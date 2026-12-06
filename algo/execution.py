"""
Order execution with fill confirmation, paper or live. In paper mode fills are simulated at
bid/ask and the broker's order APIs are never called.
"""
import config as cfg
from algo import common
from algo.broker import Broker
from algo.common import OrderError, log, event, round_tick


class UnknownOrderState(Exception):
    """An order request failed in a way that leaves it unknown whether it reached the exchange."""


class Executor:
    """Order placement with fill confirmation (see module docstring)."""
    def __init__(self, b: Broker, paper: bool):
        self.b, self.paper, self.n = b, paper, 0

    def _tag(self):
        self.n += 1
        return f"SXA{common.now_ist():%H%M%S}{self.n:03d}"      # <= 20 chars

    def _place(self, symbol, side, qty, **kw):
        tag = self._tag()
        try:
            oid = self.b.order(symbol, side, qty, tag=tag, **kw)
        except OrderError:
            raise
        except Exception as e:                    # did it reach the exchange? check by tag
            log(f"order request error ({e}); checking order book for tag {tag}")
            common.sleep(2)
            try:
                oid = self.b.find_order(tag)
            except Exception as e2:
                raise UnknownOrderState(f"{side} {symbol} x{qty}: {e}; lookup failed: {e2}")
            if not oid:
                raise OrderError(f"{side} {symbol} x{qty} not placed: {e}")
        event("ORDER_PLACED", symbol=symbol, side=side, qty=qty, order_id=oid, tag=tag,
              type="SL-LIMIT" if kw.get("trigger") is not None else
                   "LIMIT" if kw.get("limit") is not None else "MARKET", limit=kw.get("limit"),
              trigger=kw.get("trigger"), price=kw.get("price"))
        return oid

    def _wait(self, oid, timeout=None):
        """Poll until a terminal state or timeout. Returns (avg_price, filled_qty, status, raw)."""
        end = common.monotonic() + (timeout or cfg.ORDER_TIMEOUT)
        while True:
            s = self.b.order_status(oid)
            st = (s.get("status") or "").lower()
            if st in ("complete", "rejected", "cancelled") or common.monotonic() > end:
                return float(s.get("avg_price") or 0), int(s.get("filled_qty") or 0), st, s
            common.sleep(0.25)

    def _paper_price(self, symbol, side):
        """Realistic paper fill: buy at the ask, sell at the bid (LTP if no quote)."""
        q = self.b.quote(symbol)
        if q:
            px = q.get("ask") if side == "BUY" else q.get("bid")
            if px:
                return px
        return self.b.ltp(symbol)

    def buy_limit(self, symbol, qty, limit):
        """Marketable LIMIT buy (slippage capped at `limit`). Waits ENTRY_FILL_TIMEOUT, then
        cancels the rest. Returns (avg_price, filled_qty, status); filled_qty may be 0.
        Raises OrderError if the broker rejected it (margin, IP, ...)."""
        if self.paper:
            px = self._paper_price(symbol, "BUY")
            if px > limit:
                event("ORDER_UNFILLED", symbol=symbol, side="BUY", limit=limit, ask=px, mode="paper")
                return 0.0, 0, "cancelled"
            event("ORDER_FILLED", symbol=symbol, side="BUY", qty=qty, price=px, mode="paper")
            return px, qty, "complete"
        oid = self._place(symbol, "BUY", qty, limit=limit)
        px, filled, st, s = self._wait(oid, timeout=cfg.ENTRY_FILL_TIMEOUT)
        if st == "rejected":
            event("ORDER_STATUS", symbol=symbol, side="BUY", order_id=oid, status=st,
                  text=s.get("text", ""))
            raise OrderError(f"BUY {symbol} rejected: {s.get('text', '')}")
        if st != "complete":
            try: self.b.cancel(oid)
            except Exception: pass
            px, filled, st, s = self._wait(oid, timeout=5)
        event("ORDER_STATUS", symbol=symbol, side="BUY", order_id=oid, status=st, limit=limit,
              filled=filled, avg_price=px, text=s.get("text", ""))
        if st not in ("complete", "cancelled", "rejected"):
            raise UnknownOrderState(f"BUY {symbol} still {st} after cancel")
        return px, filled, st

    def market(self, symbol, side, qty):
        """MARKET order, confirmed. Returns (avg_price, filled_qty); raises OrderError if
        nothing filled. A partial fill returns the filled qty."""
        if self.paper:
            px = self._paper_price(symbol, side)
            event("ORDER_FILLED", symbol=symbol, side=side, qty=qty, price=px, mode="paper")
            return px, qty
        oid = self._place(symbol, side, qty)
        px, filled, st, s = self._wait(oid)
        if st != "complete" and filled < qty:
            try: self.b.cancel(oid)               # never leave a stray working order
            except Exception: pass
            px, filled, st, s = self._wait(oid, timeout=5)
        event("ORDER_STATUS", symbol=symbol, side=side, order_id=oid, status=st,
              filled=filled, avg_price=px, text=s.get("text", ""))
        if filled <= 0:
            raise OrderError(f"{side} {symbol} x{qty} not filled: {st} {s.get('text', '')}")
        return px, filled

    @staticmethod
    def _sl_limit_price(trigger):
        """Limit price of the stoploss-limit order: SL_LIMIT_BUFFER_PCT below the trigger."""
        return round_tick(max(trigger * (1 - cfg.SL_LIMIT_BUFFER_PCT), 0.05))

    def place_sl(self, symbol, qty, trigger):
        if self.paper:
            return None                            # paper: stop simulated from LTP
        oid = self._place(symbol, "SELL", qty, trigger=round_tick(trigger),
                          price=self._sl_limit_price(trigger))
        s = self.b.order_status(oid)
        if (s.get("status") or "").lower() in ("rejected", "cancelled"):
            raise OrderError(f"SL order refused: {s.get('text', '')}")
        return oid

    def modify_sl(self, oid, symbol, qty, trigger) -> bool:
        """Move the broker SL. On failure the old (lower) broker SL stays in place and the
        algo enforces the new level itself from LTP. Returns True if the broker accepted."""
        if self.paper or not oid:
            return True
        try:
            self.b.modify_sl(oid, symbol, qty, round_tick(trigger), self._sl_limit_price(trigger))
            return True
        except Exception as e:
            log(f"broker SL modify failed ({e}); old broker SL kept, new level enforced by algo")
            return False

    def sl_fill(self, oid):
        """(avg_price, filled_qty) if the broker SL has executed, else None."""
        if self.paper or not oid:
            return None
        s = self.b.order_status(oid)
        if (s.get("status") or "").lower() == "complete":
            return float(s.get("avg_price") or 0), int(s.get("filled_qty") or 0)
        return None

    def cancel_sl(self, oid):
        """Cancel the broker SL; returns (avg_price, filled_qty) of anything it had filled.
        Raises OrderError if it is still working afterwards."""
        if self.paper or not oid:
            return 0.0, 0
        try:
            self.b.cancel(oid)
        except Exception as e:                    # may fail because it already executed
            log(f"cancel SL {oid}: {e}")
        px, filled, st, s = self._wait(oid, timeout=10)
        if st not in ("complete", "cancelled", "rejected"):
            raise OrderError(f"SL order {oid} still {st} after cancel")
        return px, filled

    def open_qty(self, symbol, expected):
        """Net position from the broker (live) - the truth before any exit sell."""
        if self.paper:
            return expected
        return self.b.position_qty(symbol)
