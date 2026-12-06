import datetime as dt

import pytest

import backtest
import config as cfg


def test_defaults_follow_the_strategy():
    cfg.override(STRATEGY="ORB", CANDLE_MINUTES=None)        # None = the strategy's own timeframe
    assert cfg.CANDLE_MINUTES == 5
    assert (cfg.EVENT_LOG, cfg.TRADE_LOG, cfg.STATE_FILE) == ("events.csv", "trades.csv", "algo_state.json")
    cfg.override(STRATEGY="CONFLUENCE")
    assert cfg.CANDLE_MINUTES == 3
    assert cfg.STATE_FILE == "algo_state_confluence.json"


def test_explicit_candle_minutes_survive_a_strategy_change():
    cfg.override(CANDLE_MINUTES=15)
    cfg.override(STRATEGY="ORB")
    assert cfg.CANDLE_MINUTES == 15


def test_min_target_points_follows_sl_points_unless_set():
    cfg.override(SL_POINTS=40)
    assert cfg.MIN_TARGET_POINTS == 40
    cfg.override(MIN_TARGET_POINTS=25, SL_POINTS=60)
    assert cfg.MIN_TARGET_POINTS == 25


def test_unknown_or_derived_settings_are_refused():
    with pytest.raises(KeyError):
        cfg.override(NOT_A_SETTING=1)
    with pytest.raises(KeyError):
        cfg.override(EVENT_LOG="x.csv")


def test_validate_reports_typos():
    cfg.validate()
    cfg.override(TSL_MODE="SMA9", CANDLE_MINUTES=10)
    with pytest.raises(ValueError) as e:
        cfg.validate()
    assert "TSL_MODE" in str(e.value) and "CANDLE_MINUTES" in str(e.value)


@pytest.mark.parametrize("name, text, expected", [
    ("CONF_REVERSAL_EXIT", "False", False),
    ("CONF_REVERSAL_EXIT", "true", True),
    ("SL_POINTS", "40", 40),
    ("ENTRY_LIMIT_BUFFER_PCT", "0.5", 0.5),
    ("CONF_MACD", "8,21,5", (8, 21, 5)),
    ("ENTRY_CUTOFF", "14:30", dt.time(14, 30)),
    ("OI_FILTER", "off", "off"),
    ("MIN_TARGET_POINTS", "None", None),
])
def test_backtest_overrides_keep_the_setting_type(name, text, expected):
    assert backtest.parse_setting(name, text) == expected


@pytest.mark.parametrize("name, text", [
    ("CONF_REVERSAL_EXIT", "maybe"),
    ("SL_POINTS", "abc"),
    ("SL_POINTS", "True"),
    ("ENTRY_CUTOFF", "late"),
    ("NOPE", "1"),
])
def test_backtest_overrides_reject_bad_values(name, text):
    with pytest.raises(ValueError):
        backtest.parse_setting(name, text)
