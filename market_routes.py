"""
IronTrader Market, Decision, Emotion, Ladder & Today Workbench Routes
"""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, time as datetime_time
import json
import os
from pathlib import Path
import sys
import threading
from threading import Lock, Thread
from zoneinfo import ZoneInfo
from flask import Blueprint, jsonify, request
from constants import APILimitConstants
from exceptions import raise_if_invalid_stock_code
from logger_config import get_logger
from market_clock import snapshot_is_final
from research_conclusion import build_final_conclusion
from single_flight_cache import SingleFlightCache, SwrCache
from api_response import fail, ok
from news_weighting import apply_dragon_news
import workbench_service as _workbench_service
from workbench_service import (
    apply_candidate_risk_precheck,
    build_execution_context,
    build_today_workbench,
)

logger = get_logger(__name__)

market_bp = Blueprint("market_routes", __name__)

decision_maker = None
data_fetcher = None
_get_low_buy_engine_fn = None
_news_lookup = None  # (code, name) -> 个股消息面 or None；未注入时研报不计消息面


def init_market_routes(dm, df, get_low_buy_engine_fn=None, news_lookup=None):
    global decision_maker, data_fetcher, _get_low_buy_engine_fn, _news_lookup
    decision_maker = dm
    data_fetcher = df
    _get_low_buy_engine_fn = get_low_buy_engine_fn
    _news_lookup = news_lookup


# 市场情绪过滤器（懒加载单例，复用全局 DataFetcher）
_emotion_filter = None
_EMOTION_FILTER_LOCK = Lock()


def _get_emotion_filter():
    global _emotion_filter
    if _emotion_filter is None:
        with _EMOTION_FILTER_LOCK:
            if _emotion_filter is None:
                from market_emotion_filter import MarketEmotionFilter
                df = data_fetcher
                _emotion_filter = MarketEmotionFilter(df)
    return _emotion_filter


# 题材龙头梯队（懒加载单例，复用全局 DataFetcher）
_dragon_ladder = None
_DRAGON_LADDER_LOCK = Lock()


def _get_dragon_ladder():
    global _dragon_ladder
    if _dragon_ladder is None:
        with _DRAGON_LADDER_LOCK:
            if _dragon_ladder is None:
                from dragon_ladder import DragonLadder
                df = data_fetcher
                _dragon_ladder = DragonLadder(df)
    return _dragon_ladder


# 首页数据多人共享：30~60 秒内算一次；过期后先返回旧值、后台刷新（最长用 10 分钟前的旧值），
# 所以几个人同时打开页面，上游行情接口只被请求一次，也没有人需要等冷启动。
DASHBOARD_CACHE = SwrCache(fresh_ttl=30, stale_ttl=600)


def _build_market_state():
    state = decision_maker.risk_engine.get_market_state()
    if not state or state.get('error'):
        raise RuntimeError((state or {}).get('error') or '指数状态为空')
    return state


def _get_market_state():
    """指数状态（风控引擎）：执行闸的第二道闸。"""
    try:
        return DASHBOARD_CACHE.get('market-state', _build_market_state)[0]
    except Exception as exc:
        logger.warning(f"获取指数状态失败: {exc}")
        return {'error': str(exc), 'can_trade': False}


def _get_emotion_result():
    return DASHBOARD_CACHE.get('emotion', lambda: _get_emotion_filter().calculate_emotion_score())[0]


@market_bp.route('/api/market-state')
def market_state():
    """Get current market state for risk control"""
    return jsonify({'success': True, 'data': _get_market_state()})


@market_bp.route('/api/market-emotion')
def market_emotion():
    """全局市场情绪得分 + 今日执行闸（情绪闸与指数闸取更严格者）"""
    result = _get_emotion_result()
    # 执行闸每次请求现算（依赖当前时间：交易时段、午休），数据本身来自共享缓存
    payload = {**result, 'execution': build_execution_context(result, market_state=_get_market_state())}
    return jsonify({'success': True, 'data': payload})


@market_bp.route('/api/dragon-ladder')
def dragon_ladder():
    """题材龙头梯队：选最强龙头 + 分歧/一致 + 晋级率/空间高度 + 卖在一致预警"""
    refresh = request.args.get('refresh') == '1'
    if refresh:
        result = _get_dragon_ladder().build(force=True)
        DASHBOARD_CACHE.put('dragon-ladder', result)
    else:
        result = DASHBOARD_CACHE.get('dragon-ladder', lambda: _get_dragon_ladder().build())[0]
    return jsonify({'success': True, 'data': result})


# ===== 今日作战台 (Today Workbench) =====
_SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
_TODAY_WORKBENCH_CACHE_TTL = 180
_TODAY_WORKBENCH_DISK_STALE_MAX = 1800  # 盘中最多先用 30 分钟内的落盘快照顶上，后台单飞刷新
_TODAY_WORKBENCH_RISK_LOCK = Lock()
_TODAY_WORKBENCH_PHASE_RETRY_LIMIT = 2
_WORKBENCH_PHASES = (
    'review_preopen',
    'live_am',
    'review_lunch',
    'live_pm',
    'review_closed',
)
_SESSION_BLOCKERS = frozenset({
    '非A股交易时段',
    '非A股工作日',
    '非A股交易日',
    '交易日待确认',
})
_ORIG_WS_TRADING_DAY_CHECKER = _workbench_service._default_trading_day_checker
_AUTO_DISK_CACHE = object()
# _AUTO_DISK_CACHE：生产走 cache/today_workbench.json（pytest 下默认禁用防串盘）；
# Path / str：显式指定落盘文件（如测试 tmp_path）；None：禁用落盘。
_WORKBENCH_DISK_CACHE_PATH = _AUTO_DISK_CACHE
_WORKBENCH_BG_REFRESH_LOCK = Lock()
_WORKBENCH_BG_REFRESHING = False
_WORKBENCH_BG_THREAD = None
# 按交易阶段分 key 缓存（最多保留 12 个阶段）；值是 (结果, 构建完成时的阶段 key)，
# 只有构建前后阶段一致的结果才会写入缓存。
_TODAY_WORKBENCH = SingleFlightCache(
    _TODAY_WORKBENCH_CACHE_TTL,
    max_entries=12,
    should_cache=lambda key, value: value[1] == key,
)


