"""
Live market data over Angel One SmartAPI WebSocket V2 (+ optional order-update stream).

* Tick cache: last price, best bid/ask, cumulative volume, OI per token (sub-second).
* Live 5-minute candles built from ticks, bucketed by EXCHANGE timestamp. Candle volume =
  difference of the exchange's cumulative day volume between candle ends, so it is exact
  even if individual ticks are missed. A candle is marked complete only when the feed saw
  the previous candle end and stayed connected; anything else is left to REST.
* Supervisor thread: connects, subscribes, sends heartbeats, detects a silent feed and
  reconnects with backoff (logging in again if needed). Callers fall back to REST whenever
  the feed is not healthy, so a dead socket slows the algo down but never stops it.
"""
import json, logging, threading, time, datetime as dt
from collections import deque

import config as cfg
import common
from common import log, event

EXCH_BSE_CM, EXCH_BSE_FO = 3, 4
MODE_SNAP_QUOTE = 3
def _bar_len():
    return dt.timedelta(minutes=cfg.CANDLE_MINUTES)   # read at run time (3 or 5 min)


_CLOSE = dt.time(15, 30)                     # BSE equity derivatives close


def _quiet_smartapi_logs():
    """SmartAPI switches its shared file log to INFO when a socket client is created."""
    try:
        import logzero
        logzero.loglevel(logging.WARNING)
    except Exception:
        pass


def _bucket(t: dt.datetime) -> dt.datetime:
    m = t.minute - t.minute % cfg.CANDLE_MINUTES
    return t.replace(minute=m, second=0, microsecond=0)


class _Bar:
    __slots__ = ("start", "o", "h", "l", "c", "cum_end", "complete", "volume")

    def __init__(self, start, px, complete):
        self.start, self.o, self.h, self.l, self.c = start, px, px, px, px
        self.cum_end, self.complete, self.volume = None, complete, None


class _Token:
    __slots__ = ("ltp", "bid", "ask", "cum_vol", "oi", "exch_ts", "recv", "cur", "bars",
                 "last_start", "last_cum", "epoch")

    def __init__(self):
        self.ltp = self.bid = self.ask = self.cum_vol = self.oi = None
        self.exch_ts, self.recv, self.cur = None, 0.0, None
        self.bars = deque(maxlen=150)               # finished candles (today)
        self.last_start = self.last_cum = None
        self.epoch = -1


class TickStore:
    """Thread-safe tick cache + candle builder. Fed by the socket thread, read by the engine."""
    def __init__(self):
        self._lock = threading.Lock()
        self._t = {}
        self.epoch = 0                              # +1 on every disconnect
        self.last_tick = 0.0                        # monotonic time of the latest tick
        self.clock_offset = None                    # local IST - exchange time (seconds)
        self.started_before_open = False            # feed was up before 9:15 -> 9:15 candle complete

    # ---------- writer (socket thread) ----------
    def on_tick(self, token, ltp, exch_dt, cum_vol=None, bid=None, ask=None, oi=None):
        now_mono = time.monotonic()
        with self._lock:
            s = self._t.setdefault(token, _Token())
            s.ltp, s.recv = ltp, now_mono
            if bid: s.bid = bid
            if ask: s.ask = ask
            if cum_vol is not None: s.cum_vol = cum_vol
            if oi is not None: s.oi = oi
            self.last_tick = now_mono
            if exch_dt is None:
                return
            s.exch_ts = exch_dt
            now = common.now_ist()
            # snapshot ticks carry the last trade time (yesterday / Friday / pre-open): they
            # update the price but must not touch the clock offset or build candles
            if exch_dt.date() != now.date() or not (cfg.MARKET_OPEN <= exch_dt.time() < _CLOSE):
                return
            off = (now - exch_dt).total_seconds()
            if abs(off) < 300:                      # one stale packet must not skew the clock
                self.clock_offset = off if self.clock_offset is None else 0.9 * self.clock_offset + 0.1 * off
            b = _bucket(exch_dt)
            if (s.cur is not None and b < s.cur.start) or \
                    (s.cur is None and s.last_start is not None and b <= s.last_start):
                return                              # late tick for a finished candle: ignore
            if s.cur is not None and b > s.cur.start:
                self._finish(s)
            if s.cur is None:
                if s.last_start is None:            # first candle seen for this token
                    ok = self.started_before_open and b.time() == cfg.MARKET_OPEN
                    if ok:
                        s.last_cum = 0              # day volume starts at zero at the open
                else:
                    ok = b == s.last_start + _bar_len() and s.epoch == self.epoch
                s.cur = _Bar(b, ltp, ok)
            c = s.cur
            c.h, c.l, c.c = max(c.h, ltp), min(c.l, ltp), ltp
            if cum_vol is not None:
                c.cum_end = cum_vol
            s.epoch = self.epoch

    def disconnected(self):
        with self._lock:
            self.epoch += 1
            for s in self._t.values():             # candles in progress can no longer be trusted
                if s.cur is not None:
                    s.cur.complete = False

    def _finish(self, s):
        c = s.cur
        if c.cum_end is not None and s.last_cum is not None and c.complete:
            c.volume = max(c.cum_end - s.last_cum, 0)
        s.bars.append(c)
        s.last_start, s.cur = c.start, None
        if c.cum_end is not None:
            s.last_cum = c.cum_end

    # ---------- readers (engine thread) ----------
    def exchange_now(self):
        off = self.clock_offset or 0.0
        return common.now_ist() - dt.timedelta(seconds=off)

    def price(self, token):
        with self._lock:
            s = self._t.get(token)
            return None if s is None or s.ltp is None else s.ltp

    def quote(self, token):
        with self._lock:
            s = self._t.get(token)
            if s is None or s.ltp is None:
                return None
            return {"ltp": s.ltp, "bid": s.bid, "ask": s.ask, "oi": s.oi, "cum_vol": s.cum_vol,
                    "age": time.monotonic() - s.recv}

    def closed_bars(self, token):
        """Finished candles for token: list of dicts (time, open, high, low, close, volume,
        complete). A candle whose end has passed (plus BAR_SETTLE_SEC) is finished even if
        no later tick arrived yet."""
        cutoff = self.exchange_now() - dt.timedelta(seconds=cfg.BAR_SETTLE_SEC)
        with self._lock:
            s = self._t.get(token)
            if s is None:
                return []
            if s.cur is not None and s.cur.start + _bar_len() <= cutoff:
                self._finish(s)
            return [{"time": b.start, "open": b.o, "high": b.h, "low": b.l, "close": b.c,
                     "volume": b.volume, "complete": b.complete} for b in s.bars]


