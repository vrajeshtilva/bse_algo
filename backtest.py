"""
Backtest: replays past sessions through the real engine in paper mode, with a simulated
clock and Angel One historical data (see algo/replay.py for what data is used and how).

    python backtest.py                         # last 5 trading days
    python backtest.py 2026-11-30 2026-12-04   # a date range
    python backtest.py 2026-11-30 2026-12-04 OI_FILTER=off SL_POINTS=40   # override settings

Limits:
- only expiries still listed in Angel's scrip master can be fetched. On days when the algo
  would have traded an expiry that has since expired, the next listed weekly expiry is used
  instead (more time value, so premiums and point moves differ from the real contract).
- no slippage beyond the assumed spread; brokerage and taxes not included.
Results go to backtest_results/; downloaded data is cached in backtest_cache/.
"""
import ast, os, sys, time, datetime as dt

import pandas as pd

import config as cfg
from algo import PROJECT_DIR, common
from algo.credentials import check_credentials
from algo.strategies import create_engine

OUT_DIR = os.path.join(PROJECT_DIR, "backtest_results")
CACHE_DIR = os.path.join(PROJECT_DIR, "backtest_cache")

_LOCK = None


def lock_results_dir():
    """Only one backtest may write to OUT_DIR at a time. The OS releases the lock when the
    process ends (also on a crash), so there is nothing to clean up."""
    global _LOCK
    os.makedirs(OUT_DIR, exist_ok=True)
    _LOCK = open(os.path.join(OUT_DIR, ".backtest.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            _LOCK.seek(0)
            msvcrt.locking(_LOCK.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"Another backtest is already running and writing to {OUT_DIR}. "
                 "Wait for it to finish (or stop it) and run again.")


def parse_setting(name: str, text: str):
    """Convert KEY=VALUE text to the type of the setting in config.py."""
    if not name.isupper() or not hasattr(cfg, name):
        raise ValueError(f"unknown setting {name}")
    current = getattr(cfg, name)
    if isinstance(current, bool):
        low = text.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{name} must be True or False, not {text!r}")
    if isinstance(current, dt.time):
        try:
            return dt.time.fromisoformat(text.strip())
        except ValueError:
            raise ValueError(f"{name} must be a time like 14:45, not {text!r}")
    if isinstance(current, str):
        return text
    try:
        value = ast.literal_eval(text.strip())
    except (ValueError, SyntaxError):
        raise ValueError(f"{name} must be like {current!r}, not {text!r}")
    if value is None and name in cfg._AUTO:              # None = work it out (see config.py)
        return None
    number = (int, float)
    if isinstance(current, number) and isinstance(value, number) and not isinstance(value, bool):
        return value
    if isinstance(current, tuple) and isinstance(value, tuple):
        return value
    raise ValueError(f"{name} must be like {current!r}, not {text!r}")


def parse_args(argv):
    """(dates, overrides) from the command line."""
    dates = [a for a in argv if "=" not in a]
    overrides = {}
    for a in (a for a in argv if "=" in a):
        k, v = a.split("=", 1)
        try:
            overrides[k] = parse_setting(k, v)
        except ValueError as e:
            sys.exit(str(e))
    return dates, overrides


def trading_days(b, start, end):
    r = b._call("hist", b.api.getCandleData, {
        "exchange": "BSE", "symboltoken": b.spot[2], "interval": "ONE_DAY",
        "fromdate": (start - dt.timedelta(days=1)).strftime("%Y-%m-%d 00:00"),   # daily bars are stamped 00:00
        "todate": f"{end:%Y-%m-%d} {cfg.MARKET_CLOSE:%H:%M}"}) or {}
    return sorted(d for d in {pd.to_datetime(x[0]).date() for x in r.get("data") or []} if start <= d <= end)


def report():
    if not os.path.exists(cfg.TRADE_LOG):
        print("\nNo trades in the period.")
        return
    t = pd.read_csv(cfg.TRADE_LOG)
    pd.set_option("display.width", 200)
    print("\nTRADES")
    print(t[["date", "entry_time", "exit_time", "symbol", "qty", "entry", "exit", "target",
             "target_src", "reason", "pnl"]].to_string(index=False))
    per_day = t.groupby("date").pnl.agg(["count", "sum"]).rename(columns={"count": "trades", "sum": "pnl"})
    print("\nBY DAY"); print(per_day.to_string())
    wins = (t.pnl > 0).sum()
    print(f"\nTOTAL  trades={len(t)}  wins={wins}  losses={len(t) - wins}  "
          f"gross P&L=Rs {t.pnl.sum():,.2f}  (before brokerage and taxes)")
    print(f"Files: {os.path.join(OUT_DIR, cfg.TRADE_LOG)}  and  {os.path.join(OUT_DIR, cfg.EVENT_LOG)}")


def main(argv):
    dates, overrides = parse_args(argv)
    for k, v in overrides.items():
        print(f"override {k} = {v!r}")
    cfg.override(**{**overrides, "PAPER_TRADE": True, "USE_WEBSOCKET": False})
    try:
        cfg.validate()
    except ValueError as e:
        sys.exit(str(e))
    lock_results_dir()
    check_credentials()
    from algo.angel_broker import AngelBroker          # needs smartapi-python
    from algo import replay

    today = common.now_ist().date()
    if len(dates) >= 2:
        start, end = (dt.date.fromisoformat(x) for x in dates[:2])
    else:
        start, end = today - dt.timedelta(days=10), today - dt.timedelta(days=1)

    b = AngelBroker()
    days = [d for d in trading_days(b, start, end) if d < today]
    if len(dates) < 2:
        days = days[-5:]
    if not days:
        print("no trading days in range")
        return
    print(f"Backtest {days[0]} .. {days[-1]} ({len(days)} days), contracts expiry {b.expiry}, "
          f"lot size {b.lot_size}, {cfg.LOTS} lot(s), strategy {cfg.STRATEGY} "
          f"({cfg.CANDLE_MINUTES}-min candles)" + ("" if cfg.STRATEGY == "CONFLUENCE" else
                                                   f", SMA_MODE={cfg.SMA_MODE}, OI_FILTER={cfg.OI_FILTER}"))

    for f in (cfg.TRADE_LOG, cfg.EVENT_LOG, cfg.STATE_FILE, cfg.SIGNAL_LOG):
        p = os.path.join(OUT_DIR, f)
        if os.path.exists(p):
            os.remove(p)
    data = replay.HistData(b, days[0], days[-1], CACHE_DIR)
    clock = {"t": dt.datetime.combine(days[0], dt.time(9, 10))}
    replay.install(b, replay.Replay(b, data, clock))
    os.chdir(OUT_DIR)

    t0 = time.monotonic()
    for d in days:
        clock["t"] = dt.datetime.combine(d, dt.time(9, 10))
        b.today = d
        print(f"\n=== {d:%a %d %b %Y} ===" + ("   (stand-in expiry: real weekly contract has expired)"
                                              if d < b.expiry - dt.timedelta(days=7) else ""))
        create_engine(b).run()
    print(f"\nreplay took {time.monotonic() - t0:.0f}s")
    report()


if __name__ == "__main__":
    main(sys.argv[1:])
