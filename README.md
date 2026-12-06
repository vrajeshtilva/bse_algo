# SENSEX Weekly Options Buying Algo (Angel One SmartAPI)

Automated option buying on BSE SENSEX weekly options (BFO). Two strategies, chosen with
`STRATEGY` in `config.py`:

- **`CONFLUENCE`** (default): 3-minute multi-indicator confluence (SMA 9/20, VWAP, rising
  volume, RSI 14, MACD 12/26/9), ATM strike, structure stoploss, 1:2 target.
- **`ORB`**: 5-minute opening-range breakout confirmed by SMA 9/20 and volume, with strike
  selection from max pain, OI walls and OI spurts.

Both run on the same engine (order safety, trade management, crash recovery, logging), Angel
One adapter, WebSocket feed and backtester.

> **Disclaimer:** This is educational software, not financial advice. Options trading can lose
> money quickly. The default mode is **paper trading** (`PAPER_TRADE = True`, no real orders).
> Run it in paper mode for several weeks before going live.

## Strategy: CONFLUENCE (3-minute)

**Data.** SMA 9, SMA 20, RSI 14 and MACD (12, 26, 9) are calculated on SENSEX spot 3-minute
closes. The index has no volume and Sensex futures barely trade, so **volume** and **VWAP**
use the ATM option band: calls + puts at ATM +/- 2 strikes. VWAP = sum(SENSEX typical price x
band volume) / sum(band volume), reset every day at 9:15. Everything is calculated on
**closed** candles only; a candle is evaluated about 1.5 s after it closes.

**Entry (9:30-14:45, all five on the close of candle t)**

| # | BUY CALL (CE) | BUY PUT (PE) |
|---|---|---|
| 1 | SMA9 > SMA20 and SMA9 > VWAP | SMA9 < SMA20 and SMA9 < VWAP |
| 2 | Candles t-2, t-1, t all close above SMA9, SMA20 and VWAP | ... all close below all three |
| 3 | Volume rising: V(t-2) < V(t-1) < V(t) | same |
| 4 | 55 < RSI < 80 and RSI rising | 20 < RSI < 45 and RSI falling |
| 5 | MACD > signal and histogram > 0 | MACD < signal and histogram < 0 |

Set `CONF_USE_RSI = False` to drop condition 4. RSI is still calculated and logged, but no
longer required for an entry.

`CONF_ALIGN_MODE = "aligned_or_cross"` also accepts a fresh SMA9/SMA20 cross within 3 candles
for condition 1. (MACD > signal is the same as histogram > 0; `CONF_MACD_HIST_RISING = True`
additionally requires the histogram to be growing.)

**Strike:** ATM at the signal. **Limits:** max 3 trades a day, one at a time, 1 candle of
cooldown after an exit.

**Exits**
- **Stoploss:** 1 point below the option's lowest low over the 3 signal candles. The risk is
  kept between 20 and 50 premium points. Also placed as a stoploss-limit order at Angel One.
- **Target:** entry + 2 x risk (1:2).
- **Trailing:** once the premium reaches +1 x risk, the SL moves to entry, then follows the
  option's 3-minute 9-SMA minus 5 points (only ever raised).
- **Early reversal:** a CE is closed when a 3-minute SENSEX candle closes below both SMA20 and
  VWAP (PE: above both).
- **Time:** everything is closed at 15:15.

**Logs.** Every evaluated candle goes to `confluence_signals.csv` (one row: SMA9, SMA20, VWAP,
the three volumes, RSI and previous RSI, MACD, signal, histogram, each condition's pass/fail
for CE and PE, and the action or skip reason), and to the console / `events_confluence.csv` as a
`BAR` event. Trades go to `trades_confluence.csv`, today's state to `algo_state_confluence.json`.

## Strategy: ORB (5-minute)

| Time (IST) | Step |
|---|---|
| 9:16 | Option-chain snapshot: the baseline for OI spurts and max-pain shift |
| 9:15-9:30 | Opening range (ORB): high and low of SENSEX |
| 9:30-14:45 | On every closed 5-minute candle, check for an entry (below) |
| In trade | Broker stoploss, fixed/pivot target, trailing stoploss |
| 15:15 | Square off everything |

