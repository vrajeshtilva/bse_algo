"""
All strategy settings in one place. Times are IST.
Change values here; no other file needs editing for normal use.
"""
import datetime as dt

# ---------------- MODE ----------------
PAPER_TRADE = True          # True: simulated fills at bid/ask, no orders sent to Angel One

# ---------------- STRATEGY ----------------
STRATEGY = "CONFLUENCE"     # "CONFLUENCE": 3-min SMA9/SMA20/VWAP/volume/RSI/MACD
                            #   (algo/strategies/confluence.py)
                            # "ORB": 5-min opening-range breakout + OI strike engine
                            #   (algo/strategies/orb.py)

# ---------------- POSITION SIZING & RISK ----------------
LOTS = 10                    # lots per trade (lot size is read from Angel One's scrip master)
MAX_TRADES_PER_DAY = 5      # entries per day (one position open at a time)
MAX_DAILY_LOSS = 0          # rupees; no new entries once realised loss reaches this (0 = off)
COOLDOWN_CANDLES = 2        # closed candles to skip after an exit before a new entry

# ---------------- MARKET ----------------
STRIKE_STEP = 100           # Sensex strike gap
AVOID_EXPIRY_DAY = True     # on expiry day trade the NEXT weekly expiry instead of 0-DTE
CANDLE_MINUTES = None       # signal timeframe in minutes (1, 3, 5 or 15); None = the
                            #   strategy's own: 3 for CONFLUENCE, 5 for ORB
MARKET_OPEN = dt.time(9, 15)
MARKET_CLOSE = dt.time(15, 30)      # BSE derivatives close (end of the last candle)
OI_BASELINE_TIME = dt.time(9, 16)   # first option-chain snapshot (OI spurt baseline)
RANGE_END = dt.time(9, 30)          # opening range = 9:15-9:30
RANGE_WAIT_UNTIL = dt.time(9, 45)   # stop waiting for the opening-range candles after this
ENTRY_CUTOFF = dt.time(14, 45)      # no new entries after this
SQUAREOFF = dt.time(15, 15)         # forced exit

# ---------------- ENTRY SIGNAL ----------------
SMA_FAST, SMA_SLOW = 9, 20  # on SENSEX spot closes (signal timeframe)
SMA_MODE = "cross_or_trend" # "cross": SMA9 crossed SMA20 within CROSS_LOOKBACK candles
                            # "cross_or_trend": cross, OR SMA9 beyond SMA20 with price beyond both
CROSS_LOOKBACK = 3
WARMUP_DAYS = 1             # previous sessions loaded to warm up the SMAs

VOLUME_SOURCE = "ATM_OPTIONS"  # "ATM_OPTIONS" (calls+puts near ATM) or "FUTURES"
VOL_BAND_STRIKES = 2        # ATM +/- this many strikes summed (Sensex futures barely trade)
VOL_MULT = 1.5              # breakout candle volume must exceed VOL_MULT x average
VOL_AVG_LEN = 20            # max candles in the average (today's candles only)
VOL_MIN_CANDLES = 3         # below this many post-9:30 candles, the opening range is included

# ---------------- STRIKE SELECTION ----------------
STRIKE_RANGE = 3000         # chain fetched for spot +/- this many points
OI_BUFFER = 200             # skip CE if the max call-OI strike is closer than this above spot
                            # (PE: max put-OI strike closer than this below spot)
OI_SPURT_PCT = 15.0         # OI change vs the 9:16 baseline that counts as a spurt (%)
OI_SPURT_STRIKES = 5        # strikes each side of ATM checked for spurts
OI_BIAS_RATIO = 1.2         # one side's spurt score must beat the other's by this factor
OI_FILTER = "block_opposite"  # "off" | "block_opposite" (skip if OI bias opposes the trade)
                              # | "require_aligned" (trade only if OI bias agrees)

# ---------------- EXITS ----------------
SL_MODE = "day_extreme"          # "points": premium SL = entry - SL_POINTS
                            # "breakout_candle": also exit if SENSEX crosses back beyond the
                            #   breakout candle's low (CE) / high (PE); SL_POINTS stays as the
                            #   broker-side safety stop
                            # "day_extreme": exit if SENSEX goes below its day low (CE) /
                            #   above its day high (PE) as known at entry; target = entry +
                            #   TARGET_POINTS; SL_POINTS stays as the broker-side safety stop.
                            #   Used by both ORB and CONFLUENCE
SL_POINTS = 50
SL_LIMIT_BUFFER_PCT = 0.05  # broker SL-limit price = trigger x (1 - this); 0.05 = 5% below the
                            #   trigger, room to fill when price falls fast
