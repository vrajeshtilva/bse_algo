"""
Confluence strategy maths: indicators and the 5-condition entry check, the early-reversal
check, and the structure stoploss / trailing stop. Pure functions (no broker calls).

Indicator definitions (same formulas as the `ta` library):
  SMA n   : simple mean of the last n closes
  VWAP    : sum(typical price x volume) / sum(volume) over today's candles, reset at 9:15.
            typical price = (high + low + close) / 3 of SENSEX; volume = ATM option band
  RSI n   : Wilder's RSI (exponential average with alpha = 1/n)
  MACD    : EMA(12) - EMA(26); signal = EMA(9) of MACD; histogram = MACD - signal
All are computed on CLOSED candles only, so the last row is the candle that just closed.
"""
import pandas as pd

import config as cfg
from common import round_tick


# ======================= INDICATORS =======================
def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.where(d > 0, 0.0)
    down = -d.where(d < 0, 0.0)
    au = up.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    ad = down.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    r = 100 - 100 / (1 + au / ad)
    return r.where(ad != 0, 100.0).where(au.notna())


def macd(close: pd.Series, fast=12, slow=26, signal=9):
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return line, sig, line - sig


def vwap(df: pd.DataFrame) -> pd.Series:
    """Intraday VWAP, restarting every day at the first candle (9:15)."""
    tp = (df.high + df.low + df.close) / 3
    vol = df.volume.fillna(0.0)
    day = df.time.dt.date
    cum_pv = (tp * vol).groupby(day).cumsum()
    cum_v = vol.groupby(day).cumsum()
    return (cum_pv / cum_v).where(cum_v > 0)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """df: [time, open, high, low, close, volume] (warm-up days + today, oldest first)."""
    out = df.copy()
    out["sma_fast"] = sma(out.close, cfg.SMA_FAST)
    out["sma_slow"] = sma(out.close, cfg.SMA_SLOW)
    out["vwap"] = vwap(out)
    out["rsi"] = rsi(out.close, cfg.CONF_RSI_LEN)
    f, s, g = cfg.CONF_MACD
    out["macd"], out["macd_signal"], out["macd_hist"] = macd(out.close, f, s, g)
    return out


# ======================= ENTRY CHECK =======================
def _side_checks(x: pd.DataFrame, side: str) -> dict:
    """The five conditions for one side on the last CONF_CONSEC_CLOSES rows of x."""
    n = cfg.CONF_CONSEC_CLOSES
    w, last, prev = x.iloc[-n:], x.iloc[-1], x.iloc[-2]
    bull = side == "CE"
    gt = (lambda a, b: a > b) if bull else (lambda a, b: a < b)

    aligned = gt(last.sma_fast, last.sma_slow) and gt(last.sma_fast, last.vwap)
    crossed = False
    if cfg.CONF_ALIGN_MODE == "aligned_or_cross":
        k = cfg.CONF_CROSS_LOOKBACK
        f, s = x.sma_fast.iloc[-k - 1:], x.sma_slow.iloc[-k - 1:]
        above = gt(f, s)
        crossed = bool((above & ~above.shift(1, fill_value=True)).iloc[1:].any())
    align_ok = bool(aligned or crossed)

    closes_ok = bool(all(gt(r.close, r.sma_fast) and gt(r.close, r.sma_slow) and gt(r.close, r.vwap)
                         for r in w.itertuples()))
    v = list(w.volume)
    vol_ok = all(pd.notna(a) and a > 0 for a in v) and all(v[i] < v[i + 1] for i in range(n - 1))

    if bull:
        rsi_ok = cfg.CONF_RSI_BULL < last.rsi < cfg.CONF_RSI_BULL_MAX and last.rsi > prev.rsi
        macd_ok = last.macd > last.macd_signal and last.macd_hist > 0
        if cfg.CONF_MACD_HIST_RISING:
            macd_ok = macd_ok and last.macd_hist > prev.macd_hist
    else:
        rsi_ok = cfg.CONF_RSI_BEAR_MIN < last.rsi < cfg.CONF_RSI_BEAR and last.rsi < prev.rsi
        macd_ok = last.macd < last.macd_signal and last.macd_hist < 0
        if cfg.CONF_MACD_HIST_RISING:
            macd_ok = macd_ok and last.macd_hist < prev.macd_hist
    checks = {"align": align_ok, "closes": closes_ok, "volume": bool(vol_ok),
              "rsi": bool(rsi_ok), "macd": bool(macd_ok)}
    return checks


