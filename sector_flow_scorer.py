"""
板块资金流向评分模块 (维度②)
判断目标股所在板块的资金状态：流入/流出/横盘
复用现有 SectorMoneyFlowAnalyzer，增强趋势分析和高低切换识别
"""

import akshare as ak
import pandas as pd
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from data_fetcher import DataFetcher
from data_source_client import looks_like_disconnect
from logger_config import get_logger

logger = get_logger(__name__)

_INVALID_SECTORS = {"", "-", "--", "None", "none", "未知", "nan", "NaN"}
_EASTMONEY_BATCH_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"


def _clean_sector(value) -> str:
    text = str(value or "").strip()
    if text in _INVALID_SECTORS:
        return ""
    try:
        float(text)
    except ValueError:
        return text
    return ""


def _secid(code: str) -> str:
    return f"1.{code}" if str(code).startswith("6") else f"0.{code}"


def _code_from_field(value) -> str:
    text = str(value or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits if len(digits) == 6 else ""


def _as_number(value, default=0):
    """缺字段、空值和无法解析的排名/净流入按默认值，避免 None 和整数比较。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:
        return default
    return number


def eastmoney_blocked(client) -> bool:
    checker = getattr(client, "is_circuit_open", None)
    return bool(checker and checker("eastmoney"))


def note_eastmoney_down(client, error: str) -> None:
    note = getattr(client, "note_source_down", None)
    if note:
        note("eastmoney", error or "disconnected")


def _parse_sector_batch(payload) -> Dict[str, str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    diff = data.get("diff")
    if isinstance(diff, dict):
        rows = [row for row in diff.values() if isinstance(row, dict)]
    elif isinstance(diff, list):
        rows = [row for row in diff if isinstance(row, dict)]
    else:
        return {}
    found = {}
    for row in rows:
        code = _code_from_field(row.get("f12"))
        # f127 是 quote 的行业；列表接口有时把行业放在 f100
        sector = _clean_sector(row.get("f127")) or _clean_sector(row.get("f100"))
        if code and sector:
            found[code] = sector
    return found


class SectorFlowScorer:
    """板块资金流向评分器"""

    def __init__(self, data_fetcher: DataFetcher):
        self.fetcher = data_fetcher
        # 一次扫描共用的代码→行业表。None 表示当前没有扫描批次。
        self._scan_sector_map: Optional[Dict[str, str]] = None

    def score_sector(self, stock_code: str, stock_sector: str = None) -> dict:
        """
        评估目标股所在板块的资金流向状态
        
        Args:
            stock_code: 股票代码
            stock_sector: 板块名称（可选，自动识别）
        
        Returns:
            {
                'score': 0-100,
                'status': '流入' | '流出' | '横盘',
                'sector_name': str,
                'details': {
                    'sector_net_inflow': float,        # 板块主力净流入(元)
                    'sector_net_inflow_pct': float,    # 板块主力净流入占比(%)
                    'sector_rank': int,                # 板块资金流排名
                    'total_sectors': int,              # 总板块数
                    'sector_limit_up_count': int,      # 板块内涨停家数
                    'sector_leader_status': str,       # 板块龙头状态
                    'switching_direction': str,        # '被切入' | '被切出' | '中性'
                    'sector_change_pct': float,        # 板块涨跌幅(%)
                }
            }
        """
        # 获取板块名称
        if not stock_sector:
            stock_sector = self._get_stock_sector(stock_code)

        if not stock_sector or stock_sector == '未知':
            return self._neutral_result(stock_sector or '未知', 'stock_sector_missing')

        # 获取板块资金流向
        sector_flow = self._get_sector_flow(stock_sector)
        
        # 获取板块内涨停统计
        sector_zt_count = self._get_sector_zt_count(stock_sector)
        
        # 获取板块龙头状态
        leader_status = self._get_leader_status(stock_sector)

        if sector_flow.get('has_data') is False and sector_zt_count == 0 and leader_status in ('走弱', '无数据'):
            return self._neutral_result(stock_sector, 'sector_flow_missing')
        
        # 高低切换方向识别
        switching = self._detect_switching(stock_sector, sector_flow)
        
        # 计算综合得分
        score, status = self._calculate_score(
            sector_flow, sector_zt_count, leader_status, switching
        )

        return {
            'score': score,
            'status': status,
            'sector_name': stock_sector or '未知',
            'details': {
                'sector_net_inflow': sector_flow.get('net_inflow', 0),
                'sector_net_inflow_pct': sector_flow.get('net_inflow_pct', 0),
                'sector_rank': sector_flow.get('rank', 0),
                'total_sectors': sector_flow.get('total', 0),
                'sector_limit_up_count': sector_zt_count,
                'sector_leader_status': leader_status,
                'switching_direction': switching,
                'sector_change_pct': sector_flow.get('change_pct', 0),
            }
        }

    @staticmethod
    def _neutral_result(sector_name: str, reason: str = 'no_data') -> dict:
        return {
            'score': 50,
            'status': '未知',
            'sector_name': sector_name or '未知',
            'details': {
                'sector_net_inflow': 0,
                'sector_net_inflow_pct': 0,
                'sector_rank': 0,
                'total_sectors': 0,
                'sector_limit_up_count': 0,
                'sector_leader_status': '无数据',
                'switching_direction': '中性',
                'sector_change_pct': 0,
                'data_missing': True,
                'missing_reason': reason,
            }
        }

    def score_all_sectors(self) -> List[Dict]:
        """
        获取所有板块的资金流向评分，用于大盘面板
        
        Returns:
            按净流入排序的板块列表
        """
        flow_map = self.fetcher.get_sector_money_flow_map()
        if not flow_map:
            return []

        results = []
        for sector_name, flow_data in flow_map.items():
            raw_inflow = flow_data.get('net_inflow', 0)
            net_inflow = None if raw_inflow is None else _as_number(raw_inflow, 0)
            rank = _as_number(flow_data.get('rank', 999), 999)
            
            # 简单评分。没有净流入时不判成流出。
            if net_inflow is None:
                status = '横盘'
            elif net_inflow > 0:
                status = '流入'
            elif net_inflow < 0:
                status = '流出'
            else:
                status = '横盘'

            results.append({
                'sector': sector_name,
                'net_inflow': net_inflow,
                'net_inflow_pct': flow_data.get('net_inflow_pct', 0),
                'rank': rank,
                'status': status,
            })

        # 按净流入排序。缺数的排在 0 附近，不和有数的板块比 None。
        results.sort(key=lambda x: _as_number(x.get('net_inflow'), 0), reverse=True)
        return results

    def prepare_sectors(self, codes: List[str]) -> Dict[str, str]:
        """为这一轮扫描建一张代码→行业表。

        顺序：7 天缓存、涨停池里已有的行业、一次批量行情。
        东财熔断或本轮已确认断开时，不再逐只打 quote / akshare。
        仍然没有的记为「未知」，不把扫描拖死。
        """
        cleans: List[str] = []
        seen = set()
        for code in codes or []:
            clean = self.fetcher._normalize_code(code)
            if clean and clean not in seen:
                seen.add(clean)
                cleans.append(clean)

        table: Dict[str, str] = {}
        missing: List[str] = []
        for clean in cleans:
            cached = self.fetcher._get_cache(f"stock_sector_{clean}")
            sector = _clean_sector(cached)
            if sector:
                table[clean] = sector
            else:
                missing.append(clean)

        if missing:
            pool_map: Dict[str, str] = {}
            try:
                for stock in self.fetcher.get_limit_up_pool() or []:
                    pooled = self.fetcher._normalize_code(stock.get("code", ""))
                    sector = _clean_sector(stock.get("sector"))
                    if pooled and sector:
                        pool_map[pooled] = sector
            except Exception as e:
                logger.warning(f"涨停池行业读取失败: {e}")
            still: List[str] = []
            for clean in missing:
                sector = pool_map.get(clean, "")
                if sector:
                    table[clean] = sector
                    self.fetcher._set_cache(f"stock_sector_{clean}", sector)
                else:
                    still.append(clean)
            missing = still

        batch_hits = 0
        client = getattr(self.fetcher, "source_client", None)
        if missing and not eastmoney_blocked(client):
            fetched = self._fetch_sectors_batch(missing)
            if fetched:
                for clean, sector in fetched.items():
                    if clean in missing and sector:
                        table[clean] = sector
                        self.fetcher._set_cache(f"stock_sector_{clean}", sector)
                        batch_hits += 1

        unknown = 0
        for clean in cleans:
            if clean not in table:
                table[clean] = "未知"
                unknown += 1
        self._scan_sector_map = table
        logger.info(
            f"行业对照表：{len(cleans)} 只，批量命中 {batch_hits}，未知 {unknown}"
        )
        return table

    def clear_sector_map(self) -> None:
        self._scan_sector_map = None

    def _get_stock_sector(self, stock_code: str) -> str:
        """获取个股所属行业板块。扫描中优先读本轮对照表。"""
        clean_code = self.fetcher._normalize_code(stock_code)
        mapped = self._scan_sector_map
        if mapped is not None and clean_code in mapped:
            return mapped[clean_code] or "未知"

        cache_key = f"stock_sector_{clean_code}"
        cached = _clean_sector(self.fetcher._get_cache(cache_key))
        if cached:
            return cached

        for stock in self.fetcher.get_limit_up_pool() or []:
            if self.fetcher._normalize_code(stock.get("code", "")) == clean_code:
                sector = _clean_sector(stock.get("sector"))
                if sector:
                    self.fetcher._set_cache(cache_key, sector)
                    return sector
                break

        client = getattr(self.fetcher, "source_client", None)
        if eastmoney_blocked(client):
            return "未知"

        sector = self._get_stock_sector_from_eastmoney(clean_code)
        if sector and sector != "未知":
            self.fetcher._set_cache(cache_key, sector)
            return sector
        if client is not None:
            # 已经用 source_client 直连问过 push2.eastmoney.com/api/qt/stock/get，
            # ak.stock_individual_info_em 请求的是同一个东财接口，且普通 requests 会走系统代理，
            # 没必要在 client 已存在时再重复打一次。
            return "未知"

        try:
            df = ak.stock_individual_info_em(symbol=clean_code)
            if df is not None and not df.empty:
                for _, row in df.iterrows():
                    item = str(row.iloc[0]) if len(row) > 0 else ""
                    value = _clean_sector(row.iloc[1]) if len(row) > 1 else ""
                    if "行业" in item and value:
                        self.fetcher._set_cache(cache_key, value)
                        return value
        except Exception as e:
            if looks_like_disconnect(e):
                note_eastmoney_down(client, str(e))
            logger.warning(f"获取 {clean_code} 板块信息失败: {e}")

        return "未知"

    def _fetch_sectors_batch(self, codes: List[str]) -> Optional[Dict[str, str]]:
        """一次 ulist 请求取多只股票的行业。失败返回 None，调用方不再逐只重试。"""
        client = getattr(self.fetcher, "source_client", None)
        if client is None or not codes or eastmoney_blocked(client):
            return None
        try:
            result = client.get(
                "eastmoney",
                _EASTMONEY_BATCH_URL,
                params={
                    "fltt": "2",
                    "invt": "2",
                    "fields": "f12,f127,f100",
                    "secids": ",".join(_secid(code) for code in codes),
                    "ut": "b2884a393a59ad64002292a3e90d46a5",
                },
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "http://quote.eastmoney.com",
                },
                timeout=6,
                retries=1,
            )
        except Exception as e:
            if looks_like_disconnect(e):
                note_eastmoney_down(client, str(e))
            logger.warning(f"批量获取行业失败: {e}")
            return None

        if getattr(result, "circuit_open", False):
            return None
        if not getattr(result, "ok", False) or not getattr(result, "response", None):
            error = getattr(result, "error", "") or "eastmoney batch failed"
            if looks_like_disconnect(error):
                note_eastmoney_down(client, error)
            logger.info(f"批量行业未取到，跳过逐只请求: {error}")
            return None
        try:
            payload = result.response.json()
        except Exception as e:
            logger.warning(f"批量行业解析失败: {e}")
            return None
        return _parse_sector_batch(payload)

    def _get_stock_sector_from_eastmoney(self, code: str) -> str:
        """单票兜底。熔断或连接断开时直接返回未知，不再打东财。"""
        try:
            source_client = getattr(self.fetcher, "source_client", None)
            if source_client is None or eastmoney_blocked(source_client):
                return "未知"

            result = source_client.get(
                "eastmoney",
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={
                    "secid": _secid(code),
                    "fields": "f57,f58,f127",
                    "ut": "b2884a393a59ad64002292a3e90d46a5",
                },
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "http://quote.eastmoney.com",
                },
                timeout=6,
                retries=1,
            )
            if getattr(result, "circuit_open", False):
                return "未知"
            if not result.ok or not result.response:
                error = getattr(result, "error", "") or ""
                if looks_like_disconnect(error):
                    note_eastmoney_down(source_client, error)
                return "未知"
            data = result.response.json().get("data") or {}
            value = _clean_sector(data.get("f127"))
            if value:
                return value
        except Exception as e:
            if looks_like_disconnect(e):
                note_eastmoney_down(getattr(self.fetcher, "source_client", None), str(e))
            logger.warning(f"东方财富获取 {code} 板块信息失败: {e}")
        return "未知"

    def _get_sector_flow(self, sector_name: str) -> dict:
        """获取板块资金流向数据"""
        if not sector_name or sector_name == '未知':
            return {'net_inflow': 0, 'net_inflow_pct': 0, 'rank': 0, 'total': 0, 'change_pct': 0}

        flow_map = self.fetcher.get_sector_money_flow_map()
        total_sectors = len(flow_map) if flow_map else 0

        if not flow_map:
            return {'net_inflow': None, 'net_inflow_pct': 0, 'rank': 0, 'total': 0, 'change_pct': 0, 'has_data': False}

        if flow_map and sector_name in flow_map:
            data = flow_map[sector_name]
            return {
                'net_inflow': data.get('net_inflow', 0),
                'net_inflow_pct': data.get('net_inflow_pct', 0),
                'rank': data.get('rank', 0),
                'total': total_sectors,
                'change_pct': data.get('change_pct', 0),
            }

        # 模糊匹配：板块名可能不完全一致
        if flow_map:
            for key, data in flow_map.items():
                if sector_name in key or key in sector_name:
                    return {
                        'net_inflow': data.get('net_inflow', 0),
                        'net_inflow_pct': data.get('net_inflow_pct', 0),
                        'rank': data.get('rank', 0),
                        'total': total_sectors,
                        'change_pct': data.get('change_pct', 0),
                    }

        return {'net_inflow': None, 'net_inflow_pct': 0, 'rank': 0, 'total': total_sectors, 'change_pct': 0, 'has_data': False}

    def _get_sector_zt_count(self, sector_name: str) -> int:
        """获取板块内涨停家数"""
        if not sector_name or sector_name == '未知':
            return 0

        zt_pool = self.fetcher.get_limit_up_pool()
        count = 0
        for stock in zt_pool:
            stock_sector = stock.get('sector', '')
            if sector_name in stock_sector or stock_sector in sector_name:
                count += 1
        return count

    def _get_leader_status(self, sector_name: str) -> str:
        """
        判断板块龙头状态
        Returns: '强势' | '分歧' | '走弱' | '无数据'
        """
        if not sector_name or sector_name == '未知':
            return '无数据'

        zt_pool = self.fetcher.get_limit_up_pool()
        sector_stocks = [s for s in zt_pool 
                        if sector_name in s.get('sector', '') or s.get('sector', '') in sector_name]

        if not sector_stocks:
            return '走弱'  # 板块内无涨停

        # 找龙头：封单最大或连板最多。字段缺失按 0，不拿 None 去比大小。
        leader = max(
            sector_stocks,
            key=lambda x: (_as_number(x.get('limit_count'), 0), _as_number(x.get('seal_amount'), 0)),
        )

        seal_amount = _as_number(leader.get('seal_amount'), 0)
        limit_count = _as_number(leader.get('limit_count'), 0)

        # 强封 + 多连板 = 强势
        if seal_amount > 100_000_000 and limit_count >= 2:
            return '强势'
        elif seal_amount > 50_000_000:
            return '强势'
        elif len(sector_stocks) >= 2:
            return '分歧'  # 有涨停但封单一般
        else:
            return '分歧'

    def _detect_switching(self, sector_name: str, sector_flow: dict) -> str:
        """
        高低切换方向识别
        判断当前板块是资金的"切入方向"还是"切出方向"
        
        Returns: '被切入' | '被切出' | '中性'
        """
        if not sector_name or sector_name == '未知':
            return '中性'

        raw_inflow = sector_flow.get('net_inflow', 0)
        net_inflow = None if raw_inflow is None else _as_number(raw_inflow, 0)
        rank = _as_number(sector_flow.get('rank', 0), 0)
        total = _as_number(sector_flow.get('total', 1), 0)

        if total <= 0:
            return '中性'

        # 排名在前20% → 被切入方向
        if rank > 0 and rank <= max(1, total * 0.2):
            return '被切入'

        # 没有净流入时，后面的切入/切出都判断不了。
        if net_inflow is None:
            return '中性'
        
        # 排名在后20% + 净流出 → 被切出方向
        if rank > 0 and rank >= total * 0.8 and net_inflow < 0:
            return '被切出'
        
        # 净流入且排名中上
        if net_inflow > 0 and rank > 0 and rank <= total * 0.4:
            return '被切入'
        
        # 净流出且排名中下
        if net_inflow < 0 and rank > 0 and rank > total * 0.6:
            return '被切出'

        return '中性'

    def _calculate_score(self, sector_flow: dict, zt_count: int, 
                         leader_status: str, switching: str) -> Tuple[int, str]:
        """
        计算板块资金综合得分 (0-100)
        
        Returns: (score, status_label)
        """
        score = 50  # 基准分

        raw_inflow = sector_flow.get('net_inflow', 0)
        net_inflow = None if raw_inflow is None else _as_number(raw_inflow, 0)
        rank = _as_number(sector_flow.get('rank', 0), 0)
        total = _as_number(sector_flow.get('total', 1), 0)

        # === 1. 资金流向 (±25分) ===
        if net_inflow is not None:
            if net_inflow > 500_000_000:     # 净流入 > 5亿
                score += 25
            elif net_inflow > 100_000_000:   # 净流入 > 1亿
                score += 18
            elif net_inflow > 0:             # 小幅净流入
                score += 10
            elif net_inflow > -100_000_000:  # 小幅净流出
                score -= 10
            elif net_inflow > -500_000_000:  # 净流出 > 1亿
                score -= 18
            else:                            # 净流出 > 5亿
                score -= 25

        # === 2. 排名 (±10分) ===
        if total > 0 and rank > 0:
            rank_ratio = rank / total
            if rank_ratio <= 0.1:    # 前10%
                score += 10
            elif rank_ratio <= 0.3:  # 前30%
                score += 5
            elif rank_ratio >= 0.9:  # 后10%
                score -= 10
            elif rank_ratio >= 0.7:  # 后30%
                score -= 5

        # === 3. 板块涨停家数 (±10分) ===
        if zt_count >= 5:
            score += 10   # 板块效应很强
        elif zt_count >= 3:
            score += 7    # 有板块效应
        elif zt_count >= 1:
            score += 3
        else:
            score -= 5    # 板块内无涨停

        # === 4. 龙头状态 (±8分) ===
        if leader_status == '强势':
            score += 8
        elif leader_status == '分歧':
            score += 0
        elif leader_status == '走弱':
            score -= 8

        # === 5. 高低切换方向 (±12分) ===
        if switching == '被切入':
            score += 12
        elif switching == '被切出':
            score -= 12

        # 限制范围
        score = max(0, min(100, score))

        # 确定状态标签
        if score >= 65:
            status = '流入'
        elif score <= 35:
            status = '流出'
        else:
            status = '横盘'

        return score, status


# ========== 测试代码 ==========
if __name__ == "__main__":
    print("=" * 60)
    print("板块资金流向评分测试")
    print("=" * 60)

    fetcher = DataFetcher()
    scorer = SectorFlowScorer(fetcher)

    # 测试所有板块资金流向
    print("\n--- 所有板块资金流向 TOP10 ---")
    all_sectors = scorer.score_all_sectors()
    for i, s in enumerate(all_sectors[:10]):
        inflow_yi = s['net_inflow'] / 100_000_000
        print(f"  {i+1}. {s['sector']}: 净流入 {inflow_yi:.2f}亿 [{s['status']}]")

    # 测试个股板块评分
    test_codes = [('603083', '通信设备'), ('002706', None)]
    for code, sector in test_codes:
        print(f"\n--- 测试 {code} ---")
        result = scorer.score_sector(code, sector)
        print(f"  板块: {result['sector_name']}")
        print(f"  得分: {result['score']}")
        print(f"  状态: {result['status']}")
        d = result['details']
        inflow_yi = d['sector_net_inflow'] / 100_000_000 if d['sector_net_inflow'] else 0
        print(f"  净流入: {inflow_yi:.2f}亿")
        print(f"  排名: {d['sector_rank']}/{d['total_sectors']}")
        print(f"  涨停数: {d['sector_limit_up_count']}")
        print(f"  龙头: {d['sector_leader_status']}")
        print(f"  切换方向: {d['switching_direction']}")
