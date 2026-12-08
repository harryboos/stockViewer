"""Bounded, source-backed evidence for concept research; no generated market data."""
from __future__ import annotations

import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, time as day_time, timedelta
from typing import Any

import requests

from . import database
from .data_sources import market_data, number_or_none
from .eastmoney import COMMON_PARAMS, SPOT_FIELD_MAP, EastmoneyClient
from .history_sources import TushareHistoryClient, normalize_bars, ths_concept_history
from .concept_identity import concept_provider
from .storage_policy import CONCEPT_HISTORY_CACHE_VERSION

MARKET_RESEARCH_LIMIT = 12
MARKET_RESEARCH_TIMEOUT = 40

# Search vocabulary, not claims that an event has happened.
TOPIC_TERMS = (
    (("重组蛋白", "科研试剂", "生命科学工具"), ("重组蛋白", "科研试剂"), "AI制药 湿实验 验证 订单 创新药"),
    (("制糖", "糖业", "白糖", "甘蔗"), ("白糖", "糖价", "甘蔗"), "天气 厄尔尼诺 巴西 印度 产量 供需"),
    (("船舶", "造船"), ("造船", "船舶"), "新船订单 运价 交付 造船周期"),
    (("粮食", "农业", "种植"), ("粮食", "农业"), "天气 干旱 产量 出口政策 粮价"),
    (("半导体", "芯片", "光刻"), ("半导体", "芯片"), "出口限制 国产替代 库存 订单 资本开支"),
    (("算力", "通信技术", "服务器", "液冷"), ("算力", "数据中心"), "AI资本开支 订单 扩产 供需"),
    (("机器人", "减速器"), ("机器人", "人形机器人"), "量产 订单 技术进展 产业政策"),
    (("稀土", "稀有金属"), ("稀土", "稀有金属"), "出口政策 配额 供应 价格"),
    (("石油", "油气"), ("石油", "天然气"), "地缘政治 供给 库存 油价"),
    (("券商", "证券"), ("券商", "证券"), "资本市场政策 并购 成交活跃度"),
)


def research_terms(name: str) -> tuple[list[str], str]:
    base = name.removesuffix("概念") or name
    for markers, aliases, topics in TOPIC_TERMS:
        if any(marker in name for marker in markers):
            return list(dict.fromkeys([base, *aliases])), topics
    return [base], "产业政策 供需 价格 订单 技术进展 现实事件"


