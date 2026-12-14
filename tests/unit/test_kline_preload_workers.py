"""K 线预加载并发：默认 4，环境变量可改小，不超过 4。"""

from low_buy_engine import kline_preload_workers


def test_kline_preload_default_workers_is_4(monkeypatch):
    monkeypatch.delenv("LOWBUY_KLINE_PRELOAD_WORKERS", raising=False)
    assert kline_preload_workers(40) == 4


def test_kline_preload_workers_env_can_lower_but_not_exceed_4(monkeypatch):
    monkeypatch.setenv("LOWBUY_KLINE_PRELOAD_WORKERS", "1")
    assert kline_preload_workers(40) == 1
    monkeypatch.setenv("LOWBUY_KLINE_PRELOAD_WORKERS", "8")
    assert kline_preload_workers(40) == 4
    monkeypatch.setenv("LOWBUY_KLINE_PRELOAD_WORKERS", "nope")
    assert kline_preload_workers(40) == 4
