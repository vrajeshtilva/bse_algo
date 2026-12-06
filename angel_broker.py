"""
Angel One SmartAPI adapter + entry point.

Setup:
    pip install smartapi-python pyotp pandas requests logzero websocket-client
    Put your credentials in .env (next to this file). Static IP must be registered with
    Angel One for live orders (not needed for PAPER_TRADE).
Run:
    python angel_broker.py            (paper mode while config.PAPER_TRADE = True)
"""
import os, time, datetime as dt   # time: real-clock API throttling

import pandas as pd, pyotp, requests
from SmartApi import SmartConnect

import config as cfg
import common
from common import log, OrderError
from execution import Broker
import market_feed as mf
import sensex_algo

MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
CHUNK = 50                   # tokens per market-data call
# minimum seconds between calls per endpoint (Angel One rate limits)
GAPS = {"hist": 1.0, "quote": 0.35, "ltp": 0.12, "orders": 0.6, "trade": 0.15, "pos": 0.6}
INTERVALS = {1: "ONE_MINUTE", 3: "THREE_MINUTE", 5: "FIVE_MINUTE", 10: "TEN_MINUTE",
             15: "FIFTEEN_MINUTE", 30: "THIRTY_MINUTE"}
TOKEN_ERRORS = ("ag8001", "ag8002", "ag8003", "invalid token", "token expired", "tokenexception")


