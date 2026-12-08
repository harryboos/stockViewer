"""Unit tests for upgraded multi-provider stock data sources and failover chains."""
from __future__ import annotations

import unittest
from contextlib import nullcontext
from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from backend import database
from backend.data_sources import MarketDataService
from backend.eastmoney import EastmoneyClient
from backend.probe_sources import probe_stocks
from backend.sina import SinaClient
from backend.tencent import TencentClient, tencent_code


def _qt_line(
    prefixed: str,
    name: str,
    symbol: str,
    *,
    close: str = "1502.00",
    pre_close: str = "1532.88",
    opening: str = "1535.00",
    high: str = "1535.00",
    low: str = "1502.00",
    vol: str = "40335",
    amount_yuan: str = "6113999599",
    amount_wan: str = "611400",
    amount_wan_exact: str = "611399.9599",
    turnover: str = "0.32",
    pe_ttm: str = "22.85",
    amplitude: str = "2.15",
    float_mv: str = "18776.23",
    total_mv: str = "18776.23",
    pb: str = "6.92",
    vol_ratio: str = "0.97",
    change: str = "-30.88",
    pct_chg: str = "-2.01",
    stamp: str = "20261208161447",
    stock_type: str = "GP-A",
    div_yield: str = "3.46",
) -> str:
    fields = [""] * 70
    fields[0] = "1"
    fields[1] = name
    fields[2] = symbol
    fields[3] = close
    fields[4] = pre_close
    fields[5] = opening
    fields[6] = vol
    fields[30] = stamp
    fields[31] = change
    fields[32] = pct_chg
    fields[33] = high
    fields[34] = low
    fields[35] = f"{close}/{vol}/{amount_yuan}"
    fields[36] = vol
    fields[37] = amount_wan
    fields[38] = turnover
    fields[39] = pe_ttm
    fields[43] = amplitude
    fields[44] = float_mv
    fields[45] = total_mv
    fields[46] = pb
    fields[49] = vol_ratio
    fields[57] = amount_wan_exact
    fields[61] = stock_type
    fields[64] = div_yield
    return f'v_{prefixed}="{"~".join(fields)}";'


