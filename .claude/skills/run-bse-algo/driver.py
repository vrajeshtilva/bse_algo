"""
Drive bse_algo without Angel One: no network, no credentials, no .env.

    day    run one trading day through the real main.py code path (validate, startup line,
           create_engine, engine.run, broker close) with the synthetic market from
           tests/fakes.py in place of AngelBroker, on a simulated clock (a full day takes
           a few seconds). Optionally kill the process mid-day and restart it, the way a
           crash or a closed window would, to exercise crash recovery.
    smoke  run the real main.py / backtest.py scripts in a clean copy of the working tree
           (git ls-files, so no .env) and check they stop with the expected messages.

    python .claude/skills/run-bse-algo/driver.py day --strategy ORB --live --kill-at 10:40
    python .claude/skills/run-bse-algo/driver.py day SL_POINTS=40 TSL_MODE=off
    python .claude/skills/run-bse-algo/driver.py smoke

Exit code of `day` is 1 if the log shows an exception or a CRITICAL line, or (live mode)
the fake broker still holds a position or a working order after the day.
"""
import argparse, collections, datetime as dt, glob, logging, os, re, shutil, subprocess, sys, tempfile, types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
WARMUP_DAY, DAY = dt.date(2026, 11, 23), dt.date(2026, 11, 24)   # synthetic dates (labels only)
EXPIRY = dt.date(2026, 11, 26)
CRED_VARS = ("ANGEL_API_KEY", "ANGEL_CLIENT_ID", "ANGEL_PIN", "ANGEL_TOTP_SECRET")


class HardKill(BaseException):
    """Process death: not caught by the engine's `except Exception` retry loop."""


def hhmm(text):
    return dt.time.fromisoformat(text)


# ============================== day ==============================
def run_day(a):
    sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
    import config as cfg
    import backtest                      # only for parse_setting (KEY=VALUE -> typed value)
    import main as app
    from algo import common, engine as engine_mod
    from algo.broker import Broker
    from fakes import FakeMarket, OrderBookMixin

    overrides = {}
    for kv in a.settings:
        if "=" not in kv:
            sys.exit(f"expected KEY=VALUE, got {kv!r}")
        k, v = kv.split("=", 1)
        try:
            overrides[k] = backtest.parse_setting(k, v)
        except ValueError as e:
            sys.exit(str(e))
    cfg.override(**{**overrides, "STRATEGY": a.strategy, "PAPER_TRADE": not a.live,
                    "USE_WEBSOCKET": False})

    out = os.path.abspath(a.out or tempfile.mkdtemp(prefix="bse_algo_day_"))
    os.makedirs(out, exist_ok=True)
    for f in (cfg.TRADE_LOG, cfg.EVENT_LOG, cfg.STATE_FILE, cfg.SIGNAL_LOG):
        if os.path.exists(os.path.join(out, f)):
            os.remove(os.path.join(out, f))
    for f in glob.glob(os.path.join(out, cfg.LOG_DIR, "*.log")):
        os.remove(f)

    # ---- simulated clock (the program reads time only through algo.common)
    clock = {"t": dt.datetime.combine(DAY, hhmm(a.start))}
    epoch = dt.datetime(2000, 1, 1)
    kill = {"at": dt.datetime.combine(DAY, hhmm(a.kill_at)) if a.kill_at else None, "dying": False}

    def sleep(s):
        clock["t"] += dt.timedelta(seconds=max(s, 0.01))
        if kill["at"] and clock["t"] >= kill["at"]:
            kill["at"], kill["dying"] = None, True
            raise HardKill()

    common.now_ist = lambda: clock["t"]
    common.sleep = sleep
    # A killed process runs no cleanup: skip the square-off in Engine.run's `finally`
    # (the DAY_SUMMARY line it also writes is still logged, at the kill time).
    flatten = engine_mod.Engine.emergency_flatten
    engine_mod.Engine.emergency_flatten = lambda self: None if kill["dying"] else flatten(self)
    common.monotonic = lambda: (clock["t"] - epoch).total_seconds()
    if a.quiet:                           # keep the log file, drop the console copy
        make_logger = common._get_logger

        def quiet_logger():
            lg = make_logger()
            for h in [h for h in lg.handlers if type(h) is logging.StreamHandler]:
                lg.removeHandler(h)
            return lg
        common._get_logger = quiet_logger

    # ---- synthetic broker standing in for algo.angel_broker.AngelBroker
    class SyntheticBroker(OrderBookMixin, FakeMarket, Broker):
        expiry = EXPIRY

        def __init__(self):
            FakeMarket.__init__(self, [WARMUP_DAY, DAY], clock, seed=a.seed)
            self._book_init()
            self.closed = 0

        def start_feed(self):
            pass

        def close(self):
            self.closed += 1

    broker = SyntheticBroker()            # one broker for both runs: positions survive a kill
    fake_mod = types.ModuleType("algo.angel_broker")
    fake_mod.AngelBroker = lambda: broker
    sys.modules["algo.angel_broker"] = fake_mod
    app.check_credentials = lambda: None  # never read .env
    app.PROJECT_DIR = out                 # main.py chdirs here: logs/state/CSVs land in `out`

    try:
        app.main()
    except HardKill:
        kill["dying"] = False
        print(f"\n=== HARD KILL at {clock['t']:%H:%M:%S}: process gone, broker keeps its "
              f"orders/positions, {cfg.STATE_FILE} stays on disk ===")
        clock["t"] += dt.timedelta(minutes=a.down)
        print(f"=== RESTART at {clock['t']:%H:%M:%S} (python main.py again) ===\n")
        app.main()

    return report(cfg, out, broker, a.live)


