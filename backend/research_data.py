"""On-demand stock research and shared, dated market histories."""
from __future__ import annotations

import json
import threading
import time as clock
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, time
from weakref import WeakValueDictionary

from . import database
from .concept_data import ConceptResearchClient
from .concept_identity import CONCEPT_PROVIDERS, single_provider
from .data_sources import market_data
from .forecast_prices import FeedbackPriceClient
from .history_sources import history_covers_window
from .history_cache import ARCHIVE_ROWS, archive_key, cached_history, clean_history, join_histories, missing_window
from .research_store import cache_get, cache_put
from .research_pool import HISTORY_WAITING_KINDS, fetch_batch, history_result

_locks_guard = threading.Lock()
_locks: WeakValueDictionary = WeakValueDictionary()
_recent_failures: OrderedDict = OrderedDict()


def shared_read(key: str, fetch, seconds: int = 900, *, empty_seconds: float = 0, complete=None, cache_if=None, reuse=None):
    def read_cached():
        value = cache_get(key, seconds)
        # Incomplete windows need an early retry when a provider catches up;
        # complete closed-price windows can retain the usual one-hour cache.
        if value is not None and complete is not None and not complete(value):
            value = cache_get(key, min(seconds, 60))
        if value is not None and reuse is not None and not reuse(value):
            value = None
        if value is not None:
            return value
        with _locks_guard:
            failure = _recent_failures.get((str(database.DATABASE_PATH), key))
            if failure and failure[0] > clock.monotonic() and (reuse is None or reuse(failure[1])):
                return deepcopy(failure[1])
        return None

    cached = read_cached()
    if cached is not None:
        return cached
    with _locks_guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        cached = read_cached()
        if cached is not None:
            return cached
        value = fetch()
        if value and (not isinstance(value, dict) or "rows" not in value or value["rows"]):
            if cache_if is None or cache_if(value):
                cache_put(key, value)
        elif empty_seconds and isinstance(value, dict) and "rows" in value:
            # Share one outage response with waiting readers without saving an
            # empty daily series to durable storage or creating a retry stampede.
            with _locks_guard:
                failure_key = (str(database.DATABASE_PATH), key)
                _recent_failures[failure_key] = (clock.monotonic() + empty_seconds, deepcopy(value))
                _recent_failures.move_to_end(failure_key)
                while len(_recent_failures) > 512:
                    _recent_failures.popitem(last=False)
        return value


def stock_history(symbol: str) -> list[dict]:
    # The complete adjusted window comes from one fetch; never splice adjustment bases.
    return shared_read(f"stock-history:{symbol}", lambda: market_data.history(symbol, 740), 900)


def history_request(code: str, start: str, end: str, *, closed: str | None = None) -> tuple[str, str, str]:
    # Recent overlapping reports and both horizons share one closed-price window per symbol.
    closed = closed or last_closed_day()
    recent = (datetime.fromisoformat(closed).date() - timedelta(days=100)).isoformat()
    if start >= recent:
        start, end = recent, closed
    return code, start, end


