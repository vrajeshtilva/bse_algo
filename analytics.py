"""
Pure strategy calculations (no API calls): opening range, SMA/volume signal, max pain,
OI levels, OI spurt / buildup, strike selection, option pivots, initial exits, trailing SL.
"""
import pandas as pd

import config as cfg
from common import round_tick


# ======================= OPENING RANGE =======================
def in_opening_range(t: pd.Series) -> pd.Series:
    tt = t.dt.time
    return (tt >= cfg.MARKET_OPEN) & (tt < cfg.RANGE_END)


def get_orb_levels(idx: pd.DataFrame, day):
    """High / low of the 9:15-9:30 candles of `day`. Returns (high, low, n_candles);
    high/low are None when no opening-range candle exists."""
    if idx.empty:
        return None, None, 0
    times = pd.to_datetime(idx.time)
    today = idx[times.dt.date == day].assign(time=lambda d: pd.to_datetime(d.time))
    first = today[in_opening_range(today.time)]
    if first.empty:
        return None, None, 0
    return float(first.high.max()), float(first.low.min()), len(first)


# ======================= SMA + VOLUME SIGNAL =======================
def volume_ok(df: pd.DataFrame):
    """(ok, last_volume, average). Last candle's volume vs the average of TODAY's earlier
    candles. Previous days are not used: option volume moves between contracts after each
    weekly expiry, so yesterday's volume of today's contract is not comparable. The opening
    range is left out of the average once VOL_MIN_CANDLES later candles exist."""
    last = df.iloc[-1]
    prior = df.iloc[:-1]
    today = prior[(prior.time.dt.date == last.time.date()) & prior.volume.notna()]
    base = today.volume[~in_opening_range(today.time)]
    if len(base) < cfg.VOL_MIN_CANDLES:
        base = today.volume
    base = base.tail(cfg.VOL_AVG_LEN)
    avg = float(base.mean()) if len(base) else 0.0
    vol = float(last.volume) if pd.notna(last.volume) else 0.0
    return (avg > 0 and vol > cfg.VOL_MULT * avg), vol, round(avg, 1)


def sma_state(df: pd.DataFrame):
    """('BULL'|'BEAR'|None, description, sma_fast, sma_slow) for the last candle."""
    close = df.close
    fast = close.rolling(cfg.SMA_FAST).mean()
    slow = close.rolling(cfg.SMA_SLOW).mean()
    d = fast - slow
    f, s, c = fast.iloc[-1], slow.iloc[-1], close.iloc[-1]
    if pd.isna(f) or pd.isna(s):
        return None, "warming up", f, s
    before = d.iloc[-(cfg.CROSS_LOOKBACK + 1):-1]
    if d.iloc[-1] > 0 and (before <= 0).any():
        return "BULL", "cross_up", f, s
    if d.iloc[-1] < 0 and (before >= 0).any():
        return "BEAR", "cross_down", f, s
    if cfg.SMA_MODE == "cross_or_trend":
        if f > s and c > f:
            return "BULL", "trend_up", f, s
        if f < s and c < f:
            return "BEAR", "trend_down", f, s
    return None, "no_cross", f, s


def check_sma_volume_signals(df: pd.DataFrame, hi: float, lo: float) -> dict:
    """Evaluate the LAST closed candle. df: SENSEX candles (warm-up + today) with a
    volume column. Returns a dict with 'side' = 'CE' | 'PE' | None plus the metrics."""
    out = {"side": None, "bar": None, "close": None}
    if len(df) < cfg.SMA_SLOW + cfg.CROSS_LOOKBACK + 1:
        out["reason"] = "not enough candles"
        return out
    last = df.iloc[-1]
    trend, sma_desc, f, s = sma_state(df)
    v_ok, vol, avg = volume_ok(df)
    breakout = "UP" if last.close > hi else "DOWN" if last.close < lo else None
    out.update(bar=last.time, close=float(last.close), candle_high=float(last.high),
               candle_low=float(last.low), orb_high=hi, orb_low=lo, breakout=breakout,
               sma_fast=round(float(f), 2) if pd.notna(f) else None,
               sma_slow=round(float(s), 2) if pd.notna(s) else None,
               sma=sma_desc, volume=vol, volume_avg=avg, volume_ok=v_ok)
    if breakout:
        # how "late" the breakout is (logged only, not a filter): consecutive closes beyond
        # the level today including this one, and distance past it in ORB widths
        today = df[df.time.dt.date == last.time.date()]
        beyond = (today.close > hi) if breakout == "UP" else (today.close < lo)
        run = 0
        for v in beyond.iloc[::-1]:
            if not v:
                break
            run += 1
        dist = (last.close - hi) if breakout == "UP" else (lo - last.close)
        out.update(beyond_closes=run, orb_ext=round(float(dist) / max(hi - lo, 1e-9), 2))
    if breakout == "UP" and trend == "BULL" and v_ok:
        out["side"] = "CE"
    elif breakout == "DOWN" and trend == "BEAR" and v_ok:
        out["side"] = "PE"
    return out


