"""Keep stored prices on the same scale as live quotes across stock splits.

Alert rows (entry price, take-profit target, 1/3/7-day prices) and armed BUY
setups store the share price of the moment they were recorded. Yahoo's quotes
are split-adjusted, so after a split every comparison against a stored price is
off by the split ratio — SNDK split 8:1 on 2026-11-20 and its $1,802 target
became unreachable against ~$90 quotes. Depending on the direction the failure
is silent (forward split: targets never reached) or loud (reverse split, or a
double adjustment: targets suddenly below price -> false take-profits).

`apply_pending_splits` rescales every row recorded before each split, exactly
once, using the `applied_splits` ledger (migration 011). A split is CLAIMED in
the ledger before any row is touched: if something then fails part-way the
worst case is a few rows left unadjusted (silent), never a split applied twice.
Without the ledger nothing is adjusted at all.
"""
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone

from app.core.database import db
from app.core.http_client import get_http_client
from app.core.timeparse import parse_ts

logger = logging.getLogger(__name__)

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
# Look back as far as alerts are kept (ALERTS_RETENTION_DAYS defaults to 730).
_SPLIT_LOOKBACK = "2y"

# (stored price column, stored return column) recorded N days after the alert.
_PRICE_AFTER = (
    ("price_after_1d", "return_1d"),
    ("price_after_3d", "return_3d"),
    ("price_after_7d", "return_7d"),
)


@dataclass(frozen=True)
class Split:
    symbol: str
    at: datetime          # effective at this instant (Yahoo: the ex-date's open)
    numerator: float      # 8 for an 8:1 split
    denominator: float    # 1 for an 8:1 split
    ratio: str            # "8:1"

    @property
    def price_factor(self) -> float:
        """Multiply a pre-split price by this to put it on the post-split scale."""
        return self.denominator / self.numerator


async def fetch_splits(symbol: str) -> list:
    """Splits Yahoo reports for `symbol` over the lookback window, oldest first."""
    client = get_http_client()
    response = await client.get(
        f"{_CHART_URL}/{symbol.upper()}",
        params={"interval": "1d", "range": _SPLIT_LOOKBACK, "events": "split"},
        timeout=15.0,
    )
    response.raise_for_status()
    result = response.json()["chart"]["result"][0]
    events = (result.get("events") or {}).get("splits") or {}

    splits = []
    for event in events.values():
        numerator = float(event.get("numerator") or 0)
        denominator = float(event.get("denominator") or 0)
        if numerator <= 0 or denominator <= 0 or numerator == denominator:
            continue
        splits.append(Split(
            symbol=symbol,
            at=datetime.fromtimestamp(event["date"], timezone.utc),
            numerator=numerator,
            denominator=denominator,
            ratio=event.get("splitRatio") or f"{numerator:g}:{denominator:g}",
        ))
    return sorted(splits, key=lambda s: s.at)


def adjust_alert_row(row: dict, factor: float) -> dict:
    """Column updates that put a pre-split alert row on the post-split scale.

    Entry and target were recorded before the split by definition. A 1/3/7-day
    price may have been recorded after it (an alert a few days before a split),
    in which case it is already on the new scale and its stored return is wrong;
    which scale a value is on is decided by whichever of the old or new entry
    price it sits closer to (in log terms) — unambiguous for any real split.
    """
    alert = row.get("alert_price")
    if alert is None or float(alert) <= 0:
        return {}
    old_entry = float(alert)
    new_entry = old_entry * factor

    updates = {"alert_price": round(new_entry, 6)}
    if row.get("target_high") is not None:
        updates["target_high"] = round(float(row["target_high"]) * factor, 6)

    for price_col, return_col in _PRICE_AFTER:
        value = row.get(price_col)
        if value is None or float(value) <= 0:
            continue
        price = float(value)
        on_old_scale = abs(math.log(price / old_entry)) <= abs(math.log(price / new_entry))
        if on_old_scale:
            # Ratio to the entry is unchanged, so the stored return stays valid.
            updates[price_col] = round(price * factor, 6)
        else:
            # Recorded after the split against a pre-split entry: the stored
            # return was computed across scales. Recompute it (signal-oriented:
            # inverted for SELL, as the performance tracker stores it).
            raw = (price / new_entry - 1) * 100
            updates[return_col] = round(-raw if row.get("signal_type") == "SELL" else raw, 2)
    return updates