def check_confluence(df: pd.DataFrame) -> dict:
    """Evaluate the LAST closed candle t. df must already have add_indicators() columns.
    Returns {'side': 'CE'|'PE'|None, 'values': {...}, 'ce': checks, 'pe': checks, 'skip': str}."""
    n = cfg.CONF_CONSEC_CLOSES
    out = {"side": None, "values": {}, "ce": {}, "pe": {}, "skip": ""}
    if len(df) < max(cfg.SMA_SLOW, cfg.CONF_MACD[1] + cfg.CONF_MACD[2]) + n:
        out["skip"] = "not enough candles for the indicators"
        return out
    last = df.iloc[-1]
    today = df[df.time.dt.date == last.time.date()]
    w = df.iloc[-n:]
    out["values"] = {
        "bar": last.time, "close": round(float(last.close), 2),
        "sma9": _r(last.sma_fast), "sma20": _r(last.sma_slow), "vwap": _r(last.vwap),
        "vol_t2": _r(w.volume.iloc[0], 0), "vol_t1": _r(w.volume.iloc[1], 0) if n >= 2 else None,
        "vol_t": _r(last.volume, 0), "rsi": _r(last.rsi), "rsi_prev": _r(df.rsi.iloc[-2]),
        "macd": _r(last.macd), "macd_signal": _r(last.macd_signal), "macd_hist": _r(last.macd_hist)}
    if len(today) < n:
        out["skip"] = f"fewer than {n} candles today"
        return out
    need = ["sma_fast", "sma_slow", "vwap", "rsi", "macd", "macd_signal", "macd_hist"]
    if w[need].isna().any().any() or pd.isna(df.rsi.iloc[-2]):
        out["skip"] = "indicators not ready (missing volume/VWAP or warm-up)"
        return out
    out["ce"], out["pe"] = _side_checks(df, "CE"), _side_checks(df, "PE")
    if all(out["ce"].values()):
        out["side"] = "CE"
    elif all(out["pe"].values()):
        out["side"] = "PE"
    else:
        out["skip"] = "CE failed: " + ",".join(k for k, v in out["ce"].items() if not v) + \
                      " | PE failed: " + ",".join(k for k, v in out["pe"].items() if not v)
    return out


def _r(v, nd=2):
    return None if v is None or pd.isna(v) else round(float(v), nd)


def reversal(df: pd.DataFrame, side: str) -> bool:
    """Early exit: CE when the last closed candle closes below SMA20 AND VWAP (PE: above both)."""
    last = df.iloc[-1]
    if pd.isna(last.sma_slow) or pd.isna(last.vwap):
        return False
    if side == "CE":
        return bool(last.close < last.sma_slow and last.close < last.vwap)
    return bool(last.close > last.sma_slow and last.close > last.vwap)


# ======================= EXITS =======================
def structure_exit_levels(entry: float, structure_low):
    """(target, stoploss, source, note): SL below the option's 3-candle low, risk clamped to
    [CONF_SL_MIN_POINTS, CONF_SL_MAX_POINTS], target = entry + CONF_RR x risk."""
    note = ""
    if structure_low is None or pd.isna(structure_low):
        risk, note = cfg.CONF_SL_MAX_POINTS, "no option candles: max risk used"
    else:
        risk = entry - (structure_low - cfg.CONF_SL_BUFFER)
        if risk < cfg.CONF_SL_MIN_POINTS:
            risk, note = cfg.CONF_SL_MIN_POINTS, f"3-candle low {structure_low} too close: min risk"
        elif risk > cfg.CONF_SL_MAX_POINTS:
            risk, note = cfg.CONF_SL_MAX_POINTS, f"3-candle low {structure_low} too far: max risk"
    sl = round_tick(max(entry - risk, 0.05))
    target = round_tick(entry + cfg.CONF_RR * (entry - sl))
    return target, sl, f"{cfg.CONF_RR:g}R", note


def trailing_stop(entry, initial_sl, current_sl, peak, sma9=None) -> float:
    """Once the premium has reached +CONF_TRAIL_START_R x risk: SL at least at entry, then
    raised to (option 9-SMA - buffer) whenever that is higher. Never lowered."""
    risk = entry - initial_sl
    new = current_sl
    if risk > 0 and peak >= entry + cfg.CONF_TRAIL_START_R * risk:
        new = max(new, entry)
        if sma9 is not None and pd.notna(sma9):
            new = max(new, sma9 - cfg.CONF_TRAIL_SMA_BUFFER)
    return round_tick(new)
