"""
Backtest: replays past sessions through the real engine (sensex_algo.run) in paper mode,
with a simulated clock and Angel One historical data.

    python backtest.py                         # last 5 trading days
    python backtest.py 2026-11-30 2026-12-04   # a date range
    python backtest.py 2026-11-30 2026-12-04 OI_FILTER=off SL_POINTS=40   # override settings

Data used, with no look-ahead:
- signals: 5-min candles, visible only after they close
- option chain: historical OI (getOIData, 5-min) and 5-min prices as of each moment
- prices in a trade: 1-min candles, walked open -> low -> high -> close inside each minute
  (a stoploss inside a minute is hit before that minute's high: the cautious order)
- fills: paper fills at ask/bid with an assumed spread of SPREAD_PTS around the price

Limits:
- only expiries still listed in Angel's scrip master can be fetched. On days when the algo
  would have traded an expiry that has since expired, the next listed weekly expiry is used
  instead (more time value, so premiums and point moves differ from the real contract).
- no slippage beyond the assumed spread; brokerage and taxes not included.
Results go to backtest_results/; downloaded data is cached in backtest_cache/.
"""
import bisect, os, pickle, sys, time, datetime as dt

import pandas as pd

import config as cfg
import common
import angel_broker as ab
import sensex_algo as eng

SPREAD_PTS = 1.0                 # assumed bid-ask spread of the option (points)
OUT_DIR = os.path.abspath("backtest_results")
CACHE_DIR = os.path.abspath("backtest_cache")
MIN = dt.timedelta(minutes=1)
OI_BAR = dt.timedelta(minutes=5)   # historical OI / chain prices are 5-min bars


def bar_len():
    return dt.timedelta(minutes=cfg.CANDLE_MINUTES)   # signal timeframe (3 or 5 min)


class HistData:
    """Historical candles / OI per (exchange, token), downloaded once and cached on disk."""
    def __init__(self, b, first_day, last_day):
        self.b = b
        self.frm = (first_day - dt.timedelta(days=10)).strftime("%Y-%m-%d 09:15")
        self.frm_day = first_day.strftime("%Y-%m-%d 09:15")
        self.to = last_day.strftime("%Y-%m-%d 15:30")
        self.mem = {}
        os.makedirs(CACHE_DIR, exist_ok=True)

    def _get(self, kind, ex, tk):
        key = (kind, ex, str(tk))
        if key in self.mem:
            return self.mem[key]
        path = os.path.join(CACHE_DIR, f"{kind}2_{ex}_{tk}_{self.frm[:10]}_{self.to[:10]}.pkl")
        if os.path.exists(path):
            with open(path, "rb") as f:
                df = pickle.load(f)
        else:
            df = self._download(kind, ex, tk)
            with open(path, "wb") as f:
                pickle.dump(df, f)
        self.mem[key] = df
        return df

    def _download(self, kind, ex, tk):
        p = {"exchange": ex, "symboltoken": str(tk)}
        if kind == "oi":
            p.update(interval="FIVE_MINUTE", fromdate=self.frm, todate=self.to)   # earlier days: overnight OI
            r = self.b._call("hist", self.b.api.getOIData, p) or {}
            df = pd.DataFrame(r.get("data") or [], columns=["time", "oi"])
        else:
            mins = int(kind[1:])                       # c1 / c3 / c5 ...
            p.update(interval=ab.INTERVALS[mins], fromdate=self.frm if mins > 1 else self.frm_day,
                     todate=self.to)
            r = self.b._call("hist", self.b.api.getCandleData, p) or {}
            df = pd.DataFrame(r.get("data") or [],
                              columns=["time", "open", "high", "low", "close", "volume"])
        if r.get("status") is False and not r.get("data"):
            print(f"  no {kind} data for {ex}:{tk}: {r.get('message')}")
        if df.empty:
            df = df.astype({c: float for c in df.columns if c != "time"})
            df["time"] = pd.to_datetime(df["time"])
        else:
            df["time"] = ab.AngelBroker._to_ist(df["time"])
        return df.sort_values("time").reset_index(drop=True)

    def c5(self, ex, tk): return self._get("c5", ex, tk)
    def cs(self, ex, tk): return self._get(f"c{cfg.CANDLE_MINUTES}", ex, tk)   # signal timeframe
    def c1(self, ex, tk): return self._get("c1", ex, tk)
    def oi(self, ex, tk): return self._get("oi", ex, tk)