class TencentStockSourceTests(unittest.TestCase):
    def test_tencent_code_handles_all_boards(self) -> None:
        self.assertEqual(tencent_code("600519.SH"), ("sh600519", "600519"))
        self.assertEqual(tencent_code("000001"), ("sz000001", "000001"))
        self.assertEqual(tencent_code("300750.SZ"), ("sz300750", "300750"))
        self.assertEqual(tencent_code("688981"), ("sh688981", "688981"))
        self.assertEqual(tencent_code("920002.BJ"), ("bj920002", "920002"))
        with self.assertRaises(ValueError):
            tencent_code("INVALID")

    def test_qt_quotes_normalizes_star_shares_vs_lots_suspended_ohlc_and_dividend(self) -> None:
        client = TencentClient()
        body = "\n".join(
            [
                _qt_line("sh600519", "贵州茅台", "600519", vol="40335", div_yield="3.46"),
                _qt_line(
                    "sh688981", "中芯国际", "688981",
                    close="128.90", pre_close="127.28", opening="128.00", high="131.39", low="124.00",
                    vol="36927875", amount_yuan="4730037742", div_yield="0.00",
                ),
                _qt_line(
                    "bj830799", "艾融软件", "830799",
                    close="34.28", pre_close="34.28", opening="0.00", high="0.00", low="0.00",
                    vol="0", amount_yuan="0", amount_wan="0", amount_wan_exact="0",
                    change="0.00", pct_chg="0.00", div_yield="0.00",
                ),
                _qt_line("sh600000", "未来错误", "600000", stamp="20991231150000"),
            ]
        )
        with patch.object(client, "_request_text", return_value=body):
            quotes = client.qt_quotes(["600519.SH", "688981.SH", "830799.BJ", "600000.SH"])

        by_code = {item["tsCode"]: item for item in quotes}
        self.assertEqual(set(by_code), {"600519.SH", "688981.SH", "830799.BJ"})

        moutai = by_code["600519.SH"]
        self.assertEqual(moutai["vol"], 4_033_500.0)
        self.assertEqual(moutai["amount"], 6_113_999_599.0)
        self.assertEqual(moutai["peTtm"], 22.85)
        self.assertEqual(moutai["dividendYield"], 3.46)
        self.assertEqual(moutai["tradeDate"], "20261208")
        self.assertEqual(moutai["quoteTime"], "16:14")

        smic = by_code["688981.SH"]
        self.assertEqual(smic["market"], "科创板")
        self.assertEqual(smic["vol"], 36_927_875.0)  # STAR reports shares directly, not lots.
        self.assertEqual(smic["dividendYield"], 0.0)

        suspended = by_code["830799.BJ"]
        self.assertEqual(suspended["exchange"], "BSE")
        self.assertIsNone(suspended["open"])
        self.assertIsNone(suspended["high"])
        self.assertIsNone(suspended["low"])
        self.assertEqual(suspended["close"], 34.28)

        # Dividend yield cache was populated by qt_quotes and preserves 0.0.
        self.assertEqual(client.cached_dividend_yield("600519"), (True, 3.46))
        self.assertEqual(client.cached_dividend_yield("688981"), (True, 0.0))

    def test_stock_history_handles_qfq_star_bse_pct_chg_and_host_failover(self) -> None:
        client = TencentClient()
        payload = {
            "data": {
                "sh688981": {
                    "day": [
                        ["2026-11-30", "100.0", "100.0", "102.0", "99.0", "1000000", {}, "1.0", "10000.0"],
                        ["2026-12-01", "101.0", "105.0", "106.0", "100.0", "2000000", {}, "1.5", "20500.0"],
                        ["2026-12-02", "105.0", "105.0", "106.0", "104.0", "1500000", {}, "1.2", "15750.0"],
                        # Conflicting duplicate on 2026-12-02 must drop that date cleanly.
                        ["2026-12-02", "105.0", "110.0", "111.0", "104.0", "1500000", {}, "1.2", "15750.0"],
                    ]
                }
            }
        }
        with patch.object(client, "_request_json", side_effect=[RuntimeError("host1 down"), payload]) as req:
            rows = client.stock_history("688981", date(2026, 12, 1), date(2026, 12, 8))

        self.assertEqual(req.call_count, 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], "20261201")
        self.assertEqual(rows[0]["vol"], 2_000_000.0)  # STAR shares preserved
        self.assertEqual(rows[0]["amount"], 205_000_000.0)
        self.assertEqual(rows[0]["pctChg"], 5.0)  # computed from 2026-11-30 pre-window close

        bse_payload = {
            "data": {
                "bj920002": {
                    "qfqday": [
                        ["2026-12-08", "42.37", "44.32", "44.88", "42.08", "8963.00", {}, "2.01", "3920.94"],
                    ]
                }
            }
        }
        with patch.object(client, "_request_json", return_value=bse_payload):
            bse_rows = client.stock_history("920002", date(2026, 12, 1), date(2026, 12, 8))
        self.assertEqual(bse_rows[0]["vol"], 896_300.0)  # BSE lots * 100
        self.assertEqual(bse_rows[0]["amount"], 39_209_400.0)

    def test_index_turnover_history_intersects_shanghai_and_shenzhen(self) -> None:
        client = TencentClient()
        sh = {"data": {"sh000001": {"day": [
            ["2026-12-07", "3600", "3610", "3620", "3590", "100", {}, "0.9", "70000000"],
            ["2026-12-08", "3600", "3639", "3644", "3583", "100", {}, "0.9", "74314196.03"],
        ]}}}
        sz = {"data": {"sz399106": {"day": [
            ["2026-12-08", "1998", "2044", "2050", "1985", "100", {}, "2.3", "81459875.78"],
        ]}}}
        with patch.object(client, "_request_json", side_effect=[sh, sz]):
            rows = client.index_turnover_history(date(2026, 12, 1), date(2026, 12, 8))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], "20261208")
        self.assertAlmostEqual(rows[0]["turnover"], (74314196.03 + 81459875.78) * 10_000.0, places=2)