def clean_text(value: Any, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", "", str(value or "")))).strip()[:limit]


class ConceptResearchClient(EastmoneyClient):
    def _json(self, urls: list[str], params: dict[str, Any], callback: str | None = None,
              *, timeout_seconds: float = 25.0) -> dict:
        # Try every host directly before the environment proxy. Previously the
        # last host was only tried via a potentially broken system proxy.
        urls = list(dict.fromkeys(urls))
        routes = [(url, False) for url in urls] + [
            (url, True) for url in urls if requests.utils.get_environ_proxies(url)
        ]
        deadline = time.monotonic() + max(0.5, timeout_seconds)
        reason = "没有可用响应"
        for url, trust_env in routes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "请求等待超时"
                break
            with self._session(trust_env=trust_env) as session:
                try:
                    response = session.get(url, params=params, timeout=(min(3, remaining / 2), min(8, remaining / 2)))
                    response.raise_for_status()
                    raw = response.text.strip().rstrip(";")
                    if callback and raw.startswith(f"{callback}(") and raw.endswith(")"):
                        raw = raw[len(callback) + 1:-1]
                    payload = json.loads(raw)
                    if not isinstance(payload, dict) or ("data" in payload and not payload["data"]):
                        raise ValueError("invalid payload")
                    return payload
                except requests.Timeout:
                    reason = "请求等待超时"
                except requests.HTTPError as error:
                    reason = f"服务返回 HTTP {error.response.status_code}" if error.response is not None else "服务响应异常"
                except requests.ConnectionError:
                    reason = "连接中断或网络不可达"
                except (requests.RequestException, ValueError):
                    reason = "未返回有效行情数据"
                    continue
        raise RuntimeError(f"概念研究数据源暂不可用：{reason}")

    def daily_history(self, code: str, trade_date: str) -> list[dict]:
        provider = concept_provider(code)
        if provider is None:
            raise ValueError("概念代码格式不正确")
        if not isinstance(trade_date, str) or not re.fullmatch(r"\d{8}", trade_date):
            raise ValueError("行情日期格式不正确")
        end = datetime.strptime(trade_date, "%Y%m%d")
        cache_key = f"concept_history:{code}:{trade_date}:v{CONCEPT_HISTORY_CACHE_VERSION}"
        try:
            saved = json.loads(database.get_meta(cache_key) or "null")
        except (ValueError, TypeError):
            saved = None
        # Closed-session bars can be reused; intraday bars should keep refreshing.
        if (isinstance(saved, dict) and saved.get("closed") and saved.get("rows")
                and trade_date < database.china_date().replace("-", "")):
            return saved["rows"]
        if provider == "ths":
            result = ths_concept_history(code, (end - timedelta(days=60)).strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
            rows = [{"date": row["date"].replace("-", ""), "close": row["close"], "amount": row.get("amount"),
                     "pctChg": row.get("pctChg"), "historySource": result["source"], "historyUrl": result["url"]}
                    for row in result["rows"]][-40:]
            self._save_history(cache_key, trade_date, rows)
            return rows
        if TushareHistoryClient.configured():
            try:
                result = TushareHistoryClient().history(code, (end - timedelta(days=60)).strftime("%Y-%m-%d"),
                                                       end.strftime("%Y-%m-%d"))
                rows = [{"date": r["date"].replace("-", ""), "close": r["close"], "amount": r.get("amount"),
                         "pctChg": r.get("pctChg"), "historySource": result["source"], "historyUrl": result["url"]}
                        for r in result["rows"]][-40:]
                # A stale daily-only response must not suppress a fresher intraday source.
                now = datetime.now(database.CHINA_TZ)
                closed = trade_date < now.strftime("%Y%m%d") or now.strftime("%H:%M") >= "15:10"
                if rows and rows[-1]["date"] == trade_date and closed:
                    self._save_history(cache_key, trade_date, rows)
                    return rows
            except (RuntimeError, ValueError):
                pass
        try:
            payload = self._json([
                "https://91.push2his.eastmoney.com/api/qt/stock/kline/get",
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            ], {
                "secid": f"90.{code}", "klt": "101", "fqt": "0",
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "beg": (end - timedelta(days=60)).strftime("%Y%m%d"), "end": trade_date, "lmt": "40",
            })
        except RuntimeError:
            try:
                age = (datetime.now(database.CHINA_TZ) - datetime.fromisoformat(saved["fetchedAt"])).total_seconds()
            except (ValueError, KeyError, TypeError):
                age = 900
            if isinstance(saved, dict) and saved.get("rows") and 0 <= age < 900:
                return saved["rows"]
            raise
        data = payload.get("data") or {}
        if not isinstance(data, dict) or str(data.get("code")) != code:
            raise RuntimeError("概念日线标的代码不匹配")
        raw_rows, extras = [], {}
        first, last = (end - timedelta(days=60)).strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")
        for raw in data.get("klines") or []:
            fields = str(raw).split(",")
            if len(fields) < 9:
                continue
            valid = normalize_bars([fields[:5]], first, last)
            if not valid:
                continue
            raw_rows.append(fields[:5])
            amount = number_or_none(fields[6])
            extras[valid[0]["date"]] = {
                "amount": amount if amount is not None and amount >= 0 else None,
                "pctChg": number_or_none(fields[8]),
            }
        # Pass the entire list together so normalize_bars can detect and drop conflicting dates.
        rows = [
            {"date": row["date"].replace("-", ""), "close": row["close"],
             "amount": extras.get(row["date"], {}).get("amount"),
             "pctChg": extras.get(row["date"], {}).get("pctChg")}
            for row in normalize_bars(raw_rows, first, last)
        ][-40:]
        self._save_history(cache_key, trade_date, rows)
        return rows

    @staticmethod
    def _save_history(cache_key: str, trade_date: str, rows: list[dict]) -> None:
        if rows and rows[-1]["date"] == trade_date:
            now = datetime.now(database.CHINA_TZ)
            closed = trade_date < now.strftime("%Y%m%d") or now.strftime("%H:%M") >= "15:10"
            database.set_meta(cache_key, json.dumps({"fetchedAt": now.isoformat(), "closed": closed, "rows": rows}))

    def strong_stocks(self, code: str, trade_date: str) -> list[dict]:
        if concept_provider(code) == "ths":
            from .ths import ths_client
            return ths_client.strong_stocks(code, trade_date)
        urls = [f"https://{host}/api/qt/clist/get" for host in self._hosts("29")[:2]]
        payload = self._json(urls, {
            **COMMON_PARAMS, "fs": f"b:{code} f:!50", "fid": "f3", "pn": "1", "pz": "100",
            "fields": ",".join(SPOT_FIELD_MAP.values()),
        })
        rows = []
        for raw in (payload.get("data") or {}).get("diff") or []:
            symbol, name = str(raw.get("f12") or ""), clean_text(raw.get("f14"), 50)
            price, change, amount = (number_or_none(raw.get(field)) for field in ("f2", "f3", "f6"))
            timestamp = number_or_none(raw.get("f124"))
            try:
                quote_date = datetime.fromtimestamp(timestamp or 0, database.CHINA_TZ).strftime("%Y%m%d")
            except (ValueError, OverflowError, OSError):
                continue
            if (not re.fullmatch(r"\d{6}", symbol) or not name or "ST" in name.upper() or "退" in name
                    or price is None or price <= 0 or change is None or change <= 0
                    or amount is None or amount < 100_000_000 or quote_date != trade_date):
                continue
            rows.append({"code": symbol, "name": name, "price": price, "pctChg": change,
                         "amount": amount, "turnoverRate": number_or_none(raw.get("f8")), "tradeDate": quote_date,
                         "peDynamic": number_or_none(raw.get("f9")), "pb": number_or_none(raw.get("f23")),
                         "marketCap": number_or_none(raw.get("f20"))})
        unique = {row["code"]: row for row in rows}
        return sorted(unique.values(), key=lambda row: (-row["pctChg"], -row["amount"], row["code"]))[:8]

    def news(self, name: str, code: str, *, expand_terms: bool = True, timeout_seconds: float = 25.0) -> list[dict]:
        from .research_prompt import publication_time
        if expand_terms:
            terms, _ = research_terms(name)
            keyword = terms[1] if len(terms) > 1 else terms[0]
        else:
            terms = [name]
            keyword = name
        params = {"cb": "conceptResearch", "param": json.dumps({
            "uid": "", "keyword": keyword, "type": ["cmsArticleWebOld"],
            "client": "web", "clientType": "web", "clientVersion": "curr",
            "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "default",
                      "pageIndex": 1, "pageSize": 20, "preTag": "", "postTag": ""}},
        }, ensure_ascii=False)}
        url = "https://search-api-web.eastmoney.com/search/jsonp"
        payload = self._json([url, url], params, "conceptResearch", timeout_seconds=timeout_seconds)
        now = datetime.now(database.CHINA_TZ)
        result = {}
        for raw in (payload.get("result") or {}).get("cmsArticleWebOld") or []:
            if not isinstance(raw, dict):
                continue
            title, content = clean_text(raw.get("title"), 180), clean_text(raw.get("content"), 1600)
            article = str(raw.get("code") or "")
            published, precision = publication_time(raw.get("date"))
            if published is None:
                continue
            haystack = f"{title} {content}".casefold()
            matched = any(
                re.search(r"(?<![a-z0-9_])" + re.escape(term.casefold()) + r"(?![a-z0-9_])", haystack)
                if term.isascii() else term.casefold() in haystack
                for term in terms
            )
            if (not (article.isascii() and article.isdigit()) or not title or not matched
                    or not now - timedelta(days=30) <= published <= now):
                continue
            result[article] = {
                "id": f"{code}:news:{article}", "kind": "news", "title": title, "excerpt": content,
                "url": f"https://finance.eastmoney.com/a/{article}.html",
                "source": clean_text(raw.get("mediaName"), 60) or "东方财富资讯",
                "publishedAt": published.isoformat(timespec="seconds"),
                "publishedAtPrecision": precision,
            }
        return sorted(result.values(), key=lambda row: row["publishedAt"], reverse=True)[:5]