def _workbench_now():
    return datetime.now(_SHANGHAI_TZ)


def _coerce_shanghai_dt(value=None):
    current = value if value is not None else _workbench_now()
    if current.tzinfo is None:
        return current.replace(tzinfo=_SHANGHAI_TZ)
    return current.astimezone(_SHANGHAI_TZ)


def _today_workbench_session_key(now=None):
    current = _coerce_shanghai_dt(now)

    clock = current.time().replace(tzinfo=None)
    if current.weekday() >= 5:
        phase = 'review_closed'
    elif clock < datetime_time(9, 30):
        phase = 'review_preopen'
    elif clock <= datetime_time(11, 30):
        phase = 'live_am'
    elif clock < datetime_time(13, 0):
        phase = 'review_lunch'
    elif clock <= datetime_time(15, 0):
        phase = 'live_pm'
    else:
        phase = 'review_closed'
    return f"{current.date().isoformat()}:{phase}"


def _get_today_workbench_cache(cache_key, now=None):
    entry = _TODAY_WORKBENCH.get(cache_key, now=now)
    return None if entry is None else entry[0]


def _set_today_workbench_cache(cache_key, data, now=None):
    _TODAY_WORKBENCH.set(cache_key, (data, cache_key), now=now)


def _workbench_disk_cache_path():
    if _WORKBENCH_DISK_CACHE_PATH is None:
        return None
    if _WORKBENCH_DISK_CACHE_PATH is not _AUTO_DISK_CACHE:
        return Path(_WORKBENCH_DISK_CACHE_PATH)
    if 'pytest' in sys.modules:
        return None
    cache_dir = getattr(getattr(data_fetcher, 'cache_manager', None), 'cache_dir', None)
    if cache_dir:
        return Path(cache_dir) / 'today_workbench.json'
    from runtime_paths import application_data_dir
    return application_data_dir() / 'cache' / 'today_workbench.json'


def _can_persist_workbench(result):
    """仅成功构建（无 errors、非 degraded、非 deep_precheck.pending）的结果允许落盘。"""
    if not isinstance(result, Mapping) or not result:
        return False
    if result.get('errors'):
        return False
    if result.get('status') == 'degraded':
        return False
    deep = result.get('deep_precheck')
    if isinstance(deep, Mapping) and deep.get('pending'):
        return False
    return True