# ---- data access (module-level so tests can replace them) --------------------

async def _load_ledger(supabase) -> set:
    response = await db(supabase.table("applied_splits").select("symbol, split_at"))
    return {(r["symbol"], parse_ts(r["split_at"])) for r in response.data}


async def _claim(supabase, split: Split) -> bool:
    """Record the split as applied. False if it could not be claimed (already
    there, or any error) — the caller must then leave the rows alone."""
    try:
        await db(supabase.table("applied_splits").insert({
            "symbol": split.symbol,
            "split_at": split.at.isoformat(),
            "ratio": split.ratio,
        }))
        return True
    except Exception as e:
        logger.error(f"[splits] could not claim {split.symbol} {split.ratio} @ {split.at}: {e}")
        return False


async def _tracked_symbols(supabase) -> set:
    alerts = await db(
        supabase.table("alerts").select("stock_symbol").not_.is_("alert_price", "null")
    )
    arms = await db(supabase.table("buy_arms").select("symbol"))
    return {r["stock_symbol"] for r in alerts.data} | {r["symbol"] for r in arms.data}


async def _alert_rows_before(supabase, split: Split) -> list:
    response = await db(
        supabase.table("alerts")
        .select("id, signal_type, alert_price, target_high, price_after_1d, "
                "price_after_3d, price_after_7d")
        .eq("stock_symbol", split.symbol)
        .lt("sent_at", split.at.isoformat())
        .not_.is_("alert_price", "null")
    )
    return response.data


async def _update_alert(supabase, row_id: str, updates: dict) -> None:
    await db(supabase.table("alerts").update(updates).eq("id", row_id))


async def _arm_rows_before(supabase, split: Split) -> list:
    response = await db(
        supabase.table("buy_arms")
        .select("symbol, armed_price")
        .eq("symbol", split.symbol)
        .lt("armed_at", split.at.isoformat())
    )
    return response.data


async def _update_arm(supabase, symbol: str, price: float) -> None:
    await db(supabase.table("buy_arms").update({"armed_price": price}).eq("symbol", symbol))


# ---- the job ------------------------------------------------------------------

async def apply_pending_splits(supabase) -> list:
    """Rescale stored prices for every split not yet in the ledger.

    Returns the splits applied this run, as (split, alert rows changed).
    """
    try:
        ledger = await _load_ledger(supabase)
    except Exception as e:
        # No ledger, no adjustments: applying a split twice is worse than not at all.
        logger.error(f"[splits] ledger unavailable, skipping split adjustment: {e}")
        return []

    applied = []
    for symbol in sorted(await _tracked_symbols(supabase)):
        try:
            splits = await fetch_splits(symbol)
        except Exception as e:
            logger.warning(f"[splits] could not fetch splits for {symbol}: {e}")
            continue

        for split in splits:
            if (split.symbol, split.at) in ledger:
                continue
            rows = await _alert_rows_before(supabase, split)
            arms = await _arm_rows_before(supabase, split)
            if not rows and not arms:
                continue        # nothing recorded before it — nothing to rescale
            if not await _claim(supabase, split):
                continue
            ledger.add((split.symbol, split.at))

            changed = 0
            for row in rows:
                updates = adjust_alert_row(row, split.price_factor)
                if updates:
                    await _update_alert(supabase, row["id"], updates)
                    changed += 1
            for arm in arms:
                await _update_arm(
                    supabase, arm["symbol"], round(float(arm["armed_price"]) * split.price_factor, 6)
                )
            applied.append((split, changed))
    return applied
