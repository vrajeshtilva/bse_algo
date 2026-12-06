"""
Broker interface: everything the engine needs from a broker. AngelBroker implements it for
Angel One; the backtest replays history through it; the tests use a synthetic market.

All times are IST and timezone-naive.
"""
from typing import Optional

import pandas as pd


class Broker:
    """Implement the methods that raise NotImplementedError. The live-feed methods at the
    end are optional: their defaults describe a broker without a streaming feed."""
    lot_size: int = 1

    # ---------------- market data ----------------
    def candles(self, symbol: str, days: int = 0, fresh: bool = False) -> pd.DataFrame:
        """CLOSED signal-timeframe candles [time, open, high, low, close, volume] for today
        plus the previous `days` sessions, oldest first. The SENSEX index has no volume
        column. fresh=True asks for the authoritative (REST) source over a live feed."""
        raise NotImplementedError

    def option_chain(self, spot: float) -> pd.DataFrame:
        """Traded expiry, strikes around spot: [strike, ce_symbol, pe_symbol, ce_oi, pe_oi,
        ce_ltp, pe_ltp, ce_vol, pe_vol]"""
        raise NotImplementedError

    def option_symbols(self, strike: int):
        """(ce_symbol, pe_symbol) at strike for the traded expiry; None for a missing leg."""
        raise NotImplementedError

    def ltp(self, symbol: str) -> float:
        raise NotImplementedError

    def prev_day_ohlc(self, symbol: str) -> dict:
        """{'high', 'low', 'close'} of the previous session."""
        raise NotImplementedError

    # ---------------- orders (live mode only) ----------------
    def order(self, symbol, side, qty, trigger=None, price=None, tag=None, limit=None) -> str:
        """Place MARKET, LIMIT (limit=price) or stoploss-limit (trigger) order; return order id.
        Raise OrderError when the broker refused it; any other exception means unknown."""
        raise NotImplementedError

    def find_order(self, tag: str) -> Optional[str]:
        """Order id placed with this tag today, or None."""
        raise NotImplementedError

    def order_status(self, order_id: str) -> dict:
        """{'status': 'complete'|'rejected'|'cancelled'|'open'|'trigger pending'|...,
            'avg_price': float, 'filled_qty': int, 'text': str}"""
        raise NotImplementedError

    def modify_sl(self, order_id, symbol, qty, trigger, price):
        raise NotImplementedError

    def cancel(self, order_id):
        raise NotImplementedError

    def position_qty(self, symbol: str) -> int:
        """Net open intraday quantity in symbol (positive = long)."""
        raise NotImplementedError

    # ---------------- optional: live feed ----------------
    def quote(self, symbol: str) -> Optional[dict]:
        """{'ltp', 'bid', 'ask', ...} from a live feed, or None when not available."""
        return None

    def feed_status(self) -> str:
        """'live', 'down', 'connected, no ticks' or 'off' (no feed)."""
        return "off"

    def track_atm(self, spot: float):
        """Keep the options around ATM streaming (called between candles)."""

    def reconcile(self, symbol: str):
        """Differences between feed-built and REST candles (accuracy log), or None."""
        return None
