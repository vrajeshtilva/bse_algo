"""
Synthetic market for tests: a deterministic SENSEX path with weekly options around it,
served through the broker interface on a simulated clock. No network, no credentials.

FakeMarket only needs `config` and pandas, so the same market can drive any version of the
engine. FakeBroker adds a small live order book (fills, stoploss orders, positions) for
live-mode tests.
"""
import bisect, datetime as dt, math

import numpy as np
import pandas as pd

import config as cfg

OPEN, CLOSE = dt.time(9, 15), dt.time(15, 30)
MINUTES = 375                      # 9:15 -> 15:30
STRIKES = range(70000, 90001, 100)
MIN = dt.timedelta(minutes=1)


def tick(x):
    return round(round(x / 0.05) * 0.05, 2)


class FakeMarket:
    lot_size = 20

    def __init__(self, days, clock, seed=11, spot=80000.0):
        self.days, self.clock, self.seed = list(days), clock, seed
        rng = np.random.default_rng(seed)
        times, rows, px = [], [], spot
        for d in self.days:
            t0 = dt.datetime.combine(d, OPEN)
            drift, left = 0.0, 0
            for i in range(MINUTES):
                if left <= 0:                       # trending / ranging regimes
                    drift = float(rng.choice([-1, 0, 1]) * rng.uniform(4, 12))
                    left = int(rng.integers(20, 90))
                left -= 1
                o = px
                c = o + drift + float(rng.normal(0, 18))
                h = max(o, c) + abs(float(rng.normal(0, 8)))
                l = min(o, c) - abs(float(rng.normal(0, 8)))
                times.append(t0 + i * MIN)
                rows.append((round(o, 2), round(h, 2), round(l, 2), round(c, 2)))
                px = c
        self._minutes = times                       # python datetimes, shared by all symbols
        self._index = np.array(rows)                # o, h, l, c
        self._day_open = {d: self._index[i * MINUTES, 0] for i, d in enumerate(self.days)}
        self._ohlcv = {}                            # symbol -> 1-min arrays
        self._agg = {}                              # (symbol, minutes) -> DataFrame

    # ---------------- model ----------------
    @staticmethod
    def _parse(symbol):
        if symbol in ("SENSEX", "SENSEX_FUT"):
            return None, None
        return int(symbol[8:-2]), symbol[-2:]

    def _premium(self, s, k, side, i):
        intrinsic = max(s - k, 0.0) if side == "CE" else max(k - s, 0.0)
        tv = 250 * math.exp(-((s - k) / 1200) ** 2) * (1 - 0.3 * (i % MINUTES) / MINUTES)
        return tick(max(intrinsic + tv, 0.05))

    def _series(self, symbol):
        """1-min (open, high, low, close, volume) arrays for symbol."""
        if symbol in self._ohlcv:
            return self._ohlcv[symbol]
        idx = self._index
        if symbol in ("SENSEX", "SENSEX_FUT"):
            vol = np.zeros(len(idx)) if symbol == "SENSEX" else np.full(len(idx), 50.0)
            out = (idx[:, 0], idx[:, 1], idx[:, 2], idx[:, 3], vol)
        else:
            k, side = self._parse(symbol)
            rng = np.random.default_rng([self.seed, k, side == "CE"])
            o, h, l, c, v = [], [], [], [], []
            for i, (io, ih, il, ic) in enumerate(idx):
                p = [self._premium(x, k, side, i) for x in (io, ih, il, ic)]
                o.append(p[0]); c.append(p[3])
                h.append(max(p)); l.append(min(p))
                near = math.exp(-((ic - k) / 600) ** 2)
                v.append(float(int(2000 * near * (0.5 + abs(ic - io) / 15)
                                   * rng.lognormal(0, 0.4)) + 20))
            out = tuple(np.array(x) for x in (o, h, l, c, v))
        self._ohlcv[symbol] = out
        return out

    def _i(self, t):
        return bisect.bisect_right(self._minutes, t) - 1

    def _oi(self, k, side, i):
        d = self._minutes[i].date()
        move = self._index[i, 3] - self._day_open[d]
        w = math.exp(-((k - self._day_open[d]) / 800) ** 2)
        base = 100000 * (0.3 + w)
        sign = -1 if side == "CE" else 1            # call writing on falls, put writing on rises
        return round(base * (1 + 0.6 * w * math.tanh(sign * move / 400)))

    # ---------------- broker interface ----------------
    def candles(self, symbol, days=0, fresh=False):
        n = cfg.CANDLE_MINUTES
        key = (symbol, n)
        if key not in self._agg:
            o, h, l, c, v = self._series(symbol)
            df = pd.DataFrame({"time": pd.to_datetime(self._minutes), "open": o, "high": h,
                               "low": l, "close": c, "volume": v})
            df["bucket"] = df.time.dt.floor(f"{n}min")
            self._agg[key] = (df.groupby("bucket", as_index=False)
                              .agg(open=("open", "first"), high=("high", "max"),
                                   low=("low", "min"), close=("close", "last"),
                                   volume=("volume", "sum"))
                              .rename(columns={"bucket": "time"}))
        t = self.clock["t"]
        df = self._agg[key]
        df = df[(df.time + pd.Timedelta(minutes=n) <= t) & (df.time.dt.date <= t.date())]
        dates = sorted(df.time.dt.date.unique())
        df = df[df.time.dt.date.isin(dates[-(days + 1):])].reset_index(drop=True)
        return df.drop(columns="volume") if symbol == "SENSEX" else df

    def ltp(self, symbol):
        t = self.clock["t"]
        i = self._i(t)
        if i < 0:
            raise RuntimeError(f"no price yet for {symbol} at {t}")
        o, h, l, c, _ = (a[i] for a in self._series(symbol))
        if t - self._minutes[i] >= MIN or self._minutes[i].date() != t.date():
            return float(c)
        s = t.second
        return float(o if s < 15 else l if s < 30 else h if s < 45 else c)

    def quote(self, symbol):
        if symbol in ("SENSEX", "SENSEX_FUT"):
            return None
        p = self.ltp(symbol)
        return {"ltp": p, "bid": tick(p - 0.5), "ask": tick(p + 0.5)}

    def option_symbols(self, strike):
        k = int(strike)
        if k not in STRIKES:
            return None, None
        return f"SENSEX25{k}CE", f"SENSEX25{k}PE"

    def option_chain(self, spot):
        i = max(self._i(self.clock["t"]), 0)
        atm = round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP
        rows = []
        for k in range(int(atm - cfg.STRIKE_RANGE), int(atm + cfg.STRIKE_RANGE) + 1, cfg.STRIKE_STEP):
            ce, pe = self.option_symbols(k)
            if not ce:
                continue
            rows.append({"strike": k, "ce_symbol": ce, "pe_symbol": pe,
                         "ce_oi": float(self._oi(k, "CE", i)), "pe_oi": float(self._oi(k, "PE", i)),
                         "ce_ltp": self.ltp(ce), "pe_ltp": self.ltp(pe),
                         "ce_vol": 0.0, "pe_vol": 0.0})
        return pd.DataFrame(rows)

    def prev_day_ohlc(self, symbol):
        today = self.clock["t"].date()
        prev = [d for d in self.days if d < today]
        if not prev:
            p = self.ltp(symbol)
            return {"high": p, "low": p, "close": p}
        j = self.days.index(prev[-1]) * MINUTES
        o, h, l, c, _ = (a[j:j + MINUTES] for a in self._series(symbol))
        return {"high": float(h.max()), "low": float(l.min()), "close": float(c[-1])}

    # optional live-feed capabilities: no feed in the fake
    def feed_status(self):
        return "off"

    def track_atm(self, spot):
        pass

    def reconcile(self, symbol):
        return None