**Entry (all must hold)**
1. **Breakout:** a 5-minute candle closes above the ORB high (CE) or below the ORB low (PE).
2. **SMA 9/20 on SENSEX spot:** SMA 9 crossed SMA 20 in the same direction within the last
   3 candles. With `SMA_MODE = "cross_or_trend"` (the default), SMA 9 already above SMA 20
   with the close above both (or below, for PE) also counts.
3. **Volume:** breakout candle volume > 1.5x the average of today's earlier candles. Volume is
   calls + puts at ATM +/- 2 strikes (Sensex futures barely trade).

**Strike selection (live option chain, traded weekly expiry)**
- **Max pain:** the strike where option writers lose least, and its shift since 9:16.
- **OI walls:** highest call OI = resistance, highest put OI = support. A CE is skipped if the
  call wall is within 200 points above spot (PE: put wall within 200 below).
- **OI spurts:** strikes within ATM +/- 5 whose OI changed 15%+ since 9:16 are classified as
  long buildup, short buildup, short covering or long unwinding. Weighted by size, they give a
  BULLISH / BEARISH / NEUTRAL bias. By default a trade against the bias is skipped.
- **Strike:** ATM; 1 step OTM when both max pain and the OI bias favour the trade; 1 step ITM
  when max pain is against it.

**Exits**
- **Stoploss:** entry - 50 points (`SL_POINTS`), placed as a stoploss-limit order at Angel One. With
  `SL_MODE = "breakout_candle"`, the trade also exits if SENSEX goes back beyond the breakout
  candle's low (CE) or high (PE). With `SL_MODE = "day_extreme"` (ORB and CONFLUENCE), it exits
  if SENSEX goes below its day low (CE) or above its day high (PE) as they stood at entry, and the
  target is `TARGET_POINTS`; `SL_POINTS` stays as the safety stop at Angel One.
- **Target:** +100 points, or the option's pivot R1/R2 if one is nearer (at least `SL_POINTS` = 50
  points above entry). Pivots come from the option's previous-day high/low/close.
- **Trailing stoploss:** for every 30 points of gain (from the highest price reached), the
  stoploss rises 30 points from the initial stop. With the 50-point stop that is entry - 20 at
  +30, entry + 10 at +60, entry + 40 at +90, and so on (breakeven at the first step only when
  `SL_POINTS` equals `TSL_TRAIL`); the broker order is moved too. `TSL_MODE = "sma9"` trails below
  the option's 9-SMA instead.
- **Time:** everything is closed at 15:15.

**Speed and data quality**
- A WebSocket feed (Angel SmartWebSocketV2, snap-quote mode) streams SENSEX and the options at
  ATM +/- 6 strikes. 5-minute candles are built live from the ticks, so a candle is evaluated
  about 1.5 seconds after it closes (REST candles arrive later and can be incomplete).
- A candle built from ticks is used only if the feed was connected for the whole candle; if not
  (late start, disconnect), that candle comes from REST instead. The feed reconnects by itself
  and logs in again if needed; while it is down, everything falls back to REST.
- In a trade, the price is checked every 0.25 s from the feed (2 s on REST).
- The option chain and pivots are refreshed in the background, so an entry does not wait for them.
- **Entry order:** a LIMIT buy at the ask + 1% (never pays more). If it does not fill within
  5 seconds it is cancelled: logged as `ENTRY_MISSED`, not counted as a trade, no halt.
- An entry is skipped (`ENTRY_SKIPPED`) if the bid-ask spread is wider than 3%, or if the
  signal is more than 45 seconds old by the time it would be traded.
- In live mode, fills and rejections arrive over Angel's order-update socket (polling as backup).
- Paper fills use the ask for buys and the bid for sells, so paper results include the spread.

**Risk limits:** at most 5 trades a day (`MAX_TRADES_PER_DAY`), one position at a time, 2 candles of cooldown after an
exit, optional maximum daily loss (`MAX_DAILY_LOSS`).

## Files

