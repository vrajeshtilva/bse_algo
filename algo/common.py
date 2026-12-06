"""Shared helpers: IST clock, logging (text log + events CSV), strike and candle-time maths.

Other modules always call the clock through this module (common.now_ist(), common.sleep(),
common.monotonic()) and never `from algo.common import now_ist`, so the backtest and the
tests can replace the clock in one place."""
import csv, json, logging, os, threading, time, datetime as dt

import config as cfg

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))   # India has no DST


class OrderError(Exception):
    """Order refused or not filled (the broker definitely did not execute it)."""


def now_ist() -> dt.datetime:
    """Current IST wall-clock time (naive), independent of the machine's timezone."""
    return dt.datetime.now(IST).replace(tzinfo=None)


def sleep(seconds: float):
    time.sleep(seconds)


def monotonic() -> float:
    return time.monotonic()


def round_tick(x: float, tick: float = 0.05) -> float:
    return round(round(x / tick) * tick, 2)


# ---------------- strikes and candle times ----------------
def atm_strike(spot: float) -> int:
    """Strike nearest to spot."""
    return int(round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP)


def strike_band(spot: float, n: int) -> range:
    """Strikes from ATM - n steps to ATM + n steps."""
    atm, step = atm_strike(spot), cfg.STRIKE_STEP
    return range(atm - n * step, atm + n * step + 1, step)


def bar_length() -> dt.timedelta:
    """Length of a signal candle (read at run time: the backtest can change it)."""
    return dt.timedelta(minutes=cfg.CANDLE_MINUTES)


def bar_start(t):
    """Start of the candle containing t (works for datetime and pandas Timestamp)."""
    return t.replace(minute=t.minute - t.minute % cfg.CANDLE_MINUTES, second=0, microsecond=0)


# ---------------- logging ----------------
_logger = None
_event_lock = threading.Lock()                 # events.csv is written by the feed thread too


def _get_logger():
    global _logger
    if _logger is None:
        _logger = logging.getLogger("sensex_algo")
        _logger.setLevel(logging.INFO)
        _logger.propagate = False
        fmt = logging.Formatter("%(message)s")
        h = logging.StreamHandler(); h.setFormatter(fmt); _logger.addHandler(h)
        try:
            os.makedirs(cfg.LOG_DIR, exist_ok=True)
            fh = logging.FileHandler(os.path.join(cfg.LOG_DIR, f"algo_{now_ist().date()}.log"),
                                     encoding="utf-8")
            fh.setFormatter(fmt); _logger.addHandler(fh)
        except OSError as e:
            print(f"cannot open log file: {e}")
    return _logger


def log(*a):
    _get_logger().info(" ".join([now_ist().strftime("%H:%M:%S"), *map(str, a)]))


def event(name: str, **fields):
    """Structured record of a signal / strike metric / order / TSL update -> events.csv"""
    ts = now_ist()
    try:
        with _event_lock, open(cfg.EVENT_LOG, "a", newline="", encoding="utf-8") as f:
            new = f.tell() == 0
            w = csv.writer(f)
            if new:
                w.writerow(["date", "time", "event", "paper", "details"])
            w.writerow([ts.date(), ts.strftime("%H:%M:%S"), name, cfg.PAPER_TRADE,
                        json.dumps(fields, default=str)])
    except OSError as e:
        log(f"cannot write {cfg.EVENT_LOG}: {e}")
    log(f"[{name}] " + "  ".join(f"{k}={v}" for k, v in fields.items()))