TARGET_POINTS = 100          # fixed target on premium
PIVOT_TARGET_LEVELS = ("R1", "R2")  # option-pivot levels usable as an earlier target
MIN_TARGET_POINTS = None    # a pivot level is used only if at least this far above entry;
                            #   None = SL_POINTS (never a target closer than the stop)

TSL_MODE = "step"           # "off" | "step" | "sma9" (trail below the option's 9-SMA)
TSL_STEP = 30               # step mode: for every TSL_STEP points in favour ...
TSL_TRAIL = 30              # ... raise the SL by TSL_TRAIL points from the initial SL. With
                            #   SL_POINTS = 50: entry-20 at +30, entry+10 at +60, entry+40 at
                            #   +90 (breakeven at +30 only when SL_POINTS = TSL_TRAIL)
TSL_SMA_BUFFER = 5          # sma9 mode: SL = option 9-SMA - buffer (only ever raised)

# ---------------- CONFLUENCE STRATEGY (STRATEGY = "CONFLUENCE") ----------------
# Indicators on SENSEX spot 3-min candles; VWAP and volume from the ATM option band
# (calls + puts at ATM +/- VOL_BAND_STRIKES), because the index has no volume and Sensex
# futures barely trade. SMA lengths: SMA_FAST / SMA_SLOW above.
CONF_ENTRY_START = dt.time(9, 30)   # entries from here until ENTRY_CUTOFF
CONF_MAX_TRADES_PER_DAY = 5
CONF_COOLDOWN_CANDLES = 1   # closed candles skipped after an exit
CONF_ALIGN_MODE = "aligned" # "aligned": SMA9 > SMA20 and SMA9 > VWAP (PE: both below)
                            # "aligned_or_cross": also accept SMA9 crossing SMA20 within
                            #   CONF_CROSS_LOOKBACK candles
CONF_CROSS_LOOKBACK = 3
CONF_CONSEC_CLOSES = 3      # consecutive closes beyond SMA9, SMA20 and VWAP, rising volume
CONF_USE_RSI = True         # False: RSI is not an entry condition (still calculated and logged)
CONF_RSI_LEN = 14
CONF_RSI_BULL, CONF_RSI_BULL_MAX = 62, 90   # CE: RSI > 62, rising, not above 90
CONF_RSI_BEAR, CONF_RSI_BEAR_MIN = 48, 20   # PE: RSI < 48, falling, not below 20
CONF_MACD = (12, 26, 9)     # fast, slow, signal
CONF_MACD_HIST_RISING = False  # also require the histogram to grow vs the previous candle
                               # (MACD > signal already means histogram > 0)
# exits (premium points of the bought option)
CONF_SL_BUFFER = 1.0        # SL = lowest low of the option's 3 signal candles - this
CONF_SL_MIN_POINTS = 20     # risk is kept between these (a 3-candle low too close sits in
CONF_SL_MAX_POINTS = 50     #   normal noise; too far risks too much)
CONF_RR = 2.0               # target = entry + CONF_RR x risk
CONF_TRAIL_START_R = 1.0    # at +1R: SL to entry, then trailed below the option's 3-min 9-SMA
CONF_TRAIL_SMA_BUFFER = 5
CONF_REVERSAL_EXIT = True   # exit CE when a 3-min SENSEX candle closes below SMA20 and VWAP
                            # (PE: above both)

# ---------------- SPEED (WebSocket) ----------------
USE_WEBSOCKET = True        # live ticks + live candles over Angel's WebSocket (REST fallback)
USE_ORDER_STREAM = True     # live mode: order fills/rejections pushed over a socket
FEED_STRIKES = 6            # options subscribed around ATM (+/- strikes, CE and PE)
FEED_STALE_SEC = 5          # no tick for this long -> feed treated as down, REST used
BAR_SETTLE_SEC = 1.5        # wait this long after a candle ends before evaluating it
CLOCK_SKEW_WARN_SEC = 2     # warn if the PC clock differs from exchange time by more
CHAIN_REFRESH_SEC = 60      # option chain refreshed in the background this often
CHAIN_MAX_AGE_SEC = 90      # at a signal, a cached chain older than this is re-fetched
MAX_SIGNAL_DELAY_SEC = 45   # skip an entry if it would happen this late after candle close

# ---------------- ENTRY ORDER QUALITY ----------------
ENTRY_ORDER_TYPE = "MARKET"  # "LIMIT" (price capped at ask + buffer) or "MARKET"
ENTRY_LIMIT_BUFFER_PCT = 1.0  # limit price = ask (or LTP) + this %
ENTRY_FILL_TIMEOUT = 5      # seconds; an unfilled entry is cancelled (no trade, not halted)
MAX_SPREAD_PCT = 3.0        # skip the entry if (ask - bid) / mid is wider than this %

