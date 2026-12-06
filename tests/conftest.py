import datetime as dt

import pytest

import config as cfg
from algo import common
from fakes import FakeMarket, OrderBookMixin
from algo.broker import Broker

WARMUP_DAY, DAY = dt.date(2026, 11, 23), dt.date(2026, 11, 24)


class FakeBroker(OrderBookMixin, FakeMarket, Broker):
    """Synthetic market + live order book behind the real Broker interface."""
    def __init__(self, days, clock, **kw):
        FakeMarket.__init__(self, days, clock, **kw)
        self._book_init()


@pytest.fixture(scope="session", autouse=True)
def _log_dir(tmp_path_factory):
    cfg.LOG_DIR = str(tmp_path_factory.mktemp("logs"))


@pytest.fixture(autouse=True)
def restore_config():
    """Every test starts from config.py as written (plus the session log dir)."""
    saved = {k: v for k, v in vars(cfg).items() if k.isupper()}
    auto = dict(cfg._AUTO)
    yield
    for k, v in saved.items():
        setattr(cfg, k, v)
    cfg._AUTO.clear()
    cfg._AUTO.update(auto)


@pytest.fixture
def clock(monkeypatch, tmp_path):
    """Simulated IST clock driving now_ist / sleep / monotonic; files go to tmp_path."""
    c = {"t": dt.datetime.combine(DAY, dt.time(9, 10))}
    epoch = dt.datetime(2000, 1, 1)
    monkeypatch.setattr(common, "now_ist", lambda: c["t"])
    monkeypatch.setattr(common, "sleep",
                        lambda s: c.__setitem__("t", c["t"] + dt.timedelta(seconds=max(s, 0.01))))
    monkeypatch.setattr(common, "monotonic", lambda: (c["t"] - epoch).total_seconds())
    monkeypatch.chdir(tmp_path)
    return c


@pytest.fixture
def broker(clock):
    return FakeBroker([WARMUP_DAY, DAY], clock, seed=11)
