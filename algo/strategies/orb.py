"""
ORB strategy: 5-minute opening-range breakout with an OI-based strike engine.

Flow per day
  09:15-09:16  wait; 09:16 option-chain snapshot = baseline for OI-spurt / max-pain shift
  09:15-09:30  opening range (ORB) high/low on SENSEX 5-min candles
  09:30-14:45  each closed 5-min candle: breakout beyond ORB + SMA9/20 + volume confirmation
               -> live chain: max pain, OI walls, OI spurts -> strike -> BUY CE/PE
  in trade     broker SL order, fixed/pivot target, trailing SL, optional index stop
  15:15        square off. Max MAX_TRADES_PER_DAY entries, one position at a time.

Rules (pure maths): orb_rules.py. Order handling and trade management: algo/engine.py.
"""
import pandas as pd

import config as cfg
from algo import common
from algo.broker import Broker
from algo.common import log, event
from algo.engine import Engine, EndOfDay, INDEX
from algo.strategies import orb_rules as rules

CHAIN_COLUMNS = {"strike", "ce_symbol", "pe_symbol", "ce_oi", "pe_oi", "ce_ltp", "pe_ltp"}


def fetch_option_chain(b: Broker, spot: float) -> pd.DataFrame:
    """Live chain of the traded weekly expiry around spot, validated."""
    chain = b.option_chain(spot)
    if chain is None or chain.empty or not CHAIN_COLUMNS <= set(chain.columns):
        raise RuntimeError("option chain empty or incomplete")
    if chain.ce_oi.sum() <= 0 and chain.pe_oi.sum() <= 0:
        raise RuntimeError("option chain has no open interest")
    return chain


