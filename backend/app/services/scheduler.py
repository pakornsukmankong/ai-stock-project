import logging
import asyncio
import time
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
from functools import lru_cache
from app.core.logging_config import local_now
from app.core.timeparse import parse_ts
from app.core.config import get_settings
from app.core.database import get_supabase_client, db
from app.core.error_monitor import monitor
from app.services.market_data import MarketDataService
from app.services.markets import market_for_symbol, any_market_open, open_market_codes, is_etf
from app.services.indicator_engine import IndicatorEngine
from app.services.signal_engine import SignalEngine
from app.services.mtf_engine import MTFEngine
from app.services.ai_analysis import AIAnalysisService
from app.services.line_notification import LineNotificationService, MONTHLY_LIMIT, SENT
from app.schemas.stock import StockSignalSummary
from app.services.splits import apply_pending_splits

logger = logging.getLogger(__name__)

# Rows scanned to work out which positions are still open. Alerts are few
# (one per user/symbol/side at most per day), so this covers a long history.
OPEN_POSITION_SCAN_LIMIT = 5000

# An armed BUY setup can only be confirmed by a trigger at least this much later.
ARM_MIN_AGE_HOURS = 12

# How often stored prices are checked against new stock splits.
SPLIT_CHECK_INTERVAL_SECONDS = 3600