def index_history(code: str, start: str, end: str) -> dict:
    required_start, required_end = start, end
    code, start, end = history_request(code, start, end)
    # A completed month's window must not depend on prices after its exit date.
    required_end = min(required_end, end)
    calendar = FeedbackPriceClient.known_calendar()
    newly_read = True

    def complete(value):
        if required_start > required_end:
            return False
        return history_covers_window(value.get("rows", []), required_start, required_end, calendar)

    def reusable(value):
        window = value.get("_checkedWindow")
        # Legacy daily keys represent full-window requests. A new partial read
        # may be briefly cached only for the dates that were actually attempted.
        return (complete(value) or window is None or
                isinstance(window, list) and len(window) == 2 and all(isinstance(day, str) for day in window)
                and window[0] <= required_start and window[1] >= required_end)

    def save_archive(value):
        key = archive_key(code)
        with _locks_guard:
            archive_lock = _locks.setdefault(key, threading.Lock())
        with archive_lock, database._write_lock, database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            archive = {**value, "code": code}
            row = db.execute("SELECT payload_json FROM research_cache WHERE cache_key=?", (key,)).fetchone()
            previous = None
            if row:
                try:
                    previous = json.loads(row["payload_json"])
                except ValueError:
                    previous = None
            if isinstance(previous, dict):
                previous = clean_history(previous, "0001-01-01", "9999-12-31")
                combined = join_histories(previous, archive)
                if combined is not None:
                    archive = combined
                elif not {item["date"] for item in previous["rows"]}.issubset({item["date"] for item in archive["rows"]}):
                    # A narrow independent source/revised basis cannot erase a
                    # larger verified archive. Its own dated window is still saved.
                    return
            archive["rows"] = archive["rows"][-ARCHIVE_ROWS:]
            for field in ("error", "errorKind", "refreshError", "_checkedWindow"):
                archive.pop(field, None)
            db.execute("INSERT OR REPLACE INTO research_cache VALUES (?,?,?)",
                       (key, json.dumps(archive, ensure_ascii=False, separators=(",", ":")), database.now_iso()))

    def repair():
        nonlocal newly_read
        saved = cached_history(code, start, end, calendar)
        if saved and cache_get(archive_key(code)) is None:
            # Promote an existing verified window before the seven-day generic
            # cache expires, even if today's attempt to extend it is unavailable.
            save_archive(saved)
        if saved and complete(saved):
            newly_read = False
            return saved
        first, last = missing_window(saved, required_start, required_end, calendar) if saved else (start, end)
        checked = [required_start, required_end] if saved else [start, end]
        fresh = FeedbackPriceClient().history(code, first, last)
        if not fresh.get("rows"):
            return {**({**saved, "error": fresh.get("error") or "缺口行情尚未返回",
                        "errorKind": fresh.get("errorKind") or "unavailable"} if saved else fresh),
                    "_checkedWindow": checked}
        fresh = clean_history(fresh, start, end)
        combined = join_histories(saved, fresh) if saved else None
        # A fallback source or a revised index base needs its own full series.
        # Never join disjoint/contradictory segments merely because the code matches.
        if saved and combined is None and (first, last) != (start, end) and not complete(fresh):
            fresh = clean_history(FeedbackPriceClient().history(code, start, end), start, end)
            checked = [start, end]
        result = combined or fresh
        if saved and not complete(result) and len(result["rows"]) < len(saved["rows"]):
            return {**saved, "error": fresh.get("error") or "新增日线无法与已保存价格核对，等待同口径完整行情",
                    "errorKind": fresh.get("errorKind") or "unavailable", "_checkedWindow": checked}
        if result.get("rows"):
            # One bounded archive survives the moving daily request key. Preserve
            # original collection time on reused bars; only new prices advance it.
            archive = {**result, "cacheAsOf": database.now_iso()}
            if combined is not None:
                result["cacheAsOf"] = archive["cacheAsOf"]
            save_archive(archive)
        return {**result, "_checkedWindow": checked}

    result = shared_read(f"evaluation:{code}:{start}:{end}", repair, 3600,
                         empty_seconds=30, complete=complete, cache_if=lambda _: newly_read, reuse=reusable)
    result = {key: value for key, value in result.items() if key != "_checkedWindow"}
    if complete(result):
        # A shorter closed window can be ready although a later window's refresh failed.
        return {key: value for key, value in result.items() if key not in ("error", "errorKind", "refreshError")}
    return result


def stock_basic(symbol: str) -> dict:
    with database.connection() as db:
        basic = db.execute("SELECT ts_code FROM stock_basics WHERE symbol=?", (symbol,)).fetchone()
    if not basic:
        market_data.sync_catalog()
        with database.connection() as db:
            basic = db.execute("SELECT ts_code FROM stock_basics WHERE symbol=?", (symbol,)).fetchone()
        if not basic:
            raise ValueError("未找到该股票的基本资料，日线仍可独立查看")
    return database.get_stock_basics([basic["ts_code"]])[0]