def report(cfg, out, broker, live):
    import pandas as pd
    os.chdir(out)
    print("\n" + "=" * 78)
    bad = []
    if os.path.exists(cfg.TRADE_LOG):
        t = pd.read_csv(cfg.TRADE_LOG)
        pd.set_option("display.width", 200)
        print(t[["entry_time", "exit_time", "symbol", "qty", "entry", "exit", "initial_sl",
                 "final_sl", "target", "reason", "pnl"]].to_string(index=False))
        print(f"TRADES {len(t)}  P&L {t.pnl.sum():.2f}")
    else:
        print("TRADES 0")
    if os.path.exists(cfg.EVENT_LOG):
        ev = pd.read_csv(cfg.EVENT_LOG)
        print("EVENTS " + "  ".join(f"{k}={v}" for k, v in ev.event.value_counts().sort_index().items()))
    errors = collections.Counter()      # exception / CRITICAL text -> count, in log order
    for path in glob.glob(os.path.join(cfg.LOG_DIR, "*.log")):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip()
                if re.match(r"[\w.]+(Error|Exception|Interrupt)(:|$)", line) or "CRITICAL" in line:
                    errors[re.sub(r"^\d\d:\d\d:\d\d ", "", line)] += 1
                elif "Resuming open trade" in line or "ENTRY_RECOVERED" in line or "pending entry" in line:
                    print("RECOVERY", line[:160])
    bad += [f"{text}   (x{n})" for text, n in errors.items()]
    if live:
        open_pos = {s: q for s, q in broker.positions.items() if q}
        working = [oid for oid, o in broker.orders.items() if o["status"] in ("open", "trigger pending")]
        print(f"BROKER {len(broker.orders)} orders, open positions {open_pos or 'none'}, "
              f"working orders {working or 'none'}")
        if open_pos or working:
            bad.append("broker not flat after the day")
    print(f"BROKER close() calls: {broker.closed}")
    print(f"OUTPUT {out}  (events, trades, state, logs/)")
    for line in bad:
        print("PROBLEM", line)
    print("RESULT", "FAIL" if bad else "OK")
    return 1 if bad else 0


# ============================== smoke ==============================
SMOKE = [
    (["main.py"], "Missing credentials"),
    (["backtest.py", "STRATEGY=ORBX"], "Invalid settings"),
    (["backtest.py", "ENTRY_CUTOFF=25:99"], "must be a time like 14:45"),
    (["backtest.py", "SL_POINTS=True"], "SL_POINTS must be like"),
    (["backtest.py", "2026-11-30", "2026-12-04"], "Missing credentials"),
]


SKIP_DIRS = {".git", "venv", ".venv", "__pycache__", ".pytest_cache", "logs",
             "backtest_cache", "backtest_results"}


def project_files():
    """Tracked + untracked-not-ignored files (the working tree as a PR would have it); without
    git (a ZIP download) every file except the run-time ones."""
    r = subprocess.run(["git", "-C", ROOT, "ls-files", "-z", "-co", "--exclude-standard"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        return [f for f in r.stdout.split("\0") if f]
    files = []
    for d, dirs, names in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        files += [os.path.relpath(os.path.join(d, n), ROOT) for n in names
                  if n != ".env" and not re.match(r"(events|trades|algo_state).*\.(csv|json|tmp)$|confluence_signals\.csv$", n)]
    return files


def clean_copy(dest):
    for rel in project_files():
        if os.path.basename(rel) == ".env" or not os.path.isfile(os.path.join(ROOT, rel)):
            continue
        os.makedirs(os.path.join(dest, os.path.dirname(rel)), exist_ok=True)
        shutil.copy2(os.path.join(ROOT, rel), os.path.join(dest, rel))


def run_smoke(a):
    work = tempfile.mkdtemp(prefix="bse_algo_smoke_")
    clean_copy(work)
    env = {k: v for k, v in os.environ.items() if k not in CRED_VARS}
    failed = 0
    for args, expect in SMOKE:
        r = subprocess.run([sys.executable] + args, cwd=work, env=env, capture_output=True,
                           text=True, timeout=120)
        text = (r.stdout + r.stderr).strip()
        ok = r.returncode == 1 and expect in text
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  python {' '.join(args)}  -> exit {r.returncode}: "
              f"{text.splitlines()[-1] if text else ''}")
    shutil.rmtree(work, ignore_errors=True)
    print("RESULT", "FAIL" if failed else "OK")
    return 1 if failed else 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("day", help="one synthetic trading day through main.py")
    d.add_argument("--strategy", default="CONFLUENCE", choices=["CONFLUENCE", "ORB"])
    d.add_argument("--live", action="store_true", help="PAPER_TRADE=False against the fake order book")
    d.add_argument("--seed", type=int, default=11, help="synthetic market seed (default 11)")
    d.add_argument("--start", default="09:05", help="simulated start time (default 09:05)")
    d.add_argument("--kill-at", help="HH:MM: kill the process here, then restart it")
    d.add_argument("--down", type=int, default=2, help="minutes between kill and restart")
    d.add_argument("--out", help="output dir (default: a new temp dir)")
    d.add_argument("-q", "--quiet", action="store_true", help="no log on the console (still in OUT/logs)")
    d.add_argument("settings", nargs="*", help="config overrides KEY=VALUE, as for backtest.py")
    sub.add_parser("smoke", help="entry-point checks in a clean copy without .env")
    a = p.parse_args()
    sys.exit(run_day(a) if a.cmd == "day" else run_smoke(a))


if __name__ == "__main__":
    main()
