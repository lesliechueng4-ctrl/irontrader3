"""今日作战台（/api/today-workbench）落盘快照与冷启动秒开单元测试。"""

from datetime import datetime
import json
import threading
import time
from unittest.mock import patch

import app as app_module
import market_routes as routes
from workbench_service import apply_candidate_risk_precheck, build_today_workbench


SH_TZ = routes._SHANGHAI_TZ


def _emotion(as_of="2026-08-12 15:05:00", **overrides):
    base = {
        "score": 72,
        "level": "分歧",
        "confidence": 1.0,
        "as_of": as_of,
        "data_as_of": as_of,
        "cached": False,
        "stale": False,
        "degraded": False,
        "position": {
            "level": "分歧",
            "action": "半仓标准",
            "max_total_position": 0.5,
            "max_single_position": 0.15,
            "can_open": True,
        },
    }
    base.update(overrides)
    return base


def _stock(code="000001", name="龙头甲", **overrides):
    base = {
        "code": code,
        "name": name,
        "role": "龙头",
        "limit_count": 2,
        "divergence": "分歧",
        "cross": "昨弱今强",
        "buy_hint": True,
        "sell_alert": "",
        "first_limit_time": "10:15:00",
        "turnover_rate": 8.5,
    }
    base.update(overrides)
    return base


def _ladder(stocks, as_of="2026-08-12 15:05:00", **overrides):
    base = {
        "as_of": as_of,
        "data_as_of": as_of,
        "data_stale": False,
        "cached": False,
        "spirit": {"cycle": "中", "buy_hint_reliable": True},
        "sectors": [{"sector": "测试主线", "stocks": stocks}],
    }
    base.update(overrides)
    return base


def _ready_workbench(generated_dt, code="000001", name="龙头甲", stock_overrides=None):
    as_of = generated_dt.strftime("%Y-%m-%d %H:%M:%S")
    s = _stock(code=code, name=name, **(stock_overrides or {}))
    base = build_today_workbench(
        _emotion(as_of=as_of),
        _ladder([s], as_of=as_of),
        generated_at=generated_dt,
        trading_day_checker=lambda _d: True,
        market_state={"can_trade": True, "state": "主升浪", "state_type": "进攻态"},
    )
    checked = apply_candidate_risk_precheck(
        base,
        {
            code: {
                "stock_code": code,
                "decision": "低吸",
                "veto_triggered": False,
                "total_score": 78,
                "timestamp": as_of,
            }
        },
    )
    checked["errors"] = {}
    return checked


def test_pytest_disables_default_disk_cache_by_default(tmp_path, monkeypatch):
    """pytest 下未显式指定路径时默认不读写项目真实 cache/today_workbench.json；生产环境走 cache_dir。"""
    assert routes._workbench_disk_cache_path() is None

    fake_df = type("FakeDF", (), {"cache_manager": type("CM", (), {"cache_dir": str(tmp_path)})()})()
    monkeypatch.setattr(routes, "data_fetcher", fake_df)
    with patch.dict("sys.modules"):
        routes.sys.modules.pop("pytest", None)
        resolved = routes._workbench_disk_cache_path()
    assert resolved == tmp_path / "today_workbench.json"