class SinaAndEastmoneySourceTests(unittest.TestCase):
    def test_sina_batch_quotes_parses_exact_shares_yuan_and_skips_invalid(self) -> None:
        client = SinaClient()
        raw = "\n".join([
            'var hq_str_sh600519="贵州茅台,1535.000,1532.880,1502.000,1535.000,1502.000,1502.000,1502.010,4033479,6113999599.000,'
            '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-08,15:34:58,00,";',
            'var hq_str_bj920002="万达轴承,0.000,42.300,44.320,0.000,0.000,0,0,896330,39209352.680,'
            '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-08,15:30:01,00,";',
            'var hq_str_sh999999="";',
        ])
        with patch.object(client, "_request_text", return_value=raw):
            quotes = client.batch_quotes(["600519.SH", "920002.BJ", "999999.SH"])
        self.assertEqual(len(quotes), 2)
        self.assertEqual(quotes[0]["vol"], 4_033_479.0)
        self.assertEqual(quotes[0]["amount"], 6_113_999_599.0)
        self.assertEqual(quotes[0]["tradeDate"], "20261208")
        self.assertEqual(quotes[0]["quoteTime"], "15:34")
        self.assertIsNone(quotes[1]["open"])
        self.assertEqual(quotes[1]["exchange"], "BSE")

    def test_eastmoney_direct_stock_history_and_dividend_yield(self) -> None:
        client = EastmoneyClient()
        klines = [
            "2026-12-08,1535.0,1502.0,1535.0,1502.0,40335,6113999599,2.15,-2.01,-30.88,0.32",
            "2026-12-07,1500.0,1532.88,1540.0,1490.0,30000,4500000000,3.0,1.2,18.0,0.25",
        ]
        with patch.object(client, "_history_rows", return_value=klines):
            rows = client.stock_history("600519", date(2026, 12, 1), date(2026, 12, 8))
        self.assertEqual([r["date"] for r in rows], ["20261207", "20261208"])
        self.assertEqual(rows[-1]["vol"], 4_033_500.0)
        self.assertEqual(rows[-1]["amount"], 6_113_999_599.0)

        today_iso = date.today().isoformat()
        fake_response = Mock()
        fake_response.json.return_value = {
            "result": {"data": [{"SECURITY_CODE": "600519", "EX_DIVIDEND_DATE": f"{today_iso} 00:00:00", "PRETAX_BONUS_RMB": 519.81}]}
        }
        fake_session = Mock()
        fake_session.get.return_value = fake_response
        with (patch.object(client, "_session", return_value=fake_session),
              patch("backend.eastmoney.requests.utils.get_environ_proxies", return_value={})):
            dv = client.dividend_yield("600519", 1502.0)
        self.assertEqual(dv, 3.46)