class AngelBroker(Broker):
    def __init__(self):
        self._last = {}
        self._variety = {}                # order id -> variety (needed to modify/cancel)
        self.feed = None                  # market_feed.MarketFeed when USE_WEBSOCKET
        self.ostream = None               # market_feed.OrderStream when live + USE_ORDER_STREAM
        self._base, self._base_at = {}, {}   # REST candle history per (symbol) and refresh bucket
        self.api = SmartConnect(api_key=os.environ["ANGEL_API_KEY"])
        self._login()
        m = pd.DataFrame(requests.get(MASTER_URL, timeout=60).json())
        self.master = m[m.name == "SENSEX"].copy()
        self.today = common.now_ist().date()

        spot = self.master[(self.master.exch_seg == "BSE") & (self.master.symbol == "SENSEX")]
        self.spot = ("BSE", "SENSEX", spot.token.iloc[0] if len(spot) else "99919000")

        d = self.master[self.master.exch_seg == "BFO"].copy()
        d["exp"] = pd.to_datetime(d.expiry, format="%d%b%Y", errors="coerce").dt.date
        d = d[d.exp >= self.today]
        futs = d[d.instrumenttype == "FUTIDX"].sort_values("exp")
        if futs.empty:
            raise RuntimeError("No Sensex futures contract found in scrip master")
        self.fut = futs.iloc[0]
        opt = d[d.instrumenttype == "OPTIDX"].copy()
        expiries = sorted(opt.exp.dropna().unique())
        if not expiries:
            raise RuntimeError("No Sensex option expiries found in scrip master")
        self.expiry = expiries[0]
        if cfg.AVOID_EXPIRY_DAY and self.expiry == self.today and len(expiries) > 1:
            self.expiry = expiries[1]                    # skip 0-DTE options
        self.opt = opt[opt.exp == self.expiry].copy()
        self.opt["k"] = (self.opt.strike.astype(float) / 100).round().astype(int)
        self.lot_size = int(self.opt.lotsize.iloc[0])
        self.tok = {r.symbol: (r.exch_seg, r.token) for r in self.opt.itertuples()}
        self.tok[self.fut.symbol] = ("BFO", self.fut.token)

    # ======================= plumbing =======================
    def _login(self):
        s = self.api.generateSession(os.environ["ANGEL_CLIENT_ID"], os.environ["ANGEL_PIN"],
                                     pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now())
        if not s or not s.get("status"):
            raise RuntimeError(f"Login failed: {(s or {}).get('message', s)}")
        self._session = s

    def _throttle(self, kind):
        wait = GAPS[kind] - (time.monotonic() - self._last.get(kind, 0))
        if wait > 0:
            time.sleep(wait)
        self._last[kind] = time.monotonic()

    def _call(self, kind, fn, *args, retries=4, resend_on_network=True):
        """Call a SmartAPI function with throttling and recovery:
        rate limit -> back off + retry; expired session -> log in again + retry;
        network error -> retry, unless resend_on_network=False (order placement, where a
        resend could duplicate the order: the caller checks the order book instead)."""
        for attempt in range(retries + 1):
            self._throttle(kind)
            last = attempt == retries
            try:
                r = fn(*args)
            except Exception as e:
                msg = str(e).lower()
                if "access rate" in msg and not last:
                    time.sleep(2 * (attempt + 1)); continue
                if any(t in msg for t in TOKEN_ERRORS) and not last:
                    log("session expired - logging in again"); self._login(); continue
                if resend_on_network and isinstance(e, (requests.exceptions.RequestException,
                                                        ConnectionError, TimeoutError)) and not last:
                    log(f"network error ({e}); retrying"); time.sleep(2 * (attempt + 1)); continue
                raise
            if isinstance(r, dict) and r.get("status") is False:
                msg = f"{r.get('errorcode', '')} {r.get('message', '')}".lower()
                if any(t in msg for t in TOKEN_ERRORS) and not last:
                    log("session expired - logging in again"); self._login(); continue
                if "access rate" in msg and not last:
                    time.sleep(2 * (attempt + 1)); continue
            return r

    def _resolve(self, symbol):
        if symbol == "SENSEX":      return self.spot
        if symbol == "SENSEX_FUT":  return ("BFO", self.fut.symbol, self.fut.token)
        if symbol not in self.tok:  raise KeyError(f"Unknown symbol {symbol!r}")
        ex, tk = self.tok[symbol];  return (ex, symbol, tk)

    # ======================= websocket feed =======================
    def feed_credentials(self):
        return (self._session["data"]["jwtToken"], os.environ["ANGEL_API_KEY"],
                os.environ["ANGEL_CLIENT_ID"], self.api.getfeedToken())

    def _feed_token(self, symbol):
        ex, _, tk = self._resolve(symbol)
        return (mf.EXCH_BSE_CM if ex == "BSE" else mf.EXCH_BSE_FO), str(tk)

    def start_feed(self):
        """Connect the WebSocket feed (and the order stream when trading live)."""
        if not cfg.USE_WEBSOCKET:
            return
        self.feed = mf.MarketFeed(self.feed_credentials, relogin=self._login)
        self.feed.store.started_before_open = common.now_ist().time() < cfg.MARKET_OPEN
        ex, tk = self._feed_token("SENSEX")
        self.feed.subscribe(ex, [tk])
        if cfg.VOLUME_SOURCE == "FUTURES":
            self.feed.subscribe(*self._feed_token("SENSEX_FUT"))
        self.feed.start()
        ok = self.feed.wait_ready(15)
        log(f"WebSocket feed {'connected' if ok else 'NOT connected (using REST until it is)'}")
        try:
            self.track_atm(self.ltp("SENSEX"))
        except Exception as e:
            log(f"initial option subscription deferred: {e}")
        if cfg.USE_ORDER_STREAM and not cfg.PAPER_TRADE:
            self.ostream = mf.OrderStream(self.feed_credentials)
            self.ostream.start()

    def stop_feed(self):
        for x in (self.feed, self.ostream):
            if x:
                x.stop()

    def track_atm(self, spot):
        """Keep the options around ATM subscribed (volume band, likely strikes)."""
        if not self.feed:
            return
        atm = int(round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP)
        toks = []
        for k in range(atm - cfg.FEED_STRIKES * cfg.STRIKE_STEP,
                       atm + cfg.FEED_STRIKES * cfg.STRIKE_STEP + 1, cfg.STRIKE_STEP):
            for sym in self.option_symbols(k):
                if sym:
                    toks.append(self._feed_token(sym)[1])
        self.feed.subscribe(mf.EXCH_BSE_FO, toks)

    def _feed_ok(self):
        return self.feed is not None and self.feed.healthy()

    def feed_status(self):
        if not self.feed:
            return "off"
        return "live" if self._feed_ok() else ("connected, no ticks" if self.feed.connected else "down")

    def _quotes(self, tokens, exch="BFO"):
        out = []
        for i in range(0, len(tokens), CHUNK):
            r = self._call("quote", self.api.getMarketData, "FULL", {exch: tokens[i:i + CHUNK]}) or {}
            out += (r.get("data") or {}).get("fetched", [])
        return out

    def _hist(self, params):
        r = self._call("hist", self.api.getCandleData, params) or {}
        if r.get("status") is False and not r.get("data"):
            raise RuntimeError(f"getCandleData failed: {r.get('message', r)}")
        return r.get("data") or []

    def _orders(self):
        r = self._call("orders", self.api.orderBook) or {}
        if r.get("status") is False:
            raise RuntimeError(f"orderBook failed: {r.get('message', r)}")
        return r.get("data") or []

    @staticmethod
    def _to_ist(s):
        t = pd.to_datetime(s)
        if t.dt.tz is None:
            return t                                   # already IST wall time
        return t.dt.tz_convert(common.IST).dt.tz_localize(None)

    # ======================= market data =======================
    def candles(self, symbol, days=0, fresh=False):
        """Closed 5-min candles. REST history once, then candles built live from the
        WebSocket; REST again only when the feed has a gap or an incomplete candle.
        fresh=True always uses REST (authoritative, slower)."""
        if fresh or not self._feed_ok():
            return self._rest_candles(symbol, days)
        ex_type, tk = self._feed_token(symbol)
        if tk not in self.feed._tokens.get(ex_type, set()):
            self.feed.subscribe(ex_type, [tk])
        need = max(days, cfg.WARMUP_DAYS)
        store = self.feed.store
        cut = store.exchange_now() - dt.timedelta(seconds=cfg.BAR_SETTLE_SEC)
        bar = dt.timedelta(minutes=cfg.CANDLE_MINUTES)
        last_closed = mf._bucket(cut) - bar
        day_first = dt.datetime.combine(cut.date(), cfg.MARKET_OPEN)
        day_last = dt.datetime.combine(cut.date(), dt.time(15, 30)) - bar   # last candle start
        last_closed = min(last_closed, day_last)
        base = self._base.get((symbol, need))
        if base is None:
            base = self._refresh_base(symbol, need, last_closed)
        df = self._extend_with_feed(symbol, base, tk, last_closed, day_first)
        if df is None:                                   # gap the feed cannot fill
            if self._base_at.get((symbol, need)) != last_closed:
                base = self._refresh_base(symbol, need, last_closed)
                df = self._extend_with_feed(symbol, base, tk, last_closed, day_first)
            if df is None:
                df = base
        dates = sorted(df.time.dt.date.unique())
        return df[df.time.dt.date.isin(dates[-(days + 1):])].reset_index(drop=True)

    def _refresh_base(self, symbol, need, last_closed):
        base = self._rest_candles(symbol, need)
        self._base[(symbol, need)] = base
        self._base_at[(symbol, need)] = last_closed
        return base

    def _extend_with_feed(self, symbol, base, tk, last_closed, day_first):
        """base + complete feed candles up to last_closed, or None if any is missing."""
        last = base.time.max() if not base.empty else None
        if last is None or last < day_first:
            start = day_first
        else:
            start = (last + pd.Timedelta(minutes=cfg.CANDLE_MINUTES)).to_pydatetime()
        if start > last_closed:
            return base
        bars = {b["time"]: b for b in self.feed.store.closed_bars(tk)}
        rows, t = [], start
        while t <= last_closed:
            b = bars.get(t)
            if b is None or not b["complete"] or (symbol != "SENSEX" and b["volume"] is None):
                return None
            rows.append(b)
            t += dt.timedelta(minutes=cfg.CANDLE_MINUTES)
        add = pd.DataFrame(rows)[["time", "open", "high", "low", "close", "volume"]]
        if symbol == "SENSEX":
            add = add.drop(columns="volume")
        add["time"] = add["time"].astype(base["time"].dtype) if not base.empty else add["time"]
        return pd.concat([base, add], ignore_index=True)

    def reconcile(self, symbol):
        """Compare feed-built candles with Angel's REST candles (accuracy check)."""
        if not self._feed_ok():
            return None
        rest = self._rest_candles(symbol, 0)
        feed = {b["time"]: b for b in self.feed.store.closed_bars(self._feed_token(symbol)[1])
                if b["complete"]}
        diffs = []
        for r in rest.itertuples():
            b = feed.get(r.time.to_pydatetime())
            if b is None:
                continue
            d = {"time": f"{r.time:%H:%M}", "close_diff": round(b["close"] - r.close, 2)}
            if symbol != "SENSEX" and b["volume"] is not None:
                d["vol_feed"], d["vol_rest"] = b["volume"], float(r.volume)
            diffs.append(d)
        return diffs[-3:]

    def _rest_candles(self, symbol, days=0):
        ex, _, tk = self._resolve(symbol)
        now = common.now_ist()
        start = now - dt.timedelta(days=7 + 2 * days) if days else now
        data = self._hist({
            "exchange": ex, "symboltoken": tk, "interval": INTERVALS[cfg.CANDLE_MINUTES],
            "fromdate": start.strftime("%Y-%m-%d 09:15"),
            "todate": now.strftime("%Y-%m-%d %H:%M")})
        df = pd.DataFrame(data, columns=["time", "open", "high", "low", "close", "volume"])
        if df.empty:                                   # holiday / weekend / before 9:20
            df = df.astype({"time": "datetime64[ns]", "open": float, "high": float,
                            "low": float, "close": float, "volume": float})
        else:
            df["time"] = self._to_ist(df["time"])
            df = df[df.time + pd.Timedelta(minutes=cfg.CANDLE_MINUTES) <= now]   # CLOSED only
            dates = sorted(df.time.dt.date.unique())
            df = df[df.time.dt.date.isin(dates[-(days + 1):])]
        if symbol == "SENSEX":
            df = df.drop(columns="volume")             # index has no volume
        return df.reset_index(drop=True)

    def option_chain(self, spot):
        atm = round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP
        o = self.opt[(self.opt.k >= atm - cfg.STRIKE_RANGE) & (self.opt.k <= atm + cfg.STRIKE_RANGE)]
        q = {str(x["symbolToken"]): x for x in self._quotes(list(o.token))}
        rows = {}
        for r in o.itertuples():
            side = "ce" if r.symbol.endswith("CE") else "pe"
            d = rows.setdefault(r.k, {"strike": r.k, "ce_symbol": None, "pe_symbol": None,
                                      "ce_oi": 0.0, "pe_oi": 0.0, "ce_ltp": 0.0, "pe_ltp": 0.0,
                                      "ce_vol": 0.0, "pe_vol": 0.0})
            x = q.get(str(r.token), {})
            d[f"{side}_symbol"] = r.symbol
            d[f"{side}_oi"] = float(x.get("opnInterest") or 0)
            d[f"{side}_ltp"] = float(x.get("ltp") or 0)
            d[f"{side}_vol"] = float(x.get("tradeVolume") or 0)
        return pd.DataFrame(rows.values()).sort_values("strike").reset_index(drop=True)

    def option_symbols(self, strike):
        rows = self.opt[self.opt.k == int(strike)]
        ce = rows[rows.symbol.str.endswith("CE")].symbol
        pe = rows[rows.symbol.str.endswith("PE")].symbol
        return (ce.iloc[0] if len(ce) else None, pe.iloc[0] if len(pe) else None)

    def ltp(self, symbol):
        if self._feed_ok():
            ex_type, tk = self._feed_token(symbol)
            p = self.feed.store.price(tk)
            if p:
                return p
            self.feed.subscribe(ex_type, [tk])            # first use: subscribe, REST now
        return self._rest_ltp(symbol)

    def quote(self, symbol):
        """{'ltp','bid','ask',...} from the feed, or None when not available."""
        if not self._feed_ok():
            return None
        ex_type, tk = self._feed_token(symbol)
        q = self.feed.store.quote(tk)
        if q is None:
            self.feed.subscribe(ex_type, [tk])
        return q

    def _rest_ltp(self, symbol):
        ex, ts, tk = self._resolve(symbol)
        r = self._call("ltp", self.api.ltpData, ex, ts, tk) or {}
        if not r.get("data"):
            raise RuntimeError(f"ltpData failed for {symbol}: {r.get('message', r)}")
        return float(r["data"]["ltp"])

    def prev_day_ohlc(self, symbol):
        ex, _, tk = self._resolve(symbol)
        now = common.now_ist()
        data = self._hist({
            "exchange": ex, "symboltoken": tk, "interval": "ONE_DAY",
            "fromdate": (now - dt.timedelta(days=10)).strftime("%Y-%m-%d 09:15"),
            "todate": now.strftime("%Y-%m-%d 15:30")})
        rows = [x for x in data if pd.to_datetime(x[0]).date() < self.today]
        if not rows:   # new contract -> no pivots; fixed target/SL apply
            p = self.ltp(symbol)
            return {"high": p, "low": p, "close": p}
        _, _, h, l, c, _ = rows[-1]
        return {"high": h, "low": l, "close": c}

    # ======================= orders =======================
    def order(self, symbol, side, qty, trigger=None, price=None, tag=None, limit=None):
        ex, ts, tk = self._resolve(symbol)
        p = {"variety": "NORMAL", "tradingsymbol": ts, "symboltoken": tk,
             "transactiontype": side, "exchange": ex, "ordertype": "MARKET",
             "producttype": "INTRADAY", "duration": "DAY", "price": "0",
             "quantity": str(qty), "ordertag": tag}
        if trigger is not None:                        # stoploss-limit order
            p.update({"variety": "STOPLOSS", "ordertype": "STOPLOSS_LIMIT",
                      "triggerprice": str(trigger), "price": str(price)})
        elif limit is not None:                        # marketable limit (capped slippage)
            p.update({"ordertype": "LIMIT", "price": str(limit)})
        res = self._call("trade", self.api.placeOrderFullResponse, p, resend_on_network=False)
        oid = res if isinstance(res, str) else ((res or {}).get("data") or {}).get("orderid")
        if not oid:
            msg = (res or {}).get("message") if isinstance(res, dict) else res
            raise OrderError(f"order refused: {msg}")
        self._variety[oid] = p["variety"]
        return oid

    def find_order(self, tag):
        for o in self._orders():
            if o.get("ordertag") == tag:
                self._variety[str(o.get("orderid"))] = o.get("variety", "NORMAL")
                return str(o.get("orderid"))
        return None

    def order_status(self, order_id):
        if self.ostream:
            s = self.ostream.get(order_id)
            if s and s["status"] in ("complete", "rejected", "cancelled"):
                return s
        for o in self._orders():
            if str(o.get("orderid")) == str(order_id):
                return {"status": (o.get("status") or o.get("orderstatus") or "").lower(),
                        "avg_price": float(o.get("averageprice") or 0),
                        "filled_qty": int(float(o.get("filledshares") or 0)),
                        "text": o.get("text", "")}
        return {"status": "unknown", "avg_price": 0, "filled_qty": 0, "text": "not in order book"}

    def modify_sl(self, order_id, symbol, qty, trigger, price):
        ex, ts, tk = self._resolve(symbol)
        r = self._call("trade", self.api.modifyOrder, {
            "variety": self._variety.get(order_id, "STOPLOSS"), "orderid": order_id,
            "ordertype": "STOPLOSS_LIMIT", "producttype": "INTRADAY", "duration": "DAY",
            "price": str(price), "triggerprice": str(trigger), "quantity": str(qty),
            "tradingsymbol": ts, "symboltoken": tk, "exchange": ex})
        if not isinstance(r, dict) or r.get("status") is False:
            raise OrderError(f"modify refused: {(r or {}).get('message') if isinstance(r, dict) else r}")

    def cancel(self, order_id):
        r = self._call("trade", self.api.cancelOrder, order_id,
                       self._variety.get(order_id, "STOPLOSS"))
        if isinstance(r, dict) and r.get("status") is False:
            raise OrderError(f"cancel refused: {r.get('message')}")

    def position_qty(self, symbol):
        ex, ts, tk = self._resolve(symbol)
        r = self._call("pos", self.api.position) or {}
        if r.get("status") is False:
            raise RuntimeError(f"position failed: {r.get('message', r)}")
        qty = 0
        for p in r.get("data") or []:                  # data is None when there are none
            if p.get("tradingsymbol") == ts or str(p.get("symboltoken")) == str(tk):
                if (p.get("producttype") or "INTRADAY").upper() == "INTRADAY":
                    qty += int(float(p.get("netqty") or 0))
        return qty


