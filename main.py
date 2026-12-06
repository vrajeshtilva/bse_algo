"""
Live / paper trading. Start before 9:15 IST on a trading day:

    python main.py

Settings: config.py (PAPER_TRADE = True sends no orders). Credentials: .env (copy
.env.example). The static IP must be registered with Angel One for live orders.
"""
import os
import sys

import config as cfg
from algo import PROJECT_DIR
from algo.common import log
from algo.credentials import check_credentials
from algo.strategies import create_engine


def main():
    os.chdir(PROJECT_DIR)                      # logs and state files next to the code
    try:
        cfg.validate()
    except ValueError as e:
        sys.exit(str(e))
    check_credentials()
    from algo.angel_broker import AngelBroker  # needs smartapi-python

    b = AngelBroker()
    try:
        b.start_feed()
        engine = create_engine(b)
        log(f"Expiry {b.expiry} | lot size {b.lot_size} x {cfg.LOTS} lot(s) = {engine.qty} qty"
            f" | strategy {engine.name} ({cfg.CANDLE_MINUTES}-min) | max {engine.max_trades}"
            f" trades/day | PAPER_TRADE={cfg.PAPER_TRADE}")
        engine.run()
    finally:
        b.close()


if __name__ == "__main__":
    main()
