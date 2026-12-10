"""Full-market A-share screener and custom saved strategy persistence."""
from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from . import database, research_store
from .data_sources import market_data
from .market_numbers import number_or_none

ALLOWED_BOARDS = ("主板", "创业板", "科创板", "北交所")
SORT_FIELDS = (
    "amount", "pctChg", "close", "turnoverRate", "volumeRatio",
    "peTtm", "pb", "totalMv", "change5d", "change10d", "change20d", "change60d", "mainNetInflow",
)
MAX_PRESETS = 30

STARTER_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "starter:value_liquid",
        "name": "低估值高流动性",
        "description": "主板/创业板非 ST 股票，正 PE-TTM（≤25）、PB ≤3、日成交额 ≥3 亿元、总市值 ≥100 亿元。",
        "filters": {
            "boards": ["主板", "创业板"],
            "excludeSt": True,
            "minPeTtm": 0.1,
            "maxPeTtm": 25.0,
            "minPb": 0.1,
            "maxPb": 3.0,
            "minAmountYi": 3.0,
            "minTotalMvYi": 100.0,
        },
        "sortBy": "amount",
        "sortDir": "desc",
        "pickLimit": 8,
    },
    {
        "id": "starter:momentum_active",
        "name": "中期动量放量",
        "description": "近 20 日涨幅 8%～45%、近 5 日为正、当日涨幅 <9.5%、成交额 ≥2 亿元且量比 ≥1.1。",
        "filters": {
            "boards": ["主板", "创业板", "科创板"],
            "excludeSt": True,
            "minChange20d": 8.0,
            "maxChange20d": 45.0,
            "minChange5d": 0.0,
            "maxPctChg": 9.5,
            "minAmountYi": 2.0,
            "minVolumeRatio": 1.1,
        },
        "sortBy": "change20d",
        "sortDir": "desc",
        "pickLimit": 8,
    },
    {
        "id": "starter:fund_inflow",
        "name": "主力资金净流入活跃",
        "description": "当日主力净流入 ≥5000 万元、成交额 ≥3 亿元、换手率 1%～15%，过滤 ST 与涨停追高。",
        "filters": {
            "boards": ["主板", "创业板", "科创板"],
            "excludeSt": True,
            "minMainNetInflowWan": 5000.0,
            "minAmountYi": 3.0,
            "minTurnoverRate": 1.0,
            "maxTurnoverRate": 15.0,
            "minPctChg": 0.0,
            "maxPctChg": 9.5,
        },
        "sortBy": "mainNetInflow",
        "sortDir": "desc",
        "pickLimit": 8,
    },
]


