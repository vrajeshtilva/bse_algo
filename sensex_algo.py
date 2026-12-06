"""
SENSEX weekly options buying engine (BSE F&O).

Flow per day
  09:15-09:16  wait; 09:16 option-chain snapshot = baseline for OI-spurt / max-pain shift
  09:15-09:30  opening range (ORB) high/low on SENSEX 5-min candles
  09:30-14:45  each closed 5-min candle: breakout beyond ORB + SMA9/20 + volume confirmation
               -> live chain: max pain, OI walls, OI spurts -> strike -> BUY CE/PE
  in trade     broker SL order, fixed/pivot target, trailing SL, optional index stop
  15:15        square off. Max MAX_TRADES_PER_DAY entries, one position at a time.

Settings: config.py. Broker: angel_broker.py (run that file).
"""
import traceback

import pandas as pd

import config as cfg
import common
import analytics as an
from common import log, event, OrderError, round_tick
from execution import Broker, Executor, State, Trade, UnknownOrderState, record_trade

INDEX, FUT = "SENSEX", "SENSEX_FUT"
CHAIN_COLUMNS = {"strike", "ce_symbol", "pe_symbol", "ce_oi", "pe_oi", "ce_ltp", "pe_ltp"}


# ======================= MARKET DATA =======================
def fetch_option_chain(b: Broker, spot: float) -> pd.DataFrame:
    """Live chain of the traded weekly expiry around spot, validated."""
    chain = b.option_chain(spot)
    if chain is None or chain.empty or not CHAIN_COLUMNS <= set(chain.columns):
        raise RuntimeError("option chain empty or incomplete")
    if chain.ce_oi.sum() <= 0 and chain.pe_oi.sum() <= 0:
        raise RuntimeError("option chain has no open interest")
    return chain


def volume_series(b: Broker, spot: float) -> pd.DataFrame:
    """[time, volume] used to confirm breakouts (today's candles)."""
    if cfg.VOLUME_SOURCE == "FUTURES":
        return b.candles(FUT)[["time", "volume"]]
    atm = int(round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP)
    strikes = range(atm - cfg.VOL_BAND_STRIKES * cfg.STRIKE_STEP,
                    atm + cfg.VOL_BAND_STRIKES * cfg.STRIKE_STEP + 1, cfg.STRIKE_STEP)
    legs = [s for k in strikes for s in b.option_symbols(k) if s]
    parts = [p for p in (b.candles(s)[["time", "volume"]] for s in legs) if not p.empty]
    if not parts:
        log(f"no option candles around ATM {atm} for volume")
        return pd.DataFrame({"time": pd.Series(dtype="datetime64[ns]"),
                             "volume": pd.Series(dtype=float)})
    v = pd.concat(parts)
    v["time"] = pd.to_datetime(v["time"])
    return v.groupby("time", as_index=False)["volume"].sum()


