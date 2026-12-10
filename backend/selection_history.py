"""Forward-only evaluation of the first saved daily selection, never reconstructed picks."""
from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime, date, time
from statistics import median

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


def _strategy_family(key: str) -> str:
    if key.startswith("rule:"):
        return "rule"
    if key.startswith("ai:"):
        return "ai"
    if key.startswith("custom:"):
        return "custom"
    if key.startswith("consensus:"):
        return "consensus"
    return "other"


def _scorecard_summary(outcomes: list[dict]) -> dict:
    base = summarize(outcomes)
    complete = [
        float(item["returnPct"])
        for item in outcomes
        if item.get("status") == "completed" and item.get("returnPct") is not None
    ]
    wins = [value for value in complete if value > 0]
    losses = [value for value in complete if value < 0]
    avg_win = round(sum(wins) / len(wins), 4) if wins else None
    avg_loss = round(sum(losses) / len(losses), 4) if losses else None
    win_loss_ratio = (
        round(avg_win / abs(avg_loss), 2)
        if avg_win is not None and avg_loss is not None and avg_loss < 0
        else None
    )
    return {
        **base,
        "medianReturnPct": round(float(median(complete)), 4) if complete else None,
        "bestReturnPct": round(max(complete), 4) if complete else None,
        "worstReturnPct": round(min(complete), 4) if complete else None,
        "avgWinPct": avg_win,
        "avgLossPct": avg_loss,
        "winLossRatio": win_loss_ratio,
    }


def _normalize_outcome(item: dict | None, now: datetime) -> dict:
    outcome = item or {"status": "pending", "returnPct": None, "benchmarks": {}, "note": "等待核对行情"}
    if (outcome["status"] != "completed" and outcome.get("targetDate")
            and now >= datetime.combine(date.fromisoformat(outcome["targetDate"]), time(15, 10), database.CHINA_TZ)):
        return {**outcome, "status": "missing_data", "note": "观察期已结束，等待完整日线核对；上次阶段表现不计入最终统计"}
    return outcome