class OrderBookMixin:
    """Minimal live order book: MARKET fills at bid/ask, LIMIT fills if the ask is at or
    below the limit, stoploss orders fill when LTP reaches the trigger."""
    def _book_init(self):
        self.orders, self.positions, self.n_orders = {}, {}, 0
        self.partial_sl_fill = None          # set to a qty to make the next SL fill partial

    def _fill(self, o, qty, px):
        o.update(status="complete" if qty >= o["qty"] else "open", filled_qty=qty, avg_price=px)
        sign = 1 if o["side"] == "BUY" else -1
        self.positions[o["symbol"]] = self.positions.get(o["symbol"], 0) + sign * qty

    def order(self, symbol, side, qty, trigger=None, price=None, tag=None, limit=None):
        self.n_orders += 1
        oid = f"OID{self.n_orders}"
        o = {"symbol": symbol, "side": side, "qty": qty, "tag": tag, "trigger": trigger,
             "limit": limit, "status": "open", "filled_qty": 0, "avg_price": 0.0, "text": ""}
        self.orders[oid] = o
        q = self.quote(symbol) or {"bid": self.ltp(symbol), "ask": self.ltp(symbol)}
        if trigger is not None:
            o["status"] = "trigger pending"
        elif limit is not None:
            if q["ask"] <= limit:
                self._fill(o, qty, q["ask"])
        else:
            self._fill(o, qty, q["ask"] if side == "BUY" else q["bid"])
        return oid

    def find_order(self, tag):
        return next((oid for oid, o in self.orders.items() if o["tag"] == tag), None)

    def order_status(self, order_id):
        o = self.orders[order_id]
        if o["status"] == "trigger pending" and self.ltp(o["symbol"]) <= o["trigger"]:
            qty = self.partial_sl_fill or o["qty"]
            self.partial_sl_fill = None
            self._fill(o, qty, o["trigger"])
            if qty < o["qty"]:
                o["status"] = "complete"             # partially filled, rest cancelled
        return {k: o[k] for k in ("status", "avg_price", "filled_qty", "text")}

    def modify_sl(self, order_id, symbol, qty, trigger, price):
        self.orders[order_id].update(trigger=trigger, qty=qty)

    def cancel(self, order_id):
        o = self.orders[order_id]
        if o["status"] not in ("complete", "rejected"):
            o["status"] = "cancelled"

    def position_qty(self, symbol):
        return self.positions.get(symbol, 0)
