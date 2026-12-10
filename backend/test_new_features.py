"""Tests for Rule/AI Scorecard, Stock Fundamentals/Events, and Full-Market Screener."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from backend import database, research_store, screener, selection_history, stock_fundamentals
from backend.main import app
from backend.tencent import TencentClient


def _outcome(return_pct: float, *, status: str = "completed", sse_excess: float = 1.0,
             star_excess: float = 0.5, drawdown: float = -3.0) -> dict:
    return {
        "status": status,
        "returnPct": return_pct if status == "completed" else None,
        "maxDrawdownPct": drawdown if status == "completed" else None,
        "entryDate": "2026-11-02",
        "exitDate": "2026-11-16",
        "note": "ok",
        "benchmarks": {
            "sh000001": {"name": "上证指数", "returnPct": 1.0, "excessPct": sse_excess} if status == "completed" else {},
            "sh000688": {"name": "科创50", "returnPct": 1.5, "excessPct": star_excess} if status == "completed" else {},
        },
    }


class ScorecardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_patch = patch.object(database, "DATABASE_PATH", Path(self.tmp.name) / "scorecard.sqlite3")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        database.initialize()

    def _insert_report(self, run_date: str, key: str, name: str, published_at: str, picks: list[dict], outcomes: dict[str, dict]) -> int:
        with database.connection() as db:
            cur = db.execute(
                """INSERT INTO selection_reports (run_date, strategy_key, name, published_at, picks_json, origin)
                   VALUES (?,?,?,?,?,'first_success')""",
                (run_date, key, name, published_at, json.dumps(picks, ensure_ascii=False)),
            )
            report_id = int(cur.lastrowid)
            for code, value in outcomes.items():
                db.execute(
                    "INSERT INTO selection_outcomes VALUES (?,?,?,?,?)",
                    (report_id, code, 10, json.dumps(value, ensure_ascii=False), published_at),
                )
        return report_id

    def test_scorecard_computes_cohorts_consensus_latest_entry_and_paired_comparison(self) -> None:
        # Day 1: BOTH rule and AI ran. Stock 600519 appears in both -> consensus uses latest published_at (AI's outcome: +12%).
        self._insert_report(
            "2026-11-01", "rule:momentum", "价格动量", "2026-11-01T18:10:00+08:00",
            [{"code": "600519", "name": "贵州茅台", "reason": "动量强"}, {"code": "000001", "name": "平安银行", "reason": "动量次"}],
            {"600519": _outcome(8.0, sse_excess=5.0), "000001": _outcome(-4.0, sse_excess=-5.0)},
        )
        self._insert_report(
            "2026-11-01", "ai:deepseek", "deepseek-flash", "2026-11-01T19:00:00+08:00",
            [{"code": "600519", "name": "贵州茅台", "reason": "AI看好"}],
            {"600519": _outcome(12.0, sse_excess=9.0)},
        )
        # Day 2: ONLY rule ran -> must NOT pollute pairedComparison.
        self._insert_report(
            "2026-11-05", "rule:momentum", "价格动量", "2026-11-05T18:10:00+08:00",
            [{"code": "300750", "name": "宁德时代", "reason": "动量强"}],
            {"300750": _outcome(20.0, sse_excess=15.0)},
        )
        # Custom saved strategy
        self._insert_report(
            "2026-11-05", "custom:1", "自建 · 低估动量", "2026-11-05T18:30:00+08:00",
            [{"code": "601318", "name": "中国平安", "reason": "低估值"}],
            {"601318": _outcome(6.0, sse_excess=3.0)},
        )

        payload = selection_history.history_payload(sessions=10)
        by_key = {row["key"]: row for row in payload["summaries"]}

        # Rule metrics: [8, -4, 20] -> mean=8.0, median=8.0, best=20, worst=-4, avgWin=14, avgLoss=-4, winLossRatio=3.5
        rule_row = by_key["rule:momentum"]
        self.assertEqual(rule_row["family"], "rule")
        self.assertEqual(rule_row["sampleCount"], 3)
        self.assertAlmostEqual(rule_row["averageReturnPct"], 8.0)
        self.assertAlmostEqual(rule_row["medianReturnPct"], 8.0)
        self.assertEqual(rule_row["bestReturnPct"], 20.0)
        self.assertEqual(rule_row["worstReturnPct"], -4.0)
        self.assertEqual(rule_row["winLossRatio"], 3.5)

        # Consensus used latest published_at (+12.0%, NOT +8.0%) to avoid lookahead!
        consensus = by_key["consensus:multi"]
        self.assertEqual(consensus["family"], "consensus")
        self.assertEqual(consensus["sampleCount"], 1)
        self.assertEqual(consensus["averageReturnPct"], 12.0)
        self.assertIsNone(consensus["winLossRatio"])  # No losers -> never divide by zero

        # Cohorts separate rule / ai / consensus / custom accurately.
        self.assertEqual(payload["cohorts"]["rule"]["sampleCount"], 3)
        self.assertEqual(payload["cohorts"]["ai"]["sampleCount"], 1)
        self.assertEqual(payload["cohorts"]["consensus"]["sampleCount"], 1)
        self.assertEqual(payload["cohorts"]["custom"]["sampleCount"], 1)

        # Paired comparison includes ONLY 2026-11-01 (excludes Day 2's +20% rule outlier!).
        paired = payload["pairedComparison"]
        self.assertEqual(paired["sharedDays"], 1)
        self.assertEqual(paired["sharedRunDates"], ["2026-11-01"])
        self.assertAlmostEqual(paired["rule"]["averageReturnPct"], 2.0)  # mean(8, -4) = 2.0
        self.assertAlmostEqual(paired["ai"]["averageReturnPct"], 12.0)


class FundamentalsAndEventsTests(unittest.TestCase):
    def test_valuation_band_ignores_negative_pe_and_computes_percentile(self) -> None:
        band = stock_fundamentals.valuation_band([-10.0, 10.0, 20.0, 30.0, 40.0], 20.0)
        self.assertEqual(band["sampleCount"], 4)
        self.assertEqual(band["min"], 10.0)
        self.assertEqual(band["median"], 25.0)
        self.assertEqual(band["max"], 40.0)
        self.assertEqual(band["percentile"], 37.5)

        loss_band = stock_fundamentals.valuation_band([10.0, 20.0, 30.0], -5.0)
        self.assertEqual(loss_band["current"], -5.0)
        self.assertIsNone(loss_band["percentile"])

    def test_fetch_fundamentals_parses_financials_valuation_and_baostock_fallback(self) -> None:
        f10_rows = [{
            "REPORT_DATE": "2026-09-30 00:00:00", "REPORT_DATE_NAME": "2026三季报",
            "TOTALOPERATEREVE": 133_283_652_508.95, "TOTALOPERATEREVETZ": 1.82,
            "PARENTNETPROFIT": 64_467_425_981.95, "PARENTNETPROFITTZ": -0.25,
            "KCFJCXSYJLR": 64_324_824_599.18, "KCFJCXSYJLRTZ": -0.55,
            "ROEJQ": 24.47, "XSMLL": 89.58, "XSJLL": 50.94, "ZCFZL": 11.90,
            "EPSJB": 51.53, "BPS": 216.95, "MGJYXJJE": 67.24,
        }]
        val_rows = [
            {"TRADE_DATE": "2024-01-02 00:00:00", "PE_TTM": 20.0, "PB_MRQ": 6.0, "PS_TTM": 9.0, "PCF_OCF_TTM": 15.0},
            {"TRADE_DATE": "2026-12-10 00:00:00", "PE_TTM": 23.21, "PB_MRQ": 7.03, "PS_TTM": 10.93, "PCF_OCF_TTM": 17.76},
        ]

        def fake_dc(url: str, params: dict) -> list[dict]:
            if params.get("type") == "RPT_F10_FINANCE_MAINFINADATA":
                return f10_rows
            return val_rows

        with (patch.object(stock_fundamentals, "_dc_get_rows", side_effect=fake_dc),
              patch.object(stock_fundamentals.market_data, "dividend_yield", return_value=3.46)):
            result = stock_fundamentals.fetch_fundamentals("600519")

        self.assertEqual(result["periods"][0]["reportName"], "2026三季报")
        self.assertEqual(result["periods"][0]["roe"], 24.47)
        self.assertEqual(result["valuation"]["peTtm"]["current"], 23.21)
        self.assertEqual(result["valuation"]["peTtm"]["percentile"], 75.0)
        self.assertEqual(result["valuation"]["dividendYield"], 3.46)
        self.assertEqual(result["warnings"], [])

        # Fallback to BaoStock when Eastmoney F10 fails.
        fallback_periods = [{"reportDate": "2026-09-30", "reportName": "2026三季报", "roe": 20.0}]
        with (patch.object(stock_fundamentals, "_eastmoney_financials", side_effect=RuntimeError("down")),
              patch.object(stock_fundamentals, "_baostock_financials", return_value=fallback_periods),
              patch.object(stock_fundamentals, "_valuation_history", side_effect=RuntimeError("down")),
              patch.object(stock_fundamentals.market_data, "dividend_yield", return_value=None)):
            degraded = stock_fundamentals.fetch_fundamentals("600519")
        self.assertIn("BaoStock", degraded["financialSource"])
        self.assertEqual(len(degraded["periods"]), 1)
        self.assertIn("历史估值分位暂不可用", degraded["warnings"])

    def test_fetch_events_converts_unlock_units_and_builds_risk_flags(self) -> None:
        today = datetime.now(database.CHINA_TZ).date()
        soon_unlock = (today + timedelta(days=30)).isoformat()
        recent_notice = (today - timedelta(days=10)).isoformat()

        def fake_dc(url: str, params: dict) -> list[dict]:
            name = params.get("reportName")
            if name == "RPT_LIFT_STAGE":
                return [{
                    "FREE_DATE": f"{soon_unlock} 00:00:00", "FREE_SHARES_TYPE": "定向增发机构配售股份",
                    "CURRENT_FREE_SHARES": 54718.2, "LIFT_MARKET_CAP": 6949212.3, "TOTAL_RATIO": 0.0639,
                }]
            if name == "RPT_PUBLIC_OP_NEWPREDICT":
                return [{
                    "REPORT_DATE": "2026-12-31 00:00:00", "NOTICE_DATE": f"{recent_notice} 00:00:00",
                    "PREDICT_TYPE": "预减", "ADD_AMP_LOWER": -40.0, "ADD_AMP_UPPER": -20.0, "PREDICT_CONTENT": "业绩预减说明",
                }]
            if name == "RPT_SHARE_HOLDER_INCREASE":
                return [{
                    "HOLDER_NAME": "某大股东", "DIRECTION": "减持", "CHANGE_NUM": 100.0,
                    "HOLD_RATIO": 0.5, "END_DATE": f"{recent_notice} 00:00:00", "NOTICE_DATE": f"{recent_notice} 00:00:00",
                }]
            if name == "RPT_SHAREBONUS_DET":
                raise RuntimeError("dividend timeout")
            return []

        with patch.object(stock_fundamentals, "_dc_get_rows", side_effect=fake_dc):
            events = stock_fundamentals.fetch_events("688981")

        self.assertEqual(len(events["unlocks"]), 1)
        self.assertEqual(events["unlocks"][0]["totalRatioPct"], 6.39)
        self.assertEqual(events["unlocks"][0]["freeShares"], 547_182_000.0)
        self.assertEqual(events["unlocks"][0]["marketCap"], 69_492_123_000.0)
        self.assertTrue(events["unlocks"][0]["upcoming"])
        self.assertEqual(len(events["riskFlags"]), 3)
        self.assertIn("分红派息数据暂不可用", events["warnings"])


class ScreenerAndCustomStrategyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_patch = patch.object(database, "DATABASE_PATH", Path(self.tmp.name) / "screener.sqlite3")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        database.initialize()

        self.snapshot = [
            {
                "tsCode": "600519.SH", "symbol": "600519", "name": "贵州茅台", "market": "主板", "exchange": "SSE",
                "tradeDate": "20261210", "close": 1502.0, "pctChg": 1.2, "change5d": 2.0, "change10d": 3.0,
                "change20d": 12.0, "change60d": 15.0, "amount": 6_000_000_000.0, "turnoverRate": 0.32,
                "volumeRatio": 1.2, "peTtm": 22.8, "pb": 6.9, "totalMv": 1_877_600_000_000.0,
                "floatMv": 1_877_600_000_000.0, "mainNetInflow": 120_000_000.0, "source": "腾讯证券 · 沪深京 A 股",
            },
            {
                "tsCode": "000001.SZ", "symbol": "000001", "name": "平安银行", "market": "主板", "exchange": "SZSE",
                "tradeDate": "20261210", "close": 12.19, "pctChg": 0.5, "change5d": 1.0, "change10d": 1.5,
                "change20d": 4.0, "change60d": 6.0, "amount": 1_700_000_000.0, "turnoverRate": 0.73,
                "volumeRatio": 1.15, "peTtm": 5.44, "pb": 0.50, "totalMv": 236_500_000_000.0,
                "floatMv": 236_500_000_000.0, "mainNetInflow": 60_000_000.0, "source": "腾讯证券 · 沪深京 A 股",
            },
            {
                "tsCode": "000002.SZ", "symbol": "000002", "name": "ST样例", "market": "主板", "exchange": "SZSE",
                "tradeDate": "20261210", "close": 5.0, "pctChg": 5.0, "change5d": 10.0, "change10d": 15.0,
                "change20d": 25.0, "change60d": 30.0, "amount": 500_000_000.0, "turnoverRate": 5.0,
                "volumeRatio": 2.0, "peTtm": 10.0, "pb": 1.0, "totalMv": 50_000_000_000.0,
                "floatMv": 50_000_000_000.0, "mainNetInflow": 80_000_000.0, "source": "腾讯证券 · 沪深京 A 股",
            },
            {
                "tsCode": "920002.BJ", "symbol": "920002", "name": "万达轴承", "market": "北交所", "exchange": "BSE",
                "tradeDate": "20261210", "close": 44.32, "pctChg": 4.8, "change5d": None, "change10d": None,
                "change20d": None, "change60d": None, "amount": 39_000_000.0, "turnoverRate": 2.01,
                "volumeRatio": 0.71, "peTtm": 39.9, "pb": 3.65, "totalMv": 2_823_000_000.0,
                "floatMv": 1_977_000_000.0, "mainNetInflow": None, "source": "腾讯证券 · 沪深京 A 股",
            },
        ]

    def test_tencent_spot_frame_preserves_momentum_and_main_inflow(self) -> None:
        client = TencentClient()
        quote_time = datetime(2026, 12, 10, 15, 0, tzinfo=database.CHINA_TZ).timestamp()
        row = {
            "code": "sh600519", "name": "贵州茅台", "zxj": "1502", "zd": "-30", "zdf": "-2.0",
            "volume": "40335", "turnover": "611400", "zsz": "18776", "ltsz": "18776", "pe_ttm": "22.85",
            "pn": "6.92", "zdf_d5": "1.41", "zdf_d10": "2.88", "zdf_d20": "4.38", "zdf_d60": "14.13", "zljlr": "-26336.22",
        }
        with (patch.object(client, "fetch_rank_rows", return_value=[row]),
              patch.object(client, "_quote_timestamp", return_value=quote_time)):
            frame = client.spot_frame()
        self.assertEqual(frame.iloc[0]["5日涨跌幅"], "1.41")
        self.assertEqual(frame.iloc[0]["20日涨跌幅"], "4.38")
        self.assertAlmostEqual(frame.iloc[0]["主力净流入"], -263_362_200.0)

    def test_screener_filters_strictly_and_warns_on_missing_provider_metric(self) -> None:
        criteria = screener.ScreenerFilterInput(
            boards=["主板"], excludeSt=True, minPeTtm=0.1, maxPeTtm=25.0, minPb=0.1, maxPb=3.0, minAmountYi=10.0,
        )
        result = screener.run_screener(criteria, snapshot=self.snapshot)
        self.assertEqual(result["universeCount"], 4)
        self.assertEqual(result["matchedCount"], 1)
        self.assertEqual(result["items"][0]["symbol"], "000001")
        self.assertEqual(result["warnings"], [])

        # When filtering on change20d, BSE stock with change20d=None must be excluded (never treated as 0).
        bse_criteria = screener.ScreenerFilterInput(boards=["北交所"], minChange20d=-100.0)
        bse_result = screener.run_screener(bse_criteria, snapshot=self.snapshot)
        self.assertEqual(bse_result["matchedCount"], 0)

        # Provider without mainNetInflow emits explicit warning.
        stripped = [{**row, "mainNetInflow": None} for row in self.snapshot]
        warned = screener.run_screener(screener.ScreenerFilterInput(minMainNetInflowWan=100.0), snapshot=stripped)
        self.assertEqual(warned["matchedCount"], 0)
        self.assertTrue(any("主力净流入" in item for item in warned["warnings"]))

    def test_custom_strategy_crud_run_and_scorecard_recording(self) -> None:
        payload = screener.CustomStrategyInput(
            name="低估值蓝筹",
            description="主板低PE低PB",
            filters=screener.ScreenerFilterInput(boards=["主板"], excludeSt=True, minPeTtm=0.1, maxPeTtm=25.0, maxPb=3.0),
            sortBy="amount",
            sortDir="desc",
            pickLimit=5,
        )
        created = screener.save_preset(payload)
        self.assertEqual(created["name"], "低估值蓝筹")

        # Duplicate name rejected cleanly.
        with self.assertRaisesRegex(ValueError, "同名"):
            screener.save_preset(payload)

        # Run & record archives into selection_reports (first-success immutability).
        with patch.object(screener.market_data, "market_snapshot", return_value=self.snapshot):
            first_run = screener.run_preset(created["id"], record=True)
            second_run = screener.run_preset(created["id"], record=True)

        self.assertTrue(first_run["recorded"])
        self.assertEqual(first_run["picks"][0]["code"], "000001")
        self.assertFalse(second_run["recorded"])
        self.assertIn("已留档", second_run["recordNote"])

        # Recorded custom strategy shows up in Scorecard payload under custom family!
        history = selection_history.history_payload(sessions=10)
        self.assertTrue(any(row["key"] == f"custom:{created['id']}" and row["family"] == "custom" for row in history["summaries"]))

        screener.delete_preset(created["id"])
        self.assertEqual(screener.list_presets()["presets"], [])

    def test_api_routes_for_stock_fundamentals_events_and_screener(self) -> None:
        with (patch("backend.main.database.initialize"),
              patch("backend.main.start_feedback_refresh", new_callable=AsyncMock),
              patch("backend.main.SCHEDULER", Mock(enabled=False)),
              patch("backend.main.research_data.stock_fundamentals", return_value={"code": "600519", "periods": []}),
              patch("backend.main.research_data.stock_events", return_value={"code": "600519", "riskFlags": []}),
              patch.object(screener.market_data, "market_snapshot", return_value=self.snapshot),
              TestClient(app) as client):
            f_res = client.get("/api/research/stock?code=600519&part=fundamentals")
            e_res = client.get("/api/research/stock?code=600519&part=events")
            s_res = client.post("/api/screener/run", json={"boards": ["主板"], "maxPb": 3.0})
            p_res = client.get("/api/screener/presets")

        self.assertEqual(f_res.status_code, 200)
        self.assertEqual(e_res.status_code, 200)
        self.assertEqual(s_res.status_code, 200)
        self.assertEqual(s_res.json()["matchedCount"], 1)
        self.assertEqual(p_res.status_code, 200)
        self.assertEqual(len(p_res.json()["templates"]), 3)


if __name__ == "__main__":
    unittest.main()
