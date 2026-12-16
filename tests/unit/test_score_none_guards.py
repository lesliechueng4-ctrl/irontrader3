import unittest

from fundamental_scorer import FundamentalScorer
from stock_fund_analyzer import StockFundAnalyzer


class _Fetcher:
    pass


class NoneScoreGuardTest(unittest.TestCase):
    def test_fundamental_score_treats_missing_growth_as_zero(self):
        scorer = FundamentalScorer(_Fetcher())
        score = scorer._calculate_score(
            {
                "revenue_growth": None,
                "profit_growth": None,
                "roe": None,
                "gross_margin": None,
                "net_margin": None,
            },
            {"pe_ttm": None, "pb": None},
            {"rating_count": None, "buy_count": None, "target_price": None},
            True,
            True,
        )
        self.assertIsInstance(score, int)
        self.assertGreaterEqual(score, 0)
        self.assertLessEqual(score, 100)

    def test_fund_score_skips_missing_main_inflow(self):
        analyzer = StockFundAnalyzer(_Fetcher())
        fund_flow = {
            "today_has_data": True,
            "five_day_has_data": False,
            "main_net_inflow_today": None,
            "main_net_inflow_trend": "数据不足",
        }
        dragon = {
            "has_data": True,
            "institution_net": None,
            "northbound_net": None,
            "hot_money_net": None,
        }
        margin = {"has_data": True, "margin_balance_change": None}

        signal = analyzer._determine_signal(fund_flow, dragon, margin)
        score = analyzer._calculate_score(fund_flow, dragon, margin, signal)

        self.assertEqual(signal, "数据不足")
        self.assertIsInstance(score, int)


if __name__ == "__main__":
    unittest.main()
