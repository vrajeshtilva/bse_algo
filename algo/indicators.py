"""
Technical indicators on candle series (pure functions, same formulas as the `ta` library):
  SMA n   : simple mean of the last n closes
  EMA n   : exponential mean, alpha = 2 / (n + 1)
  RSI n   : Wilder's RSI (exponential average with alpha = 1/n)
  MACD    : EMA(fast) - EMA(slow); signal = EMA(signal) of MACD; histogram = MACD - signal
  VWAP    : sum(typical price x volume) / sum(volume) over each day's candles, reset daily;
            typical price = (high + low + close) / 3
"""
import pandas as pd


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