# ======================= entry point =======================
REQUIRED_ENV = ("ANGEL_API_KEY", "ANGEL_CLIENT_ID", "ANGEL_PIN", "ANGEL_TOTP_SECRET")
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def load_env_file(path=ENV_FILE):
    """Read KEY=value lines from .env next to this script. A filled-in .env value wins over
    the same variable set in the PowerShell window (avoids stale $env: placeholders)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if v:
                os.environ[k] = v


def check_credentials():
    load_env_file()
    missing = [n for n in REQUIRED_ENV if not os.environ.get(n)]
    if missing:
        raise SystemExit("Missing credentials: " + ", ".join(missing) + "\n"
                         f"Open {ENV_FILE}, fill in your values after the = signs, save, run again.")
    placeholders = [n for n in REQUIRED_ENV
                    if os.environ[n].strip().lower().startswith(("your_", "paste_"))]
    if placeholders:
        raise SystemExit("Still the example placeholder text: " + ", ".join(placeholders))
    os.environ["ANGEL_TOTP_SECRET"] = os.environ["ANGEL_TOTP_SECRET"].replace(" ", "").strip()
    try:
        pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now()
    except Exception:
        raise SystemExit("ANGEL_TOTP_SECRET is not a valid TOTP key. Use the TEXT key shown at "
                         "smartapi.angelone.in/enable-totp (letters A-Z and digits 2-7).")


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))   # logs/state next to the code
    check_credentials()
    b = AngelBroker()
    b.start_feed()
    log(f"Expiry {b.expiry} | lot size {b.lot_size} x {cfg.LOTS} lot(s) = {b.lot_size * cfg.LOTS} qty"
        f" | strategy {cfg.STRATEGY} ({cfg.CANDLE_MINUTES}-min) | max "
        f"{cfg.CONF_MAX_TRADES_PER_DAY if cfg.STRATEGY == 'CONFLUENCE' else cfg.MAX_TRADES_PER_DAY}"
        f" trades/day | PAPER_TRADE={cfg.PAPER_TRADE}")
    try:
        sensex_algo.run(b)
    finally:
        b.stop_feed()
        try: b.api.terminateSession(os.environ["ANGEL_CLIENT_ID"])
        except Exception: pass
