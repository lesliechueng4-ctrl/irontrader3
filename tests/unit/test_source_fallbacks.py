"""数据源失败时的降级：资讯非预期内容、东财连接中断、休市日涨停池为 0。"""

import json
from datetime import date, datetime
from http.client import RemoteDisconnected

import pandas as pd
import pytest

import data_fetcher as data_fetcher_module
import market_routes as routes
import market_sentiment
from market_clock import compact_date
from data_fetcher import DataFetcher
from data_source_client import SourceResult
from market_sentiment import MarketSentimentAnalyzer
from news_catalyst import NewsFetcher, TZ


class _Resp:
    def __init__(self, text: str):
        self.text = text
        self.content = text.encode("gbk")


def _result(text: str = "", ok: bool = True, error: str = ""):
    return SourceResult(source="test", ok=ok, response=_Resp(text) if ok else None, error=error)


class _Client:
    def __init__(self, by_source):
        self.by_source = by_source
        self.calls = []

    def get(self, source, url, **kwargs):
        self.calls.append(source)
        item = self.by_source[source]
        return item() if callable(item) else item


SINA_HTML = """
<div class="datelist"><ul>
&nbsp;&nbsp;&nbsp;&nbsp;2026-09-30&nbsp;10:01&nbsp;&nbsp;<a target='_blank' href='https://finance.sina.com.cn/a/1'>测试股份：签订重大销售合同</a>
&nbsp;&nbsp;&nbsp;&nbsp;2026-09-30&nbsp;10:02&nbsp;&nbsp;<a target='_blank' href='https://finance.sina.com.cn/a/2'>无关公司股价大涨</a>
</ul></div>
"""
UNEXPECTED = 'cb({"result":{"passportWeb":[{"alias":"达利食品"}]}})'


def test_news_unexpected_content_uses_sina_backup():
    client = _Client({
        "eastmoney": _result(UNEXPECTED),
        "sina": _result(SINA_HTML),
    })
    items = NewsFetcher(client=client).news("600001", "测试股份", date(2026, 9, 1))
    assert client.calls == ["eastmoney", "sina"]
    assert len(items) == 1
    assert items[0]["title"].startswith("测试股份")
    assert items[0]["source"] == "news"
    assert items[0]["type"] == "big_contract"


def test_news_backup_failure_is_not_a_card_error(monkeypatch):
    """备用源也没有时，接口返回可渲染的降级结果，而不是 503。"""
    import news_routes
    from news_catalyst import NewsCatalystService

    class Boom(NewsFetcher):
        def announcements(self, code, since):
            raise RuntimeError("资讯接口返回了非预期内容")

        def news(self, code, name, since):
            raise RuntimeError("新浪资讯接口请求失败")

    service = NewsCatalystService(fetcher=Boom(client=_Client({})), clock=lambda: datetime(2026, 9, 30, 20, 0, tzinfo=TZ))
    news_routes.set_service(service)
    try:
        from flask import Flask
        app = Flask(__name__)
        app.register_blueprint(news_routes.news_bp)
        resp = app.test_client().get("/api/news/600009?name=x")
    finally:
        news_routes.set_service(None)
    body = resp.get_json()
    assert resp.status_code == 200 and body["success"] is True
    assert body["data"]["degraded"] is True and body["data"]["events"] == []


def _fetcher(tmp_path, monkeypatch):
    monkeypatch.setenv("IRONTRADER_DATA_DIR", str(tmp_path))
    return DataFetcher()


def test_sector_money_skips_eastmoney_when_circuit_is_open(tmp_path, monkeypatch):
    fetcher = _fetcher(tmp_path, monkeypatch)
    fetcher.source_client.note_source_down("eastmoney", "RemoteDisconnected: closed")
    calls = {"eastmoney": 0, "ths": 0}

    def boom():
        calls["eastmoney"] += 1
        raise AssertionError("eastmoney should be skipped while the circuit is open")

    frame = pd.DataFrame({"行业": ["电力"], "净额": [1.5], "净占比": [2.0]})

    def ths(symbol="即时"):
        calls["ths"] += 1
        return frame

    monkeypatch.setattr(data_fetcher_module.ak, "stock_sector_fund_flow_rank", boom)
    monkeypatch.setattr(data_fetcher_module.ak, "stock_fund_flow_industry", ths)

    result = fetcher.get_sector_money_flow_map(force_refresh=True)
    assert calls == {"eastmoney": 0, "ths": 1}
    assert result["电力"]["source"] == "ths_industry"
    assert fetcher.source_client.is_circuit_open("eastmoney")


def test_sector_money_opens_shared_circuit_after_one_disconnect(tmp_path, monkeypatch):
    fetcher = _fetcher(tmp_path, monkeypatch)
    calls = {"eastmoney": 0}

    def boom(*args, **kwargs):
        calls["eastmoney"] += 1
        raise RemoteDisconnected("Remote end closed connection without response")

    frame = pd.DataFrame({"行业": ["电力"], "净额": [1.5], "净占比": [2.0]})
    monkeypatch.setattr(data_fetcher_module.ak, "stock_sector_fund_flow_rank", boom)
    monkeypatch.setattr(data_fetcher_module.ak, "stock_fund_flow_industry", lambda symbol="即时": frame)

    fetcher.get_sector_money_flow_map(force_refresh=True)
    fetcher.get_sector_money_flow_map(force_refresh=True)
    assert calls["eastmoney"] == 1
    assert fetcher.source_client.is_circuit_open("eastmoney")