def test_after_close_restart_restores_same_session_from_disk_without_rebuilding(tmp_path, monkeypatch):
    """收盘后同 session_key 重启（清空内存缓存）直接从落盘 JSON 秒回，不触发慢构建，并按当前时间刷新执行闸。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)

    t_save = datetime(2026, 8, 12, 15, 10, 0, tzinfo=SH_TZ)
    t_restart = datetime(2026, 8, 12, 20, 30, 0, tzinfo=SH_TZ)
    client = app_module.app.test_client()

    monkeypatch.setattr(routes, "_workbench_now", lambda: t_save)
    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(t_save, code="000001", name="收盘龙头"),
    ) as build_mock:
        resp1 = client.get("/api/today-workbench")
        body1 = resp1.get_json()

    assert resp1.status_code == 200
    assert body1["success"] is True
    assert body1["meta"]["cached"] is False
    assert body1["meta"]["stale"] is False
    assert build_mock.call_count == 1
    assert disk_file.is_file()

    saved_payload = json.loads(disk_file.read_text(encoding="utf-8"))
    assert saved_payload["session_key"] == "2026-08-12:review_closed"
    assert saved_payload["trade_date"] == "2026-08-12"
    assert isinstance(saved_payload["saved_at"], float)

    # 模拟重启：清空内存 SingleFlightCache，时间推进到当晚 20:30
    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: t_restart)

    with patch.object(
        routes,
        "_build_today_workbench_result",
        side_effect=AssertionError("收盘后命中落盘快照不应重新触发慢构建"),
    ):
        resp2 = client.get("/api/today-workbench")
        body2 = resp2.get_json()

    assert resp2.status_code == 200
    assert body2["meta"]["cached"] is True
    assert body2["meta"]["stale"] is False
    assert body2["meta"]["as_of"] == "2026-08-12 15:10:00"
    assert [c["code"] for c in body2["data"]["primary"]] == ["000001"]
    assert body2["data"]["execution"]["mode"] == "review"
    assert body2["data"]["execution"]["checked_at"] == "2026-08-12 20:30:00"
    assert body2["data"]["executable"] is False
    # 且已重新加载回内存缓存
    assert routes._get_today_workbench_cache("2026-08-12:review_closed") is not None


def test_weekend_restart_reuses_friday_final_close_snapshot(tmp_path, monkeypatch):
    """周五收盘后落盘的最终快照在周末重启时同样直接命中，不重拉上游。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)

    fri_close = datetime(2026, 8, 14, 15, 10, 0, tzinfo=SH_TZ)
    sat_morning = datetime(2026, 8, 15, 10, 0, 0, tzinfo=SH_TZ)
    client = app_module.app.test_client()

    monkeypatch.setattr(routes, "_workbench_now", lambda: fri_close)
    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(fri_close, code="600519", name="周五主线"),
    ):
        assert client.get("/api/today-workbench").status_code == 200

    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: sat_morning)

    with patch.object(
        routes,
        "_build_today_workbench_result",
        side_effect=AssertionError("周末不应重建已收盘的最终快照"),
    ):
        resp = client.get("/api/today-workbench")
        body = resp.get_json()

    assert resp.status_code == 200
    assert body["meta"]["cached"] is True
    assert body["meta"]["stale"] is False
    assert [c["code"] for c in body["data"]["primary"]] == ["600519"]
    assert body["data"]["execution"]["checked_at"] == "2026-08-15 10:00:00"
    assert "非A股工作日" in body["data"]["execution"]["blockers"]