class Replay:
    """Replaces the broker's market-data methods with historical data at the simulated time."""
    def __init__(self, b, data, clock):
        self.b, self.h, self.clock = b, data, clock
        self._path = {}          # symbol -> (sorted minute starts, [(o, l, h, c)])
        self._series = {}        # (kind, symbol) -> (sorted times, values)

    # ----- helpers
    def _res(self, symbol):
        ex, _, tk = self.b._resolve(symbol)
        return ex, tk

    def _minutes(self, symbol):
        if symbol not in self._path:
            df = self.h.c1(*self._res(symbol))
            ts = [t.to_pydatetime() for t in df.time]
            self._path[symbol] = (ts, list(zip(df.open, df.low, df.high, df.close)))
        return self._path[symbol]

    def _asof(self, kind, symbol, col, t):
        """Value of the last CLOSED 5-min bar at time t (first bar of the day if none closed yet)."""
        k = (kind, symbol, col)
        if k not in self._series:
            df = self.h.oi(*self._res(symbol)) if kind == "oi" else self.h.c5(*self._res(symbol))
            self._series[k] = ([x.to_pydatetime() for x in df.time], list(df[col]))
        ts, vals = self._series[k]
        i = bisect.bisect_right(ts, t - OI_BAR) - 1
        if i >= 0 and ts[i].date() == t.date():
            return float(vals[i])
        j = bisect.bisect_left(ts, dt.datetime.combine(t.date(), cfg.MARKET_OPEN))
        if j < len(ts) and ts[j].date() == t.date() and ts[j] <= t:
            return float(vals[j]) if kind == "oi" else None
        return float(vals[i]) if i >= 0 and kind == "oi" else None

    # ----- broker methods
    def candles(self, symbol, days=0, fresh=False):
        t = self.clock["t"]
        df = self.h.cs(*self._res(symbol))
        df = df[(df.time + bar_len() <= t) & (df.time.dt.date <= t.date())]
        dates = sorted(df.time.dt.date.unique())
        df = df[df.time.dt.date.isin(dates[-(days + 1):])].reset_index(drop=True)
        return df.drop(columns="volume") if symbol == "SENSEX" else df

    def ltp(self, symbol):
        t = self.clock["t"]
        ts, ohlc = self._minutes(symbol)
        i = bisect.bisect_right(ts, t) - 1
        if i < 0 or ts[i].date() != t.date():
            raise RuntimeError(f"no price yet for {symbol} at {t}")
        o, l, h, c = ohlc[i]
        if t - ts[i] >= MIN:                         # no trade in this minute: last close
            return float(c)
        s = t.second
        return float(o if s < 15 else l if s < 30 else h if s < 45 else c)

    def quote(self, symbol):
        if symbol in ("SENSEX", "SENSEX_FUT"):
            return None
        p = self.ltp(symbol)
        return {"ltp": p, "bid": round(p - SPREAD_PTS / 2, 2), "ask": round(p + SPREAD_PTS / 2, 2)}

    def option_chain(self, spot):
        t = self.clock["t"]
        atm = round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP
        near = (cfg.OI_SPURT_STRIKES + 2) * cfg.STRIKE_STEP
        rows = []
        for k in range(int(atm - cfg.STRIKE_RANGE), int(atm + cfg.STRIKE_RANGE) + 1, cfg.STRIKE_STEP):
            ce, pe = self.b.option_symbols(k)
            if not ce and not pe:
                continue
            r = {"strike": k, "ce_symbol": ce, "pe_symbol": pe, "ce_oi": 0.0, "pe_oi": 0.0,
                 "ce_ltp": 0.0, "pe_ltp": 0.0, "ce_vol": 0.0, "pe_vol": 0.0}
            for side, sym in (("ce", ce), ("pe", pe)):
                if not sym:
                    continue
                r[f"{side}_oi"] = self._asof("oi", sym, "oi", t) or 0.0
                if abs(k - atm) <= near:             # prices only matter for spurt strikes
                    r[f"{side}_ltp"] = self._asof("c5", sym, "close", t) or 0.0
            rows.append(r)
        return pd.DataFrame(rows)

    def prev_day_ohlc(self, symbol):
        t = self.clock["t"]
        df = self.h.cs(*self._res(symbol))
        prev = df[df.time.dt.date < t.date()]
        if prev.empty:
            p = self.ltp(symbol)
            return {"high": p, "low": p, "close": p}
        last = prev[prev.time.dt.date == prev.time.dt.date.max()]
        return {"high": float(last.high.max()), "low": float(last.low.min()),
                "close": float(last.close.iloc[-1])}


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


