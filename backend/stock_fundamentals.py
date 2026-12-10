"""On-demand stock fundamentals, 3-year valuation percentiles, and A-share event risk feeds."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

import requests

from . import database
from .data_sources import baostock_code, market_data, market_info
from .eastmoney import EastmoneyClient
from .market_numbers import number_or_none

F10_URL = "https://datacenter.eastmoney.com/securities/api/data/get"
DC_V1_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
NEGATIVE_PREDICT_TYPES = ("预减", "略减", "续亏", "首亏", "增亏")


def _dc_get_rows(url: str, params: dict[str, str], *, timeout: tuple[float, float] = (3.5, 8.0)) -> list[dict[str, Any]]:
    """Bounded proxy-bypassing DataCenter JSON read (falls back to env proxy if present)."""
    last_error: Exception | None = None
    routes = [False] + ([True] if requests.utils.get_environ_proxies(url) else [])
    for trust_env in routes:
        session = EastmoneyClient._session(trust_env=trust_env)
        try:
            response = session.get(url, params=params, headers={"Referer": "https://data.eastmoney.com/"}, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("数据中心返回格式异常")
            # Eastmoney DataCenter returns result=None with code=9201 when a stock
            # legitimately has 0 matching rows (e.g. no recent shareholder changes).
            result = payload.get("result")
            if result is None:
                if payload.get("success") is True or str(payload.get("code")) in {"0", "9201"}:
                    return []
                raise RuntimeError(str(payload.get("message") or "数据中心未返回有效结果"))
            rows = result.get("data") if isinstance(result, dict) else None
            if rows is None:
                return []
            if not isinstance(rows, list):
                raise RuntimeError("数据中心返回列表格式异常")
            return [row for row in rows if isinstance(row, dict)]
        except (requests.RequestException, ValueError, RuntimeError) as error:
            last_error = error
        finally:
            session.close()
    raise RuntimeError(f"数据中心连接失败：{last_error or '未知错误'}")


def _iso_date(value: Any) -> str | None:
    text = str(value or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _round_or_none(value: Any, digits: int = 2) -> float | None:
    number = number_or_none(value)
    return round(number, digits) if number is not None else None


def _eastmoney_financials(ts_code: str) -> list[dict[str, Any]]:
    rows = _dc_get_rows(
        F10_URL,
        {
            "type": "RPT_F10_FINANCE_MAINFINADATA",
            "sty": "APP_F10_MAINFINADATA",
            "filter": f'(SECUCODE="{ts_code}")',
            "p": "1",
            "ps": "6",
            "sr": "-1",
            "st": "REPORT_DATE",
            "source": "HSF10",
            "client": "PC",
        },
    )
    periods: list[dict[str, Any]] = []
    for row in rows:
        report_date = _iso_date(row.get("REPORT_DATE"))
        report_name = str(row.get("REPORT_DATE_NAME") or "").strip() or report_date
        if not report_date or not report_name:
            continue
        periods.append(
            {
                "reportDate": report_date,
                "reportName": report_name,
                "revenue": number_or_none(row.get("TOTALOPERATEREVE")),
                "revenueYoy": _round_or_none(row.get("TOTALOPERATEREVETZ")),
                "netProfit": number_or_none(row.get("PARENTNETPROFIT")),
                "netProfitYoy": _round_or_none(row.get("PARENTNETPROFITTZ")),
                "deductNetProfit": number_or_none(row.get("KCFJCXSYJLR")),
                "deductNetProfitYoy": _round_or_none(row.get("KCFJCXSYJLRTZ")),
                "roe": _round_or_none(row.get("ROEJQ")),
                "grossMargin": _round_or_none(row.get("XSMLL")),
                "netMargin": _round_or_none(row.get("XSJLL")),
                "debtRatio": _round_or_none(row.get("ZCFZL")),
                "eps": _round_or_none(row.get("EPSJB")),
                "bps": _round_or_none(row.get("BPS")),
                "ocfPerShare": _round_or_none(row.get("MGJYXJJE")),
            }
        )
    return periods


def _baostock_financials(ts_code: str) -> list[dict[str, Any]]:
    """Independent fallback for SH/SZ quarterly financials when DataCenter is unreachable."""
    if ts_code.endswith(".BJ"):
        return []
    bs_code = baostock_code(ts_code)
    today = datetime.now(database.CHINA_TZ).date()
    quarters: list[tuple[int, int]] = []
    year, quarter = today.year, (today.month - 1) // 3 + 1
    for _ in range(8):
        quarters.append((year, quarter))
        quarter -= 1
        if quarter == 0:
            quarter = 4
            year -= 1

    periods: list[dict[str, Any]] = []
    quarter_names = {1: "一季报", 2: "中报", 3: "三季报", 4: "年报"}
    with market_data._baostock_session() as bs:
        for y, q in quarters:
            if len(periods) >= 4:
                break
            profit_rs = bs.query_profit_data(code=bs_code, year=y, quarter=q)
            profit_row = None
            while profit_rs.error_code == "0" and profit_rs.next():
                profit_row = dict(zip(profit_rs.fields, profit_rs.get_row_data(), strict=False))
            if not profit_row:
                continue
            growth_rs = bs.query_growth_data(code=bs_code, year=y, quarter=q)
            growth_row: dict[str, Any] = {}
            while growth_rs.error_code == "0" and growth_rs.next():
                growth_row = dict(zip(growth_rs.fields, growth_rs.get_row_data(), strict=False))
            balance_rs = bs.query_balance_data(code=bs_code, year=y, quarter=q)
            balance_row: dict[str, Any] = {}
            while balance_rs.error_code == "0" and balance_rs.next():
                balance_row = dict(zip(balance_rs.fields, balance_rs.get_row_data(), strict=False))
            report_date = _iso_date(profit_row.get("statDate"))
            if not report_date:
                continue
            roe = number_or_none(profit_row.get("roeAvg"))
            gross_margin = number_or_none(profit_row.get("gpMargin"))
            net_margin = number_or_none(profit_row.get("npMargin"))
            debt_ratio = number_or_none(balance_row.get("liabilityToAsset"))
            yoy_np = number_or_none(growth_row.get("YOYNI"))
            periods.append(
                {
                    "reportDate": report_date,
                    "reportName": f"{y}{quarter_names[q]}",
                    "revenue": number_or_none(profit_row.get("MBRevenue")),
                    "revenueYoy": None,
                    "netProfit": number_or_none(profit_row.get("netProfit")),
                    "netProfitYoy": round(yoy_np * 100.0, 2) if yoy_np is not None else None,
                    "deductNetProfit": None,
                    "deductNetProfitYoy": None,
                    "roe": round(roe * 100.0, 2) if roe is not None else None,
                    "grossMargin": round(gross_margin * 100.0, 2) if gross_margin is not None else None,
                    "netMargin": round(net_margin * 100.0, 2) if net_margin is not None else None,
                    "debtRatio": round(debt_ratio * 100.0, 2) if debt_ratio is not None else None,
                    "eps": _round_or_none(profit_row.get("epsTTM")),
                    "bps": None,
                    "ocfPerShare": None,
                }
            )
    return periods


def valuation_band(values: list[float], current: float | None) -> dict[str, Any]:
    """Compute positive-only historical min/median/max and current percentile (0–100)."""
    positive = sorted(value for value in values if value > 0)
    if not positive:
        return {"current": _round_or_none(current), "percentile": None, "min": None, "median": None, "max": None, "sampleCount": 0}
    pct: float | None = None
    if current is not None and current > 0:
        below = sum(1 for value in positive if value < current)
        equal = sum(1 for value in positive if value == current)
        pct = round((below + 0.5 * equal) / len(positive) * 100.0, 1)
    return {
        "current": _round_or_none(current),
        "percentile": pct,
        "min": round(positive[0], 2),
        "median": round(float(median(positive)), 2),
        "max": round(positive[-1], 2),
        "sampleCount": len(positive),
    }


def _valuation_history(symbol: str) -> dict[str, Any]:
    rows = _dc_get_rows(
        DC_V1_URL,
        {
            "sortColumns": "TRADE_DATE",
            "sortTypes": "-1",
            "pageSize": "750",
            "pageNumber": "1",
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": "TRADE_DATE,PE_TTM,PB_MRQ,PS_TTM,PCF_OCF_TTM",
            "filter": f'(SECURITY_CODE="{symbol}")',
        },
    )
    dated: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        day = _iso_date(row.get("TRADE_DATE"))
        if day:
            dated.append((day, row))
    if not dated:
        return {
            "asOf": None, "startDate": None, "endDate": None, "sampleDays": 0,
            "peTtm": valuation_band([], None), "pb": valuation_band([], None),
            "psTtm": None, "pcfTtm": None, "source": "东方财富数据中心",
        }
    dated.sort(key=lambda item: item[0])
    latest_day, latest = dated[-1]
    pe_values = [val for _, row in dated if (val := number_or_none(row.get("PE_TTM"))) is not None]
    pb_values = [val for _, row in dated if (val := number_or_none(row.get("PB_MRQ"))) is not None]
    return {
        "asOf": latest_day,
        "startDate": dated[0][0],
        "endDate": latest_day,
        "sampleDays": len(dated),
        "peTtm": valuation_band(pe_values, number_or_none(latest.get("PE_TTM"))),
        "pb": valuation_band(pb_values, number_or_none(latest.get("PB_MRQ"))),
        "psTtm": _round_or_none(latest.get("PS_TTM")),
        "pcfTtm": _round_or_none(latest.get("PCF_OCF_TTM")),
        "source": "东方财富数据中心（近三年估值分位）",
    }


def fetch_fundamentals(symbol: str) -> dict[str, Any]:
    normalized = str(symbol or "").strip().zfill(6)
    if not re.fullmatch(r"\d{6}", normalized):
        raise ValueError("股票代码格式不正确")
    ts_code, _, _ = market_info(normalized)
    warnings: list[str] = []
    financial_source = "东方财富 F10 主要财务指标"

    def load_financials() -> tuple[list[dict[str, Any]], str]:
        try:
            rows = _eastmoney_financials(ts_code)
            if rows:
                return rows, "东方财富 F10 主要财务指标"
        except Exception:
            pass
        try:
            rows = _baostock_financials(ts_code)
            if rows:
                return rows, "BaoStock 季报财务数据（备用）"
        except Exception:
            pass
        return [], "财务指标暂不可用"

    def load_valuation() -> dict[str, Any] | None:
        try:
            return _valuation_history(normalized)
        except Exception:
            return None

    def load_dividend() -> float | None:
        try:
            return market_data.dividend_yield(normalized)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="stock-funda") as pool:
        f_fin = pool.submit(load_financials)
        f_val = pool.submit(load_valuation)
        f_div = pool.submit(load_dividend)
        periods, financial_source = f_fin.result()
        valuation = f_val.result()
        dividend_yield = f_div.result()

    if not periods:
        warnings.append("季报主要财务指标暂不可用或尚未披露")
    if valuation is None:
        warnings.append("历史估值分位暂不可用")
        valuation = {
            "asOf": None, "startDate": None, "endDate": None, "sampleDays": 0,
            "peTtm": valuation_band([], None), "pb": valuation_band([], None),
            "psTtm": None, "pcfTtm": None, "source": "估值分位暂不可用",
        }
    return {
        "code": normalized,
        "tsCode": ts_code,
        "asOf": database.now_iso(),
        "periods": periods,
        "financialSource": financial_source,
        "valuation": {**valuation, "dividendYield": _round_or_none(dividend_yield)},
        "warnings": warnings,
        "note": "估值分位仅统计样本期内正值交易日，亏损期负市盈率不计入分位；财报指标按原始报告期展示，不跨期年化推算。",
    }


def _earnings_forecasts(symbol: str) -> list[dict[str, Any]]:
    rows = _dc_get_rows(
        DC_V1_URL,
        {
            "sortColumns": "NOTICE_DATE",
            "sortTypes": "-1",
            "pageSize": "4",
            "pageNumber": "1",
            "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
            "columns": "SECURITY_CODE,REPORT_DATE,NOTICE_DATE,PREDICT_TYPE,PREDICT_CONTENT,ADD_AMP_LOWER,ADD_AMP_UPPER",
            "filter": f'(SECURITY_CODE="{symbol}")',
        },
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        notice_date = _iso_date(row.get("NOTICE_DATE"))
        predict_type = str(row.get("PREDICT_TYPE") or "").strip()
        if not notice_date and not predict_type:
            continue
        items.append(
            {
                "reportDate": _iso_date(row.get("REPORT_DATE")),
                "noticeDate": notice_date,
                "predictType": predict_type or "业绩预告",
                "ampLower": _round_or_none(row.get("ADD_AMP_LOWER")),
                "ampUpper": _round_or_none(row.get("ADD_AMP_UPPER")),
                "content": str(row.get("PREDICT_CONTENT") or "").strip()[:320],
            }
        )
    return items


def _dividend_events(symbol: str) -> list[dict[str, Any]]:
    rows = _dc_get_rows(
        DC_V1_URL,
        {
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
            "pageSize": "5",
            "pageNumber": "1",
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "SECURITY_CODE,REPORT_DATE,IMPL_PLAN_PROFILE,EX_DIVIDEND_DATE,PRETAX_BONUS_RMB,PLAN_NOTICE_DATE",
            "filter": f'(SECURITY_CODE="{symbol}")',
        },
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        report_date = _iso_date(row.get("REPORT_DATE"))
        profile = str(row.get("IMPL_PLAN_PROFILE") or "").strip()
        if not report_date and not profile:
            continue
        items.append(
            {
                "reportDate": report_date,
                "planNoticeDate": _iso_date(row.get("PLAN_NOTICE_DATE")),
                "exDividendDate": _iso_date(row.get("EX_DIVIDEND_DATE")),
                "pretaxBonusPer10": _round_or_none(row.get("PRETAX_BONUS_RMB"), 3),
                "planProfile": profile or "分红方案",
            }
        )
    return items


def _unlock_events(symbol: str, today_iso: str) -> list[dict[str, Any]]:
    rows = _dc_get_rows(
        DC_V1_URL,
        {
            "sortColumns": "FREE_DATE",
            "sortTypes": "-1",
            "pageSize": "6",
            "pageNumber": "1",
            "reportName": "RPT_LIFT_STAGE",
            "columns": "SECURITY_CODE,FREE_DATE,FREE_SHARES_TYPE,CURRENT_FREE_SHARES,LIFT_MARKET_CAP,TOTAL_RATIO",
            "filter": f'(SECURITY_CODE="{symbol}")',
        },
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        free_date = _iso_date(row.get("FREE_DATE"))
        if not free_date:
            continue
        # Verified live on 688981: CURRENT_FREE_SHARES is 万股, LIFT_MARKET_CAP is 万元, TOTAL_RATIO is decimal ratio.
        shares_wan = number_or_none(row.get("CURRENT_FREE_SHARES"))
        cap_wan = number_or_none(row.get("LIFT_MARKET_CAP"))
        total_ratio = number_or_none(row.get("TOTAL_RATIO"))
        items.append(
            {
                "freeDate": free_date,
                "shareType": str(row.get("FREE_SHARES_TYPE") or "").strip() or "限售股份",
                "freeShares": round(shares_wan * 10_000.0, 2) if shares_wan is not None and shares_wan >= 0 else None,
                "marketCap": round(cap_wan * 10_000.0, 2) if cap_wan is not None and cap_wan >= 0 else None,
                "totalRatioPct": round(total_ratio * 100.0, 2) if total_ratio is not None and total_ratio >= 0 else None,
                "upcoming": free_date >= today_iso,
            }
        )
    return items


def _shareholder_changes(symbol: str) -> list[dict[str, Any]]:
    rows = _dc_get_rows(
        DC_V1_URL,
        {
            "sortColumns": "END_DATE",
            "sortTypes": "-1",
            "pageSize": "6",
            "pageNumber": "1",
            "reportName": "RPT_SHARE_HOLDER_INCREASE",
            "columns": "SECURITY_CODE,HOLDER_NAME,DIRECTION,CHANGE_NUM,HOLD_RATIO,END_DATE,NOTICE_DATE",
            "filter": f'(SECURITY_CODE="{symbol}")',
        },
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        holder = str(row.get("HOLDER_NAME") or "").strip()
        direction = str(row.get("DIRECTION") or "").strip()
        if not holder and not direction:
            continue
        change_num = number_or_none(row.get("CHANGE_NUM"))
        items.append(
            {
                "holderName": holder or "重要股东",
                "direction": direction or "变动",
                "changeShares": round(change_num * 10_000.0, 2) if change_num is not None and change_num >= 0 else None,
                "totalRatioPct": _round_or_none(row.get("HOLD_RATIO"), 3),
                "endDate": _iso_date(row.get("END_DATE")),
                "noticeDate": _iso_date(row.get("NOTICE_DATE")),
            }
        )
    return items


def build_risk_flags(
    *,
    today: date,
    unlocks: list[dict[str, Any]],
    earnings_forecasts: list[dict[str, Any]],
    shareholder_changes: list[dict[str, Any]],
) -> list[str]:
    flags: list[str] = []
    today_iso = today.isoformat()
    unlock_horizon = (today + timedelta(days=90)).isoformat()
    for item in unlocks:
        free_date = item.get("freeDate")
        if free_date and today_iso <= free_date <= unlock_horizon:
            ratio = item.get("totalRatioPct")
            suffix = f"（占总股本 {ratio:.2f}%）" if ratio is not None else ""
            flags.append(f"近90日有限售解禁：{free_date}{suffix}")
            break
    forecast_cutoff = (today - timedelta(days=180)).isoformat()
    for item in earnings_forecasts:
        notice_date = item.get("noticeDate")
        pred_type = str(item.get("predictType") or "")
        if notice_date and notice_date >= forecast_cutoff and any(marker in pred_type for marker in NEGATIVE_PREDICT_TYPES):
            flags.append(f"近期负面业绩预告：{notice_date} {pred_type}")
            break
    holder_cutoff = (today - timedelta(days=60)).isoformat()
    for item in shareholder_changes:
        event_date = item.get("endDate") or item.get("noticeDate")
        if event_date and event_date >= holder_cutoff and "减持" in str(item.get("direction") or ""):
            flags.append(f"近60日存在重要股东减持（{event_date}）")
            break
    return flags


def fetch_events(symbol: str) -> dict[str, Any]:
    normalized = str(symbol or "").strip().zfill(6)
    if not re.fullmatch(r"\d{6}", normalized):
        raise ValueError("股票代码格式不正确")
    today = datetime.now(database.CHINA_TZ).date()
    today_iso = today.isoformat()
    tasks_spec = {
        "earningsForecasts": ("业绩预告", lambda: _earnings_forecasts(normalized)),
        "dividends": ("分红派息", lambda: _dividend_events(normalized)),
        "unlocks": ("限售解禁", lambda: _unlock_events(normalized, today_iso)),
        "shareholderChanges": ("股东增减持", lambda: _shareholder_changes(normalized)),
    }
    results: dict[str, list[dict[str, Any]]] = {key: [] for key in tasks_spec}
    warnings: list[str] = []
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="stock-events")
    futures = {pool.submit(fn): (key, label) for key, (label, fn) in tasks_spec.items()}
    try:
        done, pending = wait(futures, timeout=12.0)
        for future in done:
            key, label = futures[future]
            try:
                results[key] = future.result()
            except Exception:
                warnings.append(f"{label}数据暂不可用")
        for future in pending:
            future.cancel()
            _, label = futures[future]
            warnings.append(f"{label}数据请求超时")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    risk_flags = build_risk_flags(
        today=today,
        unlocks=results["unlocks"],
        earnings_forecasts=results["earningsForecasts"],
        shareholder_changes=results["shareholderChanges"],
    )
    return {
        "code": normalized,
        "asOf": database.now_iso(),
        "source": "东方财富数据中心",
        "riskFlags": risk_flags,
        **results,
        "warnings": warnings,
    }