class OrbStrategy(Engine):
    name = "ORB"

    def __init__(self, b: Broker):
        super().__init__(b)
        self._chain = (None, -1e9)           # (cached option chain, monotonic time)
        self._pivots = {}                    # symbol -> (prev-day OHLC, pivots), static for the day
        self._pivot_atm = None

    # ---------- cached market data ----------
    def get_chain(self, spot, max_age=None):
        df, at = self._chain
        if df is None or common.monotonic() - at > (max_age or cfg.CHAIN_MAX_AGE_SEC):
            df = fetch_option_chain(self.b, spot)
            self._chain = (df, common.monotonic())
        return df

    def get_pivots(self, sym):
        if sym not in self._pivots:
            prev = self.b.prev_day_ohlc(sym)
            self._pivots[sym] = (prev, rules.calculate_strike_pivots(prev["high"], prev["low"], prev["close"]))
        return self._pivots[sym]

    def background_tasks(self, spot):
        """Keep the chain fresh and the pivots of nearby strikes loaded, so an entry needs
        no slow calls."""
        super().background_tasks(spot)
        try:
            if common.monotonic() - self._chain[1] > cfg.CHAIN_REFRESH_SEC:
                self.get_chain(spot, max_age=0.001)
            atm = common.atm_strike(spot)
            if atm != self._pivot_atm:
                for k in common.strike_band(spot, 2):
                    for sym in self.b.option_symbols(k):
                        if sym:
                            self.get_pivots(sym)
                self._pivot_atm = atm
        except Exception as e:
            log(f"background task skipped: {e}")

    # ---------- before signals: OI baseline and opening range ----------
    def before_signals(self, now):
        if now.time() < cfg.MARKET_OPEN:
            return 15
        if self.d.oi_base is None and now.time() >= cfg.OI_BASELINE_TIME:
            self.take_oi_baseline(now)
        if now.time() < cfg.RANGE_END:
            return 15
        if self.d.hi is None:
            return 0 if self.build_range(now) else 10
        return None

    def take_oi_baseline(self, now):
        try:
            spot = self.b.ltp(INDEX)
            chain = fetch_option_chain(self.b, spot)
        except Exception as e:
            log(f"OI baseline not taken yet ({e}); will retry")
            return
        self.d.oi_base = rules.snapshot(chain)
        self.st.save()
        note = "" if now.time() < cfg.RANGE_END else " (started late: spurts measured from now)"
        event("OI_BASELINE", spot=spot, max_pain=self.d.oi_base["max_pain"],
              strikes=len(chain), note=note.strip())

    def build_range(self, now):
        """True when the opening range is known, False to wait. Raises EndOfDay when there
        are no candles at all (holiday or data problem)."""
        idx = self.b.candles(INDEX, fresh=True)
        hi, lo, n = rules.get_orb_levels(idx, now.date())
        if n == 3 or (now.time() >= cfg.RANGE_WAIT_UNTIL and n > 0):
            self.d.hi, self.d.lo = hi, lo
            self.st.save()
            event("ORB_LEVELS", high=hi, low=lo, candles=n,
                  warning="" if n == 3 else "incomplete opening range")
            return True
        if now.time() >= cfg.RANGE_WAIT_UNTIL:
            raise EndOfDay("No candles for today - market holiday or data problem. Stopping.")
        return False

    # ---------- signal ----------
    def look_for_entry(self, now):
        d = self.d
        idx = self.b.candles(INDEX, days=cfg.WARMUP_DAYS)
        if idx.empty or idx.time.iloc[-1].date() != now.date():
            return
        bar = idx.time.iloc[-1]
        if bar == self.last_bar:                       # each closed candle once
            return
        if self.in_cooldown(idx, bar):
            return
        df = self.with_volume(idx)
        if pd.isna(df.volume.iloc[-1]):                # volume for this bar not published yet
            return
        self.last_bar = bar
        sig = rules.check_sma_volume_signals(df, d.hi, d.lo)
        late = (common.now_ist() - (bar + common.bar_length())).total_seconds()
        event("BAR", bar=f"{bar:%H:%M}", close=sig.get("close"), breakout=sig.get("breakout"),
              sma=sig.get("sma"), sma_fast=sig.get("sma_fast"), sma_slow=sig.get("sma_slow"),
              volume=sig.get("volume"), volume_avg=sig.get("volume_avg"),
              volume_ok=sig.get("volume_ok"), beyond_closes=sig.get("beyond_closes"),
              orb_ext=sig.get("orb_ext"), signal=sig["side"], delay_s=round(late, 1),
              feed=self.b.feed_status())
        if not sig["side"]:
            self.background_tasks(float(df.close.iloc[-1]))
            return
        side, spot = sig["side"], sig["close"]
        event("SIGNAL", side=side, bar=f"{bar:%H:%M}", close=spot, orb_high=d.hi, orb_low=d.lo,
              sma=sig["sma"], volume=sig["volume"], volume_avg=sig["volume_avg"],
              beyond_closes=sig.get("beyond_closes"), orb_ext=sig.get("orb_ext"))

        if late > cfg.MAX_SIGNAL_DELAY_SEC:
            event("ENTRY_SKIPPED", reason=f"signal evaluated {late:.0f}s after candle close")
            return
        chain = self.get_chain(spot)
        m = rules.calculate_max_pain_and_oi_spurt(chain, d.oi_base, spot)
        event("STRIKE_METRICS", spot=spot, max_pain=m["max_pain"], max_pain_shift=m["max_pain_shift"],
              support_oi=m["support"], resistance_oi=m["resistance"], oi_bias=m["bias"],
              bull_score=m["bull_score"], bear_score=m["bear_score"],
              spurts=m["spurts"][:12], note=m.get("note", ""))
        strike, reason = rules.select_strike(spot, side, m)
        event("STRIKE_SELECTED", side=side, strike=strike, reason=reason)
        if strike is None:
            return
        row = chain[chain.strike == strike]
        sym = None if row.empty else row.iloc[0][f"{side.lower()}_symbol"]
        if not isinstance(sym, str) or not sym:
            log(f"Skipped: no {side} contract at {strike}")
            return
        self.enter(sym, side, strike, sig)

    # ---------- entry and exits ----------
    def prepare_entry(self, sym, side, sig):
        prev, piv = self.get_pivots(sym)
        if sig is not None:
            event("PIVOTS", symbol=sym, prev_high=prev["high"], prev_low=prev["low"],
                  prev_close=prev["close"], **piv)
        return piv

    def exit_levels(self, entry, ctx, side, sig):
        target, sl, src = rules.initial_exit_levels(entry, ctx)
        idx_stop = None
        if cfg.SL_MODE == "breakout_candle" and sig is not None:
            idx_stop = sig["candle_low"] if side == "CE" else sig["candle_high"]
        return target, sl, src, idx_stop

    def new_stop(self, t, px):
        sma9 = self.option_sma9(t.symbol) if cfg.TSL_MODE == "sma9" else None
        return rules.manage_trailing_sl(t.entry, t.initial_sl, t.sl, t.peak, sma9)

    def extra_exit(self, t, now):
        """Index stop (SL_MODE = "breakout_candle"): SENSEX back beyond the breakout candle."""
        if t.idx_stop is not None:
            spot = self.b.ltp(INDEX)
            if (t.side == "CE" and spot < t.idx_stop) or (t.side == "PE" and spot > t.idx_stop):
                return f"SL_INDEX({spot})"
        return None
