"""
SENSEX weekly options buying - 3-minute multi-indicator confluence strategy.

Flow per day (config.STRATEGY = "CONFLUENCE"; settings in the CONFLUENCE section of config.py)
  09:30-14:45  on every CLOSED 3-min SENSEX candle t, with SMA9/SMA20/RSI/MACD on SENSEX and
               VWAP/volume from the ATM option band:
                 BUY CE when all hold: (1) SMA9 > SMA20 and SMA9 > VWAP  (2) candles t-2, t-1, t
                 close above SMA9, SMA20 and VWAP  (3) volume rising V(t-2) < V(t-1) < V(t)
                 (4) 55 < RSI < 80 and rising  (5) MACD > signal and histogram > 0
                 BUY PE on the mirror conditions (RSI 20-45 and falling, MACD below signal)
               strike = ATM at the signal
  in trade     SL below the option's low of the 3 signal candles (risk clamped), target 2R,
               at +1R SL to entry then trailed below the option's 3-min 9-SMA, broker SL
               order, early exit when a SENSEX candle closes back below SMA20 and VWAP (CE)
  15:15        square off. Max CONF_MAX_TRADES_PER_DAY entries, one position at a time.

Every evaluated candle is logged with all indicator values to events_confluence.csv (BAR)
and confluence_signals.csv, with the conditions that failed.
Order handling, broker stoploss, crash recovery and logging come from sensex_algo.Algo.
"""
import csv, os

import pandas as pd

import config as cfg
import common
import confluence as conf
from common import log, event
from sensex_algo import Algo, INDEX, volume_series

SIGNAL_COLUMNS = ["date", "bar", "close", "sma9", "sma20", "vwap", "vol_t2", "vol_t1", "vol_t",
                  "rsi", "rsi_prev", "macd", "macd_signal", "macd_hist",
                  "ce_align", "ce_closes", "ce_volume", "ce_rsi", "ce_macd",
                  "pe_align", "pe_closes", "pe_volume", "pe_rsi", "pe_macd",
                  "signal", "action", "note"]