def history_payload(sessions: int = 10, page: int = 1, strategy: str = "") -> dict:
    now = datetime.now(database.CHINA_TZ)
    with database.connection() as db:
        reports = [dict(row) for row in db.execute("SELECT * FROM selection_reports ORDER BY published_at DESC,id DESC")]
        saved = {(row["report_id"], row["code"]): json.loads(row["result_json"])
                 for row in db.execute("SELECT * FROM selection_outcomes WHERE sessions=?", (sessions,))}
    groups: dict[str, dict] = {}
    entries = []
    # Track per-(run_date, code) appearances across independent rule/AI strategies
    # to construct a forward-only Multi-Strategy Consensus cohort without lookahead.
    day_code_mentions: dict[tuple[str, str], list[tuple[str, str, dict]]] = {}
    family_days: dict[str, set[str]] = {"rule": set(), "ai": set(), "custom": set(), "consensus": set()}
    family_keys: dict[str, set[str]] = {"rule": set(), "ai": set(), "custom": set(), "consensus": set()}
    family_outcomes: dict[str, list[dict]] = {"rule": [], "ai": [], "custom": [], "consensus": []}
    outcomes_by_family_day: dict[tuple[str, str], list[dict]] = {}

    for report in reports:
        key = report["strategy_key"]
        family = _strategy_family(key)
        run_date = report["run_date"]
        group = groups.setdefault(key, {"key": key, "name": report["name"], "family": family, "outcomes": [], "days": 0})
        group["days"] += 1
        if family in family_days:
            family_days[family].add(run_date)
            family_keys[family].add(key)
        picks = []
        for pick in json.loads(report["picks_json"]):
            item = _normalize_outcome(saved.get((report["id"], pick["code"])), now)
            group["outcomes"].append(item)
            if family in family_outcomes:
                family_outcomes[family].append(item)
                outcomes_by_family_day.setdefault((family, run_date), []).append(item)
            if family in ("rule", "ai"):
                day_code_mentions.setdefault((run_date, pick["code"]), []).append((key, report["published_at"], item))
            picks.append({**pick, "outcome": item})
        if not strategy or strategy == key:
            entries.append({"id": report["id"], "runDate": run_date, "strategyKey": key, "family": family,
                            "name": report["name"], "publishedAt": report["published_at"], "picks": picks,
                            "origin": report["origin"]})

    # Multi-Strategy Consensus cohort: stocks picked by >=2 distinct rule/AI
    # strategies on the same run_date. Use the latest published_at among agreeing
    # reports so entry timing is never earlier than consensus confirmation.
    consensus_outcomes: list[dict] = []
    consensus_days: set[str] = set()
    for (run_date, _code), mentions in sorted(day_code_mentions.items()):
        distinct_strategies = {strategy_key for strategy_key, _, _ in mentions}
        if len(distinct_strategies) < 2:
            continue
        latest_item = max(mentions, key=lambda item: item[1])[2]
        consensus_outcomes.append(latest_item)
        consensus_days.add(run_date)
    if consensus_outcomes:
        family_outcomes["consensus"] = consensus_outcomes
        family_days["consensus"] = consensus_days
        family_keys["consensus"] = {"consensus:multi"}

    summaries = [
        {"key": key, "name": group["name"], "family": group["family"], "days": group["days"],
         **_scorecard_summary(group["outcomes"])}
        for key, group in groups.items()
    ]
    if consensus_outcomes:
        summaries.append({
            "key": "consensus:multi",
            "name": "多策略共识（≥2种方法）",
            "family": "consensus",
            "days": len(consensus_days),
            **_scorecard_summary(consensus_outcomes),
        })
    summaries.sort(key=lambda row: (
        row["sampleCount"] > 0,
        row["averageReturnPct"] if row["averageReturnPct"] is not None else float("-inf"),
        row["sampleCount"],
        row["key"],
    ), reverse=True)

    cohort_labels = {
        "rule": "规则策略整体",
        "ai": "AI 选股整体",
        "consensus": "多策略共识（≥2种）",
        "custom": "自建条件策略",
    }
    cohorts = {
        family: {
            "family": family,
            "label": cohort_labels[family],
            "strategyCount": len(family_keys[family]),
            "days": len(family_days[family]),
            **_scorecard_summary(family_outcomes[family]),
        }
        for family in ("rule", "ai", "consensus", "custom")
    }

    # Apples-to-apples paired comparison on exact run_dates where BOTH rules and AI
    # have completed outcomes (avoids comparing 30 rule days against 3 AI days).
    completed_rule_days = {
        day for (fam, day), items in outcomes_by_family_day.items()
        if fam == "rule" and any(item.get("status") == "completed" and item.get("returnPct") is not None for item in items)
    }
    completed_ai_days = {
        day for (fam, day), items in outcomes_by_family_day.items()
        if fam == "ai" and any(item.get("status") == "completed" and item.get("returnPct") is not None for item in items)
    }
    shared_days = sorted(completed_rule_days & completed_ai_days)
    paired_rule = [item for day in shared_days for item in outcomes_by_family_day.get(("rule", day), [])]
    paired_ai = [item for day in shared_days for item in outcomes_by_family_day.get(("ai", day), [])]
    paired_comparison = {
        "sharedDays": len(shared_days),
        "sharedRunDates": shared_days[-10:],
        "rule": _scorecard_summary(paired_rule),
        "ai": _scorecard_summary(paired_ai),
    }

    return {
        "summaries": summaries,
        "cohorts": cohorts,
        "pairedComparison": paired_comparison,
        "entries": entries[(page - 1) * 10:page * 10],
        "total": len(entries),
        "page": page,
        "pageSize": 10,
        "sessions": sessions,
        "asOf": database.now_iso(),
    }
