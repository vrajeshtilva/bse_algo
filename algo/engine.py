"""
Strategy-agnostic trading engine for SENSEX weekly options buying (BSE F&O).

The Engine owns everything that does not depend on the strategy: the main loop, the daily
gates (trade limit, loss limit, entry cutoff), crash recovery, the entry order (spread check,
marketable limit, broker stoploss), trade management (target, stoploss, trailing, square-off)
and the exit sequence. A strategy subclasses Engine and fills in the hooks:

  look_for_entry(now)        evaluate the newest closed candle, call enter() on a signal
  prepare_entry(sym, side, sig) -> ctx     slow look-ups before the order (None = skip)
  exit_levels(entry, ctx, side, sig) -> (target, sl, target_src, index_stop)
  new_stop(trade, price)     stoploss after a price update (never lower)
  before_signals(now)        optional pre-signal work (opening range, OI baseline, ...)
  extra_exit(trade, now)     optional strategy exit (index stop, reversal, ...)
  background_tasks(spot)     optional work between candles

Strategies are registered in algo/strategies/__init__.py and chosen with config.STRATEGY.
"""
import datetime as dt
import traceback

import pandas as pd

import config as cfg
from algo import common
from algo.broker import Broker
from algo.common import log, event, OrderError, round_tick
from algo.execution import Executor, UnknownOrderState
from algo.state import State, Trade, record_trade

INDEX, FUT = "SENSEX", "SENSEX_FUT"


class EndOfDay(Exception):
    """Nothing more to do today (limit reached, cutoff passed, no market data)."""


