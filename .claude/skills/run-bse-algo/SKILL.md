---
name: run-bse-algo
description: Run, start, drive or test the bse_algo SENSEX options algo without Angel One. Use when asked to run the algo, simulate a trading day in paper or live mode, test a crash and restart (recovery of an open trade), check a strategy/engine/config change end-to-end, smoke-test main.py and backtest.py, or run the pytest suite.
---

bse_algo is a long-running trading loop (`main.py`) plus a backtest CLI (`backtest.py`),
both talking to Angel One SmartAPI, which this sandbox cannot reach. Drive it with
`.claude/skills/run-bse-algo/driver.py`: `day` runs one whole trading day through the real
`main.main()` (validation, startup line, `create_engine`, `engine.run()`, broker close) with
the synthetic market from `tests/fakes.py` in place of `AngelBroker`, on a simulated clock
(about 7 s per day); `smoke` runs the real scripts in a clean copy without `.env`.
Paths are relative to the repo root.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
```

Verified on Python 3.13. No credentials or network needed for anything below.

## Run (agent path): one synthetic day

```bash
.venv/bin/python .claude/skills/run-bse-algo/driver.py day -q
.venv/bin/python .claude/skills/run-bse-algo/driver.py day -q --strategy ORB --live
.venv/bin/python .claude/skills/run-bse-algo/driver.py day -q --strategy ORB --live --kill-at 10:40
.venv/bin/python .claude/skills/run-bse-algo/driver.py day -q --strategy ORB SL_POINTS=40 TSL_MODE=off
```

It prints the trade table, event counts, `RECOVERY` lines after a restart, the fake broker's
book (`--live`), the output dir, then `RESULT OK` or `RESULT FAIL` with `PROBLEM` lines.
The exit code is 1 when the log has an exception or a CRITICAL line, or (`--live`) the
broker still holds a position or a working order at the end.

| option | meaning |
|---|---|
| `--strategy CONFLUENCE\|ORB` | default CONFLUENCE (as in config.py) |
| `--live` | `PAPER_TRADE=False`: orders, SL-LIMIT stops and fills go through the fake order book |
| `--kill-at HH:MM` / `--down N` | hard-kill the process at HH:MM (no square-off), restart N min later (default 2) |
| `--seed N` | synthetic market seed (default 11; the baselines below use 11) |
| `--start HH:MM` | simulated start time (default 09:05) |
| `--out DIR` | where state, events/trades CSVs and `logs/algo_2026-11-24.log` go (default: a new temp dir); old files there are deleted first |
| `-q` | no console log (it goes to stderr otherwise, ~120 lines a day); the log file is always written |
| `KEY=VALUE ...` | config.py overrides, parsed like `backtest.py` (`ENTRY_CUTOFF=14:30`, `CONF_MACD=8,21,5`) |

Baselines on unchanged code (seed 11). A change in these numbers means behaviour changed:

| command | trades | P&L | notes |
|---|---|---|---|
| `day -q` | 3 | 1720.00 | ends "max 3 trades reached" |
| `day -q --live` | 3 | 1875.00 | 8 orders; trade 2 exits SL_BROKER at its trigger (paper: TSL at the bid) |
| `day -q --live --kill-at 10:52` | 3 | 1875.00 | resumes `algo_state_confluence.json` |
| `day -q --strategy ORB` | 4 | 7446.00 | |
| `day -q --strategy ORB --live` | 4 | 7507.00 | 11 orders, broker flat |
| `day -q --strategy ORB --live --kill-at 10:40` | 4 | 7507.00 | identical to the no-kill run |

## Smoke: the real entry scripts

```bash
.venv/bin/python .claude/skills/run-bse-algo/driver.py smoke
```

Copies the working tree (`git ls-files -co --exclude-standard`, or a plain walk without git)
minus `.env` to a temp dir, runs `main.py` and `backtest.py` there with the `ANGEL_*`
variables removed, and expects exit 1 with "Missing credentials", "Invalid settings",
"must be a time like 14:45", "must be like 50". Five `PASS` lines, `RESULT OK`, in ~2 s.

## Test

```bash
.venv/bin/python -m pytest
```

46 passed in about 18 s.

## Run (human path)

`python main.py` (before 9:15 IST, credentials in `.env`, static IP registered for live
orders) and `python backtest.py <from> <to> [KEY=VALUE ...]` need Angel One. Neither can
run in this sandbox: the proxy refuses `apiconnect.angelone.in` and
`margincalculator.angelbroking.com` (`CONNECT tunnel failed, response 403`).

## Gotchas

- **A real `.env` may sit in the repo dir** (the owner's local copy, or a container that
  had one). Never run `main.py` / `backtest.py` in the repo dir: `check_credentials()`
  loads `.env` and `AngelBroker` logs in; with `PAPER_TRADE = False` that is real money.
  `driver.py day` stubs `check_credentials` and never reads `.env`; `smoke` copies the tree
  without it.
- **Time must be read through the module**: `common.now_ist()`, `common.sleep()`,
  `common.monotonic()`. A new `from algo.common import now_ist` or `time.sleep` escapes
  the simulated clock: a `day` run then hangs, its log stuck at the 09:05 startup line
  (seen with `time.sleep` in the engine loop). Run it under `timeout 60`.
- **`Engine.run()` squares off in its `finally`** on any exception, Ctrl+C included, so a
  "crash" raised inside the loop is not a hard kill. `--kill-at` suppresses that square-off
  for the killed run; its `DAY_SUMMARY` row is still written at the kill time, so
  `DAY_SUMMARY=2` in the event counts is expected.
- **One fake broker survives the kill**: positions and the working SL order stay, as at
  Angel One, so the restart can resume them. The state file only resumes when its `date`
  equals the simulated day (2026-11-24).
- **File names depend on the strategy**: ORB writes `algo_state.json`, `events.csv`,
  `trades.csv`; CONFLUENCE writes `*_confluence.*` plus `confluence_signals.csv`.
- **`import SmartApi` calls api.ipify.org at import time** and logs
  `Exception while retriving IP Address ... 403` here, then carries on. Importing
  `algo.angel_broker` or `algo.replay` triggers it; the driver imports neither.
- **The synthetic market is a toy** (SENSEX around 80000, lot size 20, premiums from a
  formula). Use the numbers as a regression baseline, not as strategy results.

## Troubleshooting

- **`Invalid settings:` / `TSL_MODE = 'SMA9': use one of 'off', 'step', 'sma9'`, exit 1**:
  `config.validate()` in `main.py` rejected an override; values are case-sensitive and
  `CANDLE_MINUTES` must be 1, 3, 5 or 15.
- **`unknown setting NOPE`, exit 1**: override names must be upper-case `config.py` names.
- **`PROBLEM RuntimeError: ... (x5)` and `RESULT FAIL`**: the engine hit an exception on
  every retry (`MAX_CONSECUTIVE_ERRORS = 5`), then squared off and stopped. The full
  traceback is in `<out>/logs/algo_2026-11-24.log`.