# ======================= ENGINE =======================
class Algo:
    def __init__(self, b: Broker):
        self.b = b
        self.x = Executor(b, cfg.PAPER_TRADE)
        self.st = State()
        self.qty = cfg.LOTS * int(getattr(b, "lot_size", 1) or 1)
        self.last_bar = None                 # last candle evaluated for a signal
        self._sma_cache = (None, None)       # (bar, option 9-SMA) for TSL_MODE="sma9"
        self._chain = (None, -1e9)           # (cached option chain, monotonic time)
        self._pivots = {}                    # symbol -> pivots (static for the day)
        self._pivot_atm = None
        self._last_sl_check = -1e9
        self._last_save = -1e9
        self._dirty = False
        if self.d.trade:
            log(f"Resuming open trade from {cfg.STATE_FILE}: {self.d.trade}")
        elif self.d.pending:
            self.recover_pending()

    # ---------- helpers ----------
    def feed_live(self):
        return getattr(self.b, "feed_status", lambda: "off")() == "live"

    def candles(self, symbol, days=0, fresh=False):
        if fresh:
            try:
                return self.b.candles(symbol, days, fresh=True)
            except TypeError:                # broker without a feed
                pass
        return self.b.candles(symbol, days)

    def get_chain(self, spot, max_age=None):
        df, at = self._chain
        if df is None or common.monotonic() - at > (max_age or cfg.CHAIN_MAX_AGE_SEC):
            df = fetch_option_chain(self.b, spot)
            self._chain = (df, common.monotonic())
        return df

    def get_pivots(self, sym):
        if sym not in self._pivots:
            prev = self.b.prev_day_ohlc(sym)
            self._pivots[sym] = (prev, an.calculate_strike_pivots(prev["high"], prev["low"], prev["close"]))
        return self._pivots[sym]

    def background_tasks(self, spot):
        """Work done between candles so that an entry needs no slow calls."""
        try:
            if hasattr(self.b, "track_atm"):
                self.b.track_atm(spot)
            if common.monotonic() - self._chain[1] > cfg.CHAIN_REFRESH_SEC:
                self.get_chain(spot, max_age=0.001)
            atm = int(round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP)
            if atm != self._pivot_atm:
                for k in range(atm - 2 * cfg.STRIKE_STEP, atm + 2 * cfg.STRIKE_STEP + 1, cfg.STRIKE_STEP):
                    for sym in self.b.option_symbols(k):
                        if sym:
                            self.get_pivots(sym)
                self._pivot_atm = atm
            if self.feed_live() and hasattr(self.b, "reconcile"):
                diffs = self.b.reconcile(INDEX)
                if diffs:
                    event("FEED_CHECK", symbol=INDEX, last_bars=diffs)
        except Exception as e:
            log(f"background task skipped: {e}")

    def recover_pending(self):
        """A BUY was in flight when the program stopped: adopt or discard it."""
        p, d = self.d.pending, self.d
        qty = 0
        if not cfg.PAPER_TRADE:
            try:
                qty = self.b.position_qty(p["symbol"])
            except Exception as e:
                log(f"pending entry check failed ({e}) - CHECK THE ANGEL ONE APP")
                d.halted = "pending entry unverified - check the Angel One app"
        if qty > 0:
            entry = self.b.ltp(p["symbol"])
            ctx = self.prepare_entry(p["symbol"], p["side"], None)
            target, sl, src, _ = self.exit_levels(entry, ctx, p["side"], None)
            d.trade = Trade(symbol=p["symbol"], side=p["side"], strike=p["strike"], qty=qty,
                            entry=entry, target=target, sl=sl, initial_sl=sl, peak=entry,
                            target_src=src, entry_time=common.now_ist().strftime("%H:%M:%S"))
            d.trades_today += 1
            event("ENTRY_RECOVERED", symbol=p["symbol"], qty=qty, entry_approx=entry)
            try:
                d.trade.sl_order = self.x.place_sl(p["symbol"], qty, sl)
            except Exception as e:
                log(f"SL placement for recovered position failed: {e}")
        d.pending = None
        self.st.save()

    def save(self, force=True):
        """Persist state; position-critical changes force, frequent ones (peak) throttle."""
        if force or common.monotonic() - self._last_save > 5:
            self.st.save()
            self._last_save = common.monotonic()
            self._dirty = False
        else:
            self._dirty = True

    @property
    def d(self):
        return self.st.d

    # ---------- gates ----------
    def entry_block_reason(self, now):
        d = self.d
        if d.halted:
            return d.halted
        if d.trades_today >= cfg.MAX_TRADES_PER_DAY:
            return f"max {cfg.MAX_TRADES_PER_DAY} trades reached"
        if cfg.MAX_DAILY_LOSS and d.pnl_today <= -cfg.MAX_DAILY_LOSS:
            return f"daily loss limit hit ({d.pnl_today:.0f})"
        if now.time() >= cfg.ENTRY_CUTOFF:
            return "past entry cutoff"
        return None

    # ---------- pre-entry ----------
    def take_oi_baseline(self, now):
        try:
            spot = self.b.ltp(INDEX)
            chain = fetch_option_chain(self.b, spot)
        except Exception as e:
            log(f"OI baseline not taken yet ({e}); will retry")
            return
        self.d.oi_base = an.snapshot(chain)
        self.st.save()
        note = "" if now.time() < cfg.RANGE_END else " (started late: spurts measured from now)"
        event("OI_BASELINE", spot=spot, max_pain=self.d.oi_base["max_pain"],
              strikes=len(chain), note=note.strip())

    def build_range(self, now):
        """True when the opening range is known, False to wait, None to stop for the day."""
        idx = self.candles(INDEX, fresh=True)
        hi, lo, n = an.get_orb_levels(idx, now.date())
        if n == 3 or (now.time() >= cfg.RANGE_WAIT_UNTIL and n > 0):
            self.d.hi, self.d.lo = hi, lo
            self.st.save()
            event("ORB_LEVELS", high=hi, low=lo, candles=n,
                  warning="" if n == 3 else "incomplete opening range")
            return True
        if now.time() >= cfg.RANGE_WAIT_UNTIL:
            log("No candles for today - market holiday or data problem. Stopping.")
            return None
        return False

    def look_for_entry(self, now):
        d = self.d
        idx = self.b.candles(INDEX, days=cfg.WARMUP_DAYS)
        if idx.empty or idx.time.iloc[-1].date() != now.date():
            return
        bar = idx.time.iloc[-1]
        if bar == self.last_bar:                       # each closed candle once
            return
        if d.last_exit:                                # cooldown after an exit
            n_after = int((idx.time >= pd.Timestamp(d.last_exit)).sum())
            if n_after <= cfg.COOLDOWN_CANDLES:
                self.last_bar = bar
                log(f"bar {bar:%H:%M} cooldown ({n_after}/{cfg.COOLDOWN_CANDLES} candles after exit)")
                return
        if "volume" not in idx.columns:
            vol = volume_series(self.b, float(idx.close.iloc[-1]))
            vol["time"] = vol["time"].astype(idx["time"].dtype)
            idx = idx.merge(vol, on="time", how="left")
        df = idx.reset_index(drop=True)
        if pd.isna(df.volume.iloc[-1]):                # volume for this bar not published yet
            return
        self.last_bar = bar
        sig = an.check_sma_volume_signals(df, d.hi, d.lo)
        late = (common.now_ist() - (bar + pd.Timedelta(minutes=cfg.CANDLE_MINUTES))).total_seconds()
        event("BAR", bar=f"{bar:%H:%M}", close=sig.get("close"), breakout=sig.get("breakout"),
              sma=sig.get("sma"), sma_fast=sig.get("sma_fast"), sma_slow=sig.get("sma_slow"),
              volume=sig.get("volume"), volume_avg=sig.get("volume_avg"),
              volume_ok=sig.get("volume_ok"), beyond_closes=sig.get("beyond_closes"),
              orb_ext=sig.get("orb_ext"), signal=sig["side"], delay_s=round(late, 1),
              feed=getattr(self.b, "feed_status", lambda: "off")())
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
        m = an.calculate_max_pain_and_oi_spurt(chain, d.oi_base, spot)
        event("STRIKE_METRICS", spot=spot, max_pain=m["max_pain"], max_pain_shift=m["max_pain_shift"],
              support_oi=m["support"], resistance_oi=m["resistance"], oi_bias=m["bias"],
              bull_score=m["bull_score"], bear_score=m["bear_score"],
              spurts=m["spurts"][:12], note=m.get("note", ""))
        strike, reason = an.select_strike(spot, side, m)
        event("STRIKE_SELECTED", side=side, strike=strike, reason=reason)
        if strike is None:
            return
        row = chain[chain.strike == strike]
        sym = None if row.empty else row.iloc[0][f"{side.lower()}_symbol"]
        if not isinstance(sym, str) or not sym:
            log(f"Skipped: no {side} contract at {strike}")
            return
        self.enter(sym, side, strike, sig)

    # ---------- entry ----------
    # ---------- strategy hooks (ORB defaults; other strategies override) ----------
    def prepare_entry(self, sym, side, sig):
        """Slow look-ups done BEFORE the order. Returns a context for exit_levels, or None
        to skip the entry."""
        prev, piv = self.get_pivots(sym)
        if sig is not None:
            event("PIVOTS", symbol=sym, prev_high=prev["high"], prev_low=prev["low"],
                  prev_close=prev["close"], **piv)
        return piv

    def exit_levels(self, entry, ctx, side, sig):
        """(target, stoploss, target_source, index_stop) from the fill price."""
        target, sl, src = an.initial_exit_levels(entry, ctx)
        idx_stop = None
        if cfg.SL_MODE == "breakout_candle" and sig is not None:
            idx_stop = sig["candle_low"] if side == "CE" else sig["candle_high"]
        return target, sl, src, idx_stop

    def new_stop(self, t, px):
        """Stoploss after this price update (never lower than the current one)."""
        sma9 = self.option_sma9(t.symbol) if cfg.TSL_MODE == "sma9" else None
        return an.manage_trailing_sl(t.entry, t.initial_sl, t.sl, t.peak, sma9)

    def extra_exit(self, t, now):
        """Strategy-specific exit reason, or None."""
        if t.idx_stop is not None:
            spot = self.b.ltp(INDEX)
            if (t.side == "CE" and spot < t.idx_stop) or (t.side == "PE" and spot > t.idx_stop):
                return f"SL_INDEX({spot})"
        return None

    # ---------- entry ----------
    def enter(self, sym, side, strike, sig):
        d = self.d
        ctx = self.prepare_entry(sym, side, sig)
        if ctx is None:
            return
        # spread / quote quality
        q = self.b.quote(sym) if hasattr(self.b, "quote") else None
        ref = None
        if q and q.get("bid") and q.get("ask"):
            mid = (q["bid"] + q["ask"]) / 2
            spread = (q["ask"] - q["bid"]) / mid * 100 if mid > 0 else 999
            if spread > cfg.MAX_SPREAD_PCT:
                event("ENTRY_SKIPPED", symbol=sym, reason=f"spread {spread:.1f}% > {cfg.MAX_SPREAD_PCT}%",
                      bid=q["bid"], ask=q["ask"])
                return
            ref = q["ask"]
        d.pending = {"symbol": sym, "side": side, "strike": strike}
        self.save()                                     # crash here -> recover_pending()
        try:
            if cfg.ENTRY_ORDER_TYPE == "LIMIT":
                ref = ref or self.b.ltp(sym)
                limit = round_tick(ref * (1 + cfg.ENTRY_LIMIT_BUFFER_PCT / 100))
                entry, qty, st = self.x.buy_limit(sym, self.qty, limit)
                if qty <= 0:
                    d.pending = None
                    self.save()
                    event("ENTRY_MISSED", symbol=sym, limit=limit,
                          note="not filled within timeout; no trade counted")
                    return
            else:
                entry, qty = self.x.market(sym, "BUY", self.qty)
        except OrderError as e:
            d.pending, d.halted = None, f"entry failed: {e}"
            self.save()
            event("ENTRY_FAILED", symbol=sym, error=str(e))
            return
        except UnknownOrderState as e:
            log(f"CRITICAL: BUY state unknown: {e}")
            try:
                qty = self.b.position_qty(sym)
            except Exception:
                qty = 0
            if qty <= 0:
                d.pending, d.halted = None, "BUY order state unknown - CHECK THE ANGEL ONE APP"
                self.save()
                event("ENTRY_UNKNOWN", symbol=sym, error=str(e))
                return
            entry = self.b.ltp(sym)
            log(f"position found at broker ({qty}); managing it with entry~{entry}")
        if qty < self.qty:
            log(f"partial entry: {qty}/{self.qty}")
        target, sl, src, idx_stop = self.exit_levels(entry, ctx, side, sig)
        t = Trade(symbol=sym, side=side, strike=strike, qty=qty, entry=entry, target=target,
                  sl=sl, initial_sl=sl, peak=entry, target_src=src, idx_stop=idx_stop,
                  entry_time=common.now_ist().strftime("%H:%M:%S"))
        d.trade, d.pending = t, None
        d.trades_today += 1
        self.save()                                     # persist before anything else can fail
        event("ENTRY", symbol=sym, side=side, qty=qty, price=entry, target=target,
              target_src=src, sl=sl, index_stop=idx_stop, trade_no=d.trades_today)
        for i in range(2):
            try:
                t.sl_order = self.x.place_sl(sym, qty, sl)
                self.save()
                if t.sl_order:
                    event("BROKER_SL", symbol=sym, order_id=t.sl_order, trigger=sl)
                return
            except Exception as e:
                log(f"SL placement attempt {i + 1} failed: {e}")
        log("No broker stoploss possible -> exiting immediately")
        self.close("NO_BROKER_SL")

    # ---------- in trade ----------
    def option_sma9(self, sym):
        idx_bar = common.now_ist().replace(second=0, microsecond=0)
        bar = idx_bar - pd.Timedelta(minutes=idx_bar.minute % cfg.CANDLE_MINUTES)
        if self._sma_cache[0] != bar:
            c = self.b.candles(sym, days=1)
            sma = c.close.rolling(cfg.SMA_FAST).mean().iloc[-1] if len(c) >= cfg.SMA_FAST else None
            self._sma_cache = (bar, sma)
        return self._sma_cache[1]

    def manage(self, now):
        t = self.d.trade
        f = None
        if t.sl_order and common.monotonic() - self._last_sl_check >= cfg.SL_CHECK_SEC:
            self._last_sl_check = common.monotonic()
            f = self.x.sl_fill(t.sl_order)
        if f:                                           # broker stop executed
            px, filled = f
            if filled >= t.qty:
                return self.closed(px or t.sl, "SL_BROKER")
            t.qty -= filled; t.sl_order = None; self.st.save()
            return self.close("SL_BROKER_PARTIAL")
        px = self.b.ltp(t.symbol)
        if px > t.peak:
            t.peak = px
            self.save(force=False)                      # ticks are frequent: throttled
        new_sl = self.new_stop(t, px)
        if new_sl > t.sl:
            old, t.sl = t.sl, new_sl
            if cfg.PAPER_TRADE:
                ok = "paper"
            else:
                ok = self.x.modify_sl(t.sl_order, t.symbol, t.qty, new_sl) if new_sl < px else False
            self.save()
            event("TSL_UPDATE", symbol=t.symbol, old_sl=old, new_sl=new_sl, peak=t.peak,
                  ltp=px, broker_sl_moved=ok)
        if px >= t.target:
            return self.close("TARGET", px)
        if px <= t.sl:
            return self.close("TSL" if t.sl > t.initial_sl else "SL", px)
        why = self.extra_exit(t, now)
        if why:
            return self.close(why, px)
        if now.time() >= cfg.SQUAREOFF:
            return self.close("EOD", px)

    # ---------- exit ----------
    def close(self, reason, ltp=None):
        t = self.d.trade
        # 1. cancel the broker stop first so it cannot also sell
        if t.sl_order:
            px, filled = self.x.cancel_sl(t.sl_order)
            t.sl_order = None
            if filled >= t.qty:
                return self.closed(px, "SL_BROKER")
            t.qty -= filled
            self.st.save()
        # 2. sell what the broker says we hold (never more -> can never go short)
        err = None
        for i in range(cfg.EXIT_RETRIES):
            try:
                held = self.x.open_qty(t.symbol, t.qty)
                if held <= 0:
                    log("broker shows no open position - treating as closed")
                    return self.closed(ltp or self._safe_ltp(t), f"{reason}(already flat)")
                sell = min(held, t.qty)
                px, filled = self.x.market(t.symbol, "SELL", sell)
                if filled >= sell:
                    return self.closed(px, reason)
                t.qty -= filled; self.st.save()
                log(f"partial exit {filled}, {t.qty} left")
            except Exception as e:
                err = e
                log(f"EXIT attempt {i + 1} failed: {e}")
                common.sleep(2)
        # 3. could not exit: restore the protective stop, keep managing the trade
        try:
            t.sl_order = self.x.place_sl(t.symbol, t.qty, t.sl)
            self.st.save()
        except Exception as e:
            log(f"CRITICAL: could not re-place SL either: {e}")
        event("EXIT_FAILED", symbol=t.symbol, qty=t.qty, error=str(err))
        raise OrderError(f"CRITICAL: could not exit {t.symbol} x{t.qty}: {err}. "
                         "SQUARE OFF MANUALLY IN THE ANGEL ONE APP.")

    def _safe_ltp(self, t):
        try: return self.b.ltp(t.symbol)
        except Exception: return t.sl

    def closed(self, px, reason):
        d, t = self.d, self.d.trade
        pnl = record_trade(t, px, reason)
        d.pnl_today = round(d.pnl_today + pnl, 2)
        d.last_exit = common.now_ist().isoformat()
        d.trade = None
        self.st.save()
        event("EXIT", symbol=t.symbol, price=px, reason=reason, qty=t.qty, entry=t.entry,
              pnl=pnl, pnl_today=d.pnl_today, trades_today=d.trades_today)

    # ---------- loop ----------
    def step(self):
        """One iteration; returns seconds to sleep, or None to stop."""
        now = common.now_ist()
        if self.d.trade:
            self.manage(now)
            return cfg.POLL_IN_TRADE_FAST if self.feed_live() else cfg.POLL_IN_TRADE
        why = self.entry_block_reason(now)
        if why:
            log(f"No more entries today: {why}")
            return None
        if now.time() < cfg.MARKET_OPEN:
            return 15
        if self.d.oi_base is None and now.time() >= cfg.OI_BASELINE_TIME:
            self.take_oi_baseline(now)
        if now.time() < cfg.RANGE_END:
            return 15
        if self.d.hi is None:
            ok = self.build_range(now)
            return None if ok is None else (0 if ok else 10)
        self.look_for_entry(now)
        if self.d.trade:
            return 0
        expected = self.expected_bar()
        if expected is not None and (self.last_bar is None or self.last_bar < expected):
            return 2                                     # newest candle not published yet
        return self.until_next_bar()

    def expected_bar(self):
        """Start time of the newest candle that should be closed by now (today), or None."""
        now = common.now_ist() - pd.Timedelta(seconds=cfg.BAR_SETTLE_SEC)
        m = now.minute - now.minute % cfg.CANDLE_MINUTES
        bar = now.replace(minute=m, second=0, microsecond=0) - pd.Timedelta(minutes=cfg.CANDLE_MINUTES)
        if bar.time() < cfg.RANGE_END or (common.now_ist() - bar).total_seconds() > 120:
            return None                                  # give up on a candle after 2 minutes
        return pd.Timestamp(bar)

    def until_next_bar(self):
        """Sleep until just after the next candle closes (capped at POLL_IDLE)."""
        now = common.now_ist()
        m = now.minute - now.minute % cfg.CANDLE_MINUTES
        nxt = now.replace(minute=m, second=0, microsecond=0) + pd.Timedelta(minutes=cfg.CANDLE_MINUTES)
        wait = (nxt - now).total_seconds() + cfg.BAR_SETTLE_SEC
        return max(0.2, min(wait, cfg.POLL_IDLE))

    def emergency_flatten(self):
        if not self.d.trade:
            return
        log("Stopping with an open position -> squaring off")
        try:
            self.close("EMERGENCY")
        except Exception as e:
            log(f"CRITICAL: emergency square-off failed: {e}")
            log("SQUARE OFF MANUALLY IN THE ANGEL ONE APP.")

    def run(self):
        errors = 0
        try:
            while True:
                try:
                    wait = self.step()
                    errors = 0
                except KeyboardInterrupt:
                    raise
                except Exception:
                    errors += 1
                    log(f"ERROR ({errors}/{cfg.MAX_CONSECUTIVE_ERRORS}):\n{traceback.format_exc()}")
                    if errors >= cfg.MAX_CONSECUTIVE_ERRORS:
                        log("Too many consecutive errors, stopping.")
                        break
                    wait = 5
                if wait is None:
                    break
                common.sleep(wait)
        finally:
            if self._dirty:
                self.st.save()
            self.emergency_flatten()
            event("DAY_SUMMARY", trades=self.d.trades_today, pnl=self.d.pnl_today,
                  halted=self.d.halted)


def run(b: Broker):
    """Run today's session with the strategy chosen in config.STRATEGY."""
    if cfg.STRATEGY == "CONFLUENCE":
        from confluence_algo import ConfluenceAlgo     # 3-min SMA/VWAP/RSI/MACD strategy
        ConfluenceAlgo(b).run()
    else:
        Algo(b).run()


if __name__ == "__main__":
    raise SystemExit("Run angel_broker.py (or implement execution.Broker for another broker).")
