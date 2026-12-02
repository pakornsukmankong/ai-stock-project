"""Stock-split adjustment of stored prices."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import splits as sp

SNDK_SPLIT = sp.Split("SNDK", datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc), 8.0, 1.0, "8:1")


def test_price_factor():
    assert SNDK_SPLIT.price_factor == 0.125
    reverse = sp.Split("X", SNDK_SPLIT.at, 1.0, 10.0, "1:10")
    assert reverse.price_factor == 10.0


def test_sndk_row_is_rescaled_with_returns_untouched():
    """The real production row: entry, target and every 1/3/7-day price were
    recorded before the 8:1 split, so all of them divide by 8 and the stored
    returns (ratios) stay as they are."""
    row = {"signal_type": "BUY", "alert_price": 1351.408447265625, "target_high": 1802.0,
           "price_after_1d": 1299.300048828125, "price_after_3d": 1371.1199951171875,
           "price_after_7d": 1238.030029296875}
    u = sp.adjust_alert_row(row, SNDK_SPLIT.price_factor)
    assert round(u["alert_price"], 2) == 168.93
    assert round(u["target_high"], 2) == 225.25
    assert round(u["price_after_1d"], 2) == 162.41
    assert round(u["price_after_7d"], 2) == 154.75
    assert not {"return_1d", "return_3d", "return_7d"} & u.keys()


def test_price_recorded_after_the_split_keeps_its_value_and_fixes_its_return():
    """Alert 3 days before an 8:1 split: the 7-day price is already post-split
    (130 against a 1000 entry looks like -87%); it is really +4%."""
    row = {"signal_type": "BUY", "alert_price": 1000.0, "target_high": None,
           "price_after_1d": 1010.0, "price_after_3d": None, "price_after_7d": 130.0}
    u = sp.adjust_alert_row(row, 0.125)
    assert u["alert_price"] == 125.0
    assert u["price_after_1d"] == 126.25          # pre-split -> rescaled
    assert "price_after_7d" not in u              # post-split -> left alone
    assert u["return_7d"] == 4.0                  # recomputed
    assert "target_high" not in u


def test_sell_return_is_signal_oriented():
    row = {"signal_type": "SELL", "alert_price": 1000.0, "price_after_7d": 130.0}
    assert sp.adjust_alert_row(row, 0.125)["return_7d"] == -4.0


def test_row_without_a_price_is_ignored():
    assert sp.adjust_alert_row({"signal_type": "DAILY_BRIEFING:US", "alert_price": None}, 0.125) == {}


# ---- the job: exactly-once via the ledger -------------------------------------

def _wire(monkeypatch, *, ledger=frozenset(), ledger_error=None, claim=True):
    """Replace every DB/network touchpoint and return the update spies."""
    row = {"id": "r1", "signal_type": "BUY", "alert_price": 1351.41, "target_high": 1802.0,
           "price_after_1d": None, "price_after_3d": None, "price_after_7d": None}
    if ledger_error:
        monkeypatch.setattr(sp, "_load_ledger", AsyncMock(side_effect=ledger_error))
    else:
        monkeypatch.setattr(sp, "_load_ledger", AsyncMock(return_value=set(ledger)))
    monkeypatch.setattr(sp, "_tracked_symbols", AsyncMock(return_value={"SNDK"}))
    monkeypatch.setattr(sp, "fetch_splits", AsyncMock(return_value=[SNDK_SPLIT]))
    monkeypatch.setattr(sp, "_alert_rows_before", AsyncMock(return_value=[row]))
    monkeypatch.setattr(sp, "_arm_rows_before", AsyncMock(return_value=[{"symbol": "SNDK", "armed_price": 160.0}]))
    monkeypatch.setattr(sp, "_claim", AsyncMock(return_value=claim))
    upd_alert, upd_arm = AsyncMock(), AsyncMock()
    monkeypatch.setattr(sp, "_update_alert", upd_alert)
    monkeypatch.setattr(sp, "_update_arm", upd_arm)
    return upd_alert, upd_arm


@pytest.mark.asyncio
async def test_new_split_is_claimed_then_applied(monkeypatch):
    upd_alert, upd_arm = _wire(monkeypatch)
    applied = await sp.apply_pending_splits(None)
    assert [(s.symbol, n) for s, n in applied] == [("SNDK", 1)]
    sp._claim.assert_awaited_once()
    args = upd_alert.await_args.args
    assert args[1] == "r1" and round(args[2]["target_high"], 2) == 225.25
    upd_arm.assert_awaited_once_with(None, "SNDK", 20.0)


@pytest.mark.asyncio
async def test_split_already_in_ledger_is_never_applied_again(monkeypatch):
    upd_alert, upd_arm = _wire(monkeypatch, ledger={("SNDK", SNDK_SPLIT.at)})
    assert await sp.apply_pending_splits(None) == []
    upd_alert.assert_not_awaited(); upd_arm.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_ledger_means_no_adjustment(monkeypatch):
    upd_alert, upd_arm = _wire(monkeypatch, ledger_error=RuntimeError("table missing"))
    assert await sp.apply_pending_splits(None) == []
    upd_alert.assert_not_awaited(); upd_arm.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_claim_leaves_rows_alone(monkeypatch):
    upd_alert, upd_arm = _wire(monkeypatch, claim=False)
    assert await sp.apply_pending_splits(None) == []
    upd_alert.assert_not_awaited(); upd_arm.assert_not_awaited()