def recent_metrics(history: list[dict], trade_date: str) -> dict:
    """Use published bars only; stale history must never be presented as today's return."""
    bars = sorted({row["date"]: row for row in history if row["date"] <= trade_date}.values(),
                  key=lambda row: row["date"])
    def change(sessions: int) -> float | None:
        if len(bars) <= sessions or bars[-1]["date"] != trade_date:
            return None
        return round((bars[-1]["close"] / bars[-sessions - 1]["close"] - 1) * 100, 2)
    return {"change5d": change(5), "change10d": change(10),
            "historySessions": len(bars), "historyAsOf": bars[-1]["date"] if bars else None}


def concept_snapshot_warning(
    trade_date: str, updated_at: str, *, forecast: bool = False, now: datetime | None = None,
    quote_as_of: str | None = None,
) -> str | None:
    """Check quote session as well as fetch time; refetching cannot freshen old quotes."""
    action = "预测" if forecast else "推荐"
    stale = f"板块数据仍是旧缓存，请先更新板块行情后再生成{action}"
    now = (now or datetime.fromisoformat(database.now_iso())).astimezone(database.CHINA_TZ)
    today = now.date()
    try:
        if not isinstance(trade_date, str) or not re.fullmatch(r"\d{8}", trade_date):
            raise ValueError("invalid quote date")
        snapshot = datetime.fromisoformat(updated_at)
        snapshot = snapshot.replace(tzinfo=database.CHINA_TZ) if snapshot.tzinfo is None else snapshot.astimezone(database.CHINA_TZ)
        session = datetime.strptime(trade_date, "%Y%m%d").date()
        quote = datetime.fromisoformat(quote_as_of) if quote_as_of else None
        if quote is not None:
            quote = quote.replace(tzinfo=database.CHINA_TZ) if quote.tzinfo is None else quote.astimezone(database.CHINA_TZ)
    except (TypeError, ValueError):
        raise RuntimeError(stale) from None
    if snapshot > now or session > today or (quote and (quote.date() != session or quote > snapshot)):
        raise RuntimeError(stale)
    # A same-day quote is direct evidence of a current session. An old quote
    # fetched today still needs the calendar checks below.
    if snapshot.date() == today and session == today:
        if forecast and now.time() >= day_time(15, 10) and snapshot.time() < day_time(15, 10):
            raise RuntimeError(f"{stale}；当日已收盘，现有快照仍是盘中数据（{snapshot.strftime('%H:%M')}）")
        if forecast and now.time() >= day_time(15, 10) and quote and quote.time() < day_time(15):
            raise RuntimeError(f"{stale}；当日已收盘，行情源仍仅更新至 {quote.strftime('%H:%M')}")
        return None
    closed_at = datetime.combine(session, day_time(15, 10), database.CHINA_TZ)
    if snapshot < closed_at or (quote and quote.time() < day_time(15)):
        raise RuntimeError(stale)

    # Import lazily: forecast_prices uses ConceptResearchClient. Never use the
    # weekday fallback in latest_trade_date() as proof of an exchange holiday.
    from .forecast_prices import FeedbackPriceClient
    try:
        calendar = sorted({date.fromisoformat(value) for value in FeedbackPriceClient().calendar()})
    except Exception:
        raise RuntimeError("交易日历暂不可用，无法确认休市日缓存是否有效；请更新板块行情后重试") from None
    if not calendar or calendar[0] > session or calendar[-1] < today:
        raise RuntimeError("交易日历覆盖不足，无法确认休市日缓存是否有效；请更新板块行情后重试")
    trading_today = today in calendar
    before_open = trading_today and now.time() < day_time(9, 30)
    # A forward-looking forecast may use the latest completed session while
    # today's session is still incomplete. Daily recommendations stay current.
    completed_only = trading_today and forecast and now.time() < day_time(15, 10)
    previous_session = before_open or completed_only
    latest = max((day for day in calendar if day < today or (day == today and not previous_session)), default=None)
    if (trading_today and not previous_session) or latest != session:
        expected = latest.isoformat() if latest else "最近交易日"
        raise RuntimeError(f"{stale}；现有行情为 {session.isoformat()}，当前需要 {expected} 的行情")
    state = "开盘前" if before_open else "当日尚未收盘，本次预测不含当日盘中变化" if completed_only else "今日休市"
    return f"{state}，使用最近交易日 {session.isoformat()} 的收盘后板块快照；行情日期与原更新时间保持不变"