def test_sector_money_uses_ths_when_eastmoney_disconnects(tmp_path, monkeypatch):
    fetcher = _fetcher(tmp_path, monkeypatch)

    def boom():
        raise RemoteDisconnected("Remote end closed connection without response")

    frame = pd.DataFrame({"行业": ["电力"], "净额": [1.5], "净占比": [2.0]})
    monkeypatch.setattr(data_fetcher_module.ak, "stock_sector_fund_flow_rank", boom)
    monkeypatch.setattr(data_fetcher_module.ak, "stock_fund_flow_industry", lambda symbol="即时": frame)

    result = fetcher.get_sector_money_flow_map(force_refresh=True)
    assert result["电力"]["net_inflow"] == pytest.approx(1.5 * 100_000_000)
    assert fetcher.sector_money_flow_meta["source"] == "ths_industry"
    assert fetcher.sector_money_flow_meta["stale"] is False


def test_sector_money_uses_stale_cache_when_both_sources_disconnect(tmp_path, monkeypatch):
    fetcher = _fetcher(tmp_path, monkeypatch)
    cached = {
        "电力": {
            "sector": "电力", "rank": 1, "net_inflow": 10.0, "net_inflow_pct": 1.0,
            "amount": 1.0, "source": "eastmoney_industry",
        }
    }
    fetcher._set_cache("sector_money_flow", cached)
    fetcher.cache_manager.memory_cache["sector_money_flow"] = (cached, 0.0)

    def boom(*args, **kwargs):
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(data_fetcher_module.ak, "stock_sector_fund_flow_rank", boom)
    monkeypatch.setattr(data_fetcher_module.ak, "stock_fund_flow_industry", boom)

    result = fetcher.get_sector_money_flow_map(force_refresh=True)
    assert result["电力"]["net_inflow"] == 10.0
    assert fetcher.sector_money_flow_meta["stale"] is True
    assert fetcher.sector_money_flow_meta["source"] == "cache"


def test_breadth_uses_cached_counts_when_eastmoney_disconnects(tmp_path, monkeypatch):
    market_sentiment._BREADTH_CACHE.update(at=0.0, value=None, stale=False)
    fetcher = _fetcher(tmp_path, monkeypatch)
    fetcher._set_cache("market_breadth", {
        "up": 3100, "down": 2200, "total": 5400, "source": "sina", "as_of": "2026-12-11 15:00:00",
    })
    fetcher.cache_manager.memory_cache["market_breadth"] = (
        {"up": 3100, "down": 2200, "total": 5400, "source": "sina", "as_of": "2026-12-11 15:00:00"},
        0.0,
    )
    analyzer = MarketSentimentAnalyzer(fetcher)

    def boom():
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(analyzer, "_breadth_from_eastmoney", boom)
    monkeypatch.setattr(analyzer, "_breadth_from_sina", lambda: None)
    try:
        assert analyzer._get_market_breadth() == (3100, 2200, 5400)
        assert analyzer.breadth_meta["stale"] is True
        assert analyzer.breadth_meta["source"] == "cache"
    finally:
        market_sentiment._BREADTH_CACHE.update(at=0.0, value=None, stale=False)


def test_closed_day_empty_pool_uses_previous_snapshot_and_hotzt_is_ok(tmp_path, monkeypatch):
    fetcher = _fetcher(tmp_path, monkeypatch)
    snap = {
        "date": "20261211",
        "as_of": "2026-12-11 15:00:00",
        "rows": [{
            "code": "603232", "name": "格尔软件", "price": 23.05, "change_pct": 10.0,
            "seal_amount": 1000, "first_limit_time": "09:31:00", "limit_count": 1,
            "turnover_rate": 5, "sector": "软件开发", "board_type": "main",
            "limit_up_threshold": 9.5, "break_count": 0, "last_limit_time": "09:31:00",
        }],
    }
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "zt_pool_20261211.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    (cache_dir / "zt_pool_20261213.json").write_text(
        json.dumps({"date": "20261213", "as_of": "2026-12-13 23:22:00", "rows": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(data_fetcher_module.ak, "stock_zt_pool_em", lambda date: pd.DataFrame())

    rows = fetcher.get_limit_up_pool(force_refresh=True)
    assert [row["code"] for row in rows] == ["603232"]
    assert fetcher.limit_up_pool_meta["stale"] is True
    assert fetcher.limit_up_pool_meta["source"] == "snapshot"
    assert str(fetcher.limit_up_pool_meta["as_of"]).startswith("2026-12-11")
    assert "2026-12-11" in fetcher.limit_up_pool_meta["notice"]
    # 降级结果不能写成「今天」的快照。测试预先放了一份空的 20261213，今天若正好是这天，文件仍应是空行。
    today = compact_date()
    today_path = cache_dir / f"zt_pool_{today}.json"
    if today_path.exists():
        assert json.loads(today_path.read_text(encoding="utf-8")).get("rows") == []
    else:
        assert not today_path.exists()

    import app as app_module
    previous = routes.data_fetcher
    routes.data_fetcher = fetcher
    try:
        response = app_module.app.test_client().get("/api/hotzt")
        body = response.get_json()
    finally:
        routes.data_fetcher = previous
    assert response.status_code == 200 and body["success"] is True
    assert body["data"][0]["code"] == "603232"
    assert body["meta"]["stale"] is True
    assert "2026-12-11" in body["meta"]["notice"]
