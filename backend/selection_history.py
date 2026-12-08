"""Forward-only evaluation of the first saved daily selection, never reconstructed picks."""
from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime, date, time

from . import database
from .forecast_feedback import evaluate, retain_audited_outcome
from .forecast_history import BENCHMARKS, audited_timestamp, summarize, tracking_is_current
from .forecast_prices import FeedbackPriceClient, normalize_bars
from .research_data import stock_history, history_request, index_history, last_closed_day, fetch_batch
from .research_pool import HISTORY_WAITING_KINDS, history_result

HORIZONS = (5, 10, 20)


def recent_entries(limit: int = 5) -> list[dict]:
    """Digest cards need recent names and picks, not every strategy's lifetime statistics."""
    with database.connection() as db:
        reports = db.execute("SELECT * FROM selection_reports ORDER BY published_at DESC,id DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": row["id"], "runDate": row["run_date"], "strategyKey": row["strategy_key"],
             "name": row["name"], "publishedAt": row["published_at"], "origin": row["origin"],
             "picks": [{"code": pick["code"], "name": pick["name"]} for pick in json.loads(row["picks_json"])]}
            for row in reports]


def _selection_sessions(report: dict, sessions: int, calendar: list[str]) -> tuple[list[str] | None, str | None]:
    published = audited_timestamp(report.get("published_at"))
    if published is None:
        return None, "历史发布时间无效或缺少时区，无法可靠计算"
    published = published.astimezone(database.CHINA_TZ)
    day = published.date().isoformat()
    if not calendar or calendar[0] > day:
        return None, "交易日历未覆盖发布时间，无法核定首个交易日"
    offset = bisect_left(calendar, day)
    if offset < len(calendar) and calendar[offset] == day and published.time() >= time(9, 30):
        offset += 1
    eligible = calendar[offset:offset + sessions]
    if len(eligible) < sessions:
        return None, "交易日历覆盖不足，无法核定观察窗口"
    return eligible, None


def selection_outcome(report: dict, sessions: int, rows: list, indexes: dict,
                      calendar: list[str], now: datetime) -> dict:
    empty = {"status": "pending", "returnPct": None, "maxDrawdownPct": None, "benchmarks": {},
             "entryDate": None, "exitDate": None, "note": "等待发布后交易日行情", "horizonSessions": sessions}
    eligible, error = _selection_sessions(report, sessions, calendar)
    if error is not None or not eligible:
        return {**empty, "status": "missing_data", "note": error or "交易日历覆盖不足，无法核定观察窗口"}
    start, target = eligible[0], eligible[sessions - 1]
    span = (date.fromisoformat(target) - date.fromisoformat(start)).days + 1
    synthetic = {"publishedAt": report["published_at"], "result": {"window": {"startDate": start}}}
    converted = []
    for row in rows:
        day = str(row["date"])
        if len(day) == 8:
            day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        converted.append([day, row.get("open"), row.get("close"), row.get("high"), row.get("low")])
    history = {"rows": normalize_bars(converted, start, target), "source": "腾讯证券 / BaoStock / 东方财富前复权日线"}
    outcome = evaluate(synthetic, span, history, indexes, calendar, now)
    outcome.pop("path", None)
    return {**outcome, "horizonSessions": sessions, "priceBasis": "前复权价格表现，不计交易成本"}