class MarketDataUpgradedOrchestrationTests(unittest.TestCase):
    def test_default_spot_source_prefers_tencent_and_falls_back_to_eastmoney(self) -> None:
        eastmoney, tencent = Mock(), Mock()
        tx_frame = pd.DataFrame([{"代码": "600519", "名称": "贵州茅台", "最新价": 1502.0}])
        em_frame = pd.DataFrame([{"代码": "600519", "名称": "贵州茅台", "最新价": 1502.0}])
        tencent.spot_frame.return_value = tx_frame
        service = MarketDataService(eastmoney_client=eastmoney, tencent_client=tencent)
        frame, source, _ = service._spot_frame()
        self.assertIs(frame, tx_frame)
        self.assertIn("腾讯", source)
        self.assertFalse(service._is_fallback_source(source))
        eastmoney.spot_frame.assert_not_called()

        # When Tencent fails, fall back cleanly to Eastmoney and mark as fallback.
        tencent.spot_frame.side_effect = RuntimeError("tencent down")
        eastmoney.spot_frame.return_value = em_frame
        frame2, source2, _ = service._spot_frame()
        self.assertIs(frame2, em_frame)
        self.assertIn("东方财富", source2)
        self.assertTrue(service._is_fallback_source(source2))

    def test_refresh_quotes_uses_fast_tencent_and_sina_before_full_snapshot(self) -> None:
        tencent, sina = Mock(), Mock()
        tencent.qt_quotes.return_value = [{"tsCode": "600519.SH", "symbol": "600519", "source": "腾讯证券 · 实时行情"}]
        sina.batch_quotes.return_value = [{"tsCode": "920002.BJ", "symbol": "920002", "source": "新浪财经 · 实时行情"}]
        service = MarketDataService(tencent_client=tencent, sina_client=sina)
        saved = {"600519.SH": {"tsCode": "600519.SH"}, "920002.BJ": {"tsCode": "920002.BJ"}}
        with (patch.object(service, "market_snapshot", side_effect=AssertionError("must not download full market")),
              patch.object(service, "sync_catalog"),
              patch.object(database, "get_quotes", side_effect=[{}, saved]),
              patch.object(database, "upsert_stock_basics") as upsert_basics,
              patch.object(database, "upsert_quotes") as upsert_quotes,
              patch.object(database, "set_meta")):
            result = service.refresh_quotes(["600519.SH", "920002.BJ"], force=True)
        self.assertEqual(set(result), {"600519.SH", "920002.BJ"})
        self.assertEqual(len(upsert_quotes.call_args.args[0]), 2)
        upsert_basics.assert_called_once()

    def test_enrich_quotes_merges_same_date_only(self) -> None:
        tencent = Mock()
        tencent.qt_quotes.return_value = [
            {"tsCode": "600519.SH", "tradeDate": "20261208", "open": 1535.0, "high": 1535.0, "low": 1502.0, "dividendYield": 3.46, "amount": 6_113_999_599.0},
            {"tsCode": "000001.SZ", "tradeDate": "20261207", "open": 11.0, "dividendYield": 5.0},
        ]
        service = MarketDataService(tencent_client=tencent)
        rows = [
            {"tsCode": "600519.SH", "tradeDate": "20261208", "open": None, "high": None, "low": None, "amount": 6_114_000_000.0},
            {"tsCode": "000001.SZ", "tradeDate": "20261208", "open": None, "high": None, "low": None, "amount": 1_720_920_000.0},
        ]
        enriched = service.enrich_quotes(rows)
        self.assertEqual(enriched[0]["open"], 1535.0)
        self.assertEqual(enriched[0]["dividendYield"], 3.46)
        self.assertEqual(enriched[0]["amount"], 6_113_999_599.0)
        # Date mismatch on 000001.SZ must never be merged.
        self.assertIsNone(enriched[1]["open"])
        self.assertNotIn("dividendYield", enriched[1])

    def test_history_and_batch_prefer_tencent_and_fallback_to_baostock(self) -> None:
        tencent = Mock()
        tx_bars = [{"date": "20261208", "close": 1502.0}]
        tencent.stock_history.side_effect = lambda symbol, start, end: tx_bars if symbol == "600519" else (_ for _ in ()).throw(RuntimeError("miss"))
        service = MarketDataService(tencent_client=tencent)
        bs_bars = [{"date": "20261208", "close": 12.19}]
        with (patch.object(service, "_baostock_session", return_value=nullcontext(Mock())) as bs_session,
              patch.object(service, "_query_baostock_history", return_value=bs_bars)):
            batch = service.history_batch(["600519", "000001"])
        self.assertEqual(batch["600519"], tx_bars)
        self.assertEqual(batch["000001"], bs_bars)
        bs_session.assert_called_once()

    def test_index_turnover_history_prefers_tencent_then_baostock(self) -> None:
        tencent = Mock()
        tx_rows = [{"date": "20261208", "turnover": 1_557_740_718_100.0}]
        tencent.index_turnover_history.return_value = tx_rows
        service = MarketDataService(tencent_client=tencent)
        with (patch.object(service, "_cached_json_any", return_value=None),
              patch.object(service, "_baostock_index_turnover_history") as bs_fallback,
              patch.object(database, "set_meta")):
            rows, error = service._index_turnover_history()
        self.assertIsNone(error)
        self.assertEqual(rows, tx_rows)
        bs_fallback.assert_not_called()

        tencent.index_turnover_history.side_effect = RuntimeError("down")
        bs_rows = [{"date": "20261208", "turnover": 1_557_740_718_027.5}]
        with (patch.object(service, "_cached_json_any", return_value=None),
              patch.object(service, "_baostock_index_turnover_history", return_value=bs_rows),
              patch.object(database, "set_meta")):
            rows2, error2 = service._index_turnover_history()
        self.assertIsNone(error2)
        self.assertEqual(rows2, bs_rows)

    def test_hot_concept_snapshot_uses_ths_first_and_falls_back_to_eastmoney(self) -> None:
        service = MarketDataService(sector_source="ths")
        ths_result = {"tradeDate": "20261208", "source": "同花顺公开行情", "concepts": [{"name": "芯片", "code": "THS:885756", "stocks": []}], "error": None}
        with (patch.object(database, "get_meta", return_value=None),
              patch.object(database, "set_meta"),
              patch.object(service, "_hot_concepts_from_ths", return_value=ths_result),
              patch.object(service, "_hot_concepts_from_eastmoney") as em_hot):
            result = service.hot_concept_snapshot()
        self.assertEqual(result["source"], "同花顺公开行情")
        em_hot.assert_not_called()

        em_result = {"tradeDate": "20261208", "source": "东方财富概念板块", "concepts": [{"name": "算力", "code": "BK1136", "stocks": []}], "error": None}
        with (patch.object(database, "get_meta", return_value=None),
              patch.object(database, "set_meta"),
              patch.object(service, "_hot_concepts_from_ths", side_effect=RuntimeError("ths blocked")),
              patch.object(service, "_hot_concepts_from_eastmoney", return_value=em_result)):
            fallback = service.hot_concept_snapshot(force=True)
        self.assertEqual(fallback["source"], "东方财富概念板块")

    def test_probe_stocks_reports_available_and_unavailable_safely(self) -> None:
        with (patch("backend.tencent.TencentClient.qt_quotes", return_value=[{"tsCode": "600519.SH", "tradeDate": "20261208", "dividendYield": 3.46}]),
              patch("backend.sina.SinaClient.batch_quotes", return_value=[{"tsCode": "600519.SH", "tradeDate": "20261208"}]),
              patch("backend.tencent.TencentClient.stock_history", return_value=[{"date": "20261208", "close": 1502.0}]),
              patch("backend.tencent.TencentClient.index_turnover_history", return_value=[{"date": "20261208", "turnover": 1.5e12}]),
              patch("backend.data_sources.MarketDataService._baostock_history", return_value=[{"date": "20261208", "close": 1502.0}]),
              patch("backend.eastmoney.EastmoneyClient.stock_history", side_effect=RuntimeError("RemoteDisconnected"))):
            results = probe_stocks()
        by_name = {item["source"]: item for item in results}
        self.assertEqual(by_name["tencent_qt_quotes"]["status"], "available")
        self.assertTrue(by_name["tencent_qt_quotes"]["hasDividendYield"])
        self.assertTrue(by_name["tencent_stock_history_qfq"]["supportsBse"])
        self.assertEqual(by_name["eastmoney_stock_history"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
