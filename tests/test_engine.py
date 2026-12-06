"""Engine behaviour on the synthetic market: full paper sessions, live order handling,
crash recovery and candle timing."""
import datetime as dt
import json

import pandas as pd
import pytest

import config as cfg
from algo.engine import EndOfDay
from algo.state import State
from algo.strategies import create_engine
from conftest import DAY, FakeBroker, WARMUP_DAY


def events(name=None):
    df = pd.read_csv(cfg.EVENT_LOG)
    return df if name is None else df[df.event == name]


def trades():
    return pd.read_csv(cfg.TRADE_LOG)


@pytest.mark.parametrize("strategy", ["ORB", "CONFLUENCE"])
def test_paper_session_is_consistent(strategy, broker):
    cfg.override(STRATEGY=strategy)
    engine = create_engine(broker)
    engine.run()

    t, ev = trades(), events()
    assert len(t) >= 1, "the synthetic day should produce at least one trade"
    assert (ev.event == "ENTRY").sum() == (ev.event == "EXIT").sum() == len(t)
    assert len(t) <= engine.max_trades
    assert engine.d.trade is None and engine.d.pending is None
    assert engine.d.pnl_today == pytest.approx(t.pnl.sum())
    assert ev.event.iloc[-1] == "DAY_SUMMARY"
    saved = json.load(open(cfg.STATE_FILE))
    assert saved["date"] == DAY.isoformat() and saved["trades_today"] == len(t)


def test_live_session_leaves_no_position_or_working_order(broker):
    cfg.override(STRATEGY="ORB", PAPER_TRADE=False)
    create_engine(broker).run()

    assert len(trades()) >= 1
    assert all(q == 0 for q in broker.positions.values())
    working = [o for o in broker.orders.values() if o["status"] in ("open", "trigger pending")]
    assert working == []
    assert len(events("BROKER_SL")) == len(trades())


def test_restart_resumes_the_day(broker, clock):
    cfg.override(STRATEGY="ORB")
    clock["t"] = dt.datetime.combine(DAY, dt.time(12, 0))
    create_engine(broker).run()
    done = len(trades())
    clock["t"] = dt.datetime.combine(DAY, dt.time(14, 0))
    engine = create_engine(broker)
    assert engine.d.trades_today == done                 # count survives the restart
    assert engine.d.hi is not None                       # opening range is not rebuilt


@pytest.mark.parametrize("strategy", ["ORB", "CONFLUENCE"])
def test_pending_entry_is_adopted_after_a_crash(strategy, broker, clock):
    """Regression: CONFLUENCE used to crash on start-up here (AttributeError), on every
    restart, leaving the position without a stoploss."""
    cfg.override(STRATEGY=strategy, PAPER_TRADE=False)
    clock["t"] = dt.datetime.combine(DAY, dt.time(11, 0))
    sym = broker.option_symbols(80000)[0]
    broker.positions[sym] = 20
    with open(cfg.STATE_FILE, "w") as f:
        json.dump({"date": DAY.isoformat(),
                   "pending": {"symbol": sym, "side": "CE", "strike": 80000}}, f)

    engine = create_engine(broker)
    engine.resume()

    t = engine.d.trade
    assert t is not None and t.symbol == sym and t.qty == 20 and t.sl < t.entry < t.target
    assert broker.orders[t.sl_order]["status"] == "trigger pending"
    assert engine.d.pending is None and engine.d.trades_today == 1
    assert len(events("ENTRY_RECOVERED")) == 1


def test_partial_broker_stop_fill_is_booked(broker, clock):
    """Regression: P&L of a partially filled broker stop used to be dropped."""
    cfg.override(STRATEGY="ORB", PAPER_TRADE=False)
    clock["t"] = dt.datetime.combine(DAY, dt.time(11, 0))
    engine = create_engine(broker)
    sym = broker.option_symbols(80000)[0]
    engine.enter(sym, "CE", 80000, None)
    t = engine.d.trade
    entry, qty = t.entry, t.qty

    sl = broker.orders[t.sl_order]
    sl["trigger"] = broker.ltp(sym) + 10                # the broker stop fires now ...
    broker.partial_sl_fill = 5                          # ... but only 5 units fill
    clock["t"] += dt.timedelta(seconds=5)
    bid = broker.quote(sym)["bid"]
    engine.manage(clock["t"])

    row = trades().iloc[-1]
    assert row.reason == "SL_BROKER_PARTIAL"
    assert row.pnl == pytest.approx(5 * (sl["trigger"] - entry) + (qty - 5) * (bid - entry))
    assert engine.d.pnl_today == pytest.approx(row.pnl)
    assert broker.positions[sym] == 0


def test_a_late_candle_is_polled_quickly(broker, clock):
    """Regression: expected_bar() measured its 2-minute window from the candle START, so it
    never matched and a candle that REST published late waited up to POLL_IDLE (10 s)."""
    cfg.override(STRATEGY="CONFLUENCE", CANDLE_MINUTES=3)
    engine = create_engine(broker)
    clock["t"] = dt.datetime.combine(DAY, dt.time(10, 3, 5))
    assert engine.expected_bar() == pd.Timestamp(dt.datetime.combine(DAY, dt.time(10, 0)))
    clock["t"] = dt.datetime.combine(DAY, dt.time(10, 5, 30))
    assert engine.expected_bar() is None                # gave up after 2 minutes

    real = broker.candles
    broker.candles = lambda s, days=0, fresh=False: real(s, days, fresh).iloc[:-1]   # REST lag
    clock["t"] = dt.datetime.combine(DAY, dt.time(10, 3, 5))
    engine.look_for_entry(clock["t"])                   # sees only the 09:57 candle
    assert engine.step() == 2


@pytest.mark.parametrize("strategy", ["ORB", "CONFLUENCE"])
def test_holiday_stops_the_day(strategy, clock):
    cfg.override(STRATEGY=strategy)
    b = FakeBroker([WARMUP_DAY], clock)                 # no data for DAY
    clock["t"] = dt.datetime.combine(DAY, dt.time(9, 46))
    engine = create_engine(b)
    with pytest.raises(EndOfDay):
        for _ in range(50):
            clock["t"] += dt.timedelta(seconds=engine.step())
    engine.run()                                        # and run() ends cleanly
    assert events().event.iloc[-1] == "DAY_SUMMARY"


def test_state_ignores_another_days_file(clock):
    with open(cfg.STATE_FILE, "w") as f:
        json.dump({"date": "2020-01-01", "trades_today": 3}, f)
    assert State().d.trades_today == 0


@pytest.mark.parametrize("strategy", ["ORB", "CONFLUENCE"])
def test_day_extreme_stop_uses_sensex_day_low_or_high(strategy, broker):
    cfg.override(STRATEGY=strategy, SL_MODE="day_extreme", TARGET_POINTS=80, SL_POINTS=100,
                 PIVOT_TARGET_LEVELS=(), TSL_MODE="off")
    create_engine(broker).run()

    entries = events("ENTRY")
    assert len(entries) >= 1
    idx = broker.candles("SENSEX")
    for details in entries.details:
        e = json.loads(details)
        assert e["target"] == pytest.approx(e["price"] + 80)
        assert e["sl"] == pytest.approx(e["price"] - 100)
        assert e["index_stop"] is not None
        assert idx.low.min() <= e["index_stop"] <= idx.high.max()
