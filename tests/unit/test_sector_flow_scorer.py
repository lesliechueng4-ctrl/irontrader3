import unittest
from unittest.mock import patch

from data_source_client import DataSourceClient
from sector_flow_scorer import SectorFlowScorer


class _FetcherWithoutSectorData:
    def __init__(self):
        self.cache = {}
        self.source_client = None

    def _normalize_code(self, code):
        return str(code)

    def _get_cache(self, key):
        return self.cache.get(key)

    def _set_cache(self, key, value):
        self.cache[key] = value

    def get_limit_up_pool(self):
        return []

    def get_sector_money_flow_map(self):
        return {}


class SectorFlowScorerTest(unittest.TestCase):
    def test_missing_sector_is_neutral_not_outflow(self):
        scorer = SectorFlowScorer(_FetcherWithoutSectorData())

        result = scorer.score_sector("600000")

        self.assertEqual(result["score"], 50)
        self.assertEqual(result["status"], "未知")
        self.assertTrue(result["details"]["data_missing"])

    def test_missing_sector_money_flow_keeps_neutral_base(self):
        scorer = SectorFlowScorer(_FetcherWithoutSectorData())

        result = scorer.score_sector("600000", "半导体")

        self.assertEqual(result["score"], 50)
        self.assertEqual(result["status"], "未知")

    def test_missing_flow_numbers_do_not_crash_when_sector_has_limit_ups(self):
        class Fetcher(_FetcherWithoutSectorData):
            def get_sector_money_flow_map(self):
                return {
                    "电力": {
                        "net_inflow": None,
                        "net_inflow_pct": None,
                        "rank": None,
                        "change_pct": None,
                    },
                    "银行": {
                        "net_inflow": 20_000_000,
                        "net_inflow_pct": 1.2,
                        "rank": 3,
                        "change_pct": 0.4,
                    },
                }

            def get_limit_up_pool(self):
                return [
                    {"code": "600001", "sector": "半导体", "limit_count": 2, "seal_amount": None},
                    {"code": "600002", "sector": "半导体", "limit_count": None, "seal_amount": 80_000_000},
                ]

        scorer = SectorFlowScorer(Fetcher())

        unmatched = scorer.score_sector("600000", "半导体")
        self.assertIsInstance(unmatched["score"], int)
        self.assertEqual(unmatched["details"]["switching_direction"], "中性")
        self.assertEqual(unmatched["details"]["sector_leader_status"], "分歧")

        missing_rank = scorer.score_sector("600000", "电力")
        self.assertIsInstance(missing_rank["score"], int)
        self.assertEqual(missing_rank["details"]["switching_direction"], "中性")

        rows = scorer.score_all_sectors()
        self.assertEqual([row["sector"] for row in rows], ["银行", "电力"])
        self.assertEqual(rows[1]["status"], "横盘")

    def test_stock_sector_uses_eastmoney_f127_fallback(self):
        class Response:
            @staticmethod
            def json():
                return {"data": {"f127": "化学制药"}}

        class SourceClient:
            def get(self, *args, **kwargs):
                return type("Result", (), {"ok": True, "response": Response()})()

        fetcher = _FetcherWithoutSectorData()
        fetcher.source_client = SourceClient()
        scorer = SectorFlowScorer(fetcher)

        sector = scorer._get_stock_sector("603259")

        self.assertEqual(sector, "化学制药")
        self.assertEqual(fetcher.cache["stock_sector_603259"], "化学制药")

    def test_open_circuit_does_not_request_eastmoney_per_stock(self):
        calls = []

        class SourceClient:
            def is_circuit_open(self, source):
                return source == "eastmoney"

            def get(self, *args, **kwargs):
                calls.append(args)
                raise AssertionError("circuit is open")

            def note_source_down(self, *args, **kwargs):
                raise AssertionError("circuit is already open")

        fetcher = _FetcherWithoutSectorData()
        fetcher.source_client = SourceClient()
        scorer = SectorFlowScorer(fetcher)
        codes = [f"{600000 + i:06d}" for i in range(12)]

        with patch("sector_flow_scorer.ak.stock_individual_info_em", side_effect=AssertionError("no akshare")):
            table = scorer.prepare_sectors(codes)
            for code in codes:
                self.assertEqual(scorer._get_stock_sector(code), "未知")

        self.assertEqual(calls, [])
        self.assertEqual(set(table), set(codes))

    def test_disconnect_issues_one_batch_request_not_one_per_stock(self):
        class SourceClient:
            def __init__(self):
                self.calls = []
                self.open = False

            def is_circuit_open(self, source):
                return self.open and source == "eastmoney"

            def note_source_down(self, source, error=""):
                if source == "eastmoney":
                    self.open = True

            def get(self, source, url, **kwargs):
                self.calls.append(source)
                return type("Result", (), {
                    "ok": False,
                    "response": None,
                    "circuit_open": False,
                    "error": "RemoteDisconnected: Remote end closed connection without response",
                })()

        fetcher = _FetcherWithoutSectorData()
        client = SourceClient()
        fetcher.source_client = client
        scorer = SectorFlowScorer(fetcher)
        codes = [f"{600100 + i:06d}" for i in range(8)]
        ak_calls = []

        with patch(
            "sector_flow_scorer.ak.stock_individual_info_em",
            side_effect=lambda **kwargs: ak_calls.append(kwargs),
        ):
            table = scorer.prepare_sectors(codes)
            for code in codes:
                self.assertEqual(scorer._get_stock_sector(code), "未知")

        self.assertEqual(client.calls, ["eastmoney"])
        self.assertEqual(ak_calls, [])
        self.assertTrue(all(table[code] == "未知" for code in codes))

    def test_prepare_uses_cache_pool_and_one_batch(self):
        class Response:
            @staticmethod
            def json():
                return {"data": {"diff": [
                    {"f12": "600003", "f127": "软件开发"},
                    {"f12": "600004", "f100": "电力"},
                ]}}

        class SourceClient:
            def __init__(self):
                self.calls = []

            def is_circuit_open(self, source):
                return False

            def get(self, source, url, **kwargs):
                self.calls.append(kwargs.get("params", {}).get("secids", ""))
                return type("Result", (), {
                    "ok": True,
                    "response": Response(),
                    "circuit_open": False,
                    "error": "",
                })()

        fetcher = _FetcherWithoutSectorData()
        fetcher.cache["stock_sector_600001"] = "银行"
        fetcher.get_limit_up_pool = lambda: [{"code": "600002", "sector": "化学制药"}]
        client = SourceClient()
        fetcher.source_client = client
        scorer = SectorFlowScorer(fetcher)

        table = scorer.prepare_sectors(["600001", "600002", "600003", "600004", "600005"])

        self.assertEqual(len(client.calls), 1)
        self.assertNotIn("600001", client.calls[0])
        self.assertNotIn("600002", client.calls[0])
        self.assertIn("1.600003", client.calls[0])
        self.assertEqual(table["600001"], "银行")
        self.assertEqual(table["600002"], "化学制药")
        self.assertEqual(table["600003"], "软件开发")
        self.assertEqual(table["600004"], "电力")
        self.assertEqual(table["600005"], "未知")
        self.assertEqual(scorer._get_stock_sector("600003"), "软件开发")
        self.assertEqual(len(client.calls), 1)

    def test_shared_circuit_from_data_source_client_skips_the_batch(self):
        client = DataSourceClient()
        client.note_source_down("eastmoney", "RemoteDisconnected: closed")
        calls = []
        client.get = lambda *args, **kwargs: calls.append(args)

        fetcher = _FetcherWithoutSectorData()
        fetcher.source_client = client
        scorer = SectorFlowScorer(fetcher)
        codes = ["603232", "600519", "000001"]

        with patch("sector_flow_scorer.ak.stock_individual_info_em", side_effect=AssertionError("no akshare")):
            table = scorer.prepare_sectors(codes)

        self.assertEqual(calls, [])
        self.assertTrue(all(table[code] == "未知" for code in codes))

    def test_single_stock_sector_skips_redundant_akshare_when_source_client_present(self):
        class SourceClient:
            def is_circuit_open(self, source):
                return False

            def get(self, *args, **kwargs):
                return type("Result", (), {"ok": True, "response": type("R", (), {"json": staticmethod(lambda: {"data": {}})})()})()

        fetcher = _FetcherWithoutSectorData()
        fetcher.source_client = SourceClient()
        scorer = SectorFlowScorer(fetcher)

        with patch("sector_flow_scorer.ak.stock_individual_info_em", side_effect=AssertionError("should not fall back to akshare")):
            self.assertEqual(scorer._get_stock_sector("603259"), "未知")


if __name__ == "__main__":
    unittest.main()