def _concept_overview(forecast: bool) -> tuple[dict, str | None]:
    """Refresh a stale memory snapshot once, without repeating a known failed fetch."""
    overview = market_data.sector_overview(False)
    for attempt in range(2):
        try:
            note = concept_snapshot_warning(overview.get("tradeDate"), overview.get("updatedAt"), forecast=forecast,
                                            quote_as_of=overview.get("quoteAsOf"))
            return overview, note
        except RuntimeError as error:
            if attempt or overview.get("refreshStatus") == "failed" or overview.get("usingCachedSnapshot"):
                detail = overview.get("refreshError")
                suffix = f"；{detail}" if detail else "；已自动尝试更新，尚未取得符合日期要求的板块行情"
                raise RuntimeError(f"{error}{suffix}") from None
            overview = market_data.sector_overview(True)
    raise AssertionError("unreachable")


def candidate_view(board: dict, history: list[dict], stocks: list[dict], warnings: list[str],
                   *, overview: dict, forecast: bool = False) -> dict:
    trade_date = overview["tradeDate"]
    code = board["code"]
    metrics = recent_metrics(history, trade_date)
    if metrics["change5d"] is None:
        warnings.append("近5日趋势暂无法核验，预测的技术面依据不完整" if forecast else
                        "近5日趋势暂无法核验，按当日表现观察，不视为已确认的持续强势")
    if metrics["change10d"] is None:
        warnings.append("近10日涨幅暂缺")
    if metrics["historyAsOf"] and metrics["historyAsOf"] != trade_date:
        warnings.append(f"历史行情仅更新至 {metrics['historyAsOf']}，未计作当日趋势")
    if not stocks:
        warnings.append("暂未取得同一交易日上涨且成交额达到1亿元的成份股行情")
    sustained = any(metrics[key] is not None and metrics[key] > 0 for key in ("change5d", "change10d"))
    candidate = {
        "code": code, "name": board["name"], "tradeDate": trade_date,
        "pctChg": board["pctChg"], "amount": board.get("amount"),
        "amountDelta": board.get("amountDelta"),
        "breadth": board["breadth"], "upCount": board["upCount"], "downCount": board["downCount"],
        "mainNetInflow": board.get("mainNetInflow"), **metrics, "stocks": stocks, "warnings": warnings,
        "strengthStatus": "recent_strength" if sustained else "today_active",
        "evidence": [{"id": f"{code}:market", "kind": "data", "title": "概念行情与可用历史表现",
                      "source": "同花顺公开概念行情" if concept_provider(code) == "ths" else "东方财富概念板块",
                      "publishedAt": overview.get("quoteAsOf") or overview["updatedAt"],
                      "url": "https://q.10jqka.com.cn/gn/" if concept_provider(code) == "ths" else f"https://quote.eastmoney.com/bk/90.{code}.html",
                      "excerpt": "见本卡片行情指标与成份股快照"}],
    }
    if not forecast and history and history[-1].get("historySource"):
        candidate["evidence"].append({"id": f"{code}:history", "kind": "data", "title": "概念历史日线",
                                      "source": history[-1]["historySource"], "publishedAt": overview["updatedAt"],
                                      "url": history[-1]["historyUrl"], "excerpt": "同来源、同代码概念指数历史表现"})
    if forecast:
        from .forecast_data import add_forecast_metrics
        candidate["candidateSignals"] = board.get("candidateSignals", [])
        add_forecast_metrics(candidate, history, overview["updatedAt"])
    return candidate


