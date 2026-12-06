"""Pure strategy maths: indicators, ORB rules, CONFLUENCE rules."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

import config as cfg
from algo import indicators as ind
from algo.strategies import confluence_rules as conf
from algo.strategies import orb_rules as orb


def candles(closes, start="2026-11-24 09:15", minutes=3, volume=None):
    t = pd.date_range(start, periods=len(closes), freq=f"{minutes}min")
    c = pd.Series(closes, dtype=float)
    df = pd.DataFrame({"time": t, "open": c.shift(1).fillna(c.iloc[0]), "high": c + 2,
                       "low": c - 2, "close": c})
    if volume is not None:
        df["volume"] = pd.Series(volume, dtype=float)
    return df


# ---------------- indicators ----------------
def test_rsi_is_100_when_price_only_rises():
    r = ind.rsi(pd.Series(np.arange(1.0, 40.0)), 14)
    assert r.iloc[:13].isna().all() and (r.iloc[13:] == 100).all()


def test_macd_histogram_is_line_minus_signal():
    line, sig, hist = ind.macd(pd.Series(np.sin(np.arange(80) / 5) * 50 + 1000))
    assert np.allclose((line - sig).dropna(), hist.dropna())


def test_vwap_restarts_each_day():
    a = candles([100, 110], start="2026-11-23 15:24", volume=[1, 1])
    b = candles([200, 220], start="2026-11-24 09:15", volume=[1, 3])
    v = ind.vwap(pd.concat([a, b], ignore_index=True))
    assert v.iloc[2] == pytest.approx(200) and v.iloc[3] == pytest.approx((200 + 3 * 220) / 4)


# ---------------- ORB ----------------
def test_orb_levels_use_only_the_opening_range():
    df = candles([100, 105, 98, 130, 90], minutes=5)
    assert orb.get_orb_levels(df, dt.date(2026, 11, 24)) == (107.0, 96.0, 3)


def chain(ce_oi, pe_oi, strikes=(79800, 79900, 80000, 80100, 80200)):
    n = len(strikes)
    return pd.DataFrame({"strike": strikes, "ce_oi": ce_oi, "pe_oi": pe_oi,
                         "ce_ltp": [100.0] * n, "pe_ltp": [100.0] * n})


def test_max_pain_and_oi_walls():
    c = chain([0, 0, 50, 900, 100], [100, 800, 50, 0, 0])
    assert orb.max_pain(c) == 80000
    assert orb.oi_levels(c) == (79900, 80100)          # (support, resistance)


@pytest.mark.parametrize("m, side, expected", [
    ({"resistance": 80100, "support": 79000}, "CE", None),                   # call wall too close
    ({"bias": "BEARISH"}, "CE", None),                                       # OI bias opposes
    ({"max_pain": 80300, "max_pain_shift": 200, "bias": "BULLISH"}, "CE", 80100),   # 1 OTM
    ({"max_pain": 79700, "max_pain_shift": -200}, "CE", 79900),              # 1 ITM
    ({}, "PE", 80000),                                                       # ATM
])
def test_select_strike(m, side, expected):
    base = {"max_pain": 80000, "max_pain_shift": 0, "bias": "NEUTRAL",
            "support": 70000, "resistance": 90000}
    strike, _ = orb.select_strike(80010.0, side, {**base, **m})
    assert strike == expected


def test_pivot_target_used_only_when_nearer_and_far_enough():
    cfg.override(TARGET_POINTS=100, SL_POINTS=30)
    assert orb.initial_exit_levels(200, {"R1": 260, "R2": 320}) == (260, 170, "R1")
    assert orb.initial_exit_levels(200, {"R1": 210, "R2": 350}) == (300, 170, "+100")


def test_step_trailing_never_trails_into_a_loss():
    cfg.override(TSL_MODE="step", TSL_STEP=30, TSL_TRAIL=30)
    assert orb.manage_trailing_sl(200, 170, 170, 229) == 170
    assert orb.manage_trailing_sl(200, 170, 170, 230) == 200       # breakeven at +30
    assert orb.manage_trailing_sl(200, 170, 230, 210) == 230       # never lowered


# ---------------- CONFLUENCE ----------------
def test_structure_stop_is_clamped_and_target_is_2r():
    cfg.override(CONF_SL_MIN_POINTS=20, CONF_SL_MAX_POINTS=50, CONF_RR=2.0, CONF_SL_BUFFER=1.0)
    assert conf.structure_exit_levels(200, 171)[:2] == (260, 170)     # 30 risk
    assert conf.structure_exit_levels(200, 195)[:2] == (240, 180)     # min 20
    assert conf.structure_exit_levels(200, 100)[:2] == (300, 150)     # max 50
    assert conf.structure_exit_levels(200, None)[:2] == (300, 150)


def test_trailing_stop_starts_at_1r():
    cfg.override(CONF_TRAIL_START_R=1.0, CONF_TRAIL_SMA_BUFFER=5)
    assert conf.trailing_stop(200, 170, 170, 229) == 170
    assert conf.trailing_stop(200, 170, 170, 230) == 200
    assert conf.trailing_stop(200, 170, 200, 260, sma9=240) == 235


def zigzag_uptrend(final_volumes):
    """A choppy uptrend (RSI stays in the 55-80 band) ending in 3 candles of given volume."""
    closes = list(80000 + np.cumsum([0] + [6, -4] * 20 + [5, 6, 7]))
    return candles(closes, volume=[1000.0] * (len(closes) - 3) + final_volumes)


def test_confluence_buys_a_call_when_all_five_conditions_hold():
    cfg.override(CONF_USE_RSI=True, CONF_RSI_BULL=55, CONF_RSI_BULL_MAX=80)
    sig = conf.check_confluence(conf.add_indicators(zigzag_uptrend([1500, 2000, 2600])))
    assert sig["side"] == "CE"
    assert all(sig["ce"].values())
    assert [k for k, ok in sig["pe"].items() if ok] == ["volume"]   # rising volume is shared
    assert 55 < sig["values"]["rsi"] < 80


def test_confluence_needs_rising_volume():
    cfg.override(CONF_USE_RSI=True, CONF_RSI_BULL=55, CONF_RSI_BULL_MAX=80)
    sig = conf.check_confluence(conf.add_indicators(zigzag_uptrend([1500, 2600, 2000])))
    assert sig["side"] is None
    assert [k for k, ok in sig["ce"].items() if not ok] == ["volume"]
    assert "CE failed: volume" in sig["skip"]


def test_reversal_exit():
    df = pd.DataFrame({"close": [100.0], "sma_slow": [105.0], "vwap": [103.0]})
    assert conf.reversal(df, "CE") and not conf.reversal(df, "PE")


def test_confluence_rsi_condition_can_be_switched_off():
    # a steady climb pushes RSI above the 80 cap, so only the RSI condition fails
    closes = list(80000 + np.cumsum([0] + [6, -2] * 20 + [5, 6, 7]))
    df = conf.add_indicators(candles(closes, volume=[1000.0] * (len(closes) - 3) + [1500, 2000, 2600]))

    cfg.override(CONF_USE_RSI=True, CONF_RSI_BULL=55, CONF_RSI_BULL_MAX=80)
    sig = conf.check_confluence(df)
    assert sig["side"] is None
    assert [k for k, ok in sig["ce"].items() if not ok] == ["rsi"]

    cfg.override(CONF_USE_RSI=False)
    sig = conf.check_confluence(df)
    assert sig["side"] == "CE" and "rsi" not in sig["ce"]
    assert sig["values"]["rsi"] is not None                     # still logged
