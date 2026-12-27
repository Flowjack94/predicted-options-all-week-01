"""Unit tests for the Meridian Options Theta strategy helpers."""

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bind
import bot


def test_bind_nonce_shape():
    nonce = bind.bind_nonce("predicted-options-all-week-01", "acct", "agt_x")
    assert len(nonce) == 44
    assert nonce.startswith("mf1:")
    assert all(ch in "abcdefghijklmnopqrstuvwxyz234567" for ch in nonce[4:])


def test_option_symbols_only():
    assert bot.is_option_symbol("BTC_USDC-29JAN27-55000-C")
    assert bot.is_option_symbol("ETH_USDC-29JAN27-1400-P")
    assert bot.is_option_symbol("SPY270115P00695000")
    assert not bot.is_option_symbol("BTC-USD")
    assert not bot.is_option_symbol("SPY")
    assert not bot.is_option_symbol("BTC-PERP.HYPERLIQUID")


def test_strike_selection():
    assert bot.round_to_step(50143 * 1.10, 1000) == 55000
    assert bot.round_to_step(50143 * 0.90, 1000) == 45000
    assert bot.round_to_step(1605 * 1.12, 100) == 1800
    assert bot.round_to_step(1605 * 0.88, 100) == 1400
    assert bot.deribit_symbol("BTC_USDC", 55000, "C") == "BTC_USDC-29JAN27-55000-C"


def test_spy_put_symbol():
    symbol, strike = bot.spy_put_symbol(740.23)
    assert strike == 695.0
    assert symbol == "SPY270115P00695000"
    assert bot.OCC_RE.match(symbol)


def test_bs_put_bounds():
    atm = bot.bs_put(740.0, 740.0, 18 / 365)
    otm = bot.bs_put(740.0, 695.0, 18 / 365)
    far = bot.bs_put(740.0, 600.0, 18 / 365)
    assert atm > otm > far >= 0.0
    assert 0.05 < otm < 3.0  # ~6% OTM, 18 days, 17% vol: small but real
    assert bot.bs_put(740.0, 695.0, 0) == 0.0


def test_exit_rules():
    # Stop: mark at 1.9x entry premium.
    assert bot.exit_reason(190.0, 100.0, 50000, 55000, "C", 5) == "stop"
    # Strike proximity both sides.
    assert bot.exit_reason(120.0, 100.0, 54000, 55000, "C", 5) == "strike-proximity"
    assert bot.exit_reason(120.0, 100.0, 46000, 45000, "P", 5) == "strike-proximity"
    # Take profit only after a day held.
    assert bot.exit_reason(30.0, 100.0, 50000, 55000, "C", 30) == "take-profit"
    assert bot.exit_reason(30.0, 100.0, 50000, 55000, "C", 5) is None
    # Quiet middle: hold.
    assert bot.exit_reason(90.0, 100.0, 50000, 55000, "C", 30) is None
    assert bot.exit_reason(90.0, 100.0, 50000, 45000, "P", 30) is None


def test_nyse_session():
    # Monday 2026-12-28 15:00 UTC = 10:00 EST: open.
    assert bot.in_nyse_session(datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc))
    # Sunday: closed. Before open / after close: closed.
    assert not bot.in_nyse_session(datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc))
    assert not bot.in_nyse_session(datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc))
    assert not bot.in_nyse_session(datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc))
    # New Year's Day 2027 (Friday): holiday.
    assert not bot.in_nyse_session(datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc))
    # Final session Monday 2027-01-04: open.
    assert bot.in_nyse_session(datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc))


def test_qty_formatting():
    assert bot.fmt_qty(0.15, 2) == "0.15"
    assert bot.fmt_qty(0.8, 1) == "0.8"
    assert bot.fmt_qty(1, 0) == "1"