# ======================= OPTION CHAIN ANALYTICS =======================
def max_pain(chain: pd.DataFrame) -> int:
    """Strike at which option writers pay out least if expiry settles there."""
    best, best_loss = None, float("inf")
    for k in chain.strike:
        loss = ((k - chain.strike).clip(lower=0) * chain.ce_oi).sum() \
             + ((chain.strike - k).clip(lower=0) * chain.pe_oi).sum()
        if loss < best_loss:
            best, best_loss = k, loss
    return int(best)


def oi_levels(chain: pd.DataFrame):
    """(support = max put-OI strike, resistance = max call-OI strike)"""
    return (int(chain.loc[chain.pe_oi.idxmax(), "strike"]),
            int(chain.loc[chain.ce_oi.idxmax(), "strike"]))


def classify_buildup(d_oi: float, d_price: float) -> str:
    if d_oi > 0:
        return "LONG_BUILDUP" if d_price > 0 else "SHORT_BUILDUP"
    return "SHORT_COVERING" if d_price > 0 else "LONG_UNWINDING"


# what each buildup means for the UNDERLYING (+1 bullish, -1 bearish)
_DIRECTION = {
    ("CE", "LONG_BUILDUP"): +1, ("CE", "SHORT_COVERING"): +1,
    ("CE", "SHORT_BUILDUP"): -1, ("CE", "LONG_UNWINDING"): -1,   # call writing / longs exit
    ("PE", "LONG_BUILDUP"): -1, ("PE", "SHORT_COVERING"): -1,
    ("PE", "SHORT_BUILDUP"): +1, ("PE", "LONG_UNWINDING"): +1,   # put writing / longs exit
}


def snapshot(chain: pd.DataFrame) -> dict:
    """Baseline for OI spurt detection (JSON-serialisable)."""
    return {"max_pain": max_pain(chain),
            "rows": {str(int(r.strike)): [float(r.ce_oi), float(r.pe_oi),
                                          float(r.ce_ltp), float(r.pe_ltp)]
                     for r in chain.itertuples()}}


def calculate_max_pain_and_oi_spurt(chain: pd.DataFrame, baseline, spot: float) -> dict:
    """Max pain (+ shift since baseline), OI support/resistance, and OI spurts near ATM
    classified as long buildup / short buildup / short covering / long unwinding.
    bias = BULLISH | BEARISH | NEUTRAL from the size-weighted spurts."""
    mp = max_pain(chain)
    sup, res = oi_levels(chain)
    m = {"max_pain": mp, "support": sup, "resistance": res, "spurts": [],
         "bull_score": 0.0, "bear_score": 0.0, "bias": "NEUTRAL",
         "max_pain_base": None, "max_pain_shift": 0}
    if not baseline:
        m["note"] = "no OI baseline yet"
        return m
    m["max_pain_base"] = baseline["max_pain"]
    m["max_pain_shift"] = mp - baseline["max_pain"]
    atm = round(spot / cfg.STRIKE_STEP) * cfg.STRIKE_STEP
    lo, hi = atm - cfg.OI_SPURT_STRIKES * cfg.STRIKE_STEP, atm + cfg.OI_SPURT_STRIKES * cfg.STRIKE_STEP
    rows = baseline["rows"]
    for r in chain[(chain.strike >= lo) & (chain.strike <= hi)].itertuples():
        base = rows.get(str(int(r.strike)))
        if not base:
            continue
        for side, oi, px, b_oi, b_px in (("CE", r.ce_oi, r.ce_ltp, base[0], base[2]),
                                         ("PE", r.pe_oi, r.pe_ltp, base[1], base[3])):
            if b_oi <= 0:
                continue
            chg = (oi - b_oi) / b_oi * 100
            if abs(chg) < cfg.OI_SPURT_PCT:
                continue
            kind = classify_buildup(oi - b_oi, px - b_px)
            weight = abs(oi - b_oi)
            if _DIRECTION[(side, kind)] > 0: m["bull_score"] += weight
            else:                            m["bear_score"] += weight
            m["spurts"].append({"strike": int(r.strike), "side": side, "oi_chg_pct": round(chg, 1),
                                "price_chg": round(px - b_px, 2), "buildup": kind})
    b, s = m["bull_score"], m["bear_score"]
    if b > 0 and b >= cfg.OI_BIAS_RATIO * s:   m["bias"] = "BULLISH"
    elif s > 0 and s >= cfg.OI_BIAS_RATIO * b: m["bias"] = "BEARISH"
    return m