def test_intraday_cold_start_serves_stale_snapshot_immediately_and_refreshes_in_background(
    tmp_path, monkeypatch
):
    """盘中内存未命中但有近期落盘快照时：秒回 stale 快照（现算执行闸）+ 单飞后台刷新，刷新完自动切到最新结果。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)
    client = app_module.app.test_client()

    t_initial = datetime(2026, 8, 12, 10, 0, 0, tzinfo=SH_TZ)
    t_cold_start = datetime(2026, 8, 12, 10, 5, 0, tzinfo=SH_TZ)  # 5 分钟后（> 180s TTL，< 30min）

    monkeypatch.setattr(routes, "_workbench_now", lambda: t_initial)
    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(t_initial, code="000001", name="旧候选"),
    ):
        assert client.get("/api/today-workbench").status_code == 200

    # 模拟盘中重启：内存清空
    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: t_cold_start)

    bg_started = threading.Event()
    bg_release = threading.Event()
    build_calls = 0
    calls_lock = threading.Lock()

    def slow_fresh_build(refresh=False):
        nonlocal build_calls
        with calls_lock:
            build_calls += 1
        bg_started.set()
        bg_release.wait(timeout=5.0)
        return _ready_workbench(t_cold_start, code="000002", name="新候选")

    with patch.object(routes, "_build_today_workbench_result", side_effect=slow_fresh_build):
        t0 = time.monotonic()
        resp_stale1 = client.get("/api/today-workbench")
        elapsed = time.monotonic() - t0
        body_stale1 = resp_stale1.get_json()

        # 必须毫秒级秒回，不等后台慢构建
        assert elapsed < 1.0
        assert bg_started.wait(timeout=2.0)
        assert body_stale1["meta"] == {
            "cached": True,
            "stale": True,
            "as_of": "2026-08-12 10:00:00",
        }
        assert [c["code"] for c in body_stale1["data"]["primary"]] == ["000001"]
        # 执行闸按当前时刻 10:05 重新计算，且 stale 快照不允许直接执行
        assert body_stale1["data"]["execution"]["checked_at"] == "2026-08-12 10:05:00"
        assert body_stale1["data"]["executable"] is False
        assert "情绪数据陈旧" in body_stale1["data"]["execution"]["blockers"]

        # 后台刷新尚未完成期间再来第二个请求：同样秒回，且单飞不重复启动构建
        resp_stale2 = client.get("/api/today-workbench")
        assert resp_stale2.get_json()["meta"]["stale"] is True
        assert build_calls == 1

        # 放行后台构建并等待完成
        bg_release.set()
        routes._wait_workbench_background_refresh(timeout=3.0)

        # 下一次请求直接命中后台刷新完成的新结果
        resp_fresh = client.get("/api/today-workbench")
        body_fresh = resp_fresh.get_json()

    assert build_calls == 1
    assert body_fresh["meta"] == {
        "cached": True,
        "stale": False,
        "as_of": "2026-08-12 10:05:00",
    }
    assert [c["code"] for c in body_fresh["data"]["primary"]] == ["000002"]
    assert body_fresh["data"]["executable"] is True


def test_cross_phase_lunch_to_live_pm_demotes_unbuyable_stock_from_primary(tmp_path, monkeypatch):
    """午休复盘阶段保存的一字板候选，下午开盘冷启动秒回时必须按盘中口径剔出优先关注。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)
    client = app_module.app.test_client()

    t_lunch = datetime(2026, 8, 12, 12, 0, 0, tzinfo=SH_TZ)
    t_pm = datetime(2026, 8, 12, 13, 2, 0, tzinfo=SH_TZ)

    # 午休复盘阶段：一字板（buyable=False）允许在 primary 中供研究
    lunch_wb = _ready_workbench(
        t_lunch,
        code="000001",
        name="一字龙头",
        stock_overrides={"first_limit_time": "09:25:00", "turnover_rate": 0.4},
    )
    assert [c["code"] for c in lunch_wb["primary"]] == ["000001"]
    assert lunch_wb["primary"][0]["buyable"] is False

    monkeypatch.setattr(routes, "_workbench_now", lambda: t_lunch)
    with patch.object(routes, "_build_today_workbench_result", return_value=lunch_wb):
        assert client.get("/api/today-workbench").status_code == 200

    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: t_pm)

    bg_release = threading.Event()

    def slow_pm_build(refresh=False):
        bg_release.wait(timeout=5.0)
        return _ready_workbench(t_pm, code="000003", name="下午换手龙")

    with patch.object(routes, "_build_today_workbench_result", side_effect=slow_pm_build):
        resp = client.get("/api/today-workbench")
        body = resp.get_json()
        bg_release.set()
        routes._wait_workbench_background_refresh(timeout=3.0)

    assert body["meta"]["stale"] is True
    assert body["data"]["execution"]["mode"] == "live"
    assert body["data"]["primary"] == []
    assert body["data"]["watch"][0]["code"] == "000001"
    assert any("一字板" in b for b in body["data"]["watch"][0]["blockers"])