def trading_days(b, start, end):
    r = b._call("hist", b.api.getCandleData, {
        "exchange": "BSE", "symboltoken": b.spot[2], "interval": "ONE_DAY",
        "fromdate": (start - dt.timedelta(days=1)).strftime("%Y-%m-%d 00:00"),   # daily bars are stamped 00:00
        "todate": end.strftime("%Y-%m-%d 15:30")}) or {}
    return sorted(d for d in {pd.to_datetime(x[0]).date() for x in r.get("data") or []} if start <= d <= end)


def main():
    lock_results_dir()
    ab.check_credentials()
    real_now = common.now_ist
    today = real_now().date()
    args = [a for a in sys.argv[1:] if "=" not in a]
    for a in (a for a in sys.argv[1:] if "=" in a):        # KEY=VALUE config overrides
        k, v = a.split("=", 1)
        if not hasattr(cfg, k):
            sys.exit(f"unknown setting {k}")
        old = getattr(cfg, k)
        setattr(cfg, k, type(old)(v) if isinstance(old, (int, float)) and not isinstance(old, bool) else v)
        print(f"override {k} = {getattr(cfg, k)!r}")
    keys = {a.split("=", 1)[0] for a in sys.argv[1:] if "=" in a}
    if "STRATEGY" in keys:
        if "CANDLE_MINUTES" not in keys:
            cfg.CANDLE_MINUTES = 3 if cfg.STRATEGY == "CONFLUENCE" else 5
        sfx = "" if cfg.STRATEGY == "ORB" else "_" + cfg.STRATEGY.lower()
        cfg.EVENT_LOG, cfg.TRADE_LOG, cfg.STATE_FILE = f"events{sfx}.csv", f"trades{sfx}.csv", f"algo_state{sfx}.json"
    if len(args) >= 2:
        start, end = (dt.date.fromisoformat(x) for x in args[:2])
    else:
        start, end = today - dt.timedelta(days=10), today - dt.timedelta(days=1)

    cfg.PAPER_TRADE = True
    cfg.USE_WEBSOCKET = False
    b = ab.AngelBroker()
    days = [d for d in trading_days(b, start, end) if d < today]
    if len(args) < 2:
        days = days[-5:]
    if not days:
        print("no trading days in range"); return
    print(f"Backtest {days[0]} .. {days[-1]} ({len(days)} days), contracts expiry {b.expiry}, "
          f"lot size {b.lot_size}, {cfg.LOTS} lot(s), strategy {cfg.STRATEGY} "
          f"({cfg.CANDLE_MINUTES}-min candles)" + ("" if cfg.STRATEGY == "CONFLUENCE" else
                                                   f", SMA_MODE={cfg.SMA_MODE}, OI_FILTER={cfg.OI_FILTER}"))

    os.makedirs(OUT_DIR, exist_ok=True)
    for f in (cfg.TRADE_LOG, cfg.EVENT_LOG, cfg.STATE_FILE, cfg.SIGNAL_LOG):
        p = os.path.join(OUT_DIR, f)
        if os.path.exists(p):
            os.remove(p)
    data = HistData(b, days[0], days[-1])
    clock = {"t": dt.datetime.combine(days[0], dt.time(9, 10))}
    rp = Replay(b, data, clock)
    b.candles, b.ltp, b.quote = rp.candles, rp.ltp, rp.quote
    b.option_chain, b.prev_day_ohlc = rp.option_chain, rp.prev_day_ohlc
    common.now_ist = lambda: clock["t"]
    common.sleep = lambda s: clock.__setitem__("t", clock["t"] + dt.timedelta(seconds=max(s, 0.01)))
    os.chdir(OUT_DIR)

    t0 = time.monotonic()
    for d in days:
        clock["t"] = dt.datetime.combine(d, dt.time(9, 10))
        b.today = d
        print(f"\n=== {d:%a %d %b %Y} ===" + ("   (stand-in expiry: real weekly contract has expired)"
                                              if d < b.expiry - dt.timedelta(days=7) else ""))
        eng.run(b)
    print(f"\nreplay took {time.monotonic() - t0:.0f}s")

    if not os.path.exists(cfg.TRADE_LOG):
        print("\nNo trades in the period."); return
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


if __name__ == "__main__":
    main()
