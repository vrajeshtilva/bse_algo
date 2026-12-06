"""
The day's persisted progress (open trade, trade count, P&L, ...) and the closed-trade log.
"""
import csv, json, os
from dataclasses import dataclass, asdict
from typing import Optional

import config as cfg
from algo import common
from algo.common import log


@dataclass
class Trade:
    symbol: str; side: str; strike: int; qty: int; entry: float
    target: float; sl: float; initial_sl: float; peak: float
    target_src: str = ""
    idx_stop: Optional[float] = None     # SENSEX level for SL_MODE="breakout_candle"/"day_extreme"
    sl_order: Optional[str] = None
    entry_time: str = ""
    realized: float = 0.0                # P&L already booked by partial exits

    def reduce(self, filled: int, price: float):
        """Book a partial exit of `filled` units at `price`; the rest stays open."""
        self.realized = round(self.realized + (price - self.entry) * filled, 2)
        self.qty -= filled


@dataclass
class DayState:
    date: str = ""
    trades_today: int = 0
    pnl_today: float = 0.0
    halted: str = ""                      # non-empty = no more entries today (reason)
    hi: Optional[float] = None
    lo: Optional[float] = None
    oi_base: Optional[dict] = None
    last_exit: Optional[str] = None       # ISO time of the last exit (cooldown)
    pending: Optional[dict] = None        # entry order in flight (crash recovery)
    trade: Optional[Trade] = None


class State:
    """Persists the day's progress so a restart neither forgets an open trade nor exceeds
    the daily trade limit."""
    def __init__(self, path=None):
        self.path = path or cfg.STATE_FILE
        today = common.now_ist().date().isoformat()
        self.d = DayState(date=today)
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    raw = json.load(f)
                if raw.get("date") == today:
                    t = raw.pop("trade", None)
                    self.d = DayState(**{k: v for k, v in raw.items() if k in DayState.__annotations__})
                    self.d.trade = Trade(**t) if t else None
            except Exception as e:
                log(f"could not read {self.path}: {e}")

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self.d), f, indent=1, default=str)
        os.replace(tmp, self.path)


TRADE_COLUMNS = ["date", "entry_time", "exit_time", "symbol", "side", "strike", "qty",
                 "entry", "exit", "initial_sl", "final_sl", "target", "target_src",
                 "reason", "pnl", "paper"]


def record_trade(t: Trade, exit_px: float, reason: str) -> float:
    """Append the closed trade to TRADE_LOG; returns its P&L (including partial exits).
    qty is what was still open at the final exit."""
    pnl = round(t.realized + (exit_px - t.entry) * t.qty, 2)
    new = not os.path.exists(cfg.TRADE_LOG)
    with open(cfg.TRADE_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(TRADE_COLUMNS)
        now = common.now_ist()
        w.writerow([now.date(), t.entry_time, now.strftime("%H:%M:%S"), t.symbol, t.side,
                    t.strike, t.qty, t.entry, exit_px, t.initial_sl, t.sl, t.target,
                    t.target_src, reason, pnl, cfg.PAPER_TRADE])
    return pnl
