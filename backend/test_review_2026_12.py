from __future__ import annotations

import asyncio
import json
import math
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pandas as pd

from backend import (
    ai,
    concept_data,
    concept_forecast,
    concept_news,
    database,
    forecast_evaluation,
    forecast_feedback,
    forecast_history,
    forecast_pipeline,
    glm_transport,
    history_cache,
    history_sources,
    research_data,
    research_jobs,
    research_store,
    selection_history,
    strategies,
    strategy_factors,
)
from backend.data_sources import MarketDataService
from backend.forecast_prices import CALENDAR_KEY, FeedbackPriceClient
from backend.test_concept_forecast import forecast_evidence, forecast_result
from backend.test_forecast_feedback import calendar_fixture, instant, prices, report_fixture
from backend.test_forecast_pipeline import execute_batch, history as pipeline_history, overview as pipeline_overview


class FakeStreamResponse:
    def __init__(self, status_code: int, *, headers: dict | None = None, chunks: list[bytes] | None = None,
                 error: Exception | None = None):
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/event-stream"}
        self._chunks = chunks or []
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def aiter_text(self):
        for chunk in self._chunks:
            yield chunk.decode("utf-8")
        if self._error is not None:
            raise self._error


class BackendReview202612Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        target = patch.object(database, "DATABASE_PATH", Path(temporary.name) / "review202612.sqlite3")
        target.start()
        self.addCleanup(target.stop)
        database.initialize()

    def test_intraday_forecast_fetches_benchmarks_and_avoids_double_fetching_concepts(self):
        snapshot = pipeline_overview(2)
        rows = pipeline_history(40)
        benchmark_payload = {"rows": rows, "source": "腾讯指数日线", "url": "https://gu.qq.com/"}
        client = Mock()
        client.daily_history.return_value = rows
        client.strong_stocks.return_value = []
        with (patch.object(forecast_pipeline, "ConceptResearchClient", return_value=client),
              patch.object(forecast_pipeline, "discover_world_news", AsyncMock(return_value=({}, {"status": "available"}))),
              patch.object(forecast_pipeline, "cached_histories", return_value={}),
              patch.object(forecast_pipeline, "fetch_batch", side_effect=execute_batch),
              patch.object(FeedbackPriceClient, "calendar", return_value=[row["date"] for row in rows]),
              patch.object(FeedbackPriceClient, "history", return_value=benchmark_payload) as bench_fetch,
              patch("backend.research_data.index_history") as closed_index,
              patch.object(forecast_pipeline.database, "now_iso", return_value="2026-09-11T14:00:00+08:00")):
            result = forecast_pipeline.collect_forecast_evidence(snapshot, None, "")
        closed_index.assert_not_called()
        self.assertEqual(bench_fetch.call_count, 2)
        self.assertEqual({call.args[0] for call in bench_fetch.call_args_list}, {"sh000001", "sh000688"})
        self.assertEqual(client.daily_history.call_count, 2)
        self.assertEqual(set(result["_benchmarks"]), {"sh000001", "sh000688"})
        self.assertEqual(len(result["candidates"]), 2)
        self.assertTrue(any(
            period["status"] == "available"
            for bench in result["candidates"][0]["relativeStrength"]["benchmarks"]
            for period in bench["periods"].values()
        ))

    def test_forecast_omits_duplicate_history_source_and_still_accepts_history_citation(self):
        board = {"code": "THS:886042", "name": "测试概念", "pctChg": 2.0, "amount": 1e8,
                 "breadth": 80.0, "upCount": 8, "downCount": 2}
        hist = [{"date": f"202609{day:02d}", "close": 100 + day, "amount": 1e7,
                 "historySource": "同花顺概念指数日线", "historyUrl": "https://q.10jqka.com.cn/gn/"}
                for day in range(1, 26)]
        overview = {"tradeDate": "20260925", "updatedAt": "2026-09-25T16:00:00+08:00"}
        rec = concept_data.candidate_view(board, hist, [], [], overview=overview, forecast=False)
        fc = concept_data.candidate_view(board, hist, [], [], overview=overview, forecast=True)
        self.assertIn("THS:886042:history", {item["id"] for item in rec["evidence"]})
        self.assertNotIn("THS:886042:history", {item["id"] for item in fc["evidence"]})
        # Belt-and-suspenders: if :history is supplied in forecast evidence, technical accepts it.
        evidence = forecast_evidence()
        evidence["candidates"][0]["evidence"].append({
            "id": "BK1001:history", "kind": "data", "title": "概念历史日线",
            "source": "东方财富", "publishedAt": "2026-09-11T15:00:00+08:00",
            "url": "https://quote.eastmoney.com/bk/90.BK1001.html", "excerpt": "历史表现",
        })
        raw = forecast_result()
        raw["concepts"][0]["technical"]["evidenceIds"] = ["BK1001:history"]
        assembled = concept_forecast.assemble_result(raw, evidence)
        self.assertEqual(assembled["concepts"][0]["technical"]["sources"][0]["id"], "BK1001:history")

    def test_unstarted_forecast_report_does_not_fail_feedback_refresh_or_pin_queue(self):
        database.set_meta(CALENDAR_KEY, json.dumps({"dates": calendar_fixture(), "fetchedOn": "2026-09-14"}))
        token = database.start_ai_run("forecast:deepseek", "deepseek-flash", "2026-09-12", "test", True)
        with patch.object(database, "now_iso", return_value="2026-09-12T18:00:00+08:00"):
            database.finish_ai_run("forecast:deepseek", "2026-09-12", report_fixture()["result"], None, token)
        # Before first session closes (2026-09-14 14:00 CST): report must not be queued or fail refresh.
        pre_close = instant("2026-09-14T14:00:00")
        with patch.object(forecast_history, "datetime") as clock:
            clock.now.return_value = pre_close
            self.assertEqual(forecast_history.reports_to_refresh(), [])
        # Even if refresh_feedback receives an unstarted report directly, it must succeed with 0 waiting.
        refresh_token = forecast_feedback.claim_refresh()
        with (patch.object(FeedbackPriceClient, "calendar", return_value=calendar_fixture()),
              patch.object(forecast_feedback, "reports_to_refresh", return_value=[forecast_history.get_report(1)]),
              patch.object(forecast_feedback, "datetime") as clock):
            clock.now.return_value = pre_close
            clock.combine = datetime.combine
            clock.fromisoformat = datetime.fromisoformat
            forecast_feedback.refresh_feedback(refresh_token)
        status = forecast_history.refresh_status()
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(status["outcomesWaiting"], 0)
        self.assertIsNone(status["error"])

    def test_utc_as_of_matches_china_tz_in_feedback_and_history(self):
        report = report_fixture()
        # 2026-09-14 07:30 UTC == 2026-09-14 15:30+08:00 (after China market close)
        utc_after_close = datetime(2026, 9, 14, 7, 30, tzinfo=timezone.utc)
        cn_after_close = datetime(2026, 9, 14, 15, 30, tzinfo=database.CHINA_TZ)
        self.assertEqual(
            forecast_feedback.pending_outcome(report, 15, utc_after_close),
            forecast_feedback.pending_outcome(report, 15, cn_after_close),
        )
        self.assertEqual(
            forecast_feedback.observation_window(report, 15, calendar_fixture(), utc_after_close),
            forecast_feedback.observation_window(report, 15, calendar_fixture(), cn_after_close),
        )
        with self.assertRaises(ValueError):
            forecast_feedback.pending_outcome(report, 15, datetime(2026, 9, 14, 15, 30))

    def test_selection_refresh_skips_evening_unstarted_reports_and_bounds_benchmark_window(self):
        with database.connection() as db:
            # Published 2026-09-14 18:10 CST: first eligible session is 2026-09-15.
            research_store.archive_selection(
                db, "2026-09-14", "rule:evening", "晚间策略",
                "2026-09-14T18:10:00+08:00", [{"code": "600519", "name": "贵州茅台"}],
            )
        with (patch.object(FeedbackPriceClient, "calendar", return_value=calendar_fixture()),
              patch.object(selection_history, "stock_history") as stock_fetch,
              patch.object(selection_history, "index_history") as index_fetch,
              patch.object(selection_history, "datetime") as clock):
            clock.now.return_value = instant("2026-09-14T18:35:00")
            clock.combine = datetime.combine
            clock.fromisoformat = datetime.fromisoformat
            result = selection_history.refresh_selections(Mock())
        self.assertEqual(result["checked"], 0)
        stock_fetch.assert_not_called()
        index_fetch.assert_not_called()

        # Verify benchmark window is bounded to the 20-session window even years later.
        captured_spans = []
        def capture_index(code, start, end):
            captured_spans.append((code, start, end))
            return prices()

        with (patch.object(FeedbackPriceClient, "calendar", return_value=calendar_fixture()),
              patch.object(selection_history, "stock_history", return_value=prices()["rows"]),
              patch.object(selection_history, "index_history", side_effect=capture_index),
              patch.object(selection_history, "datetime") as clock):
            clock.now.return_value = instant("2029-09-14T18:00:00")
            clock.combine = datetime.combine
            clock.fromisoformat = datetime.fromisoformat
            selection_history.refresh_selections(Mock())
        self.assertTrue(captured_spans)
        for _, start, end in captured_spans:
            history_sources.validate_window(start, end)
            self.assertLessEqual(end, "2026-10-30")

    def test_stock_news_does_not_expand_bank_name_into_grain_topic(self):
        database.upsert_stock_basics([{
            "tsCode": "601288.SH", "symbol": "601288", "name": "农业银行",
            "area": "北京", "industry": "银行", "market": "主板", "exchange": "SSE",
        }])
        captured = {}
        def fake_json(urls, params, callback=None, **kwargs):
            captured["keyword"] = json.loads(params["param"])["keyword"]
            return {"result": {"cmsArticleWebOld": [
                {"code": "1001", "title": "农业银行发布业绩快报", "content": "存款稳健增长",
                 "date": database.now_iso(), "mediaName": "财联社"},
                {"code": "1002", "title": "秋收粮食丰产预期升温", "content": "玉米小麦增产",
                 "date": database.now_iso(), "mediaName": "财经网"},
            ]}}
        with patch.object(concept_data.ConceptResearchClient, "_json", side_effect=fake_json):
            payload = research_data.stock_news("601288")
        self.assertEqual(captured["keyword"], "农业银行")
        self.assertEqual([item["title"] for item in payload["items"]], ["农业银行发布业绩快报"])

    def test_history_covers_window_rejects_inverted_range_and_cache_merges_transitively(self):
        self.assertFalse(history_sources.history_covers_window(
            [{"date": "2026-09-17"}], "2026-09-18", "2026-09-17", ("2026-09-17", "2026-09-18"),
        ))
        def bar(day, close=100.0):
            return {"date": day, "open": close, "close": close, "high": close + 1, "low": close - 1}
        base = {"source": "测试源", "url": "https://example.org", "code": "BK1001"}
        # Insert 3 segments so oldest record bridges the first two disjoint segments.
        with database.connection() as db:
            db.execute("INSERT INTO research_cache VALUES (?,?,?)", (
                "evaluation:BK1001:c", json.dumps({**base, "rows": [bar("2026-09-16"), bar("2026-09-17")]}),
                "2026-09-18T18:00:00+08:00",
            ))
            db.execute("INSERT INTO research_cache VALUES (?,?,?)", (
                "evaluation:BK1001:a", json.dumps({**base, "rows": [bar("2026-09-14"), bar("2026-09-15")]}),
                "2026-09-17T18:00:00+08:00",
            ))
            db.execute("INSERT INTO research_cache VALUES (?,?,?)", (
                "evaluation:BK1001:b", json.dumps({**base, "rows": [bar("2026-09-15"), bar("2026-09-16")]}),
                "2026-09-16T18:00:00+08:00",
            ))
        merged = history_cache.cached_history("BK1001", "2026-09-14", "2026-09-17")
        self.assertEqual([row["date"] for row in merged["rows"]], ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"])

    def test_rotation_preserves_previous_items_and_timestamp_when_zero_rows_refresh(self):
        previous_updated = "2026-10-09T18:00:00+08:00"
        saved_item = {"code": "THS:886001", "name": "昨日样本", "asOf": "2026-10-09",
                      "returns": {"5": 1, "10": 2, "20": 3}, "previousReturns": {"5": 0, "10": 1, "20": 2}, "path": []}
        research_store.cache_put("rotation", {
            "asOf": "2026-10-09", "totalCount": 1, "universeAsOf": previous_updated,
            "updatedAt": previous_updated, "sourceProvider": "ths", "scope": "旧样本", "items": [saved_item],
        })
        new_universe = {"asOf": "2026-10-10T18:00:00+08:00", "provider": "ths", "scope": "今日样本",
                        "boards": [{"code": "THS:886099", "name": "今日新抽样"}]}
        with (patch.object(research_data, "latest_universe", return_value=new_universe),
              patch.object(database, "china_date", return_value="2026-10-10"),
              patch.object(research_data, "last_closed_day", return_value="2026-10-10"),
              patch.object(FeedbackPriceClient, "calendar", return_value=calendar_fixture()),
              patch.object(research_data, "index_history", return_value={"rows": [], "errorKind": "unavailable"})):
            with self.assertRaisesRegex(RuntimeError, "本批已核对 0 项"):
                research_data.refresh_rotation(Mock())
        after = research_store.cache_get("rotation")
        self.assertEqual(after["items"], [saved_item])
        self.assertEqual(after["updatedAt"], previous_updated)

    def test_daily_history_drops_conflicting_valid_bars_and_validates_trade_date(self):
        client = concept_data.ConceptResearchClient()
        with self.assertRaises(ValueError):
            client.daily_history("BK1001", "202691")
        klines = [
            "2026-09-18,100,102,103,99,10,500000,1,2",
            "2026-09-18,100,108,109,99,10,600000,1,8",  # conflicting valid close
            "2026-09-21,102,105,106,101,10,700000,1,3",
        ]
        with (patch.dict("os.environ", {"TUSHARE_TOKEN": ""}),
              patch.object(client, "_json", return_value={"data": {"code": "BK1001", "klines": klines}})):
            rows = client.daily_history("BK1001", "20260921")
        self.assertEqual([row["date"] for row in rows], ["20260921"])

    def test_news_password_url_rejected_and_utc_news_normalized(self):
        now = datetime.now(database.CHINA_TZ).isoformat(timespec="seconds")
        results = concept_news.normalize_search_results({"search_result": [
            {"link": "https://:secret@example.org/news/1", "title": "测试", "content": "内容", "publish_date": now},
            {"link": "https://example.org/news/2", "title": "测试2", "content": "内容2", "publish_date": now},
        ]}, "BK1001")
        self.assertEqual([item["url"] for item in results], ["https://example.org/news/2"])

        client = concept_data.ConceptResearchClient()
        utc_recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        with patch.object(client, "_json", return_value={"result": {"cmsArticleWebOld": [
            "not-a-dict",
            {"code": "123", "title": "Microsoft report", "content": "micro chip", "date": utc_recent},
            {"code": "456", "title": "国内CRO订单增长", "content": "研发需求回暖", "date": utc_recent},
        ]}}):
            items = client.news("CRO", "BK1001", expand_terms=False)
        self.assertEqual([item["id"] for item in items], ["BK1001:news:456"])
        self.assertTrue(items[0]["publishedAt"].endswith("+08:00"))

    def test_glm_transport_retries_429_with_dropped_error_body_and_handles_null_fields(self):
        async def run():
            responses = [
                FakeStreamResponse(429, headers={"retry-after": "0"}, error=httpx.RemoteProtocolError("reset")),
                FakeStreamResponse(200, chunks=[
                    b'data: {"error":null,"choices":null}\n\n',
                    b'data: {"error":null,"choices":[{"index":0,"delta":{"content":"{\\"ok\\":true}"},"finish_reason":""}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    b'data: [DONE]\n\n',
                ]),
            ]
            client = Mock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client.stream.side_effect = responses
            with (patch.object(glm_transport.httpx, "AsyncClient", return_value=client),
                  patch.object(glm_transport.asyncio, "sleep", AsyncMock())):
                result = await glm_transport.post_research(
                    "https://api.deepseek.com/chat/completions", {}, {"model": "deepseek-flash"},
                    timeout_seconds=30, provider="deepseek",
                )
            self.assertEqual(result["choices"][0]["message"]["content"], '{"ok":true}')
            self.assertEqual(client.stream.call_count, 2)

            # Repeated empty data: lines must still trip MAX_EVENT_CHARS.
            empty_lines = FakeStreamResponse(200, chunks=[b"data:\n" * (glm_transport.MAX_EVENT_CHARS + 5)])
            with self.assertRaises(glm_transport.RequestFailure):
                await glm_transport.read_stream(empty_lines, AsyncMock(), "deepseek")

        asyncio.run(run())

    def test_ai_timeout_classification_and_force_deduplication(self):
        async def run():
            client = Mock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client.stream.side_effect = httpx.ReadTimeout("slow")
            with patch.object(ai.httpx, "AsyncClient", return_value=client):
                with self.assertRaises(TimeoutError):
                    await ai._post_json("https://example.org", {}, {})

            ai._scoped_tasks.clear()
            started = asyncio.Event()
            release = asyncio.Event()
            calls = []

            async def fake_run(force, provider=None, failed_only=False):
                calls.append((force, provider, failed_only))
                if not force:
                    started.set()
                    await release.wait()
                return {"runDate": database.china_date(), "runs": []}

            with patch.object(ai, "_run_daily_ai", side_effect=fake_run):
                normal = asyncio.create_task(ai.run_daily_ai(False))
                await started.wait()
                forced = await ai.run_daily_ai(True)
                release.set()
                await normal
            self.assertEqual(forced["runs"], [])
            self.assertEqual(calls, [(False, None, False), (True, None, False)])

        asyncio.run(run())

    def test_evaluation_missed_leader_tie_breaks_by_smallest_code(self):
        group = {"conceptProvider": "eastmoney", "rankingMissingUniverseCount": 0, "_ranking": [],
                 "_percentiles": [], "_top20": [], "missedLeader": {"inPoolCount": 0, "outsidePoolCount": 0, "unknownCount": 0, "cases": []}}
        row = {"id": 1, "run_date": "2026-09-12"}
        result = {"candidateAudit": {"decisionAt": "2026-09-12T17:50:00+08:00", "complete": True,
                                     "candidates": [{"code": "BK1001"}, {"code": "BK1002"}]}}
        selected = {"BK1001": {"returnPct": 5.0}}
        prices_map = {"BK1001": {"returnPct": 5.0}, "BK1002": {"returnPct": 12.0}, "BK1003": {"returnPct": 12.0}}
        pool = {"BK1001": "已选", "BK1002": "入池赢家", "BK1003": "池外赢家"}
        forecast_evaluation._comparison(
            group, row, result, selected, prices_map, pool, instant("2026-09-12T18:00:00"), ("2026-09-14", "2026-09-25"),
        )
        self.assertEqual(group["missedLeader"]["cases"][0]["code"], "BK1002")
        self.assertEqual(group["missedLeader"]["inPoolCount"], 1)

    def test_strategy_factors_rejects_negative_and_nan_closes_without_shifting_bars(self):
        rows = [{"date": (date(2026, 6, 1) + timedelta(days=i)).strftime("%Y%m%d"),
                 "close": 100.0 + i, "pctChg": 1.0, "amount": 1e8, "vol": 1e6} for i in range(70)]
        rows[10]["close"] = -2.0
        rows[11]["close"] = math.nan
        spot = {"tsCode": "600519.SH", "symbol": "600519", "name": "测试", "tradeDate": rows[-1]["date"], "close": rows[-1]["close"]}
        with patch("backend.strategy_factors.market_data.dividend_yield", return_value=None):
            result = strategy_factors.build_factor_row(spot, rows)
        self.assertIsNotNone(result)
        self.assertGreater(result["change60d"], 0)
        # Missing latest close must return None rather than borrowing an earlier bar's close.
        bad_rows = [dict(row) for row in rows]
        bad_rows[-1]["close"] = None
        bad_spot = {**spot, "close": None}
        self.assertIsNone(strategy_factors.build_factor_row(bad_spot, bad_rows))

    def test_large_watchlist_cannot_evict_liquid_market_candidates(self):
        watch_stocks = [{
            "tsCode": f"000{i:03d}.SZ", "symbol": f"000{i:03d}", "name": f"自选{i}",
            "exchange": "SZSE", "amount": 10_000_000 + i, "totalMv": 1e10, "close": 10.0,
        } for i in range(1, 26)]
        liquid_stocks = [{
            "tsCode": f"600{i:03d}.SH", "symbol": f"600{i:03d}", "name": f"龙头{i}",
            "exchange": "SSE", "amount": 5_000_000_000 + i * 1_000_000, "totalMv": 1e11, "close": 50.0,
        } for i in range(1, 20)]
        database.upsert_stock_basics(watch_stocks + liquid_stocks)
        for stock in watch_stocks:
            database.add_watch_stock(stock["tsCode"])
        with patch.object(strategies.market_data, "market_snapshot", return_value=watch_stocks + liquid_stocks):
            selected = strategies._candidate_rows(False)
        selected_codes = {row["tsCode"] for row in selected}
        top_liquid = {row["tsCode"] for row in sorted(liquid_stocks, key=lambda r: r["amount"], reverse=True)[:strategies.STRATEGY.sample_size]}
        self.assertTrue(top_liquid.issubset(selected_codes))

    def test_data_sources_timestamp_overflow_zero_dividend_and_operations_naive_timestamp(self):
        service = MarketDataService()
        frame = pd.DataFrame([
            {"代码": "600519", "名称": "贵州茅台", "最新价": 1500.0, "行情时间": 1e20},
            {"代码": "000858", "名称": "五粮液", "最新价": 150.0, "行情时间": 1_750_000_000},
        ])
        with patch.object(service, "latest_trade_date", return_value="20260918"):
            rows = service._normalize_spot(frame, "测试源")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tradeDate"], "20260918")
        self.assertIsNone(rows[0]["quoteTime"])

        fake_ak = Mock()
        fake_ak.stock_a_lg_indicator.return_value = pd.DataFrame([{"dv_ttm": 0.0, "dv_ratio": 3.5}])
        with (patch.object(service._tencent_client, "dividend_yield", side_effect=RuntimeError("offline")),
              patch.object(service, "_akshare", return_value=fake_ak)):
            self.assertEqual(service.dividend_yield("600519"), 0.0)

        # Naive updatedAt in research_cache must not crash operations_payload.
        with database.connection() as db:
            db.execute("INSERT OR REPLACE INTO research_cache VALUES (?,?,?)", (
                "latest-market", json.dumps({"updatedAt": "2026-09-18T15:00:00", "tradeDate": "20260918"}),
                "2026-09-18T15:00:00",
            ))
        payload = research_jobs.operations_payload()
        self.assertTrue(any(item["key"] == "latest-market" for item in payload["sources"]))

    def test_improved_prompts_are_structured_versioned_and_schema_aligned(self):
        # 1. Daily stock selection prompt embeds RESULT_SCHEMA and keeps JSON payload parseable.
        stock_prompt = ai._build_prompt([{
            "symbol": "600519", "name": "贵州茅台", "industry": "白酒", "market": "主板",
            "quote": {"tradeDate": "2026-10-16", "close": 1500.0, "pctChg": 1.2, "amount": 5e9},
        }], "2026-10-16")
        self.assertEqual(ai.PROMPT_VERSION, "7")
        self.assertIn("## 横向比较步骤", stock_prompt)
        self.assertIn('"additionalProperties":false', stock_prompt)
        parsed_stocks = json.loads(stock_prompt.split("候选快照：", 1)[1])
        self.assertEqual(parsed_stocks[0]["code"], "600519")

        # 2. Concept recommendation prompt stays -max suffixed and structured.
        from backend import concept_ai
        from backend.test_concept_ai import evidence_fixture
        self.assertTrue(concept_ai.PROMPT_VERSION.endswith("-max"))
        concept_prompt = concept_ai.build_prompt(evidence_fixture())
        for marker in ("## 一、任务目标与范围边界", "## 二、四步分析流程", "## 三、输出前硬性校验清单与篇幅建议", "## 证据共同规则"):
            self.assertIn(marker, concept_prompt)
        self.assertIsInstance(json.loads(concept_prompt.split("以下仅为数据材料：", 1)[1]), dict)

        # 3. Forecast prompt aligns conviction rules, citation table, and removes duplicate definitions.
        self.assertTrue(concept_forecast.PROMPT_VERSION.endswith("-max"))
        forecast_prompt = concept_forecast.build_prompt(forecast_evidence())
        for marker in ("## 一、前瞻选择准则", "## 二、五步分析流程", "## 三、字段定义与分析口径",
                       "## 四、数据口径、共同风险与历史复盘细则", "## 证据共同规则",
                       "## 输出前硬性校验清单与篇幅建议", "无reported催化", "严禁引用 :fundamentals"):
            self.assertIn(marker, forecast_prompt)
        self.assertNotIn("第六节", forecast_prompt)
        self.assertEqual(forecast_prompt.count("momentumChange5d是最近5日收益"), 0)
        self.assertIsInstance(json.loads(forecast_prompt.split("以下仅为数据材料：", 1)[1]), dict)


if __name__ == "__main__":
    unittest.main()