class AnalysisScheduler:
    """Orchestrates the stock analysis pipeline.

    Flow:
    1. Get all active watchlist stocks
    2. Fetch market data for each
    3. Calculate indicators
    4. Run signal engine (rule-based) — the buy-on-dip gate and the
       take-profit gate (price back at its prior swing high)
    5. If either fires → AI analysis → LINE notification → Save alert
       (the sell side is opt-in per user; buy takes priority if both fire)
    """

    def __init__(self) -> None:
        self.market_data = MarketDataService()
        self.indicator_engine = IndicatorEngine()
        self.signal_engine = SignalEngine()
        self.mtf_engine = MTFEngine()
        self.ai_service = AIAnalysisService()
        self.line_service = LineNotificationService()
        # Log-noise control only (NOT gating). The AI is consulted for every
        # active signal each cycle — its 30-min cache throttles cost and the 24h
        # per-user+symbol cooldown throttles alerts. These dicts just avoid
        # repeating the same line every 5 minutes while a persistent signal stays
        # active: the rule-based "BUY/SELL SIGNAL" line is logged on the rising
        # edge, and the "AI decision" line only when the verdict changes. Keyed by
        # (symbol, kind) where kind is "BUY" or "SELL" — the two sides are tracked
        # independently.
        self._signal_active: dict[tuple[str, str], bool] = {}
        self._last_ai_action: dict[tuple[str, str], str] = {}
        # Guards against two cycles running at once (the interval job overlapping
        # a slow run, or a manual /analysis/trigger landing mid-cycle).
        self._cycle_lock = asyncio.Lock()
        # (user_id, symbol) -> price of the latest BUY alert inside the repeat-BUY
        # window. Refreshed at the start of each cycle.
        self._last_buys: dict = {}
        # symbol -> (armed_price, armed_at): buy setups seen once and waiting for a
        # lower re-trigger. Mirrors the buy_arms table so a restart keeps them.
        self._buy_arms: dict = {}
        # monotonic time of the last stock-split check (None = never)
        self._splits_checked_at = None

    @property
    def supabase(self):
        return get_supabase_client()

    @property
    def is_running(self) -> bool:
        """True while a cycle is in flight."""
        return self._cycle_lock.locked()

    async def run_analysis_cycle(self) -> None:
        """Run one complete analysis cycle for all active stocks."""
        # Skip only when EVERY supported market is closed. Symbols are filtered to
        # the currently-open exchange(s) inside the cycle, so a Thai stock is
        # analyzed during SET hours and a US stock during US hours.
        if not any_market_open():
            print(f"[{local_now():%Y-%m-%d %H:%M:%S %Z}] All markets closed. Skipping analysis.")
            return

        if self._cycle_lock.locked():
            print(f"[{local_now():%Y-%m-%d %H:%M:%S %Z}] Analysis cycle already running. Skipping.")
            return

        async with self._cycle_lock:
            await self._run_cycle()

    async def _run_cycle(self) -> None:
        print(f"[{local_now():%Y-%m-%d %H:%M:%S %Z}] Starting analysis cycle...")

        try:
            # One query up-front for the whole watcher graph, instead of one query
            # per symbol plus one per (user, symbol) pair later in the cycle.
            watchers = await self._get_watchers()
            all_symbols = list(watchers.keys())
            if not all_symbols:
                print("No active symbols to analyze.")
                monitor.log_scheduler_success()
                return

            # Forget log-state for symbols no longer watched, so a re-added symbol
            # logs its signal freshly. Keyed on ALL watched symbols (not just the
            # ones analyzed this cycle), so a closed-market symbol keeps its state
            # until its exchange opens again.
            # State is keyed by (symbol, kind) — keep entries whose symbol is still
            # watched.
            active_set = set(all_symbols)
            self._signal_active = {
                k: v for k, v in self._signal_active.items() if k[0] in active_set
            }
            self._last_ai_action = {
                k: v for k, v in self._last_ai_action.items() if k[0] in active_set
            }

            # Analyze only symbols whose exchange is open right now. US and SET
            # sessions don't overlap, so most cycles this is a single market.
            open_codes = open_market_codes()
            symbols = [s for s in all_symbols if market_for_symbol(s).code in open_codes]
            if not symbols:
                print("No watched symbols are in an open market this cycle.")
                monitor.log_scheduler_success()
                return

            # Rescale stored prices for any new stock split FIRST, so every
            # comparison below (take-profit targets, repeat guard, armed setups)
            # is on the same scale as today's quotes.
            await self._maybe_apply_splits()

            recently_alerted = await self._get_recently_alerted()
            # Positions the user was told to open — SELL is a take-profit on these.
            open_buys = await self._get_open_buy_positions()
            self._last_buys = await self._get_last_buys()
            await self._load_buy_arms()

            # Collect buy signals per user across the whole cycle so each user
            # receives ONE digest message instead of one push per signal.
            pending: dict[str, dict] = {}

            # Analyze symbols concurrently. Each symbol costs two Yahoo round-trips
            # plus heavy pandas work, so a serial loop made cycle time scale
            # linearly with watchlist size. The semaphore keeps us from tripping
            # Yahoo's rate limiting.
            concurrency = max(1, get_settings().analysis_concurrency)
            semaphore = asyncio.Semaphore(concurrency)

            async def analyze(symbol: str) -> None:
                async with semaphore:
                    await self._analyze_symbol(
                        symbol, pending, watchers, recently_alerted, open_buys
                    )

            await asyncio.gather(*(analyze(symbol) for symbol in symbols))

            await self._dispatch_notifications(pending)

            print(f"[{local_now():%Y-%m-%d %H:%M:%S %Z}] Analysis cycle complete.")
            monitor.log_scheduler_success()

        except Exception as e:
            monitor.log_scheduler_failure(str(e))
            logger.error(f"Analysis cycle FAILED: {e}")

    async def _get_watchers(self) -> dict[str, list[dict]]:
        """Map every actively-tracked symbol to the users watching it.

        Replaces the old per-symbol `_collect_users` query (N queries per cycle)
        with a single fetch of the watchlist graph.
        """
        try:
            response = await db(
                self.supabase.table("watchlist_stocks")
                .select(
                    "symbol, watchlists(user_id, "
                    "users(line_user_id, min_confidence, notify_buy, notify_sell))"
                )
                .eq("is_enabled", True)
            )

            watchers: dict[str, list[dict]] = {}
            for row in response.data:
                symbol = row.get("symbol")
                if not symbol:
                    continue

                entry = watchers.setdefault(symbol, [])

                watchlist = row.get("watchlists") or {}
                user = watchlist.get("users") or {}
                user_id = watchlist.get("user_id")
                line_user_id = user.get("line_user_id")

                # Symbols with no LINE-connected watcher still need analyzing (so
                # alerts land on the dashboard), hence the key is created above.
                if user_id and line_user_id:
                    entry.append(
                        {
                            "user_id": user_id,
                            "line_user_id": line_user_id,
                            "min_confidence": user.get("min_confidence") or "All",
                            # Columns added in migration 007; default to the
                            # pre-migration behaviour if a row predates it.
                            "notify_buy": user.get("notify_buy", True),
                            "notify_sell": user.get("notify_sell", False),
                        }
                    )

            return watchers
        except Exception as e:
            logger.error(f"Error fetching active symbols: {e}")
            return {}

    async def _get_recently_alerted(self) -> set[tuple[str, str, str]]:
        """(user_id, symbol, signal_type) triples alerted within the cooldown window.

        Keyed by signal_type so a BUY cooldown doesn't suppress a later SELL on
        the same symbol (and vice versa) — they're independent alerts.
        Fetched once per cycle instead of one query per candidate.
        """
        try:
            cooldown_hours = get_settings().alert_cooldown_hours
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=cooldown_hours)).isoformat()

            response = await db(
                self.supabase.table("alerts")
                .select("user_id, stock_symbol, signal_type")
                .gte("sent_at", cutoff)
            )

            return {
                (row["user_id"], row["stock_symbol"], row.get("signal_type", "BUY"))
                for row in response.data
            }
        except Exception as e:
            logger.error(f"Error fetching recent alerts: {e}")
            # Fail closed: an empty set would let every signal through and
            # re-alert users who are still inside their cooldown window.
            raise

    async def _maybe_apply_splits(self) -> None:
        """Apply new stock splits to stored prices, at most once an hour. Splits
        take effect at the open, so the first cycle of the day picks them up."""
        now = time.monotonic()
        if (self._splits_checked_at is not None
                and now - self._splits_checked_at < SPLIT_CHECK_INTERVAL_SECONDS):
            return
        self._splits_checked_at = now
        try:
            for split, rows in await apply_pending_splits(self.supabase):
                print(f"  SPLIT applied: {split.symbol} {split.ratio} "
                      f"(effective {split.at:%Y-%m-%d}) — rescaled {rows} alert row(s)")
        except Exception as e:
            logger.error(f"Stock-split adjustment failed: {e}")

    async def _get_last_buys(self) -> dict:
        """(user_id, symbol) -> price of the most recent BUY alert in the repeat-BUY
        window (REBUY_WINDOW_DAYS). Empty when the guard is disabled or on error —
        failing open here only means a repeat alert, never a missed first one."""
        window_days = get_settings().rebuy_window_days
        if window_days <= 0:
            return {}
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            response = await db(
                self.supabase.table("alerts")
                .select("user_id, stock_symbol, alert_price, sent_at")
                .eq("signal_type", "BUY")
                .gte("sent_at", cutoff)
                .order("sent_at", desc=True)
            )
            last: dict = {}
            for row in response.data:              # newest first
                key = (row["user_id"], row["stock_symbol"])
                if key not in last and row.get("alert_price"):
                    last[key] = float(row["alert_price"])
            return last
        except Exception as e:
            logger.error(f"Error fetching recent BUY prices: {e}")
            return {}

    # ---- BUY timing: confirmation + repeat guard ----------------------------
    async def _load_buy_arms(self) -> None:
        """Refresh armed setups from the DB, dropping expired ones. On any error
        the in-memory copy is kept, so a missing table only costs restart-safety."""
        window = timedelta(days=get_settings().buy_confirm_window_days)
        now = datetime.now(timezone.utc)
        try:
            response = await db(
                self.supabase.table("buy_arms").select("symbol, armed_price, armed_at")
            )
            self._buy_arms = {
                row["symbol"]: (float(row["armed_price"]), parse_ts(row["armed_at"]))
                for row in response.data
            }
        except Exception as e:
            logger.error(f"Error loading armed BUY setups (using in-memory copy): {e}")
        self._buy_arms = {
            sym: arm for sym, arm in self._buy_arms.items() if now - arm[1] <= window
        }

    async def _arm_buy(self, symbol: str, price: float) -> None:
        armed_at = datetime.now(timezone.utc)
        self._buy_arms[symbol] = (price, armed_at)
        await self._persist_arm(symbol, price, armed_at)

    async def _persist_arm(self, symbol: str, price: float, armed_at: datetime) -> None:
        try:
            await db(
                self.supabase.table("buy_arms").upsert(
                    {"symbol": symbol, "armed_price": price, "armed_at": armed_at.isoformat()},
                    on_conflict="symbol",
                )
            )
        except Exception as e:
            logger.error(f"Error saving armed BUY setup for {symbol}: {e}")

    def _buy_confirmed(self, symbol: str, price: float) -> bool:
        """Has an earlier, higher trigger for this symbol been confirmed by a lower
        re-trigger? Always True when confirmation is switched off."""
        settings = get_settings()
        if settings.buy_confirm_drop_pct <= 0:
            return True
        arm = self._buy_arms.get(symbol)
        if not arm:
            return False
        armed_price, armed_at = arm
        age = datetime.now(timezone.utc) - armed_at
        if age > timedelta(days=settings.buy_confirm_window_days):
            return False
        # The backtest confirmed on a LATER session, so the same trigger sliding
        # a little intraday does not count as its own confirmation.
        if age < timedelta(hours=ARM_MIN_AGE_HOURS):
            return False
        return price <= armed_price * (1 - settings.buy_confirm_drop_pct / 100)

    def _buy_allowed_for(self, user_id: str, symbol: str, price: float) -> bool:
        """A user who already got a recent BUY needs a materially lower price
        (repeat guard); anyone else needs the setup to be confirmed."""
        last_price = self._last_buys.get((user_id, symbol))
        if last_price:
            return price <= last_price * (1 - get_settings().rebuy_min_drop_pct / 100)
        return self._buy_confirmed(symbol, price)

    async def _get_open_buy_positions(self) -> dict:
        """Map (user_id, symbol) -> take-profit target for every OPEN position.

        A position is open when the user's latest alert for that symbol was a BUY.
        The target is the swing high recorded when that BUY fired — frozen, not
        re-read each cycle: a moving target drifts down during the dip and exits
        far too early (+3.9%/78% win vs +12.8%/97% frozen, Jan-2020->2026).

        A take-profit alert is only meaningful for a position you were told to
        enter, so SELL is paired against this set. Without the pairing the rule
        fires on any stock reclaiming its prior high — 8x more alerts than the
        paired round trip that was actually backtested.

        Fails closed (empty set -> no SELL alerts) rather than spamming.
        """
        try:
            response = await db(
                self.supabase.table("alerts")
                .select("user_id, stock_symbol, signal_type, sent_at, target_high")
                .order("sent_at", desc=True)
                .limit(OPEN_POSITION_SCAN_LIMIT)
            )
            latest: dict = {}
            for row in response.data:          # newest first
                key = (row["user_id"], row["stock_symbol"])
                if key not in latest:
                    latest[key] = row
            return {
                k: float(r["target_high"])
                for k, r in latest.items()
                if r.get("signal_type", "BUY") == "BUY" and r.get("target_high")
            }
        except Exception as e:
            logger.error(f"Error fetching open positions: {e}")
            return {}

    async def _analyze_symbol(
        self,
        symbol: str,
        pending: dict,
        watchers: dict[str, list[dict]],
        recently_alerted: set[tuple[str, str, str]],
        open_buys: set = frozenset(),
    ) -> None:
        """Run full analysis pipeline for a single stock symbol with multi-timeframe."""
        try:
            # Step 1: Fetch daily market data (primary timeframe)
            df = await self.market_data.fetch_ohlcv(symbol)
            if df is None or df.empty:
                return

            # Step 2: Calculate daily indicators
            indicators = self.indicator_engine.calculate(df)
            if indicators is None:
                return

            # Step 3: Run Multi-Timeframe analysis (4H + 1H), reusing the daily
            # indicators we already computed above (no redundant daily fetch).
            mtf_result = None
            try:
                mtf_result = await self.mtf_engine.analyze(
                    symbol, daily_df=df, daily_indicators=indicators
                )
            except Exception as e:
                logger.warning(f"MTF analysis failed for {symbol} (using single TF): {e}")
                mtf_result = None

            # Step 4: Run BOTH rule-based gates (buy-on-dip and sell-at-top).
            # There is NO edge-trigger gate here: the previous version locked a
            # persistently-active signal after a single AI HOLD, so a strong-trend
            # symbol was never re-evaluated. Now every active signal is sent to the
            # AI each cycle — cost is bounded by the analysis cache (~one real call
            # per 30 min) and alert spam by the 24h cooldown.
            symbol_watchers = watchers.get(symbol, [])

            buy_signal = self.signal_engine.evaluate_with_mtf(indicators, mtf_result)
            buy_score = buy_signal.mtf_adjusted_score if mtf_result else buy_signal.total_score
            self._log_rule_edge("BUY", symbol, buy_signal.is_buy_signal, buy_score, buy_signal)

            # Take-profit: has price reached the target frozen when each holder's
            # BUY fired? Targets are per-user, so a symbol can be "done" for one
            # holder and not another.
            price = indicators.current_price
            targets = {
                w["user_id"]: open_buys[(w["user_id"], symbol)]
                for w in symbol_watchers
                if (w["user_id"], symbol) in open_buys
            }
            reached = {u: t for u, t in targets.items() if t and price >= t}
            sell_fires = bool(reached)
            if targets:
                nearest = min(targets.values())
                self._log_rule_edge(
                    "SELL", symbol, sell_fires, price / nearest * 100,
                    SimpleNamespace(target_high=nearest,
                                    reasons=[f"{len(reached)}/{len(targets)} holder(s) at target"]),
                )

            # Step 5: Decide which side (if any) to send to the AI. BUY and SELL
            # setups are near mutually exclusive (a dip vs an overbought top), but
            # if both fire, BUY wins. The SELL side is opt-in and default-off, so
            # only spend an AI call on it when at least one watcher enabled it —
            # the BUY side keeps its prior behaviour (always analyzed, for the
            # dashboard and logs).
            price_now = indicators.current_price
            buy_watchers = [w for w in symbol_watchers if w.get("notify_buy", True)]
            if buy_watchers:
                buy_ready = any(
                    self._buy_allowed_for(w["user_id"], symbol, price_now) for w in buy_watchers
                )
            else:
                buy_ready = self._buy_confirmed(symbol, price_now)

            if buy_signal.is_buy_signal and not buy_ready:
                # No AI call and no alert yet (token saving). Either the setup is
                # seen for the first time — arm it and wait for a lower re-trigger
                # — or everyone watching was alerted recently near this price.
                needs_arm = not buy_watchers or any(
                    (w["user_id"], symbol) not in self._last_buys for w in buy_watchers
                )
                if needs_arm and symbol not in self._buy_arms:
                    await self._arm_buy(symbol, price_now)
                    drop = get_settings().buy_confirm_drop_pct
                    print(f"  BUY setup armed for {symbol} at ${price_now:.2f} — "
                          f"alert on a re-trigger >= {drop:g}% lower")
                self._last_ai_action.pop((symbol, "BUY"), None)
            elif buy_signal.is_buy_signal:
                await self._run_ai_side(
                    "BUY", symbol, df, indicators, mtf_result, buy_signal, buy_score,
                    pending, symbol_watchers, recently_alerted, open_buys,
                )
            elif (
                sell_fires
                and not is_etf(symbol)  # ETFs are held, not traded around
                and any(w["notify_sell"] and w["user_id"] in reached for w in symbol_watchers)
            ):
                # No market-regime gate here: a take-profit target is about the
                # position, not the market. (The old sell-at-top rule needed one
                # and still never fired — see signal_engine's SELL notes.)
                target_signal = SimpleNamespace(
                    reasons=[f"Reached take-profit target ${min(reached.values()):.2f} "
                             f"(the swing high when the buy signal fired)"],
                    mtf_confluence="not_available",
                )
                await self._run_ai_side(
                    "SELL", symbol, df, indicators, mtf_result, target_signal,
                    round(price / min(reached.values()) * 100), pending, symbol_watchers,
                    recently_alerted, reached,
                )
            else:
                # Neither side actionable — drop any remembered AI verdicts so a
                # re-arm next time re-asks rather than reusing a stale one.
                self._last_ai_action.pop((symbol, "BUY"), None)
                self._last_ai_action.pop((symbol, "SELL"), None)

        except Exception as e:
            logger.error(f"Error analyzing {symbol}: {e}")

    def _log_rule_edge(self, kind: str, symbol: str, now_active: bool, score, signal) -> None:
        """Log the (long) rule-based line only on the rising edge of a signal.

        Also forgets the AI verdict on the falling edge so a re-arm re-asks.
        """
        key = (symbol, kind)
        was_active = self._signal_active.get(key, False)
        self._signal_active[key] = now_active

        if now_active and not was_active:
            if kind == "BUY":
                print(f"  BUY SIGNAL for {symbol} (score: {score}/100, "
                      f"base: {signal.total_score}, MTF bonus: +{signal.mtf_bonus}, "
                      f"penalty: -{signal.mtf_penalty}): {signal.reasons}")
            else:
                print(f"  TAKE-PROFIT for {symbol} (at {score:.0f}% of target "
                      f"${getattr(signal, 'target_high', 0):.2f}): {signal.reasons}")

        if not now_active:
            self._last_ai_action.pop(key, None)

    async def _run_ai_side(
        self, kind, symbol, df, indicators, mtf_result, signal, score,
        pending, symbol_watchers, recently_alerted, open_buys=frozenset(),
    ) -> None:
        """Send one side's signal to the AI and, if it agrees, queue the alert."""
        summary = self._build_summary(symbol, df, indicators, mtf_result, signal, score, kind)

        # AI analysis (served from the 30-min cache when fresh).
        analysis = await self.ai_service.analyze(summary)
        if analysis is None:
            # AI failed — leave last_action untouched so the failure is retried
            # next cycle rather than remembered as a verdict.
            return

        key = (symbol, kind)
        # Only notify when the AI's verdict matches this side (a SELL setup needs
        # the AI to say SELL; anything else — HOLD, or a contrary BUY — is skipped).
        # Log the verdict only when it changes, so a steady HOLD doesn't repeat.
        if analysis.action != kind:
            if self._last_ai_action.get(key) != analysis.action:
                print(f"  AI decision for {symbol} ({kind} setup): {analysis.action} — skipping notification")
            self._last_ai_action[key] = analysis.action
            return

        if self._last_ai_action.get(key) != kind:
            print(f"  AI decision for {symbol}: {kind} — queueing alert")
        self._last_ai_action[key] = kind

        self._collect_users(
            symbol, analysis, indicators.current_price, pending,
            symbol_watchers, recently_alerted, kind, open_buys,
            (indicators.prior_swing_high or None) if kind == "BUY" else None,
        )

    def _build_summary(self, symbol, df, indicators, mtf_result, signal, score, kind) -> StockSignalSummary:
        """Build the compact AI summary. The MTF bonus/penalty is a BUY-side
        concept, so it's zeroed for the SELL side (which carries only the
        informational confluence label)."""
        mtf_bonus = getattr(signal, "mtf_bonus", 0)
        mtf_penalty = getattr(signal, "mtf_penalty", 0)
        return StockSignalSummary(
            symbol=symbol,
            price=indicators.current_price,
            score=score,
            # Trend
            ema_9=indicators.ema_9,
            ema_21=indicators.ema_21,
            ema_50=indicators.ema_50,
            ema_200=indicators.ema_200,
            macd_value=indicators.macd_value,
            macd_signal=indicators.macd_signal,
            macd_histogram=indicators.macd_histogram,
            supertrend_direction=indicators.supertrend_direction,
            supertrend_value=indicators.supertrend_value,
            # Momentum
            rsi=indicators.rsi,
            rsi_state=indicators.rsi_state,
            stoch_k=indicators.stoch_k,
            stoch_d=indicators.stoch_d,
            # Volatility
            atr=indicators.atr,
            bb_upper=indicators.bb_upper,
            bb_middle=indicators.bb_middle,
            bb_lower=indicators.bb_lower,
            bb_position=indicators.bb_position,
            # Volume
            volume_ratio=indicators.current_volume / indicators.avg_volume if indicators.avg_volume > 0 else 1.0,
            # Market Structure
            pivot=indicators.pivot_levels.pivot,
            r1=indicators.pivot_levels.r1,
            r2=indicators.pivot_levels.r2,
            s1=indicators.pivot_levels.s1,
            s2=indicators.pivot_levels.s2,
            # Patterns
            candle_patterns=indicators.candle_patterns.get_detected(),
            signal_reasons=signal.reasons,
            # Multi-Timeframe
            mtf_trend_alignment=signal.mtf_confluence,
            mtf_4h_trend=mtf_result.four_hour.trend_direction if mtf_result and mtf_result.four_hour.is_valid else "n/a",
            mtf_1h_trend=mtf_result.one_hour.trend_direction if mtf_result and mtf_result.one_hour.is_valid else "n/a",
            mtf_4h_rsi=mtf_result.four_hour.indicators.rsi if mtf_result and mtf_result.four_hour.indicators else 0.0,
            mtf_1h_rsi=mtf_result.one_hour.indicators.rsi if mtf_result and mtf_result.one_hour.indicators else 0.0,
            mtf_bonus=mtf_bonus,
            mtf_penalty=mtf_penalty,
            # Historical Candle Data
            weekly_candles=self._build_weekly_candles(df),
            daily_candles=self._build_recent_daily_candles(df),
        )

    def _build_weekly_candles(self, df) -> list[dict]:
        """Resample daily data to weekly candles (52 weeks = 1 year overview).

        Provides AI with long-term price structure:
        - Major support/resistance zones
        - Overall trend direction
        - Historical highs/lows
        """
        try:
            weekly = df.resample("W").agg({
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }).dropna()

            # Take last 52 weeks
            weekly = weekly.tail(52)

            candles = []
            for idx, row in weekly.iterrows():
                candles.append({
                    "date": idx.strftime("%Y-%m-%d"),
                    "o": round(row["open"], 2),
                    "h": round(row["high"], 2),
                    "l": round(row["low"], 2),
                    "c": round(row["close"], 2),
                    "v": int(row["volume"]),
                })
            return candles
        except Exception as e:
            logger.error(f"Error building weekly candles: {e}")
            return []

    def _build_recent_daily_candles(self, df) -> list[dict]:
        """Get last 30 daily candles for recent price action context.

        Provides AI with short-term context:
        - Recent momentum and volume patterns
        - Consolidation/breakout detection
        - Gap up/down identification
        - Recent support/resistance tests
        """
        try:
            recent = df.tail(30)

            candles = []
            for idx, row in recent.iterrows():
                candles.append({
                    "date": idx.strftime("%Y-%m-%d"),
                    "o": round(row["open"], 2),
                    "h": round(row["high"], 2),
                    "l": round(row["low"], 2),
                    "c": round(row["close"], 2),
                    "v": int(row["volume"]),
                })
            return candles
        except Exception as e:
            logger.error(f"Error building daily candles: {e}")
            return []

    def _collect_users(
        self,
        symbol: str,
        analysis: "AIAnalysisResult",
        price: float,
        pending: dict,
        watchers: list[dict],
        recently_alerted: set[tuple[str, str, str]],
        kind: str,
        open_buys=frozenset(),
        target_high: float = None,
    ) -> None:
        """Queue this signal for every eligible user into the per-user digest buckets.

        Purely in-memory: the watcher list and the cooldown set are both fetched
        once per cycle by the caller. `kind` is "BUY" or "SELL" — users are
        filtered by their per-side toggle and the cooldown is tracked per side.

        Every path that drops a signal logs why: an AI-approved signal that
        reaches nobody is the single most confusing outcome to debug from outside.
        """
        toggle_field = "notify_buy" if kind == "BUY" else "notify_sell"

        if not watchers:
            logger.info(
                f"  {symbol}: {kind} approved but no watcher has LINE connected — not sent"
            )
            return

        for watcher in watchers:
            user_id = watcher["user_id"]

            # Respect the user's per-side toggle (buy vs sell notifications).
            if not watcher.get(toggle_field, kind == "BUY"):
                continue

            if kind == "BUY" and not self._buy_allowed_for(user_id, symbol, price):
                last = self._last_buys.get((user_id, symbol))
                why = (f"got a BUY at ${last:.2f} recently — repeat suppressed until "
                       f"{get_settings().rebuy_min_drop_pct:g}% lower") if last else "setup not confirmed yet"
                logger.info(f"  {symbol}: {user_id} {why}")
                continue

            # A take-profit only makes sense on a position this user was told to
            # open, has not yet closed, and whose target price has been reached.
            if kind == "SELL" and user_id not in open_buys:
                logger.info(
                    f"  {symbol}: target reached but {user_id} has no open BUY — skipping"
                )
                continue

            # Skip if the user was already alerted for this stock+side within the
            # cooldown window (ALERT_COOLDOWN_HOURS). Logged: an AI-approved alert
            # dropped here is otherwise invisible, which reads as "the system
            # didn't notify me" with nothing in the logs to explain it.
            if (user_id, symbol, kind) in recently_alerted:
                logger.info(
                    f"  {symbol}: {user_id} already alerted ({kind}) within the last "
                    f"{get_settings().alert_cooldown_hours}h — skipping"
                )
                continue

            if not self._meets_confidence_preference(
                analysis.confidence, watcher["min_confidence"]
            ):
                logger.info(
                    f"  {symbol}: confidence {analysis.confidence} below "
                    f"{user_id}'s minimum ({watcher['min_confidence']}) — skipping"
                )
                continue

            bucket = pending.setdefault(
                user_id, {"line_user_id": watcher["line_user_id"], "items": []}
            )
            bucket["items"].append(
                {"symbol": symbol, "analysis": analysis, "price": price,
                 "target_high": target_high}
            )

    async def _dispatch_notifications(self, pending: dict) -> None:
        """Send one digest per user, with LINE monthly-quota awareness.

        - If the LINE monthly quota is exhausted, skip sending but still persist
          alerts to the DB so users can see them on the dashboard (fallback).
        - Transient LINE failures are NOT persisted, so they are retried on the
          next cycle.
        """
        if not pending:
            return

        # Check the LINE monthly quota once before sending the batch.
        monthly_limit_hit = False
        quota = await self.line_service.get_quota_status()
        if (
            quota["type"] == "limited"
            and quota.get("remaining") is not None
            and quota["remaining"] <= 0
        ):
            monthly_limit_hit = True
            print(
                f"[LINE] Monthly quota exhausted ({quota['used']}/{quota['limit']}). "
                f"Saving alerts to DB only (dashboard fallback)."
            )

        for user_id, bucket in pending.items():
            items = bucket["items"]
            should_save = False

            if monthly_limit_hit:
                # Known-exhausted: DB-only fallback, don't even attempt LINE.
                should_save = True
            else:
                message = self.line_service.format_digest(items)
                status = await self.line_service.send_text(bucket["line_user_id"], message)

                if status == SENT:
                    should_save = True
                    symbols = ", ".join(item["symbol"] for item in items)
                    logger.info(
                        f"[LINE] Sent alert to {user_id}: {len(items)} signal(s) ({symbols})"
                    )
                elif status == MONTHLY_LIMIT:
                    # Quota ran out mid-batch — fall back to DB for this and the rest.
                    monthly_limit_hit = True
                    should_save = True
                else:
                    # Transient (rate limit / other failure): leave unsaved so the
                    # next cycle retries delivery.
                    logger.warning(f"[LINE] Delivery failed for {user_id} ({status}); will retry next cycle.")

            if should_save:
                for item in items:
                    await self._save_alert(
                        user_id, item["symbol"], item["analysis"], item["price"],
                        item.get("target_high"),
                    )

    def _meets_confidence_preference(self, confidence: str, min_confidence: str) -> bool:
        """Check if alert confidence meets user's minimum preference.

        Hierarchy: High > Medium > Low
        - 'All' = receive everything
        - 'Medium' = receive Medium and High
        - 'High' = receive only High
        """
        if min_confidence == "All":
            return True

        confidence_levels = {"High": 3, "Medium": 2, "Low": 1}
        alert_level = confidence_levels.get(confidence, 0)
        min_level = confidence_levels.get(min_confidence, 0)

        return alert_level >= min_level

    async def _save_alert(
        self,
        user_id: str,
        symbol: str,
        analysis: "AIAnalysisResult",
        price: float = None,
        target_high: float = None,
    ) -> None:
        """Save alert to history. signal_type follows the AI verdict (BUY/SELL).

        A BUY also records `target_high` — the swing high price had fallen from —
        which the matching take-profit SELL later compares against.
        """
        try:
            signal_type = analysis.action if analysis.action in ("BUY", "SELL") else "BUY"
            await db(
                self.supabase.table("alerts").insert(
                    {
                        "user_id": user_id,
                        "stock_symbol": symbol,
                        "signal_type": signal_type,
                        "ai_summary": analysis.summary,
                        "confidence": analysis.confidence,
                        "reasons": analysis.reasons,
                        "alert_price": price,
                        "target_high": target_high,
                        "sent_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            )
        except Exception as e:
            logger.error(f"Error saving alert for {user_id}/{symbol}: {e}")


@lru_cache()
def get_analysis_scheduler() -> AnalysisScheduler:
    """The single scheduler instance shared by the cron job and /analysis/trigger.

    Must be a singleton: the edge-trigger state and the run lock live on the
    instance, so a per-request `AnalysisScheduler()` would both re-alert
    already-active signals and run a second cycle concurrently with the job.
    """
    return AnalysisScheduler()