| File | Purpose |
|------|---------|
| `config.py` | **All settings** (mode, lots, times, signal, strike, exit, TSL parameters) |
| `main.py` | **Entry point** for live / paper trading (`python main.py`) |
| `backtest.py` | Replays past days through the real engine with historical data |
| `algo/engine.py` | Strategy-independent engine: main loop, daily limits, entry order, trade management, exits, crash recovery |
| `algo/strategies/orb.py` | ORB strategy: opening range, OI baseline, signal, strike selection, pivot targets |
| `algo/strategies/orb_rules.py` | ORB maths: `get_orb_levels()`, `check_sma_volume_signals()`, `calculate_max_pain_and_oi_spurt()`, `select_strike()`, `calculate_strike_pivots()`, `manage_trailing_sl()` |
| `algo/strategies/confluence.py` | CONFLUENCE strategy: signal, structure stoploss, trailing, reversal exit, signal log |
| `algo/strategies/confluence_rules.py` | CONFLUENCE maths: indicator frame, the 5-condition check, exits |
| `algo/strategies/__init__.py` | Strategy registry (`STRATEGY` -> class) |
| `algo/indicators.py` | SMA, EMA, RSI, MACD, VWAP |
| `algo/broker.py` | Broker interface the engine trades through |
| `algo/angel_broker.py` | Angel One SmartAPI adapter (REST, feed, orders) |
| `algo/market_feed.py` | WebSocket tick feed, live candle builder, order-update stream |
| `algo/execution.py` | Paper/live order execution with fill confirmation |
| `algo/state.py` | Saved day state (restarts) and the trade log |
| `algo/replay.py` | Historical data and simulated clock for the backtest |
| `algo/credentials.py` | Reads and checks `.env` |
| `algo/common.py` | IST clock, logging, strike and candle-time helpers |
| `tests/` | Automated tests on a synthetic market (no Angel One account needed) |
| `.env.example` | Template for `.env`, your Angel One credentials (private, never committed) |

Created at runtime:

| File | Contents |
|------|---------|
| `logs/algo_YYYY-MM-DD.log` | Readable log of everything the algo did |
| `events.csv` | One row per event: every candle evaluated, signal, strike metrics, order, order status, trailing SL update, exit, feed up/down, skipped or missed entries |
| `confluence_signals.csv` | CONFLUENCE: every evaluated 3-min candle with all indicator values and the reason for the decision |
| `events_confluence.csv`, `trades_confluence.csv`, `algo_state_confluence.json` | The same files for the CONFLUENCE strategy |
| `trades.csv` | One row per closed trade with entry, exit, stoploss, target, reason and P&L |
| `algo_state.json` | Today's progress (ORB, OI baseline, open trade, trade count, P&L) for restarts |
| `logs/<date>/` | SmartAPI's own logs. These can contain your session token: keep them private |

## Requirements

- Python 3.9 or newer
- An Angel One account with F&O enabled
- A SmartAPI app (API key) and TOTP enabled
- A static IP registered with Angel One (for live orders only)

## Installation

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Open `.env` in the project folder and fill in your values after the `=` signs:

```
ANGEL_API_KEY=        # API key of your app on smartapi.angelone.in
ANGEL_CLIENT_ID=      # your Angel One login ID, e.g. A12345678
ANGEL_PIN=            # your 4-digit login PIN
ANGEL_TOTP_SECRET=    # TEXT key from smartapi.angelone.in/enable-totp
```

Never share or commit `.env` (`.gitignore` excludes it).

## Running

Start before 9:15 AM on a trading day:

```powershell
.\venv\Scripts\python.exe main.py
```

It prints the expiry, lot size, quantity, strategy and mode, then logs each candle's
evaluation, signals, orders, trailing SL moves and exits (ORB also logs the OI baseline,
opening range and strike metrics).

To test a strategy on past days (paper, historical data):

```powershell
.\venv\Scripts\python.exe backtest.py 2026-11-30 2026-12-04
```

Add `STRATEGY=ORB` or any other `KEY=VALUE` setting to override `config.py` for that run
(for example `CONF_REVERSAL_EXIT=False`, `ENTRY_CUTOFF=14:30`, `CONF_MACD=8,21,5`).
`main.py` stops by itself when it is done for the day.