class ScreenerFilterInput(BaseModel):
    query: str = Field(default="", max_length=30)
    boards: list[Literal["主板", "创业板", "科创板", "北交所"]] = Field(default_factory=list)
    excludeSt: bool = True
    minPrice: float | None = None
    maxPrice: float | None = None
    minPctChg: float | None = None
    maxPctChg: float | None = None
    minChange5d: float | None = None
    maxChange5d: float | None = None
    minChange20d: float | None = None
    maxChange20d: float | None = None
    minChange60d: float | None = None
    maxChange60d: float | None = None
    minAmountYi: float | None = None
    maxAmountYi: float | None = None
    minTurnoverRate: float | None = None
    maxTurnoverRate: float | None = None
    minVolumeRatio: float | None = None
    maxVolumeRatio: float | None = None
    minPeTtm: float | None = None
    maxPeTtm: float | None = None
    minPb: float | None = None
    maxPb: float | None = None
    minTotalMvYi: float | None = None
    maxTotalMvYi: float | None = None
    minMainNetInflowWan: float | None = None
    maxMainNetInflowWan: float | None = None
    sortBy: Literal[
        "amount", "pctChg", "close", "turnoverRate", "volumeRatio",
        "peTtm", "pb", "totalMv", "change5d", "change10d", "change20d", "change60d", "mainNetInflow",
    ] = "amount"
    sortDir: Literal["asc", "desc"] = "desc"
    limit: int = Field(default=50, ge=1, le=100)
    force: bool = False

    @field_validator(
        "minPrice", "maxPrice", "minPctChg", "maxPctChg",
        "minChange5d", "maxChange5d", "minChange20d", "maxChange20d",
        "minChange60d", "maxChange60d", "minAmountYi", "maxAmountYi",
        "minTurnoverRate", "maxTurnoverRate", "minVolumeRatio", "maxVolumeRatio",
        "minPeTtm", "maxPeTtm", "minPb", "maxPb", "minTotalMvYi", "maxTotalMvYi",
        "minMainNetInflowWan", "maxMainNetInflowWan",
    )
    @classmethod
    def _finite_number(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("筛选阈值必须为有限数字")
        return value


class CustomStrategyInput(BaseModel):
    id: int | None = Field(default=None, ge=1)
    name: str = Field(..., min_length=1, max_length=40)
    description: str = Field(default="", max_length=240)
    filters: ScreenerFilterInput
    sortBy: Literal[
        "amount", "pctChg", "close", "turnoverRate", "volumeRatio",
        "peTtm", "pb", "totalMv", "change5d", "change10d", "change20d", "change60d", "mainNetInflow",
    ] = "amount"
    sortDir: Literal["asc", "desc"] = "desc"
    pickLimit: int = Field(default=8, ge=1, le=10)


_RANGE_SPECS: tuple[tuple[str, str, str, float, str], ...] = (
    ("close", "minPrice", "maxPrice", 1.0, "最新价"),
    ("pctChg", "minPctChg", "maxPctChg", 1.0, "当日涨跌幅"),
    ("change5d", "minChange5d", "maxChange5d", 1.0, "5日涨跌幅"),
    ("change20d", "minChange20d", "maxChange20d", 1.0, "20日涨跌幅"),
    ("change60d", "minChange60d", "maxChange60d", 1.0, "60日涨跌幅"),
    ("amount", "minAmountYi", "maxAmountYi", 100_000_000.0, "成交额"),
    ("turnoverRate", "minTurnoverRate", "maxTurnoverRate", 1.0, "换手率"),
    ("volumeRatio", "minVolumeRatio", "maxVolumeRatio", 1.0, "量比"),
    ("peTtm", "minPeTtm", "maxPeTtm", 1.0, "市盈率(TTM)"),
    ("pb", "minPb", "maxPb", 1.0, "市净率"),
    ("totalMv", "minTotalMvYi", "maxTotalMvYi", 100_000_000.0, "总市值"),
    ("mainNetInflow", "minMainNetInflowWan", "maxMainNetInflowWan", 10_000.0, "主力净流入"),
)


def _format_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "tsCode": row["tsCode"],
        "symbol": row["symbol"],
        "name": row["name"],
        "market": row.get("market"),
        "exchange": row.get("exchange"),
        "tradeDate": row.get("tradeDate"),
        "close": row.get("close"),
        "pctChg": row.get("pctChg"),
        "change5d": row.get("change5d"),
        "change10d": row.get("change10d"),
        "change20d": row.get("change20d"),
        "change60d": row.get("change60d"),
        "amount": row.get("amount"),
        "turnoverRate": row.get("turnoverRate"),
        "volumeRatio": row.get("volumeRatio"),
        "peTtm": row.get("peTtm"),
        "pb": row.get("pb"),
        "totalMv": row.get("totalMv"),
        "floatMv": row.get("floatMv"),
        "mainNetInflow": row.get("mainNetInflow"),
    }


