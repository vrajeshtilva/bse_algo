"""
Historical replay for the backtest: past candles, OI and prices served through the broker
interface at a simulated time, with no look-ahead.

- signals: candles of the signal timeframe, visible only after they close
- option chain: historical OI (getOIData, 5-min) and 5-min prices as of each moment
- prices in a trade: 1-min candles, walked open -> low -> high -> close inside each minute
  (a stoploss inside a minute is hit before that minute's high: the cautious order)
- fills: paper fills at ask/bid with an assumed spread of SPREAD_PTS around the price
"""
import bisect, os, pickle, datetime as dt

import pandas as pd

import config as cfg
from algo import common
from algo.angel_broker import AngelBroker, INTERVALS

SPREAD_PTS = 1.0                 # assumed bid-ask spread of the option (points)
MIN = dt.timedelta(minutes=1)
OI_BAR = dt.timedelta(minutes=5)   # historical OI / chain prices are 5-min bars
_EPOCH = dt.datetime(2000, 1, 1)


class HistData:
    """Historical candles / OI per (exchange, token), downloaded once and cached on disk."""
    def __init__(self, b, first_day, last_day, cache_dir):
        self.b = b
        self.frm = (first_day - dt.timedelta(days=10)).strftime("%Y-%m-%d 09:15")
        self.frm_day = first_day.strftime("%Y-%m-%d 09:15")
        self.to = last_day.strftime("%Y-%m-%d 15:30")
        self.mem = {}
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)

    def _get(self, kind, ex, tk):
        key = (kind, ex, str(tk))
        if key in self.mem:
            return self.mem[key]
        path = os.path.join(self.cache_dir, f"{kind}2_{ex}_{tk}_{self.frm[:10]}_{self.to[:10]}.pkl")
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
            p.update(interval=INTERVALS[mins], fromdate=self.frm if mins > 1 else self.frm_day,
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
            df["time"] = AngelBroker._to_ist(df["time"])
        return df.sort_values("time").reset_index(drop=True)

    def c5(self, ex, tk): return self._get("c5", ex, tk)
    def cs(self, ex, tk): return self._get(f"c{cfg.CANDLE_MINUTES}", ex, tk)   # signal timeframe
    def c1(self, ex, tk): return self._get("c1", ex, tk)
    def oi(self, ex, tk): return self._get("oi", ex, tk)


class Replay:
    """Replaces the broker's market-data methods with historical data at the simulated time."""
    def __init__(self, b, data, clock):
        self.b, self.h, self.clock = b, data, clock      # clock: {"t": simulated IST datetime}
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
        df = df[(df.time + common.bar_length() <= t) & (df.time.dt.date <= t.date())]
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
        atm = common.atm_strike(spot)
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


def install(b: AngelBroker, rp: Replay):
    """Serve b's market data from the replay and run the whole program on the simulated
    clock: wall time, sleeps and the monotonic clock behind every cache and throttle."""
    clock = rp.clock
    b.candles, b.ltp, b.quote = rp.candles, rp.ltp, rp.quote
    b.option_chain, b.prev_day_ohlc = rp.option_chain, rp.prev_day_ohlc
    common.now_ist = lambda: clock["t"]
    common.sleep = lambda s: clock.__setitem__("t", clock["t"] + dt.timedelta(seconds=max(s, 0.01)))
    common.monotonic = lambda: (clock["t"] - _EPOCH).total_seconds()