To run the tests (synthetic market, no Angel One login):

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\venv\Scripts\python.exe -m pytest
```

Settings are checked at start-up: a typo such as `TSL_MODE = "SMA9"` stops the program with a
message instead of silently switching the feature off.

## Paper mode vs live mode

In `config.py`:

```python
PAPER_TRADE = True   # simulated fills at bid/ask, no orders sent
LOTS = 1             # quantity = LOTS x the lot size from Angel One (currently 20)
```

Set `PAPER_TRADE = False` only after weeks of paper trading. Start live with 1 lot and check
in the Angel One app that the stoploss order appears after entry and moves when it trails.

## Safety behaviour (live mode)

- Every order is confirmed in the order book. A rejected BUY stops new entries for the day.
- Each order carries a unique tag. If a request times out, the order book is checked for that
  tag, so an order that did reach the exchange is still managed and never sent twice.
- Right after entry a stoploss-limit SELL is placed at Angel One. If it cannot be placed, the
  position is closed immediately. Trailing moves it up; if a move fails, the old broker stop
  stays and the algo enforces the new level itself.
- Before exiting, the broker stop is cancelled first, and the sell quantity is taken from your
  net position at Angel One, so the algo can never sell more than you hold (no accidental short).
- If all exit attempts fail, the stoploss is put back and `SQUARE OFF MANUALLY` is logged.
- Rate limits are spaced out and retried; an expired session logs in again; network errors are
  retried. After 5 errors in a row, or on Ctrl+C, open positions are squared off and it stops.
- The entry order is saved before it is sent. If the program dies before the fill is recorded,
  the next start checks your Angel One position and takes over that position with its stoploss
  (`ENTRY_RECOVERED`).
- A restart during the day resumes the open trade and keeps the day's trade count and P&L.
- All times are India time (IST), whatever timezone your computer uses.

## Configuration (config.py)

**CONFLUENCE settings**

| Setting | Default | Meaning |
|---------|---------|---------|
| `STRATEGY` | `CONFLUENCE` | `CONFLUENCE` or `ORB` |
| `CONF_MAX_TRADES_PER_DAY` | `3` | Entries per day |
| `CONF_ALIGN_MODE` | `aligned` | `aligned` or `aligned_or_cross` |
| `CONF_CONSEC_CLOSES` | `3` | Candles that must close beyond all lines with rising volume |
| `CONF_USE_RSI` | `True` | `False`: RSI is not an entry condition (still logged) |
| `CONF_RSI_BULL` / `CONF_RSI_BULL_MAX` | `55` / `80` | CE RSI band |
| `CONF_RSI_BEAR` / `CONF_RSI_BEAR_MIN` | `45` / `20` | PE RSI band |
| `CONF_MACD` | `(12, 26, 9)` | MACD fast, slow, signal |
| `CONF_SL_MIN_POINTS` / `CONF_SL_MAX_POINTS` | `20` / `50` | Risk range for the structure stoploss |
| `CONF_RR` | `2.0` | Target = entry + this x risk |
| `CONF_TRAIL_START_R` | `1.0` | Breakeven and 9-SMA trail start at this multiple of risk |
| `CONF_REVERSAL_EXIT` | `True` | Early exit on a close beyond SMA20 and VWAP |
| `VOL_BAND_STRIKES` | `2` | ATM +/- strikes summed for volume and VWAP |

**ORB and shared settings**

| Setting | Default | Meaning |
|---------|---------|---------|
| `PAPER_TRADE` | `True` | Paper mode on/off |
| `LOTS` | `1` | Lots per trade |
| `MAX_TRADES_PER_DAY` | `5` | Entries per day |
| `MAX_DAILY_LOSS` | `0` | Stop new entries after this realised loss in rupees (0 = off) |
| `COOLDOWN_CANDLES` | `2` | Candles to skip after an exit |
| `AVOID_EXPIRY_DAY` | `True` | On expiry day, trade the next weekly expiry |
| `SMA_MODE` | `cross_or_trend` | `cross` = fresh crossover only; `cross_or_trend` = crossover or established trend |
| `CROSS_LOOKBACK` | `3` | Candles in which a crossover counts |
| `VOLUME_SOURCE` | `ATM_OPTIONS` | `ATM_OPTIONS` or `FUTURES` |
| `VOL_BAND_STRIKES` | `2` | Strikes each side of ATM in the volume total |
| `VOL_MULT` | `1.5` | Volume must exceed this multiple of the average |
| `OI_BUFFER` | `200` | Minimum distance to the opposing OI wall |
| `OI_SPURT_PCT` | `15` | OI change since 9:16 that counts as a spurt (%) |
| `OI_SPURT_STRIKES` | `5` | Strikes each side of ATM checked for spurts |
| `OI_FILTER` | `block_opposite` | `off`, `block_opposite` or `require_aligned` |
| `SL_MODE` | `points` | `points`, `breakout_candle` or `day_extreme` |
| `SL_POINTS` | `50` | Initial stoploss below entry (premium points) |
| `TARGET_POINTS` | `100` | Fixed target |
| `PIVOT_TARGET_LEVELS` | `("R1", "R2")` | Pivot levels used as a nearer target |
| `TSL_MODE` | `step` | `off`, `step` or `sma9` |
| `TSL_STEP` / `TSL_TRAIL` | `30` / `30` | Every 30 points of gain raises the SL 30 points from the initial stop |
| `MIN_TARGET_POINTS` | `None` (= `SL_POINTS`) | A pivot target is used only if at least this far above entry |
| `CANDLE_MINUTES` | `None` (3 CONFLUENCE, 5 ORB) | Signal timeframe in minutes (1, 3, 5 or 15) |
| `SL_LIMIT_BUFFER_PCT` | `0.05` | Broker SL-limit price = trigger x (1 - this), i.e. 5% below |
| `ENTRY_CUTOFF` / `SQUAREOFF` | `14:45` / `15:15` | No entries after / forced exit |
| `USE_WEBSOCKET` | `True` | Live tick feed and candles (REST fallback) |
| `USE_ORDER_STREAM` | `True` | Live mode: order updates over a socket |
| `FEED_STRIKES` | `6` | Options subscribed each side of ATM |
| `FEED_STALE_SEC` | `5` | No tick for this long = feed down, use REST |
| `BAR_SETTLE_SEC` | `1.5` | Wait after a candle ends before evaluating it |
| `MAX_SIGNAL_DELAY_SEC` | `45` | Skip an entry that would happen later than this after the candle |
| `ENTRY_ORDER_TYPE` | `LIMIT` | `LIMIT` (capped at ask + buffer) or `MARKET` |
| `ENTRY_LIMIT_BUFFER_PCT` | `1.0` | Limit price = ask + this % |
| `ENTRY_FILL_TIMEOUT` | `5` | Seconds before an unfilled entry is cancelled |
| `MAX_SPREAD_PCT` | `3.0` | Skip the entry if the bid-ask spread is wider |
| `POLL_IN_TRADE_FAST` | `0.25` | Seconds between checks in a trade with the feed live |

## Troubleshooting

| Problem | Likely fix |
|---------|-----------|
| `Missing credentials` | Copy `.env.example` to `.env`, fill it in and save it |
| `Login failed` | Check client ID, PIN, TOTP key and API key; check the PC clock (TOTP depends on it) |
| `No candles for today ... Stopping` | Market holiday, or data not available |
| `exceeding access rate` in logs | Retried automatically; if frequent, raise the gaps in `algo/angel_broker.py` (`GAPS`) |
| Order rejected | Static IP registered? F&O enabled? Enough margin? |
| No signals | Normal on many days; `events.csv` shows each candle's breakout/SMA/volume checks |
| `FEED_DOWN` / `feed=down` in events | Internet or Angel issue; it reconnects by itself and uses REST meanwhile |
| `CLOCK_SKEW` event | PC clock is off: turn on automatic time sync in Windows settings |
| Many `ENTRY_MISSED` | Price moving fast past the limit; raise `ENTRY_LIMIT_BUFFER_PCT` a little |
| Many `ENTRY_SKIPPED` (spread) | Illiquid strike; normal near expiry or at far strikes |
| Old trade resumed unexpectedly | Delete `algo_state.json` only when sure you have no open position |

## Safety checklist before going live

- [ ] Ran in paper mode for several weeks and reviewed `trades.csv` / `events.csv`
- [ ] Verified lot size, expiry and quantity in the startup line
- [ ] Static IP registered and working
- [ ] Tested 1 lot: stoploss order appears after entry and moves with the trailing SL
- [ ] Tested 1 lot: the LIMIT entry fills (or is cancelled cleanly) and order updates arrive
- [ ] Understand the maximum loss per trade and per day
- [ ] Watch the script during market hours; know how to square off manually in the Angel One app