def stock_profile(symbol: str) -> dict:
    stock = stock_basic(symbol)
    with database.connection() as db:
        selections = db.execute("SELECT * FROM selection_reports ORDER BY published_at DESC LIMIT 1000").fetchall()
        forecasts = db.execute("SELECT result_json, published_at FROM forecast_reports ORDER BY id DESC LIMIT 100").fetchall()
    hits = []
    for report in selections:
        pick = next((pick for pick in json.loads(report["picks_json"]) if pick["code"] == symbol), None)
        if pick:
            hits.append({"date": report["run_date"], "publishedAt": report["published_at"],
                         "strategy": report["name"], "reason": pick.get("reason", ""), "score": pick.get("score")})
    from .report_storage import decode_result
    concepts = {}
    for report in forecasts:
        for concept in decode_result(report["result_json"]).get("concepts", []):
            if any(item["code"] == symbol for item in concept.get("stocks", [])):
                concepts.setdefault(concept["code"], {"code": concept["code"], "name": concept["name"],
                                                       "asOf": report["published_at"], "source": "历史概念研究成份股"})
    sectors = cache_get("latest-sectors") or {}
    for board in sectors.get("conceptBoards", []) + sectors.get("researchConcepts", []):
        if any(leader.get("code") == symbol for leader in board.get("leaders", [])):
            concepts[board["code"]] = {"code": board["code"], "name": board["name"],
                                        "asOf": sectors.get("updatedAt"), "source": "板块成份股行情"}
    return {"stock": stock, "quote": database.get_quotes([stock["tsCode"]]).get(stock["tsCode"]),
            "selections": hits[:40], "concepts": list(concepts.values()),
            "conceptScope": "已采集到的概念关联，非完整成份关系；显示关联记录日期"}


def stock_series(symbol: str) -> dict:
    rows = stock_history(symbol)
    return {"rows": rows[-160:], "asOf": database.now_iso(), "adjustment": "前复权",
            "source": "腾讯证券 / BaoStock / 东方财富日线", "warning": None if rows else "日线暂不可用，请稍后重试"}


def stock_news(symbol: str) -> dict:
    def fetch():
        stock = stock_basic(symbol)
        return {"items": ConceptResearchClient().news(stock["name"], symbol, expand_terms=False),
                "asOf": database.now_iso()}
    return shared_read(f"stock-news:{symbol}", fetch, 1800)


def stock_fundamentals(symbol: str) -> dict:
    from .stock_fundamentals import fetch_fundamentals
    return shared_read(f"stock-fundamentals:{symbol}", lambda: fetch_fundamentals(symbol), 3600)


def stock_events(symbol: str) -> dict:
    from .stock_fundamentals import fetch_events
    return shared_read(f"stock-events:{symbol}", lambda: fetch_events(symbol), 1800)


def last_closed_day(now: datetime | None = None) -> str:
    now = now or datetime.now(database.CHINA_TZ)
    return (now.date() if now.time() >= time(15, 10) else now.date() - timedelta(days=1)).isoformat()


def latest_universe(provider: str | None = None) -> dict | None:
    if provider is not None and provider not in CONCEPT_PROVIDERS:
        raise ValueError("不支持的概念范围来源")
    with database.connection() as db:
        row = db.execute("""SELECT * FROM concept_universes WHERE (? IS NULL OR provider=?)
            ORDER BY as_of DESC, rowid DESC LIMIT 1""", (provider, provider)).fetchone()
    return {"asOf": row["as_of"], "provider": row["provider"], "scope": row["scope"],
            "boards": json.loads(row["boards_json"])} if row else None