def _parse_saved_at(value):
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), _SHANGHAI_TZ)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip().replace('Z', '+00:00')
        try:
            return _coerce_shanghai_dt(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def _save_workbench_disk_cache(session_key, result, now=None):
    path = _workbench_disk_cache_path()
    if path is None or not _can_persist_workbench(result):
        return False
    current = _coerce_shanghai_dt(now)
    key_text = str(session_key or '')
    trade_date = key_text.split(':', 1)[0] if ':' in key_text else current.date().isoformat()
    payload = {
        'saved_at': current.timestamp(),
        'saved_at_text': current.strftime('%Y-%m-%d %H:%M:%S'),
        'session_key': key_text,
        'trade_date': trade_date,
        'data': result,
    }
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
        return True
    except Exception as exc:
        logger.warning(f"今日作战台快照落盘失败: {exc}")
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        return False


def _load_workbench_disk_cache():
    path = _workbench_disk_cache_path()
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(payload, Mapping):
            return None
        data = payload.get('data')
        if not _can_persist_workbench(data):
            return None
        saved_dt = _parse_saved_at(payload.get('saved_at'))
        if saved_dt is None:
            return None
        session_key = str(payload.get('session_key') or '')
        trade_date = str(
            payload.get('trade_date')
            or (session_key.split(':', 1)[0] if ':' in session_key else saved_dt.date().isoformat())
        )
        as_of = str(
            data.get('generated_at')
            or payload.get('saved_at_text')
            or saved_dt.strftime('%Y-%m-%d %H:%M:%S')
        )
        return {
            'saved_at': saved_dt.timestamp(),
            'saved_dt': saved_dt,
            'as_of': as_of,
            'session_key': session_key,
            'trade_date': trade_date,
            'data': data,
        }
    except Exception as exc:
        logger.warning(f"读取今日作战台落盘快照失败: {exc}")
        return None


def _reconstruct_emotion_for_execution(workbench_data, *, mark_stale=False):
    live_emotion = DASHBOARD_CACHE.peek('emotion')
    if isinstance(live_emotion, Mapping) and live_emotion:
        emo = dict(live_emotion)
        if mark_stale:
            emo['stale'] = True
        return emo

    prev_exec = workbench_data.get('execution')
    prev_exec = prev_exec if isinstance(prev_exec, Mapping) else {}
    prev_pos = prev_exec.get('position')
    prev_pos = prev_pos if isinstance(prev_pos, Mapping) else {}
    prev_gates = prev_exec.get('gates')
    prev_gates = prev_gates if isinstance(prev_gates, Mapping) else {}
    prev_emo_gate = prev_gates.get('emotion')
    prev_emo_gate = prev_emo_gate if isinstance(prev_emo_gate, Mapping) else {}
    prev_fresh = workbench_data.get('freshness')
    if not isinstance(prev_fresh, Mapping) or not prev_fresh:
        prev_fresh = prev_exec.get('freshness')
    prev_fresh = prev_fresh if isinstance(prev_fresh, Mapping) else {}
    prev_market = workbench_data.get('market')
    prev_market = prev_market if isinstance(prev_market, Mapping) else {}

    level = (
        prev_emo_gate.get('level')
        or prev_pos.get('level')
        or prev_market.get('emotion_level')
        or '未知'
    )
    action = prev_emo_gate.get('action') or prev_pos.get('source_action') or ''
    can_open = (
        prev_emo_gate['can_open']
        if 'can_open' in prev_emo_gate
        else bool(prev_pos.get('can_open', False))
    )
    emo = {
        'score': prev_market.get('emotion_score', 0),
        'level': level,
        'confidence': prev_fresh.get('emotion_confidence', prev_market.get('emotion_confidence', 0.0)),
        'as_of': prev_fresh.get('emotion_as_of') or workbench_data.get('generated_at') or '',
        'cached': True,
        'stale': True if mark_stale else bool(prev_fresh.get('emotion_stale')),
        'degraded': bool(prev_fresh.get('emotion_degraded')),
        'position': {
            'level': level,
            'action': action,
            'can_open': bool(can_open),
            'max_total_position': prev_pos.get('max_total_position', prev_market.get('max_total_position', 0.0)),
            'max_single_position': prev_pos.get('max_single_position', prev_market.get('max_single_position', 0.0)),
        },
    }
    data_date_src = str(prev_fresh.get('emotion_data_date_source') or '')
    data_date_val = str(prev_fresh.get('emotion_data_date') or '')
    if data_date_src == 'data_as_of' and data_date_val:
        emo['data_as_of'] = data_date_val
    elif data_date_val and not emo['as_of']:
        emo['as_of'] = data_date_val
    return emo


def _reconstruct_market_state_for_execution(workbench_data):
    live_state = DASHBOARD_CACHE.peek('market-state')
    if isinstance(live_state, Mapping) and live_state:
        return dict(live_state)

    prev_exec = workbench_data.get('execution')
    prev_exec = prev_exec if isinstance(prev_exec, Mapping) else {}
    prev_gates = prev_exec.get('gates')
    prev_gates = prev_gates if isinstance(prev_gates, Mapping) else {}
    market_gate = prev_gates.get('market')
    if market_gate is None or not isinstance(market_gate, Mapping):
        return None
    if not market_gate.get('known'):
        return {
            'error': str(market_gate.get('reason') or '指数状态未知'),
            'can_trade': False,
        }
    return {
        'can_trade': bool(market_gate.get('can_trade')),
        'state': str(market_gate.get('state') or ''),
        'state_type': str(market_gate.get('state_type') or ''),
        'reason': str(market_gate.get('reason') or ''),
        'suggestion': str(market_gate.get('suggestion') or ''),
    }


def _fast_trading_day_checker(prev_exec, now_dt):
    """冷启动重算执行闸时绝不阻塞联网拉交易日历；优先复用内存日历或快照已确认的当日结论。"""
    if _workbench_service._default_trading_day_checker is not _ORIG_WS_TRADING_DAY_CHECKER:
        return None
    if _workbench_service._TRADING_CALENDAR_DATES is not None:
        return None
    prev_checked = str((prev_exec or {}).get('checked_at') or '')[:10]
    prev_is_trading = (prev_exec or {}).get('is_trading_day')
    target_date = now_dt.date()
    if prev_checked == target_date.isoformat() and isinstance(prev_is_trading, bool):
        return lambda day: prev_is_trading if day == target_date else (False if day.weekday() >= 5 else None)
    return lambda day: False if day.weekday() >= 5 else None


def _refresh_workbench_execution(workbench_data, *, now=None, mark_stale=False):
    """返回深拷贝并按当前时刻重新计算统一执行闸，绝不返回过期的执行状态。"""
    if not isinstance(workbench_data, Mapping):
        return workbench_data
    out = deepcopy(dict(workbench_data))
    if 'execution' not in out:
        return out

    now_dt = _coerce_shanghai_dt(now)
    prev_exec = out.get('execution') if isinstance(out.get('execution'), Mapping) else {}
    emotion_input = _reconstruct_emotion_for_execution(out, mark_stale=mark_stale)
    market_state_input = _reconstruct_market_state_for_execution(out)
    checker = _fast_trading_day_checker(prev_exec, now_dt)

    new_exec = build_execution_context(
        emotion_input,
        now=now_dt,
        trading_day_checker=checker,
        market_state=market_state_input,
    )
    out['execution'] = new_exec

    if isinstance(out.get('market'), dict):
        out['market']['can_open'] = new_exec['position']['can_open']
        out['market']['max_total_position'] = new_exec['position']['max_total_position']
        out['market']['max_single_position'] = new_exec['position']['max_single_position']
        out['market']['action'] = new_exec['action']

    if isinstance(out.get('freshness'), dict):
        out['freshness'].update(new_exec['freshness'])

    new_gate_blockers = [
        b for b in new_exec['blockers']
        if b not in _SESSION_BLOCKERS and b != '情绪数据陈旧'
    ]
    if new_gate_blockers:
        out['blockers'] = list(dict.fromkeys([*(out.get('blockers') or []), *new_gate_blockers]))

    # 盘中模式：买不进的涨停股（一字/秒板/封死）绝不进优先关注；若当前实时全局闸关闭同样降入观察池
    if isinstance(out.get('primary'), list) and out['primary']:
        kept_primary = []
        demoted_watch = []
        for item in out['primary']:
            if not isinstance(item, dict):
                continue
            extra_blockers = []
            if new_exec['mode'] == 'live' and item.get('buyable') is False:
                extra_blockers.append(f"盘中{item.get('buyable_reason') or '买不进'}")
            if new_gate_blockers:
                extra_blockers.extend(new_gate_blockers)
            if extra_blockers:
                blockers = list(dict.fromkeys([*extra_blockers, *(item.get('blockers') or [])]))
                demoted_watch.append({**item, 'tier': 'watch', 'blockers': blockers})
            else:
                kept_primary.append(item)
        if demoted_watch:
            for idx, item in enumerate(kept_primary, start=1):
                item['rank'] = idx
            existing_watch = out.get('watch') if isinstance(out.get('watch'), list) else []
            merged_watch = [*demoted_watch, *existing_watch][: _workbench_service.WATCH_LIMIT]
            for idx, item in enumerate(merged_watch, start=1):
                if isinstance(item, dict):
                    item['rank'] = idx
            out['primary'] = kept_primary
            out['watch'] = merged_watch

    deep = out.get('deep_precheck') if isinstance(out.get('deep_precheck'), Mapping) else {}
    has_deep_issue = bool(deep.get('pending')) or int(deep.get('errors') or 0) > 0
    has_errors = bool(out.get('errors'))
    global_blockers = list(out.get('blockers') or [])
    out['executable'] = bool(
        not mark_stale
        and not has_errors
        and not has_deep_issue
        and out.get('status') != 'degraded'
        and new_exec['can_execute']
        and not global_blockers
    )

    if isinstance(out.get('warnings'), list):
        preserved = [w for w in out['warnings'] if w not in _SESSION_BLOCKERS and w != '情绪数据陈旧']
        out['warnings'] = list(dict.fromkeys([*new_exec['blockers'], *preserved]))

    return out


def _is_adjacent_prev_phase(saved_phase, current_phase):
    if saved_phase not in _WORKBENCH_PHASES or current_phase not in _WORKBENCH_PHASES:
        return False
    return _WORKBENCH_PHASES.index(current_phase) - _WORKBENCH_PHASES.index(saved_phase) == 1


def _try_restore_final_workbench_from_disk(cache_key, now=None):
    """非盘中变化时段（收盘后、午休、周末等）若落盘快照同阶段或已是收盘最终态，直接恢复进内存并返回。"""
    snap = _load_workbench_disk_cache()
    if snap is None:
        return None
    now_dt = _coerce_shanghai_dt(now)
    current_phase = cache_key.split(':', 1)[1] if ':' in str(cache_key) else ''
    if current_phase.startswith('live_'):
        return None

    saved_key = snap['session_key']
    saved_phase = saved_key.split(':', 1)[1] if ':' in saved_key else ''
    saved_dt = snap['saved_dt']
    if (now_dt - saved_dt).total_seconds() < -60:
        return None

    same_session = saved_key == cache_key
    final_closed = (
        saved_phase in ('review_closed', 'review_lunch')
        and snapshot_is_final(saved_dt, now_dt)
    )
    if not (same_session or final_closed):
        return None

    restored = _refresh_workbench_execution(snap['data'], now=now_dt, mark_stale=False)
    _set_today_workbench_cache(cache_key, restored)
    return restored, snap['as_of']


def _try_serve_stale_workbench_from_disk(cache_key, now=None):
    """盘中冷启动或跨阶段过渡：若是今天近期（30 分钟内）或上一紧邻阶段的快照，先返回旧快照并重算执行闸。"""
    snap = _load_workbench_disk_cache()
    if snap is None:
        return None
    now_dt = _coerce_shanghai_dt(now)
    key_text = str(cache_key or '')
    today_iso = key_text.split(':', 1)[0] if ':' in key_text else now_dt.date().isoformat()
    current_phase = key_text.split(':', 1)[1] if ':' in key_text else ''

    if snap['trade_date'] != today_iso:
        return None

    age_seconds = (now_dt - snap['saved_dt']).total_seconds()
    if age_seconds < -60:
        return None

    saved_key = snap['session_key']
    saved_phase = saved_key.split(':', 1)[1] if ':' in saved_key else ''
    within_stale_window = age_seconds < _TODAY_WORKBENCH_DISK_STALE_MAX
    from_prev_phase = _is_adjacent_prev_phase(saved_phase, current_phase)
    if not (within_stale_window or from_prev_phase):
        return None

    # 盘中同阶段且仍在 _TODAY_WORKBENCH_CACHE_TTL 内的重启快照不标 stale，超过 TTL 或跨阶段标 stale
    is_stale = (saved_key != key_text) or (age_seconds >= _TODAY_WORKBENCH_CACHE_TTL)
    stale_copy = _refresh_workbench_execution(snap['data'], now=now_dt, mark_stale=is_stale)
    return stale_copy, snap['as_of'], is_stale


def _trigger_workbench_background_refresh(expected_key=None):
    """单飞后台刷新：同一时刻最多跑一个后台构建线程，完成后自动写入内存与磁盘。"""
    global _WORKBENCH_BG_REFRESHING, _WORKBENCH_BG_THREAD
    with _WORKBENCH_BG_REFRESH_LOCK:
        if _WORKBENCH_BG_REFRESHING:
            return False
        if expected_key and _TODAY_WORKBENCH.is_building(expected_key):
            return False
        _WORKBENCH_BG_REFRESHING = True

        def _run():
            global _WORKBENCH_BG_REFRESHING
            try:
                _get_or_build_today_workbench(refresh=False)
            except Exception as exc:
                logger.warning(f"今日作战台后台刷新失败: {exc}")
            finally:
                with _WORKBENCH_BG_REFRESH_LOCK:
                    _WORKBENCH_BG_REFRESHING = False

        thread = Thread(target=_run, daemon=True, name='workbench-bg-refresh')
        _WORKBENCH_BG_THREAD = thread
        thread.start()
        return True


def _wait_workbench_background_refresh(timeout=5.0):
    thread = _WORKBENCH_BG_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def _reset_today_workbench_for_tests():
    global _WORKBENCH_DISK_CACHE_PATH, _WORKBENCH_BG_REFRESHING, _WORKBENCH_BG_THREAD
    _wait_workbench_background_refresh(timeout=2.0)
    _WORKBENCH_DISK_CACHE_PATH = _AUTO_DISK_CACHE
    with _WORKBENCH_BG_REFRESH_LOCK:
        _WORKBENCH_BG_REFRESHING = False
        _WORKBENCH_BG_THREAD = None
    if not any(_TODAY_WORKBENCH.is_building(k) for k in list(_TODAY_WORKBENCH._flights.keys())):
        _TODAY_WORKBENCH.clear()


def _pending_risk_precheck(result, warning='个股风险预检正在运行，本次候选暂列观察'):
    pending = apply_candidate_risk_precheck(result, {}, analyzed_codes=[])
    pending['status'] = 'degraded'
    if pending.get('quality') != 'low':
        pending['quality'] = 'medium'
    pending['executable'] = False
    pending.setdefault('deep_precheck', {})['pending'] = True
    pending['warnings'] = list(dict.fromkeys([*pending.get('warnings', []), warning]))
    return pending


def _apply_today_workbench_deep_quality(result):
    deep = result.get('deep_precheck') or {}
    reviewed = int(deep.get('reviewed') or 0)
    deep_errors = int(deep.get('errors') or 0)
    if deep_errors <= 0:
        return result

    result['executable'] = False
    result['warnings'] = list(dict.fromkeys([
        *result.get('warnings', []),
        f"个股风险预检有 {deep_errors} 只异常，相关候选仅供观察",
    ]))
    if reviewed <= 0:
        result['status'] = 'degraded'
        result['quality'] = 'low'
        result['primary'] = []
        result['warnings'] = list(dict.fromkeys([
            *result['warnings'],
            '个股风险预检全部失败，已取消优先关注',
        ]))
    elif result.get('quality') != 'low':
        result['quality'] = 'medium'
    return result


def _risk_precheck_workbench_candidates(result):
    if not _TODAY_WORKBENCH_RISK_LOCK.acquire(blocking=False):
        return _pending_risk_precheck(result)

    ordered = [*result.get('primary', []), *result.get('watch', [])]
    codes = list(dict.fromkeys(item.get('code') for item in ordered if item.get('code')))[:6]
    try:
        engine_getter = _get_low_buy_engine_fn
        if not codes or not engine_getter:
            return apply_candidate_risk_precheck(result, {}, analyzed_codes=[])

        engine = engine_getter()
        analyses, analyzed_codes = {}, []
        with ThreadPoolExecutor(max_workers=min(4, len(codes))) as executor:
            futures = {executor.submit(engine.analyze, code): code for code in codes}
            for future in as_completed(futures):
                code = futures[future]
                analyzed_codes.append(code)
                try:
                    analyses[code] = future.result()
                except Exception as exc:
                    logger.warning(f"今日候选-个股风险预检失败 {code}: {exc}")
                    analyses[code] = {'error': str(exc)}
        checked = apply_candidate_risk_precheck(result, analyses, analyzed_codes=analyzed_codes)
        return _apply_today_workbench_deep_quality(checked)
    finally:
        _TODAY_WORKBENCH_RISK_LOCK.release()


def _build_today_workbench_result(refresh=False):
    emotion, ladder, errors = {}, {}, {}
    try:
        emotion = _get_emotion_result()
    except Exception as exc:
        logger.error(f"今日作战台-情绪数据失败: {exc}")
        errors['emotion'] = str(exc)
    try:
        ladder = _get_dragon_ladder().build(force=refresh)
    except Exception as exc:
        logger.error(f"今日作战台-梯队数据失败: {exc}")
        errors['ladder'] = str(exc)

    result = build_today_workbench(emotion, ladder, market_state=_get_market_state())
    if not errors:
        try:
            result = _risk_precheck_workbench_candidates(result)
        except Exception as exc:
            logger.error(f"今日作战台-个股风险预检失败: {exc}")
            errors['risk_precheck'] = str(exc)
            result = _pending_risk_precheck(result, '个股风险预检暂不可用，本次候选仅供观察')
    result['errors'] = errors
    if errors:
        result['status'] = 'degraded'
        result['quality'] = 'low'
        result['executable'] = False
        result['primary'] = []
        result['warnings'] = list(dict.fromkeys([
            *result.get('warnings', []),
            *(("情绪数据暂不可用",) if 'emotion' in errors else ()),
            *(("梯队数据暂不可用",) if 'ladder' in errors else ()),
            *(("个股风险预检暂不可用",) if 'risk_precheck' in errors else ()),
        ]))
    return _apply_today_workbench_deep_quality(result)


def _get_or_build_today_workbench(refresh=False):
    """同一交易阶段内只构建一次；构建期间跨越交易阶段（如 11:30 午休）则丢弃结果按新阶段重建。"""
    cache_key = _today_workbench_session_key()

    if not refresh:
        cached = _get_today_workbench_cache(cache_key)
        if cached is not None:
            return _refresh_workbench_execution(cached, mark_stale=False), True
        final_hit = _try_restore_final_workbench_from_disk(cache_key)
        if final_hit is not None:
            return final_hit[0], True

    def build():
        result = _build_today_workbench_result(refresh=refresh)
        return result, _today_workbench_session_key()

    for phase_retry in range(_TODAY_WORKBENCH_PHASE_RETRY_LIMIT + 1):
        (result, completed_key), cache_hit = _TODAY_WORKBENCH.get_or_build(cache_key, build, refresh=refresh)
        if cache_hit or completed_key == cache_key:
            if not cache_hit:
                _save_workbench_disk_cache(completed_key, result)
            return _refresh_workbench_execution(result, mark_stale=False), cache_hit
        logger.info("今日作战台构建跨交易阶段，丢弃旧结果并重建: %s -> %s", cache_key, completed_key)
        cache_key = completed_key
    raise RuntimeError('今日作战台交易阶段持续变化，请稍后重试')


def _resolve_today_workbench(refresh=False):
    """路由层获取今日作战台：冷启动支持落盘快照秒开与盘中后台单飞刷新，返回 (data, meta)。"""
    if not refresh:
        now_dt = _workbench_now()
        cache_key = _today_workbench_session_key()

        cached = _get_today_workbench_cache(cache_key)
        if cached is not None:
            fresh = _refresh_workbench_execution(cached, now=now_dt, mark_stale=False)
            return fresh, {
                'cached': True,
                'stale': False,
                'as_of': str(fresh.get('generated_at') or '') if isinstance(fresh, Mapping) else '',
            }

        final_hit = _try_restore_final_workbench_from_disk(cache_key, now=now_dt)
        if final_hit is not None:
            restored, as_of = final_hit
            return restored, {
                'cached': True,
                'stale': False,
                'as_of': as_of,
            }

        stale_hit = _try_serve_stale_workbench_from_disk(cache_key, now=now_dt)
        if stale_hit is not None:
            stale_copy, as_of, is_stale = stale_hit
            _trigger_workbench_background_refresh(cache_key)
            return stale_copy, {
                'cached': True,
                'stale': is_stale,
                'as_of': as_of,
            }

    result, cache_hit = _get_or_build_today_workbench(refresh=refresh)
    as_of = str(result.get('generated_at') or '') if isinstance(result, Mapping) else ''
    return result, {
        'cached': cache_hit,
        'stale': False,
        'as_of': as_of,
    }


@market_bp.route('/api/today-workbench')
def today_workbench():
    """聚合情绪闸与题材梯队，生成低成本、可解释的今日候选预检。"""
    refresh = request.args.get('refresh') == '1'
    result, meta = _resolve_today_workbench(refresh=refresh)
    return ok(result, meta=meta)


@market_bp.route('/api/stock/<code>')
def stock_analysis(code):
    """Analyze single stock"""
    raise_if_invalid_stock_code(code)
    dm = decision_maker
    result = dm.make_decision(code)
    return jsonify({'success': True, 'data': result})


@market_bp.route('/api/analyze/<code>')
def unified_analyze(code):
    """
    统一分析入口：一次返回 龙头决策(dragon) + 低吸分析(lowbuy) + 市场状态
    任一引擎失败不影响另一个，错误信息放在 errors 中
    """
    raise_if_invalid_stock_code(code)
    dragon, lowbuy, emotion, errors = None, None, None, {}

    # 消息面与两个引擎并行抓取；取不到时两边都按"消息面暂无"处理
    news_future, news_pool = None, None
    if _news_lookup:
        news_pool = ThreadPoolExecutor(max_workers=1)
        news_future = news_pool.submit(_news_lookup, code, request.args.get('name', ''))

    def _news():
        if not news_future:
            return None
        try:
            return news_future.result(timeout=30)
        except Exception as e:
            logger.info(f"统一分析-消息面暂无 {code}: {e}")
            return None

    try:
        emotion = _get_emotion_result()
    except Exception as e:
        logger.warning(f"统一分析-执行状态失败 {code}: {e}")
        errors['emotion'] = str(e)
        emotion = {}

    try:
        dm = decision_maker
        dragon = dm.make_decision(code, emotion_snapshot=emotion)
        structured_error = (dragon.get('stock_info') or {}).get('error') if isinstance(dragon, dict) else None
        if structured_error:
            errors['dragon'] = str(structured_error)
    except Exception as e:
        logger.error(f"统一分析-龙头引擎失败 {code}: {e}")
        errors['dragon'] = str(e)

    try:
        engine_getter = _get_low_buy_engine_fn
        engine = engine_getter() if engine_getter else None
        if engine:
            lowbuy = engine.analyze(code, emotion_snapshot=emotion, news=_news() if _news_lookup else None)
            if isinstance(lowbuy, dict) and (lowbuy.get('data_error') or lowbuy.get('error')):
                errors['lowbuy'] = str(lowbuy.get('error') or lowbuy.get('error_code') or '低吸数据不可用')
    except Exception as e:
        logger.error(f"统一分析-低吸引擎失败 {code}: {e}")
        errors['lowbuy'] = str(e)

    if news_pool:
        news_pool.shutdown(wait=False)
    if isinstance(dragon, dict) and _news_lookup:
        dragon = apply_dragon_news(dragon, _news())

    if dragon is None and lowbuy is None:
        return jsonify({'success': False, 'error': f"分析失败: {errors}"}), 500

    market = (dragon or {}).get('market_state') or _get_market_state()
    execution = build_execution_context(emotion or {}, market_state=market)
    freshness_state = execution.get('freshness', {})
    emotion_data_is_today = freshness_state.get('emotion_data_is_today') is True
    emotion_data_as_of = (emotion or {}).get('data_as_of') or (emotion or {}).get('as_of')
    conclusion_data_status = (
        'partial'
        if errors.get('emotion') or not emotion_data_is_today
        else 'complete'
    )
    conclusion_freshness = (
        'off_session' if execution.get('mode') == 'review'
        else 'stale' if not emotion_data_is_today
            or freshness_state.get('emotion_stale')
            or freshness_state.get('emotion_degraded')
        else 'cached' if freshness_state.get('emotion_cached')
        else 'live'
    )
    conclusion_execution = {
        **execution,
        'data_status': conclusion_data_status,
        'freshness': conclusion_freshness,
        'as_of': emotion_data_as_of,
        'snapshot_id': (emotion or {}).get('as_of') or execution.get('checked_at'),
        'market_state': (dragon or {}).get('market_state', {}),
    }
    final_conclusion = build_final_conclusion(
        dragon,
        lowbuy,
        errors={key: value for key, value in errors.items() if key in {'dragon', 'lowbuy'}},
        execution=conclusion_execution,
    )

    return jsonify({'success': True, 'data': {
        'code': code,
        'market_state': (dragon or {}).get('market_state', {}),
        'execution': execution,
        'execution_snapshot_id': conclusion_execution['snapshot_id'],
        'final_conclusion': final_conclusion,
        'dragon': dragon,
        'lowbuy': lowbuy,
        'errors': errors,
    }})


@market_bp.route('/api/stock/kline/<path:code_or_name>')
def stock_kline(code_or_name):
    """获取个股近 N 日 K 线数据供图表可视化"""
    days = int(request.args.get('days', 40))
    days = max(5, min(days, 120))
    dm = decision_maker
    code = dm._resolve_code(code_or_name) if dm and hasattr(dm, '_resolve_code') else code_or_name
    try:
        raise_if_invalid_stock_code(code)
    except Exception:
        pass

    df_inst = data_fetcher
    if not df_inst:
        return jsonify({'success': False, 'error': 'DataFetcher 未就绪'}), 500

    df = df_inst.get_stock_history(code, days=days)
    if df is None or df.empty:
        return jsonify({'success': False, 'error': '无法获取历史 K 线数据'}), 404

    candles = []
    for _, row in df.iterrows():
        dt_val = row.get('date')
        if hasattr(dt_val, 'strftime'):
            dt_str = dt_val.strftime('%Y-%m-%d')
        else:
            dt_str = str(dt_val)[:10]
        candles.append({
            'date': dt_str,
            'open': float(row.get('open') or 0),
            'high': float(row.get('high') or 0),
            'low': float(row.get('low') or 0),
            'close': float(row.get('close') or 0),
            'volume': float(row.get('volume') or 0),
            'amount': float(row.get('amount') or 0),
        })
    return jsonify({'success': True, 'data': {'code': code, 'candles': candles}})


@market_bp.route('/api/hotzt')
def hot_zt_stocks():
    """Get limit-up stocks sorted by seal amount"""
    refresh = request.args.get('refresh') == '1'
    df_inst = data_fetcher
    df = df_inst.get_limit_up_pool(force_refresh=refresh)

    pool_meta = dict(getattr(df_inst, 'limit_up_pool_meta', {}) or {})
    if df is None or len(df) == 0:
        notice = pool_meta.get('notice') or '休市 / 暂无涨停'
        return ok([], meta={
            'count': 0,
            'as_of': pool_meta.get('as_of', ''),
            'stale': True,
            'status': pool_meta.get('market_status') or 'empty',
            'notice': notice,
        })

    if isinstance(df, list):
        stocks_list = list(df)
    else:
        stocks_list = df.to_dict('records')

    stocks_list.sort(key=lambda x: x.get('seal_amount', 0), reverse=True)
    stocks_list = stocks_list[:APILimitConstants.MAX_HOT_STOCKS]

    stocks = []
    for row in stocks_list:
        stocks.append({
            'code': row['code'],
            'name': row['name'],
            'seal_amount': row['seal_amount'],
            'limit_count': row['limit_count'],
            'first_limit_time': str(row['first_limit_time']),
            'sector': row.get('sector', '')
        })

    meta = {
        'count': len(stocks),
        'as_of': pool_meta.get('as_of', ''),
        'stale': bool(pool_meta.get('stale')),
        'status': pool_meta.get('market_status') or '',
        'notice': pool_meta.get('notice') or '',
    }
    return ok(stocks, meta=meta)


@market_bp.route('/api/hot-sectors')
def hot_sectors():
    """Get sectors with most limit-up stocks"""
    df_inst = data_fetcher
    df = df_inst.get_limit_up_pool()

    pool_meta = dict(getattr(df_inst, 'limit_up_pool_meta', {}) or {})
    if df is None or len(df) == 0:
        notice = pool_meta.get('notice') or '休市 / 暂无涨停'
        return ok([], meta={
            'count': 0,
            'as_of': pool_meta.get('as_of', ''),
            'stale': True,
            'notice': notice,
        })

    if isinstance(df, list):
        stocks_list = df
    else:
        stocks_list = df.to_dict('records')

    sector_data = {}
    for stock in stocks_list:
        sector = stock.get('sector', 'Other')
        if sector not in sector_data:
            sector_data[sector] = {
                'name': sector,
                'count': 0,
                'stocks': []
            }
        sector_data[sector]['count'] += 1
        sector_data[sector]['stocks'].append({
            'code': stock['code'],
            'name': stock['name']
        })

    sectors = list(sector_data.values())
    sectors.sort(key=lambda x: x['count'], reverse=True)

    return jsonify({'success': True, 'data': sectors, 'count': len(sectors)})


# ===== zt-pool 响应级缓存 =====
_ZT_POOL_CACHE_TTL = 180
_ZT_POOL_KEY = 'zt-pool'
# 只缓存成功的响应；并发请求共享同一次构建（含强制刷新与异常）
_ZT_POOL = SingleFlightCache(
    _ZT_POOL_CACHE_TTL,
    # 空池不缓存：休市降级结果要能在数据源恢复后马上换掉
    should_cache=lambda key, payload: bool(payload.get('success')) and bool(payload.get('data')),
)


def _get_zt_pool_cache(now=None):
    return _ZT_POOL.get(_ZT_POOL_KEY, now=now)


def _set_zt_pool_cache(payload, now=None):
    _ZT_POOL.set(_ZT_POOL_KEY, payload, now=now)


def _build_zt_pool_payload(refresh=False):
    df_inst = data_fetcher
    dm_inst = decision_maker

    df = df_inst.get_limit_up_pool(force_refresh=refresh)

    pool_meta = dict(getattr(df_inst, 'limit_up_pool_meta', {}) or {})
    if df is None or len(df) == 0:
        notice = pool_meta.get('notice') or '休市 / 暂无涨停'
        return {
            'success': True,
            'data': [],
            'count': 0,
            'meta': {
                'as_of': pool_meta.get('as_of', ''),
                'stale': True,
                'notice': notice,
                'status': pool_meta.get('market_status') or 'empty',
            },
        }

    if isinstance(df, list):
        stocks_list = df
    else:
        stocks_list = df.to_dict('records')

    codes = [s['code'] for s in stocks_list]
    try:
        batch_results = dm_inst.batch_make_decision(codes)
    except Exception as e:
        logger.error(f"批量决策失败，回退单股模式: {e}")
        batch_results = {}

    results = []
    for stock in stocks_list:
        code = stock['code']
        try:
            decision_result = batch_results.get(code) or dm_inst.make_decision(code)
            results.append({
                'code': code,
                'name': stock['name'],
                'decision': decision_result.get('decision', 'IGNORE'),
                'confidence': decision_result.get('confidence', 0),
                'reason': decision_result.get('reason', ''),
                'risk_warning': decision_result.get('risk_warning', ''),
                'seal_amount': stock['seal_amount'],
                'limit_count': stock['limit_count'],
                'first_limit_time': str(stock['first_limit_time']),
                'sector': stock.get('sector', ''),
                'turnover_rate': stock.get('turnover_rate', 0),
                'market_state': decision_result.get('market_state', {}),
                'stock_info': decision_result.get('stock_info', {}),
                'sector_effect': decision_result.get('sector_effect', {}),
                'sector_money': decision_result.get('sector_money', {}),
                'chip_quality': decision_result.get('chip_quality', {}),
                'arbitrage': decision_result.get('arbitrage', [])
            })
        except Exception as e:
            logger.error(f"Error analyzing {code}: {e}")
            results.append({
                'code': code,
                'name': stock['name'],
                'decision': 'N/A',
                'confidence': 0,
                'reason': f'分析异常: {str(e)[:50]}',
                'seal_amount': stock['seal_amount'],
                'limit_count': stock['limit_count'],
                'first_limit_time': str(stock['first_limit_time']),
                'sector': stock.get('sector', ''),
                'turnover_rate': stock.get('turnover_rate', 0),
                'market_state': {},
                'stock_info': {},
                'sector_effect': {},
                'sector_money': {},
                'chip_quality': {},
                'arbitrage': []
            })

    results.sort(key=lambda x: x['seal_amount'], reverse=True)
    return {'success': True, 'data': results, 'count': len(results)}


def _get_or_build_zt_pool(refresh=False):
    return _ZT_POOL.get_or_build(
        _ZT_POOL_KEY,
        lambda: _build_zt_pool_payload(refresh=refresh),
        refresh=refresh,
    )


@market_bp.route('/api/zt-pool')
def zt_pool():
    """
    Get limit-up pool with decision analysis
    Enhanced: Include chip quality scoring
    """
    refresh = request.args.get('refresh') == '1'
    payload, cache_hit = _get_or_build_zt_pool(refresh=refresh)
    if not payload.get('success'):
        return jsonify(payload)
    meta = {'count': payload.get('count', 0), 'cached': cache_hit}
    meta.update(payload.get('meta') or {})
    return ok(payload.get('data'), meta=meta)


_DIRECTORY = None
_DIRECTORY_LOCK = Lock()


def get_stock_directory():
    """股票代码 / 名称表（搜索联想用，落盘缓存 7 天、后台构建，见 stock_directory.py）。"""
    global _DIRECTORY
    if _DIRECTORY is None:
        with _DIRECTORY_LOCK:
            if _DIRECTORY is None:
                from stock_directory import default_directory
                _DIRECTORY = default_directory(data_fetcher)
    return _DIRECTORY


@market_bp.route('/api/search')
def search_stocks():
    """按代码或名称搜股票。名单没准备好时最多等 2 秒，然后先返回空结果（meta.ready=false），不占住线程。"""
    query = request.args.get('q', '').strip()
    if not query:
        return fail('请输入代码或名称', status=400)
    results, ready = get_stock_directory().search(query, APILimitConstants.MAX_SEARCH_RESULTS)
    return ok(results, meta=None if ready else {'ready': False})