def collect_concept_evidence(*, forecast: bool = False, discovery_key: str | None = None) -> dict:
    overview, freshness_note = _concept_overview(forecast)
    if forecast:
        from .forecast_pipeline import collect_forecast_evidence
        discovery = overview.get("forecastDiscoveryBoards") or overview.get("forecastConcepts") or [
            *overview.get("researchConcepts", overview.get("conceptBoards", [])),
            *(row for row in overview.get("turnoverBoards", []) if row.get("kind") == "concept")]
        snapshot = {**overview, "forecastDiscoveryBoards": list({row["code"]: row for row in discovery}.values())}
        return collect_forecast_evidence(snapshot, freshness_note, discovery_key)
    trade_date = overview["tradeDate"]
    diversified = forecast and "forecastConcepts" in overview
    board_candidates = overview["forecastConcepts"] if diversified else [
        *overview.get("researchConcepts", overview["conceptBoards"]),
        *(row for row in overview.get("turnoverBoards", []) if row["kind"] == "concept"),
    ]
    boards = {row["code"]: row for row in board_candidates
              if not any(marker in row["name"] for marker in ("风格", "小盘股", "做市商"))}
    client = ConceptResearchClient()


    def enrich(board: dict) -> dict:
        warnings = []
        try:
            history = client.daily_history(board["code"], trade_date)
        except Exception:
            history = []
            warnings.append("历史行情接口暂不可用")
        try:
            stocks = client.strong_stocks(board["code"], trade_date)
        except Exception:
            stocks = []
            warnings.append("成份股行情接口暂不可用")
        return candidate_view(board, history, stocks, warnings, overview=overview, forecast=forecast)

    selected = list(boards.values())[:MARKET_RESEARCH_LIMIT]
    if not selected:
        detail = overview.get("refreshError") or "请更新板块后重试"
        raise RuntimeError(f"暂未取得可用的概念板块行情；{detail}")
    executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="concept-evidence")
    futures = {executor.submit(enrich, board): board for board in selected}
    candidates = []
    try:
        done, pending = wait(futures, timeout=MARKET_RESEARCH_TIMEOUT)
        for future in done:
            try:
                candidates.append(future.result())
            except (ValueError, KeyError, TypeError):
                candidates.append(candidate_view(futures[future], [], [], ["扩展行情格式异常，保留板块快照"], overview=overview, forecast=forecast))
        for future in pending:
            future.cancel()
            candidates.append(candidate_view(futures[future], [], [], ["扩展行情收集超时，保留已取得的板块快照"], overview=overview, forecast=forecast))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    if not forecast:
        candidates = [row for row in candidates if row["strengthStatus"] == "recent_strength" or row["pctChg"] > 0]
    candidates.sort(key=lambda row: (row["strengthStatus"] == "recent_strength", bool(row["stocks"]),
                                     row["change5d"] if row["change5d"] is not None else row["pctChg"], row["code"]), reverse=True)
    return {"tradeDate": trade_date, "dataAsOf": overview["updatedAt"], "quoteAsOf": overview.get("quoteAsOf"),
            "candidateSelection": ({**overview.get("forecastCandidateSelection", {}), "selectedCount": len(selected)} if diversified else
                                   {"method": "legacy-active-snapshot", "selectedCount": len(selected), "limit": MARKET_RESEARCH_LIMIT}),
            "comparisonUniverse": {"asOf": overview["updatedAt"],
                "scope": overview.get("scope") or ("预测当时可获取的全部有效概念" if overview.get("conceptUniverse") else "预测当时可获取的概念候选（非全市场）"),
                "boards": overview.get("conceptUniverse") or [{"code": row["code"], "name": row["name"]} for row in selected]},
            "scope": ((overview.get("scope", "") + "。" if overview.get("scope") else "")
                      + (f"从已取得行情按涨幅、上涨广度、成交额多路选取{len(selected)}个候选比较（非全市场穷举）。" if diversified else
                         f"从概念涨幅榜与成交额榜选取{len(selected)}个活跃方向比较（非全市场穷举）。")
                      + ("当前沿用旧快照候选，更新板块行情后启用多路召回。" if forecast and not diversified else "")
                      + ("保留短期回调方向，预测的是候选间的相对强势机会。" if forecast else
                         "优先近5/10日正收益方向；历史缺失或短期回调时，仅将当日上涨方向列为活跃观察。")),
            "warnings": list(dict.fromkeys([*overview.get("warnings", []), *([freshness_note] if freshness_note else [])])),
            "candidates": candidates}