def select_strike(spot: float, side: str, m: dict):
    """(strike or None, reason). ATM by default;
    1 step OTM when max pain AND the OI-spurt bias both favour the trade (room to run),
    1 step ITM when max pain is against the trade (more delta, less decay)."""
    step = cfg.STRIKE_STEP
    sign = 1 if side == "CE" else -1
    want = "BULLISH" if side == "CE" else "BEARISH"
    against = "BEARISH" if side == "CE" else "BULLISH"
    # OI wall too close in the trade direction
    if side == "CE" and 0 < m["resistance"] - spot < cfg.OI_BUFFER:
        return None, f"call-OI wall {m['resistance']} within {cfg.OI_BUFFER} pts"
    if side == "PE" and 0 < spot - m["support"] < cfg.OI_BUFFER:
        return None, f"put-OI wall {m['support']} within {cfg.OI_BUFFER} pts"
    # OI spurt filter
    if cfg.OI_FILTER == "block_opposite" and m["bias"] == against:
        return None, f"OI spurt bias {m['bias']} opposes {side}"
    if cfg.OI_FILTER == "require_aligned" and m["bias"] != want:
        return None, f"OI spurt bias {m['bias']} not {want}"
    # max-pain score: position vs spot and shift since the morning baseline
    mp_score = 0
    if abs(m["max_pain"] - spot) >= step:       mp_score += 1 if m["max_pain"] > spot else -1
    if abs(m["max_pain_shift"]) >= step:        mp_score += 1 if m["max_pain_shift"] > 0 else -1
    mp_score *= sign                            # >0 favours this trade
    atm = int(round(spot / step) * step)
    if mp_score > 0 and m["bias"] == want:
        return atm + sign * step, "1 OTM: max pain and OI spurt both favour the trade"
    if mp_score < 0:
        return atm - sign * step, "1 ITM: max pain against the trade"
    return atm, "ATM"


# ======================= PIVOTS & EXITS =======================
def calculate_strike_pivots(high: float, low: float, close: float) -> dict:
    """Standard floor pivots from the previous day's OHLC of the option."""
    p = (high + low + close) / 3
    return {"PP": round(p, 2), "R1": round(2 * p - low, 2), "R2": round(p + (high - low), 2),
            "S1": round(2 * p - high, 2), "S2": round(p - (high - low), 2)}


def initial_exit_levels(entry: float, piv: dict):
    """(target, stoploss, target_source) on premium from the FILL price."""
    target, source = entry + cfg.TARGET_POINTS, f"+{cfg.TARGET_POINTS}"
    for name in cfg.PIVOT_TARGET_LEVELS:
        lvl = piv.get(name)
        if lvl is not None and entry + cfg.MIN_TARGET_POINTS <= lvl < target:
            target, source = lvl, name                 # nearer pivot resistance
    sl = max(entry - cfg.SL_POINTS, 0.05)
    return round_tick(target), round_tick(sl), source


def manage_trailing_sl(entry: float, initial_sl: float, current_sl: float, peak: float,
                       sma9: float = None) -> float:
    """New stoploss (never lower than current_sl).
    step: for every TSL_STEP points the premium has moved above entry (using the peak),
          the SL rises TSL_TRAIL points from the initial SL.
    sma9: SL = option's 9-SMA - TSL_SMA_BUFFER."""
    new = current_sl
    if cfg.TSL_MODE == "step" and peak > entry:
        steps = int((peak - entry) // cfg.TSL_STEP)
        new = max(new, initial_sl + steps * cfg.TSL_TRAIL)
    elif cfg.TSL_MODE == "sma9" and sma9 is not None and pd.notna(sma9):
        new = max(new, sma9 - cfg.TSL_SMA_BUFFER)
    return round_tick(new)
