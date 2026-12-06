"""
Strategies, each an Engine subclass: pick one with config.STRATEGY.

To add a strategy: subclass algo.engine.Engine in a new module here, register it in
STRATEGIES, and add its default candle length to config._STRATEGY_CANDLE_MINUTES.
"""
import config as cfg
from algo.broker import Broker
from algo.engine import Engine
from algo.strategies.confluence import ConfluenceStrategy
from algo.strategies.orb import OrbStrategy

STRATEGIES = {"CONFLUENCE": ConfluenceStrategy, "ORB": OrbStrategy}


def create_engine(b: Broker) -> Engine:
    """The engine for config.STRATEGY, trading through broker b."""
    try:
        cls = STRATEGIES[cfg.STRATEGY]
    except KeyError:
        raise ValueError(f"unknown STRATEGY {cfg.STRATEGY!r}; use one of {', '.join(STRATEGIES)}")
    return cls(b)
