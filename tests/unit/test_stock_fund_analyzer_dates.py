from datetime import date, datetime
import pandas as pd

import stock_fund_analyzer as sfa
from market_clock import TZ
from stock_fund_analyzer import StockFundAnalyzer


class _DummyFetcher:
    def __init__(self):
        self.store = {}

    def _get_cache(self, key):
        return self.store.get(key)

    def _set_cache(self, key, val):
        self.store[key] = val


def test_lhb_dates_skip_today_before_17_and_weekends(monkeypatch):
    fetcher = _DummyFetcher()
    analyzer = StockFundAnalyzer(fetcher)

    # 2026-12-14 周一 15:10（17:00 前）：不查周一，且跳过周日/周六，从周五往前取 5 个交易日
    monkeypatch.setattr(sfa, "_market_now", lambda: datetime(2026, 12, 14, 15, 10, tzinfo=TZ))
    dates = analyzer._lhb_dates()
    assert dates[0] == date(2026, 12, 11)
    assert all(d.weekday() < 5 for d in dates)
    assert len(dates) == 5

    # 2026-12-14 周一 17:30（17:00 后）：包含今天
    monkeypatch.setattr(sfa, "_market_now", lambda: datetime(2026, 12, 14, 17, 30, tzinfo=TZ))
    dates_after = analyzer._lhb_dates()
    assert dates_after[0] == date(2026, 12, 14)


def test_lhb_network_error_records_short_miss_not_day_long_empty(monkeypatch):
    fetcher = _DummyFetcher()
    analyzer = StockFundAnalyzer(fetcher)
    monkeypatch.setattr(sfa, "_market_now", lambda: datetime(2026, 12, 16, 14, 0, tzinfo=TZ))

    calls = []

    def boom(start_date, end_date):
        calls.append(start_date)
        raise RuntimeError("NoneType is not subscriptable")

    monkeypatch.setattr(sfa.ak, "stock_lhb_detail_em", boom)

    res = analyzer._get_dragon_tiger("000001")
    assert res["has_data"] is False
    # 不应把失败写入 lhb_detail_*（1天TTL），只写 lhb_miss_*（默认 60s）
    assert not any(k.startswith("lhb_detail_") for k in fetcher.store)
    assert any(k.startswith("lhb_miss_") for k in fetcher.store)

    # 短时间内第二只股票复用 miss 标记，不再重复打爆接口
    calls_before = len(calls)
    analyzer._get_dragon_tiger("000002")
    assert len(calls) == calls_before


def test_margin_queries_previous_trading_day_not_today(monkeypatch):
    fetcher = _DummyFetcher()
    analyzer = StockFundAnalyzer(fetcher)
    monkeypatch.setattr(
        sfa,
        "_recent_trading_days",
        lambda count, include_today=False, **kw: [date(2026, 12, 15), date(2026, 12, 12)],
    )

    queried = []

    def fake_sse(date):
        queried.append(date)
        return pd.DataFrame({"证券代码": ["600519"], "融资余额": [123456.0]})

    monkeypatch.setattr(sfa.ak, "stock_margin_detail_sse", fake_sse)

    res = analyzer._get_margin_data("600519")
    assert queried == ["20261215"]
    assert res["has_data"] is True
    assert res["margin_balance"] == 123456.0