class Engine:
    name = "BASE"

    def __init__(self, b: Broker):
        self.b = b
        self.x = Executor(b, cfg.PAPER_TRADE)
        self.st = State()
        self.qty = cfg.LOTS * int(getattr(b, "lot_size", 1) or 1)
        self.last_bar = None                 # last candle evaluated for a signal
        self._sma_cache = (None, None)       # (candle, option 9-SMA) for SMA trailing
        self._last_sl_check = -1e9
        self._last_save = -1e9
        self._dirty = False

    # ======================= settings per strategy =======================
    @property
    def max_trades(self) -> int:
        return cfg.MAX_TRADES_PER_DAY

    @property
    def cooldown_candles(self) -> int:
        return cfg.COOLDOWN_CANDLES

    # ======================= strategy hooks =======================
    def before_signals(self, now):
        """Work needed before signals can be checked. Returns seconds to wait, or None when
        ready. Raise EndOfDay to stop for the day."""
        return None

    def look_for_entry(self, now):
        raise NotImplementedError

    def prepare_entry(self, sym, side, sig):
        """Slow look-ups done BEFORE the order. Returns a context for exit_levels, or None
        to skip the entry. sig is None when adopting a recovered position."""
        raise NotImplementedError

    def exit_levels(self, entry, ctx, side, sig):
        """(target, stoploss, target_source, index_stop) from the fill price."""
        raise NotImplementedError

    def new_stop(self, t: Trade, px: float) -> float:
        """Stoploss after this price update (never lower than the current one)."""
        raise NotImplementedError

    def extra_exit(self, t: Trade, now):
        """Strategy-specific exit reason, or None."""
        return None

    # ---------- SL_MODE = "day_extreme" (shared by all strategies) ----------
    def day_extreme_stop(self, side):
        """SENSEX day low so far (CE) / day high so far (PE) from today's closed candles,
        or None when there are none."""
        idx = self.b.candles(INDEX)
        if idx.empty:
            return None
        today = idx[idx.time.dt.date == common.now_ist().date()]
        if today.empty:
            return None
        return float(today.low.min()) if side == "CE" else float(today.high.max())

    def index_stop_exit(self, t: Trade):
        """Exit reason when SENSEX is beyond the trade's index stop, else None."""
        if t.idx_stop is None:
            return None
        spot = self.b.ltp(INDEX)
        if (t.side == "CE" and spot < t.idx_stop) or (t.side == "PE" and spot > t.idx_stop):
            return f"SL_INDEX({spot})"
        return None

    def background_tasks(self, spot):
        """Work done between candles so that an entry needs no slow calls."""
        try:
            self.b.track_atm(spot)
            if self.feed_live():
                diffs = self.b.reconcile(INDEX)
                if diffs:
                    event("FEED_CHECK", symbol=INDEX, last_bars=diffs)
        except Exception as e:
            log(f"background task skipped: {e}")

    # ======================= helpers =======================
    @property
    def d(self):
        return self.st.d

    def feed_live(self):
        return self.b.feed_status() == "live"

    def save(self, force=True):
        """Persist state; position-critical changes force, frequent ones (peak) throttle."""
        if force or common.monotonic() - self._last_save > 5:
            self.st.save()
            self._last_save = common.monotonic()
            self._dirty = False
        else:
            self._dirty = True

    def band_volume(self, spot: float) -> pd.DataFrame:
        """[time, volume] per candle used for volume checks and VWAP (today + warm-up):
        calls + puts at ATM +/- VOL_BAND_STRIKES, or the future (VOLUME_SOURCE)."""
        if cfg.VOLUME_SOURCE == "FUTURES":
            return self.b.candles(FUT)[["time", "volume"]]
        legs = [s for k in common.strike_band(spot, cfg.VOL_BAND_STRIKES)
                for s in self.b.option_symbols(k) if s]
        parts = [p for p in (self.b.candles(s)[["time", "volume"]] for s in legs) if not p.empty]
        if not parts:
            log(f"no option candles around ATM {common.atm_strike(spot)} for volume")
            return pd.DataFrame({"time": pd.Series(dtype="datetime64[ns]"),
                                 "volume": pd.Series(dtype=float)})
        v = pd.concat(parts)
        v["time"] = pd.to_datetime(v["time"])
        return v.groupby("time", as_index=False)["volume"].sum()

    def with_volume(self, idx: pd.DataFrame) -> pd.DataFrame:
        """SENSEX candles with a volume column added (the index itself has none)."""
        if "volume" not in idx.columns:
            vol = self.band_volume(float(idx.close.iloc[-1]))
            vol["time"] = vol["time"].astype(idx["time"].dtype)
            idx = idx.merge(vol, on="time", how="left")
        return idx.reset_index(drop=True)

    def in_cooldown(self, candles: pd.DataFrame, bar) -> bool:
        """True (and the candle marked as seen) while too few candles have closed since the
        last exit."""
        if not self.d.last_exit:
            return False
        n_after = int((candles.time >= pd.Timestamp(self.d.last_exit)).sum())
        if n_after > self.cooldown_candles:
            return False
        self.last_bar = bar
        log(f"bar {bar:%H:%M} cooldown ({n_after}/{self.cooldown_candles} candles after exit)")
        return True

    def option_sma9(self, sym):
        """9-SMA of the option's closes, cached per candle."""
        bar = common.bar_start(common.now_ist())
        if self._sma_cache[0] != bar:
            c = self.b.candles(sym, days=1)
            sma = c.close.rolling(cfg.SMA_FAST).mean().iloc[-1] if len(c) >= cfg.SMA_FAST else None
            self._sma_cache = (bar, sma)
        return self._sma_cache[1]

    # ======================= candle timing =======================
    def last_closed_bar(self) -> pd.Timestamp:
        """Start of the newest candle that has closed (and settled) by now."""
        settled = common.now_ist() - dt.timedelta(seconds=cfg.BAR_SETTLE_SEC)
        return pd.Timestamp(common.bar_start(settled) - common.bar_length())

    def expected_bar(self):
        """The newest closed candle while it may still be in publication (up to 2 minutes
        after it closed), else None."""
        bar = self.last_closed_bar()
        closed_for = (common.now_ist() - (bar + common.bar_length())).total_seconds()
        if bar.time() < cfg.RANGE_END or closed_for > 120:
            return None
        return bar

    def until_next_bar(self):
        """Sleep until just after the next candle closes (capped at POLL_IDLE)."""
        now = common.now_ist()
        nxt = common.bar_start(now) + common.bar_length()
        wait = (nxt - now).total_seconds() + cfg.BAR_SETTLE_SEC
        return max(0.2, min(wait, cfg.POLL_IDLE))

    # ======================= gates =======================
    def entry_block_reason(self, now):
        d = self.d
        if d.halted:
            return d.halted
        if d.trades_today >= self.max_trades:
            return f"max {self.max_trades} trades reached"
        if cfg.MAX_DAILY_LOSS and d.pnl_today <= -cfg.MAX_DAILY_LOSS:
            return f"daily loss limit hit ({d.pnl_today:.0f})"
        if now.time() >= cfg.ENTRY_CUTOFF:
            return "past entry cutoff"
        return None

    # ======================= start-up =======================
    def resume(self):
        """After a restart: keep managing an open trade, or settle an entry that was in
        flight when the program stopped."""
        if self.d.trade:
            log(f"Resuming open trade from {cfg.STATE_FILE}: {self.d.trade}")
        elif self.d.pending:
            self.recover_pending()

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
            target, sl, src, idx_stop = self.exit_levels(entry, ctx, p["side"], None)
            d.trade = Trade(symbol=p["symbol"], side=p["side"], strike=p["strike"], qty=qty,
                            entry=entry, target=target, sl=sl, initial_sl=sl, peak=entry,
                            target_src=src, idx_stop=idx_stop, entry_time=common.now_ist().strftime("%H:%M:%S"))
            d.trades_today += 1
            event("ENTRY_RECOVERED", symbol=p["symbol"], qty=qty, entry_approx=entry)
            try:
                d.trade.sl_order = self.x.place_sl(p["symbol"], qty, sl)
            except Exception as e:
                log(f"SL placement for recovered position failed: {e}")
        d.pending = None
        self.st.save()

    # ======================= entry =======================
    def enter(self, sym, side, strike, sig):
        d = self.d
        ctx = self.prepare_entry(sym, side, sig)
        if ctx is None:
            return
        # spread / quote quality
        q = self.b.quote(sym)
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

    # ======================= in trade =======================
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
            t.reduce(filled, px or t.sl)
            t.sl_order = None
            self.st.save()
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

    # ======================= exit =======================
    def close(self, reason, ltp=None):
        t = self.d.trade
        # 1. cancel the broker stop first so it cannot also sell
        if t.sl_order:
            px, filled = self.x.cancel_sl(t.sl_order)
            t.sl_order = None
            if filled >= t.qty:
                return self.closed(px, "SL_BROKER")
            if filled:
                t.reduce(filled, px or t.sl)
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
                t.reduce(filled, px or self._safe_ltp(t))
                self.st.save()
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
        try:
            return self.b.ltp(t.symbol)
        except Exception:
            return t.sl

    def closed(self, px, reason):
        d, t = self.d, self.d.trade
        pnl = record_trade(t, px, reason)
        d.pnl_today = round(d.pnl_today + pnl, 2)
        d.last_exit = common.now_ist().isoformat()
        d.trade = None
        self.st.save()
        event("EXIT", symbol=t.symbol, price=px, reason=reason, qty=t.qty, entry=t.entry,
              pnl=pnl, pnl_today=d.pnl_today, trades_today=d.trades_today)

    def emergency_flatten(self):
        if not self.d.trade:
            return
        log("Stopping with an open position -> squaring off")
        try:
            self.close("EMERGENCY")
        except Exception as e:
            log(f"CRITICAL: emergency square-off failed: {e}")
            log("SQUARE OFF MANUALLY IN THE ANGEL ONE APP.")

    # ======================= loop =======================
    def step(self) -> float:
        """One iteration; returns seconds to sleep. Raises EndOfDay to stop."""
        now = common.now_ist()
        if self.d.trade:
            self.manage(now)
            return cfg.POLL_IN_TRADE_FAST if self.feed_live() else cfg.POLL_IN_TRADE
        why = self.entry_block_reason(now)
        if why:
            raise EndOfDay(f"No more entries today: {why}")
        wait = self.before_signals(now)
        if wait is not None:
            return wait
        self.look_for_entry(now)
        if self.d.trade:
            return 0
        expected = self.expected_bar()
        if expected is not None and (self.last_bar is None or self.last_bar < expected):
            return 2                                     # newest candle not published yet
        return self.until_next_bar()

    def run(self):
        """Run today's session until EndOfDay, too many errors or Ctrl+C; an open position
        is squared off on the way out."""
        errors = 0
        try:
            self.resume()
            while True:
                try:
                    wait = self.step()
                    errors = 0
                except EndOfDay as e:
                    log(str(e))
                    break
                except KeyboardInterrupt:
                    raise
                except Exception:
                    errors += 1
                    log(f"ERROR ({errors}/{cfg.MAX_CONSECUTIVE_ERRORS}):\n{traceback.format_exc()}")
                    if errors >= cfg.MAX_CONSECUTIVE_ERRORS:
                        log("Too many consecutive errors, stopping.")
                        break
                    wait = 5
                common.sleep(wait)
        finally:
            if self._dirty:
                self.st.save()
            self.emergency_flatten()
            event("DAY_SUMMARY", trades=self.d.trades_today, pnl=self.d.pnl_today,
                  halted=self.d.halted)