def refresh_selections(progress) -> dict:
    client = FeedbackPriceClient()
    calendar = client.calendar()
    now = datetime.now(database.CHINA_TZ)
    with database.connection() as db:
        reports = [dict(row) for row in db.execute("SELECT * FROM selection_reports ORDER BY id")]
        saved = {(row["report_id"], row["code"], row["sessions"]): (json.loads(row["result_json"]), row["updated_at"])
                 for row in db.execute("SELECT * FROM selection_outcomes")}
    pending = []
    closed = last_closed_day(now)
    report_spans: dict[int, tuple[str, str]] = {}

    def ready(item):
        return bool(item and item[0]["status"] == "completed" and all(
            item[0].get("benchmarks", {}).get(code, {}).get("returnPct") is not None for code in BENCHMARKS))

    for report in reports:
        published = audited_timestamp(report.get("published_at"))
        if published is not None:
            published_day = published.astimezone(database.CHINA_TZ).date().isoformat()
            if published_day > closed:
                continue
            eligible_first, _ = _selection_sessions(report, 1, calendar)
            if eligible_first and eligible_first[0] > closed:
                # Published after 09:30 (e.g. evening/intraday) or before a holiday:
                # wait until the first eligible session actually closes.
                continue
            eligible_max, _ = _selection_sessions(report, max(HORIZONS), calendar)
            if eligible_max:
                report_spans[report["id"]] = (eligible_max[0], min(eligible_max[-1], closed))
            elif eligible_first:
                report_spans[report["id"]] = (eligible_first[0], closed)
            else:
                report_spans[report["id"]] = (published_day, closed)
        for pick in json.loads(report["picks_json"]):
            old = [saved.get((report["id"], pick["code"], n)) for n in HORIZONS]
            if all(ready(item) for item in old):
                continue
            if all(item and (ready(item) or tracking_is_current(item[0], calendar, now)) and all(
                       item[0].get("benchmarks", {}).get(code, {}).get("returnPct") is not None for code in BENCHMARKS)
                   for item in old):
                continue
            pending.append((min((item[1] if item else "") for item in old), report, pick))
    batch = sorted(pending, key=lambda item: (item[0], item[1]["id"]))[:24]
    progress(0, len(batch), "核对选股后的真实日线")
    histories = fetch_batch(list(dict.fromkeys(pick["code"] for _, _, pick in batch)), stock_history, background=True)
    index_requests = list(dict.fromkeys(
        history_request(code, *report_spans[report["id"]], closed=closed)
        for _, report, _ in batch if report["id"] in report_spans for code in BENCHMARKS
    ))
    index_prices = fetch_batch(index_requests, lambda item: index_history(*item), background=True)
    missing, waiting, benchmark_waiting = 0, 0, 0
    attempted = getattr(histories, "attempted", set(histories))
    for index, (_, report, pick) in enumerate(batch):
        if (pick["code"] not in attempted or
                getattr(histories, "errors", {}).get(pick["code"]) in HISTORY_WAITING_KINDS):
            waiting += 1
            continue
        span = report_spans.get(report["id"])
        indexes = ({code: history_result(index_prices, history_request(code, *span, closed=closed)) for code in BENCHMARKS}
                   if span else {})
        outcomes = []
        for n in HORIZONS:
            if ready(saved.get((report["id"], pick["code"], n))):
                continue
            value = selection_outcome(report, n, histories.get(pick["code"], []), indexes, calendar, now)
            if value.get("dataStatus") == "unavailable" or value["status"] == "missing_data":
                missing += 1
            elif value.get("returnPct") is not None:
                absent = [code for code in BENCHMARKS if value.get("benchmarks", {}).get(code, {}).get("returnPct") is None]
                if any(indexes.get(code, {}).get("errorKind") not in HISTORY_WAITING_KINDS for code in absent):
                    missing += 1
                elif absent:
                    benchmark_waiting += 1
            outcomes.append((n, value))
        # All horizons for this pick share one short transaction; fetches have
        # already finished, so the write lock never covers a network request.
        with database._write_lock, database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for n, value in outcomes:
                current = db.execute("SELECT result_json FROM selection_outcomes WHERE report_id=? AND code=? AND sessions=?",
                                     (report["id"], pick["code"], n)).fetchone()
                original = json.loads(current[0]) if current else None
                value = retain_audited_outcome(original, value)
                if value is original:
                    # Queue order uses the latest attempt, including a failed
                    # benchmark refill; preserve final prices without starving later picks.
                    db.execute("UPDATE selection_outcomes SET updated_at=? WHERE report_id=? AND code=? AND sessions=?",
                               (database.now_iso(), report["id"], pick["code"], n))
                    continue
                db.execute("INSERT OR REPLACE INTO selection_outcomes VALUES (?,?,?,?,?)",
                           (report["id"], pick["code"], n, json.dumps(value, ensure_ascii=False), database.now_iso()))
        progress(index + 1, len(batch), "核对选股后的真实日线")
    if missing:
        raise RuntimeError(f"本批有 {missing} 项选股观察缺少完整个股或基准日线，已保留此前结果，可稍后重试")
    if waiting or benchmark_waiting:
        raise RuntimeError(f"本批有 {waiting} 项选股行情、{benchmark_waiting} 项基准行情尚未取得查询结果，保留此前结果，可继续核对")
    return {"checked": len(batch) - waiting, "remaining": max(0, len(pending) - len(batch)) + waiting}


def history_payload(sessions: int = 10, page: int = 1, strategy: str = "") -> dict:
    now = datetime.now(database.CHINA_TZ)
    with database.connection() as db:
        reports = [dict(row) for row in db.execute("SELECT * FROM selection_reports ORDER BY published_at DESC,id DESC")]
        saved = {(row["report_id"], row["code"]): json.loads(row["result_json"])
                 for row in db.execute("SELECT * FROM selection_outcomes WHERE sessions=?", (sessions,))}
    groups, entries = {}, []
    for report in reports:
        key = report["strategy_key"]
        group = groups.setdefault(key, {"key": key, "name": report["name"], "outcomes": [], "days": 0})
        group["days"] += 1
        picks = []
        for pick in json.loads(report["picks_json"]):
            item = saved.get((report["id"], pick["code"])) or {
                "status": "pending", "returnPct": None, "benchmarks": {}, "note": "等待核对行情"}
            if (item["status"] != "completed" and item.get("targetDate")
                    and now >= datetime.combine(date.fromisoformat(item["targetDate"]), time(15, 10), database.CHINA_TZ)):
                item = {**item, "status": "missing_data", "note": "观察期已结束，等待完整日线核对；上次阶段表现不计入最终统计"}
            group["outcomes"].append(item)
            picks.append({**pick, "outcome": item})
        if not strategy or strategy == key:
            entries.append({"id": report["id"], "runDate": report["run_date"], "strategyKey": key,
                            "name": report["name"], "publishedAt": report["published_at"], "picks": picks,
                            "origin": report['origin']})
    summaries = [{"key": key, "name": group["name"], "days": group["days"], **summarize(group["outcomes"])}
                 for key, group in groups.items()]
    return {"summaries": summaries, "entries": entries[(page - 1) * 10:page * 10], "total": len(entries),
            "page": page, "pageSize": 10, "sessions": sessions, "asOf": database.now_iso()}