class MarketFeed:
    """Supervised SmartWebSocketV2 connection feeding a TickStore."""
    def __init__(self, credentials, relogin=None):
        self.credentials = credentials              # () -> (jwt, api_key, client_code, feed_token)
        self.relogin = relogin
        self.store = TickStore()
        self._tokens = {EXCH_BSE_CM: set(), EXCH_BSE_FO: set()}
        self._sent = {EXCH_BSE_CM: set(), EXCH_BSE_FO: set()}
        self._ws, self._stop = None, threading.Event()
        self._sub_lock = threading.Lock()
        self.connected = False
        self._threads = []

    # ---------- public ----------
    def start(self):
        for target in (self._supervise, self._watchdog):
            t = threading.Thread(target=target, daemon=True, name=f"feed-{target.__name__}")
            t.start(); self._threads.append(t)

    def stop(self):
        self._stop.set()
        try:
            if self._ws: self._ws.close_connection()
        except Exception:
            pass

    def subscribe(self, exch_type, tokens):
        tokens = {str(t) for t in tokens}
        with self._sub_lock:
            self._tokens[exch_type] |= tokens
        if self.connected:
            self._send_subscriptions()

    def healthy(self):
        return self.connected and (time.monotonic() - self.store.last_tick) < cfg.FEED_STALE_SEC

    def wait_ready(self, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.connected:
            time.sleep(0.1)
        return self.connected

    # ---------- socket callbacks ----------
    def _on_open(self, wsapp):
        self.connected = True
        with self._sub_lock:
            self._sent = {EXCH_BSE_CM: set(), EXCH_BSE_FO: set()}
        self._send_subscriptions()
        event("FEED_UP", tokens=sum(len(v) for v in self._tokens.values()))

    def _on_data(self, wsapp, m):
        try:
            if not isinstance(m, dict) or "last_traded_price" not in m:
                return
            ts = m.get("exchange_timestamp") or 0
            exch_dt = (dt.datetime.fromtimestamp(ts / 1000, common.IST).replace(tzinfo=None)
                       if ts > 1e12 else None)
            bid = ask = None
            buys = [x.get("price", 0) for x in (m.get("best_5_buy_data") or []) if x.get("price")]
            sells = [x.get("price", 0) for x in (m.get("best_5_sell_data") or []) if x.get("price")]
            if buys: bid = max(buys) / 100
            if sells: ask = min(sells) / 100
            if bid and ask and bid > ask:           # defensive: sides swapped
                bid, ask = ask, bid
            self.store.on_tick(str(m["token"]), m["last_traded_price"] / 100, exch_dt,
                               cum_vol=m.get("volume_trade_for_the_day"), bid=bid, ask=ask,
                               oi=m.get("open_interest"))
        except Exception as e:                      # never let a bad packet kill the socket
            log(f"feed packet error: {e}")

    def _send_subscriptions(self):
        ws = self._ws
        if ws is None:
            return
        with self._sub_lock:
            todo = [{"exchangeType": ex, "tokens": sorted(toks - self._sent[ex])}
                    for ex, toks in self._tokens.items() if toks - self._sent[ex]]
            for x in todo:
                self._sent[x["exchangeType"]] |= set(x["tokens"])
        if todo:
            try:
                ws.subscribe("sxalgo", MODE_SNAP_QUOTE, todo)
            except Exception as e:
                log(f"feed subscribe failed: {e}")

    # ---------- threads ----------
    def _supervise(self):
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        backoff, failures = 1, 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                jwt, key, client, feed = self.credentials()
                ws = SmartWebSocketV2(jwt, key, client, feed, max_retry_attempt=0)
                _quiet_smartapi_logs()
                ws.input_request_dict = {}           # library default is shared between instances
                ws.on_open, ws.on_data = self._on_open, self._on_data
                ws.on_error = lambda *a, **k: None
                ws.on_close = lambda *a, **k: None
                self._ws = ws
                ws.connect()                         # blocks until the socket closes
            except Exception as e:
                log(f"feed connection error: {e}")
            was_up, self.connected = self.connected, False
            self.store.disconnected()
            if self._stop.is_set():
                break
            if was_up:
                event("FEED_DOWN", note="falling back to REST until reconnected")
            failures = 0 if time.monotonic() - started > 60 else failures + 1
            if failures >= 3 and self.relogin:
                try: self.relogin()
                except Exception as e: log(f"feed relogin failed: {e}")
            time.sleep(min(backoff, 30))
            backoff = 1 if failures == 0 else min(backoff * 2, 30)

    def _watchdog(self):
        warned = False
        while not self._stop.wait(5):
            ws = self._ws
            if not (self.connected and ws and ws.wsapp):
                continue
            try:
                ws.wsapp.send("ping")                # Angel's text heartbeat
            except Exception:
                pass
            now = common.now_ist().time()
            market = cfg.MARKET_OPEN <= now <= cfg.SQUAREOFF
            if market and time.monotonic() - self.store.last_tick > 3 * cfg.FEED_STALE_SEC:
                log("feed silent during market hours -> reconnecting")
                try: ws.close_connection()
                except Exception: pass
            off = self.store.clock_offset
            if off is not None and abs(off) > cfg.CLOCK_SKEW_WARN_SEC and not warned:
                warned = True
                event("CLOCK_SKEW", seconds=round(off, 2),
                      note="PC clock differs from exchange; candle timing uses exchange time")


class OrderStream:
    """Optional Angel order-update socket: terminal order states seen here are used at once;
    the REST order book stays the fallback, so an unexpected message format is harmless."""
    def __init__(self, credentials):
        self.credentials = credentials
        self._lock = threading.Lock()
        self._orders = {}
        self._stop = threading.Event()
        self.connected = False

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="order-stream").start()

    def stop(self):
        self._stop.set()

    def get(self, order_id):
        with self._lock:
            return self._orders.get(str(order_id))

    def _on_data(self, wsapp, message, data_type=None, cont=None):
        try:
            if isinstance(message, (bytes, bytearray)):
                message = message.decode("utf-8", "ignore")
            if not isinstance(message, str) or not message.startswith("{"):
                return
            d = json.loads(message)
            o = d.get("orderData") or {}
            oid = str(o.get("orderid") or "")
            st = (o.get("status") or o.get("orderstatus") or "").lower()
            if oid and st:
                with self._lock:
                    self._orders[oid] = {"status": st,
                                         "avg_price": float(o.get("averageprice") or 0),
                                         "filled_qty": int(float(o.get("filledshares") or 0)),
                                         "text": o.get("text", "")}
        except Exception:
            pass

    def _run(self):
        from SmartApi.smartWebSocketOrderUpdate import SmartWebSocketOrderUpdate
        while not self._stop.is_set():
            try:
                jwt, key, client, feed = self.credentials()
                ws = SmartWebSocketOrderUpdate(jwt, key, client, feed)
                _quiet_smartapi_logs()
                ws.on_data = self._on_data
                ws.on_message = lambda *a: None
                ws.on_close = lambda *a, **k: None   # we reconnect ourselves
                ws.retry_connect = lambda: None
                self.connected = True
                ws.connect()
            except Exception as e:
                log(f"order stream error: {e}")
            self.connected = False
            if self._stop.wait(5):
                break