def test_force_refresh_ignores_disk_snapshot_and_overwrites_disk_file(tmp_path, monkeypatch):
    """refresh=1 强制重建会跳过内存与旧落盘快照，并用新结果覆盖更新落盘文件。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)
    client = app_module.app.test_client()

    t1 = datetime(2026, 8, 12, 15, 10, 0, tzinfo=SH_TZ)
    t2 = datetime(2026, 8, 12, 15, 25, 0, tzinfo=SH_TZ)

    monkeypatch.setattr(routes, "_workbench_now", lambda: t1)
    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(t1, code="000001", name="旧主选"),
    ):
        assert client.get("/api/today-workbench").status_code == 200

    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: t2)
    refresh_flags = []

    def rebuild(refresh=False):
        refresh_flags.append(refresh)
        return _ready_workbench(t2, code="000009", name="强制刷新主选")

    with patch.object(routes, "_build_today_workbench_result", side_effect=rebuild):
        resp = client.get("/api/today-workbench?refresh=1")
        body = resp.get_json()

    assert resp.status_code == 200
    assert refresh_flags == [True]
    assert body["meta"]["cached"] is False
    assert body["meta"]["stale"] is False
    assert [c["code"] for c in body["data"]["primary"]] == ["000009"]

    persisted = json.loads(disk_file.read_text(encoding="utf-8"))
    assert persisted["saved_at"] == t2.timestamp()
    assert [c["code"] for c in persisted["data"]["primary"]] == ["000009"]


def test_degraded_or_errored_or_pending_results_never_overwrite_good_disk_snapshot(
    tmp_path, monkeypatch
):
    """degraded、含 errors 或 deep_precheck.pending 的结果不会覆盖磁盘上已有的健康快照。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)
    client = app_module.app.test_client()

    t_good = datetime(2026, 8, 12, 10, 0, 0, tzinfo=SH_TZ)
    monkeypatch.setattr(routes, "_workbench_now", lambda: t_good)
    good_wb = _ready_workbench(t_good, code="000001", name="健康快照")

    with patch.object(routes, "_build_today_workbench_result", return_value=good_wb):
        assert client.get("/api/today-workbench").status_code == 200

    good_disk_raw = json.loads(disk_file.read_text(encoding="utf-8"))
    assert [c["code"] for c in good_disk_raw["data"]["primary"]] == ["000001"]

    bad_variants = [
        {**good_wb, "status": "degraded", "primary": []},
        {**good_wb, "errors": {"ladder": "上游超时"}, "primary": []},
        {**good_wb, "deep_precheck": {"reviewed": 0, "passed": 0, "excluded": 0, "errors": 0, "pending": True}},
    ]

    for idx, bad_wb in enumerate(bad_variants, start=1):
        t_bad = datetime(2026, 8, 12, 10, 10 + idx, 0, tzinfo=SH_TZ)
        monkeypatch.setattr(routes, "_workbench_now", lambda: t_bad)
        with patch.object(routes, "_build_today_workbench_result", return_value=bad_wb):
            resp = client.get("/api/today-workbench?refresh=1")
            assert resp.status_code == 200

        after_raw = json.loads(disk_file.read_text(encoding="utf-8"))
        assert after_raw["saved_at"] == t_good.timestamp()
        assert [c["code"] for c in after_raw["data"]["primary"]] == ["000001"]


def test_too_old_or_yesterday_disk_snapshot_is_not_served_in_live_session(tmp_path, monkeypatch):
    """盘中同阶段超过 30 分钟或跨交易日的旧快照不能冒充今日盘中数据，必须同步重新构建。"""
    disk_file = tmp_path / "today_workbench.json"
    monkeypatch.setattr(routes, "_WORKBENCH_DISK_CACHE_PATH", disk_file)
    client = app_module.app.test_client()

    t_early = datetime(2026, 8, 12, 9, 31, 0, tzinfo=SH_TZ)
    t_late = datetime(2026, 8, 12, 11, 20, 0, tzinfo=SH_TZ)  # 同一阶段已过 109 分钟 (> 30min)

    monkeypatch.setattr(routes, "_workbench_now", lambda: t_early)
    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(t_early, code="000001", name="早盘旧票"),
    ):
        assert client.get("/api/today-workbench").status_code == 200

    routes._TODAY_WORKBENCH.clear()
    monkeypatch.setattr(routes, "_workbench_now", lambda: t_late)

    with patch.object(
        routes,
        "_build_today_workbench_result",
        return_value=_ready_workbench(t_late, code="000008", name="午盘前新票"),
    ) as build_mock:
        resp = client.get("/api/today-workbench")
        body = resp.get_json()

    assert build_mock.call_count == 1
    assert body["meta"]["cached"] is False
    assert body["meta"]["stale"] is False
    assert [c["code"] for c in body["data"]["primary"]] == ["000008"]