def refresh_rotation(progress) -> dict:
    provider = market_data._sector_source
    universe = latest_universe(provider)
    if not universe or universe["asOf"][:10] != database.china_date():
        market_data.sector_overview(False)
        universe = latest_universe(provider)
    if not universe:
        raise RuntimeError("暂无可用概念列表，请先更新板块行情")
    calendar = FeedbackPriceClient().calendar()
    if not calendar or calendar[-1] < last_closed_day():
        raise RuntimeError("交易日历未覆盖最近收盘日期，保留上次轮动结果")
    closed = [day for day in calendar if day <= last_closed_day()]
    if len(closed) < 26:
        raise RuntimeError("交易日历覆盖不足，暂不能计算板块轮动")
    end, start = closed[-1], closed[-26]
    saved = cache_get("rotation") or {"items": []}
    records = {row["code"]: row for row in saved["items"]}
    pending = [board for board in universe["boards"] if records.get(board["code"], {}).get("asOf") != end]
    # Failed concepts rotate to the back on the next batch, allowing healthy sources to progress.
    attempted = saved.get("attempted", {})
    pending.sort(key=lambda board: attempted.get(board["code"], ""))
    progress(0, min(40, len(pending)), "核对概念轮动日线")
    prices = fetch_batch([board["code"] for board in pending[:40]], lambda code: index_history(code, start, end), background=True)
    refreshed, missing, waiting = 0, 0, 0
    attempted_requests = getattr(prices, "attempted", set(prices))
    # Incremental batches keep hundreds of concept histories from blocking other modules.
    for board in pending[:40]:
        if board["code"] not in attempted_requests:
            waiting += 1
            continue
        data = history_result(prices, board["code"])
        attempted[board["code"]] = database.now_iso()
        if data.get("errorKind") in HISTORY_WAITING_KINDS:
            waiting += 1
            continue
        rows = {row["date"]: row for row in data.get("rows", [])}
        expected = closed[-26:]
        if all(day in rows for day in expected):
            refreshed += 1
            closes = [rows[day]["close"] for day in expected]
            returns = {str(n): round((closes[-1] / closes[-n-1] - 1) * 100, 4) for n in (5, 10, 20)}
            previous = {str(n): round((closes[-6] / closes[-n-6] - 1) * 100, 4) for n in (5, 10, 20)}
            records[board["code"]] = {**board, "returns": returns, "previousReturns": previous,
                                       "asOf": end, "path": [{"date": day, "close": rows[day]["close"]} for day in expected]}
        else:
            missing += 1
        progress(refreshed + missing, min(40, len(pending)), "核对概念轮动日线")
    allowed = {board["code"] for board in universe["boards"]}
    updated = sum(row.get('asOf') == end for code, row in records.items() if code in allowed)
    if updated == 0 and saved.get("items"):
        # Preserve the last verified rotation population and its real timestamp when
        # a batch refreshes zero items (e.g., an outage or a new THS daily sample).
        result = {**saved, "attempted": {code: value for code, value in attempted.items() if code in allowed}}
    else:
        result = {"items": [row for code, row in records.items() if code in allowed], "asOf": end if updated else saved.get('asOf', end),
                  "totalCount": len(allowed), "universeAsOf": universe["asOf"], "updatedAt": database.now_iso(),
                  "sourceProvider": universe.get("provider") or single_provider(universe["boards"]),
                  "scope": universe.get("scope") or "已保存的概念范围，排名仅代表已核对样本",
                  "attempted": {code: value for code, value in attempted.items() if code in allowed}}
    cache_put("rotation", result)
    if missing:
        raise RuntimeError(f'本批已核对 {refreshed} 项，仍有 {missing} 项概念日线不完整，另有 {waiting} 项等待读取；已保留此前结果，稍后可继续分批核对')
    if waiting:
        raise RuntimeError(f'本批已核对 {refreshed} 项，仍有 {waiting} 项轮动行情尚未取得查询结果；不计作日线缺失，可继续核对')
    return result


def rotation_payload() -> dict:
    value = cache_get("rotation") or {"items": [], "asOf": None, "totalCount": 0, "updatedAt": None}
    provider = value.get("sourceProvider") or single_provider(value["items"])
    # Rank changes use the same fully observed population on both dates.
    current = [row for row in value["items"] if row["asOf"] == value["asOf"]]
    for days in ("5", "10", "20"):
        today = sorted(current, key=lambda row: (-row["returns"][days], row["code"]))
        before = sorted(current, key=lambda row: (-row["previousReturns"][days], row["code"]))
        ranks = {row["code"]: rank + 1 for rank, row in enumerate(before)}
        for rank, row in enumerate(today):
            row.setdefault("ranks", {})[days] = rank + 1
            row.setdefault("rankChanges", {})[days] = ranks[row["code"]] - rank - 1
    snapshot = cache_get("rotation-snapshot") or {}
    snapshot_provider = snapshot.get("sourceProvider") or single_provider(snapshot.get("boards", []))
    if provider and snapshot_provider and provider != snapshot_provider:
        snapshot = {}  # Another provider's snapshot date does not describe these rows.
    metrics = {row["code"]: row for row in snapshot.get("boards", [])}
    return {**value, "items": [{**row, "snapshot": metrics.get(row["code"])} for row in current],
            "sourceProvider": provider,
            "scope": value.get("scope") or (f"{CONCEPT_PROVIDERS[provider]}已保存概念范围，排名仅代表已核对样本" if provider else None),
            "coveredCount": len(current), "snapshotAsOf": snapshot.get("asOf")}