def _describe_match(row: dict[str, Any], sort_by: str) -> str:
    parts = []
    if row.get("pctChg") is not None:
        parts.append(f"当日 {float(row['pctChg']):+.2f}%")
    if row.get("change20d") is not None:
        parts.append(f"20日 {float(row['change20d']):+.1f}%")
    if row.get("amount") is not None:
        parts.append(f"成交额 {float(row['amount']) / 100_000_000:.2f}亿")
    if row.get("peTtm") is not None:
        parts.append(f"PE(TTM) {float(row['peTtm']):.1f}")
    if row.get("pb") is not None:
        parts.append(f"PB {float(row['pb']):.2f}")
    if sort_by == "mainNetInflow" and row.get("mainNetInflow") is not None:
        parts.append(f"主力净流入 {float(row['mainNetInflow']) / 10_000:.0f}万")
    return " · ".join(parts) or "满足自定义筛选条件"


def run_screener(
    criteria: ScreenerFilterInput,
    *,
    force: bool = False,
    snapshot: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rows = snapshot if snapshot is not None else market_data.market_snapshot(force=force or criteria.force)
    trade_date = max((str(row.get("tradeDate") or "") for row in rows if row.get("tradeDate")), default="") or None
    source = str(rows[0].get("source") or "全市场行情快照") if rows else "全市场行情快照"

    available_metrics = {
        field: any(row.get(field) is not None for row in rows)
        for field, _, _, _, _ in _RANGE_SPECS
    }
    warnings: list[str] = []
    for field, min_key, max_key, _, label in _RANGE_SPECS:
        if (getattr(criteria, min_key) is not None or getattr(criteria, max_key) is not None) and not available_metrics.get(field):
            warnings.append(f"当前行情源（{source}）未提供“{label}”，设置该条件时匹配结果为空；不以 0 填补缺失值。")
    if not available_metrics.get(criteria.sortBy):
        warnings.append(f"当前行情源暂缺排序字段，已按可用字段回退排序。")

    query = criteria.query.strip().lower()
    allowed_boards = set(criteria.boards)
    matched: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("name") or "")
        symbol = str(row.get("symbol") or "")
        if criteria.excludeSt and ("ST" in name.upper() or "退" in name):
            continue
        if allowed_boards and row.get("market") not in allowed_boards:
            continue
        if query and query not in symbol.lower() and query not in name.lower():
            continue
        ok = True
        for field, min_key, max_key, scale, _ in _RANGE_SPECS:
            low = getattr(criteria, min_key)
            high = getattr(criteria, max_key)
            if low is None and high is None:
                continue
            value = number_or_none(row.get(field))
            if value is None:
                ok = False
                break
            if low is not None and value < low * scale:
                ok = False
                break
            if high is not None and value > high * scale:
                ok = False
                break
        if ok:
            matched.append(row)

    sort_key = criteria.sortBy if available_metrics.get(criteria.sortBy) else "amount"
    reverse = criteria.sortDir == "desc"

    def key_fn(row: dict[str, Any]) -> tuple[bool, float, str]:
        val = number_or_none(row.get(sort_key))
        if val is None:
            return (True, 0.0, str(row.get("symbol") or ""))
        return (False, -val if reverse else val, str(row.get("symbol") or ""))

    matched.sort(key=key_fn)
    limited = [_format_item(row) for row in matched[:criteria.limit]]
    return {
        "tradeDate": trade_date,
        "source": source,
        "asOf": database.now_iso(),
        "universeCount": len(rows),
        "matchedCount": len(matched),
        "items": limited,
        "availableMetrics": available_metrics,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _preset_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "filters": json.loads(row["filters_json"]),
        "sortBy": row["sort_by"],
        "sortDir": row["sort_dir"],
        "pickLimit": int(row["pick_limit"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def list_presets() -> dict[str, Any]:
    with database.connection() as db:
        rows = db.execute("SELECT * FROM custom_strategies ORDER BY updated_at DESC, id DESC").fetchall()
    return {
        "presets": [_preset_row(row) for row in rows],
        "templates": STARTER_TEMPLATES,
        "asOf": database.now_iso(),
    }


def save_preset(payload: CustomStrategyInput) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise ValueError("策略名称不能为空")
    description = payload.description.strip()
    filters_dict = payload.filters.model_dump(exclude={"force", "limit"}, exclude_none=True)
    filters_json = json.dumps(filters_dict, ensure_ascii=False, separators=(",", ":"))
    now = database.now_iso()
    with database._write_lock, database.connection() as db:
        if payload.id is not None:
            existing = db.execute("SELECT id FROM custom_strategies WHERE id=?", (payload.id,)).fetchone()
            if not existing:
                raise ValueError("要更新的自定义策略不存在")
            try:
                db.execute(
                    """UPDATE custom_strategies
                       SET name=?, description=?, filters_json=?, sort_by=?, sort_dir=?, pick_limit=?, updated_at=?
                       WHERE id=?""",
                    (name, description, filters_json, payload.sortBy, payload.sortDir, payload.pickLimit, now, payload.id),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError("已存在同名自定义策略，请更换名称") from error
            row = db.execute("SELECT * FROM custom_strategies WHERE id=?", (payload.id,)).fetchone()
        else:
            count = db.execute("SELECT COUNT(*) FROM custom_strategies").fetchone()[0]
            if count >= MAX_PRESETS:
                raise ValueError(f"最多保存 {MAX_PRESETS} 个自定义策略，请先删除不需要的策略")
            try:
                cursor = db.execute(
                    """INSERT INTO custom_strategies
                       (name, description, filters_json, sort_by, sort_dir, pick_limit, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (name, description, filters_json, payload.sortBy, payload.sortDir, payload.pickLimit, now, now),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError("已存在同名自定义策略，请更换名称") from error
            row = db.execute("SELECT * FROM custom_strategies WHERE id=?", (cursor.lastrowid,)).fetchone()
    return _preset_row(row)


def delete_preset(preset_id: int) -> None:
    with database._write_lock, database.connection() as db:
        deleted = db.execute("DELETE FROM custom_strategies WHERE id=?", (preset_id,)).rowcount
    if not deleted:
        raise ValueError("该自定义策略不存在")


def run_preset(preset_id: int, *, record: bool = False, force: bool = False) -> dict[str, Any]:
    with database.connection() as db:
        row = db.execute("SELECT * FROM custom_strategies WHERE id=?", (preset_id,)).fetchone()
    if not row:
        raise ValueError("该自定义策略不存在")
    preset = _preset_row(row)
    criteria = ScreenerFilterInput(
        **{**preset["filters"], "sortBy": preset["sortBy"], "sortDir": preset["sortDir"], "limit": max(preset["pickLimit"], 50)}
    )
    screen = run_screener(criteria, force=force)
    picks = [
        {
            "code": item["symbol"],
            "name": item["name"],
            "industry": item.get("market") or "A股",
            "score": None,
            "reason": _describe_match(item, preset["sortBy"]),
        }
        for item in screen["items"][:preset["pickLimit"]]
    ]
    recorded = False
    strategy_key = f"custom:{preset['id']}"
    record_note = None
    if record:
        run_date = database.china_date()
        now = database.now_iso()
        with database._write_lock, database.connection() as db:
            existed = db.execute(
                "SELECT 1 FROM selection_reports WHERE run_date=? AND strategy_key=?",
                (run_date, strategy_key),
            ).fetchone()
            if existed:
                record_note = "今日已留档该自定义策略的首次选股，保留原首版以保证历史成绩单客观性。"
            elif not picks:
                record_note = "当前没有满足条件的股票，未写入历史成绩单。"
            else:
                research_store.archive_selection(
                    db, run_date, strategy_key, f"自建 · {preset['name']}", now, picks, origin="first_success"
                )
                recorded = True
                record_note = f"已将前 {len(picks)} 只命中股票记入历史选股成绩单（{run_date}），将按 5/10/20 个交易日自动跟踪。"
    return {
        "preset": preset,
        "picks": picks,
        "recorded": recorded,
        "strategyKey": strategy_key,
        "recordNote": record_note,
        **screen,
    }