def log_signal_row(values: dict, sig: dict, action: str, note: str = ""):
    """One row per evaluated candle -> SIGNAL_LOG (flat CSV for analysis in Excel)."""
    row = dict(values)
    bar = row.pop("bar", None)
    row.update(date=bar.date() if bar is not None else "", bar=f"{bar:%H:%M}" if bar is not None else "")
    for side in ("ce", "pe"):
        for k, v in (sig.get(side) or {}).items():
            row[f"{side}_{k}"] = v
    row.update(signal=sig.get("side") or "", action=action, note=note)
    try:
        new = not os.path.exists(cfg.SIGNAL_LOG) or os.path.getsize(cfg.SIGNAL_LOG) == 0
        with open(cfg.SIGNAL_LOG, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SIGNAL_COLUMNS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(row)
    except OSError as e:
        log(f"cannot write {cfg.SIGNAL_LOG}: {e}")


class ConfluenceAlgo(Algo):
    def __init__(self, b):
        super().__init__(b)
        self._signal_bars = []          # start times of the 3 candles behind the last signal
        self._rev_bar = None            # last candle checked for an early-reversal exit
        self._rev_try = -1e9
        self._no_data = False

    # ---------- data ----------
    def frame(self):
        """SENSEX candles (warm-up + today) + ATM-band volume + all indicators."""
        idx = self.b.candles(INDEX, days=cfg.WARMUP_DAYS)
        if idx.empty:
            return idx
        if "volume" not in idx.columns:
            vol = volume_series(self.b, float(idx.close.iloc[-1]))
            vol["time"] = vol["time"].astype(idx["time"].dtype)
            idx = idx.merge(vol, on="time", how="left")
        return conf.add_indicators(idx.reset_index(drop=True))

    def background_tasks(self, spot):
        """Only what this strategy needs between candles: keep the ATM options subscribed."""
        try:
            if hasattr(self.b, "track_atm"):
                self.b.track_atm(spot)
            if self.feed_live() and hasattr(self.b, "reconcile"):
                diffs = self.b.reconcile(INDEX)
                if diffs:
                    event("FEED_CHECK", symbol=INDEX, last_bars=diffs)
        except Exception as e:
            log(f"background task skipped: {e}")

    # ---------- gates ----------
    def entry_block_reason(self, now):
        d = self.d
        if d.halted:
            return d.halted
        if d.trades_today >= cfg.CONF_MAX_TRADES_PER_DAY:
            return f"max {cfg.CONF_MAX_TRADES_PER_DAY} trades reached"
        if cfg.MAX_DAILY_LOSS and d.pnl_today <= -cfg.MAX_DAILY_LOSS:
            return f"daily loss limit hit ({d.pnl_today:.0f})"
        if now.time() >= cfg.ENTRY_CUTOFF:
            return "past entry cutoff"
        return None

    # ---------- signal ----------
    def look_for_entry(self, now):
        d = self.d
        raw = self.b.candles(INDEX, days=cfg.WARMUP_DAYS)
        if raw.empty or raw.time.iloc[-1].date() != now.date():
            self._no_data = True
            return
        self._no_data = False
        bar = raw.time.iloc[-1]
        if bar == self.last_bar:                       # each closed candle once
            return
        bar_close = bar + pd.Timedelta(minutes=cfg.CANDLE_MINUTES)
        if bar_close.time() < cfg.CONF_ENTRY_START:    # before the entry window
            self.last_bar = bar
            return
        if d.last_exit:
            n_after = int((raw.time >= pd.Timestamp(d.last_exit)).sum())
            if n_after <= cfg.CONF_COOLDOWN_CANDLES:
                self.last_bar = bar
                log(f"bar {bar:%H:%M} cooldown ({n_after}/{cfg.CONF_COOLDOWN_CANDLES} candles after exit)")
                return
        df = self.frame()
        if df.empty or df.time.iloc[-1] != bar or pd.isna(df.volume.iloc[-1]):
            return                                      # volume for this candle not published yet
        self.last_bar = bar
        sig = conf.check_confluence(df)
        v = sig["values"]
        late = (common.now_ist() - bar_close).total_seconds()
        event("BAR", bar=f"{bar:%H:%M}", close=v.get("close"), sma9=v.get("sma9"),
              sma20=v.get("sma20"), vwap=v.get("vwap"),
              volume=[v.get("vol_t2"), v.get("vol_t1"), v.get("vol_t")],
              rsi=v.get("rsi"), rsi_prev=v.get("rsi_prev"), macd=v.get("macd"),
              macd_signal=v.get("macd_signal"), macd_hist=v.get("macd_hist"),
              signal=sig["side"], skip=sig["skip"], delay_s=round(late, 1),
              feed=getattr(self.b, "feed_status", lambda: "off")())
        if not sig["side"]:
            log_signal_row(v, sig, "no_signal", sig["skip"])
            self.background_tasks(float(df.close.iloc[-1]))
            return
        side, spot = sig["side"], float(v["close"])
        event("SIGNAL", side=side, **{k: (f"{x:%H:%M}" if k == "bar" else x) for k, x in v.items()})
        if late > cfg.MAX_SIGNAL_DELAY_SEC:
            note = f"signal evaluated {late:.0f}s after candle close"
            log_signal_row(v, sig, "skipped", note)
            event("ENTRY_SKIPPED", reason=note)
            return
        atm = int(round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP)
        ce, pe = self.b.option_symbols(atm)
        sym = ce if side == "CE" else pe
        if not sym:
            log_signal_row(v, sig, "skipped", f"no {side} contract at {atm}")
            log(f"Skipped: no {side} contract at {atm}")
            return
        event("STRIKE_SELECTED", side=side, strike=atm, symbol=sym, reason="ATM")
        log_signal_row(v, sig, "entry", sym)
        self._signal_bars = list(df.time.iloc[-cfg.CONF_CONSEC_CLOSES:])
        self.enter(sym, side, atm, sig)

    # ---------- strategy hooks ----------
    def prepare_entry(self, sym, side, sig):
        """Low of the bought option over the 3 signal candles (structure stoploss)."""
        low = None
        try:
            c = self.b.candles(sym)
            if sig is not None and self._signal_bars:
                w = c[c.time.isin(self._signal_bars)]
            else:                                       # recovery: last 3 closed candles
                w = c.tail(cfg.CONF_CONSEC_CLOSES)
            if not w.empty:
                low = float(w.low.min())
        except Exception as e:
            log(f"option candles for the structure stop not available ({e})")
        event("STRUCTURE", symbol=sym, low_3_candles=low, candles=len(self._signal_bars))
        return {"low": low}

    def exit_levels(self, entry, ctx, side, sig):
        target, sl, src, note = conf.structure_exit_levels(entry, ctx.get("low"))
        if note:
            log(f"stoploss: {note}")
        return target, sl, src, None

    def new_stop(self, t, px):
        risk = t.entry - t.initial_sl
        sma9 = None
        if risk > 0 and t.peak >= t.entry + cfg.CONF_TRAIL_START_R * risk:
            sma9 = self.option_sma9(t.symbol)
        return conf.trailing_stop(t.entry, t.initial_sl, t.sl, t.peak, sma9)

    def extra_exit(self, t, now):
        """Early reversal: a SENSEX candle that closed after entry is back below SMA20 and
        VWAP (CE) / above both (PE). Checked once per closed candle."""
        if not cfg.CONF_REVERSAL_EXIT:
            return None
        settle = common.now_ist() - pd.Timedelta(seconds=cfg.BAR_SETTLE_SEC)
        m = settle.minute - settle.minute % cfg.CANDLE_MINUTES
        expected = pd.Timestamp(settle.replace(minute=m, second=0, microsecond=0)) \
            - pd.Timedelta(minutes=cfg.CANDLE_MINUTES)
        if expected == self._rev_bar or common.monotonic() - self._rev_try < 2:
            return None
        self._rev_try = common.monotonic()
        entry_dt = pd.Timestamp(f"{now.date()} {t.entry_time}")
        if expected < entry_dt.floor(f"{cfg.CANDLE_MINUTES}min"):
            return None                                 # no candle closed since entry yet
        df = self.frame()
        if df.empty or df.time.iloc[-1] < expected or pd.isna(df.volume.iloc[-1]):
            return None                                 # not published yet: retry shortly
        self._rev_bar = df.time.iloc[-1]
        if conf.reversal(df, t.side):
            last = df.iloc[-1]
            event("REVERSAL", symbol=t.symbol, bar=f"{last.time:%H:%M}", close=round(last.close, 2),
                  sma20=round(last.sma_slow, 2), vwap=round(last.vwap, 2))
            return "REVERSAL"
        return None

    # ---------- loop ----------
    def step(self):
        now = common.now_ist()
        if self.d.trade:
            self.manage(now)
            return cfg.POLL_IN_TRADE_FAST if self.feed_live() else cfg.POLL_IN_TRADE
        why = self.entry_block_reason(now)
        if why:
            log(f"No more entries today: {why}")
            return None
        if now.time() < cfg.CONF_ENTRY_START:
            return min(15, self.until_next_bar())
        self.look_for_entry(now)
        if self.d.trade:
            return 0
        if self._no_data and now.time() >= cfg.RANGE_WAIT_UNTIL and self.last_bar is None:
            log("No candles for today - market holiday or data problem. Stopping.")
            return None
        expected = self.expected_bar()
        if expected is not None and (self.last_bar is None or self.last_bar < expected):
            return 2                                     # newest candle not published yet
        return self.until_next_bar()