# ---------------- ROBUSTNESS ----------------
POLL_IN_TRADE = 2           # seconds between checks in a trade when only REST is available
POLL_IN_TRADE_FAST = 0.25   # seconds between checks in a trade when the feed is live
SL_CHECK_SEC = 1.0          # how often the broker stoploss order's status is checked
POLL_IDLE = 10              # max seconds between checks while waiting for a signal
MAX_CONSECUTIVE_ERRORS = 5  # then square off and stop
ORDER_TIMEOUT = 20          # seconds to wait for an order to fill
EXIT_RETRIES = 5

# ---------------- FILES ----------------
LOG_DIR = "logs"            # algo_YYYY-MM-DD.log (human-readable)
SIGNAL_LOG = "confluence_signals.csv"   # CONFLUENCE: every evaluated candle with all indicator values
# EVENT_LOG, TRADE_LOG and STATE_FILE are set below from STRATEGY (separate files per strategy)


# ======================= derived settings (nothing to edit below) =======================
_STRATEGY_CANDLE_MINUTES = {"CONFLUENCE": 3, "ORB": 5}
_CHOICES = {
    "STRATEGY": tuple(_STRATEGY_CANDLE_MINUTES),
    "SMA_MODE": ("cross", "cross_or_trend"),
    "VOLUME_SOURCE": ("ATM_OPTIONS", "FUTURES"),
    "OI_FILTER": ("off", "block_opposite", "require_aligned"),
    "SL_MODE": ("points", "breakout_candle", "day_extreme"),
    "TSL_MODE": ("off", "step", "sma9"),
    "CONF_ALIGN_MODE": ("aligned", "aligned_or_cross"),
    "ENTRY_ORDER_TYPE": ("LIMIT", "MARKET"),
}
# Settings whose None means "work it out": the values as written above.
_AUTO = {"CANDLE_MINUTES": CANDLE_MINUTES, "MIN_TARGET_POINTS": MIN_TARGET_POINTS}
_DERIVED = ("EVENT_LOG", "TRADE_LOG", "STATE_FILE")


def _resolve():
    """Fill in the settings that follow from others."""
    g = globals()
    g["CANDLE_MINUTES"] = _AUTO["CANDLE_MINUTES"] or _STRATEGY_CANDLE_MINUTES.get(STRATEGY, 5)
    g["MIN_TARGET_POINTS"] = SL_POINTS if _AUTO["MIN_TARGET_POINTS"] is None else _AUTO["MIN_TARGET_POINTS"]
    sfx = "" if STRATEGY == "ORB" else "_" + STRATEGY.lower()
    g["EVENT_LOG"] = f"events{sfx}.csv"         # every signal, strike metric, order, TSL update
    g["TRADE_LOG"] = f"trades{sfx}.csv"         # one row per closed trade with P&L
    g["STATE_FILE"] = f"algo_state{sfx}.json"   # today's progress, for restarts


def override(**values):
    """Change settings at run time (backtest command line, tests). The settings that follow
    from them (CANDLE_MINUTES, MIN_TARGET_POINTS, file names) are recomputed unless given."""
    g = globals()
    unknown = [k for k in values if not k.isupper() or k not in g or k in _DERIVED]
    if unknown:
        raise KeyError("unknown setting " + ", ".join(unknown))
    for k, v in values.items():
        if k in _AUTO:
            _AUTO[k] = v
        g[k] = v
    _resolve()


def validate():
    """Raise ValueError listing every setting that is out of range (typos would otherwise
    silently switch a feature off)."""
    g = globals()
    errors = [f"{k} = {g[k]!r}: use one of {', '.join(map(repr, ok))}"
              for k, ok in _CHOICES.items() if g[k] not in ok]
    if CANDLE_MINUTES not in (1, 3, 5, 15):
        errors.append(f"CANDLE_MINUTES = {CANDLE_MINUTES!r}: use 1, 3, 5 or 15 "
                      "(candles must line up with the 9:15 open)")
    if not (MARKET_OPEN < RANGE_END <= ENTRY_CUTOFF < SQUAREOFF <= MARKET_CLOSE):
        errors.append("times must satisfy MARKET_OPEN < RANGE_END <= ENTRY_CUTOFF < SQUAREOFF "
                      "<= MARKET_CLOSE")
    if not (isinstance(LOTS, int) and LOTS > 0):
        errors.append(f"LOTS = {LOTS!r}: must be a whole number above 0")
    if errors:
        raise ValueError("Invalid settings:\n  " + "\n  ".join(errors))


_resolve()
