from __future__ import annotations

import math
import random
import re
import time
from datetime import date, timedelta
from typing import Any

import pandas as pd
import requests

from .config import MARKET, MarketSettings
from .market_numbers import number_or_none


API_PATH = "/api/qt/clist/get"
COMMON_PARAMS = {
    "po": "1",
    "np": "1",
    "ut": "bd1d9ddb04089700cf9c27f6f7426281",
    "fltt": "2",
    "invt": "2",
    "fid": "f12",
}

SPOT_FIELD_MAP = {
    "代码": "f12", "名称": "f14", "最新价": "f2", "涨跌幅": "f3", "涨跌额": "f4",
    "成交量": "f5", "成交额": "f6", "振幅": "f7", "换手率": "f8", "市盈率-动态": "f9",
    "量比": "f10", "最高": "f15", "最低": "f16", "今开": "f17", "昨收": "f18",
    "总市值": "f20", "流通市值": "f21", "市净率": "f23", "行情时间": "f124",
}

CONCEPT_FIELD_MAP = {
    "板块名称": "f14", "板块代码": "f12", "最新价": "f2", "涨跌额": "f4", "涨跌幅": "f3",
    "成交额": "f6", "总市值": "f20", "换手率": "f8", "上涨家数": "f104", "下跌家数": "f105",
    "领涨股票": "f128", "领涨股票-涨跌幅": "f136", "行情时间": "f124",
}

CONSTITUENT_FIELD_MAP = {
    "代码": "f12", "名称": "f14", "最新价": "f2", "涨跌幅": "f3", "涨跌额": "f4",
    "成交量": "f5", "成交额": "f6", "振幅": "f7", "换手率": "f8", "市盈率-动态": "f9",
    "最高": "f15", "最低": "f16", "今开": "f17", "昨收": "f18", "市净率": "f23",
}

SECTOR_FUND_FLOW_FIELD_MAP = {
    "名称": "f14", "涨跌幅": "f3", "主力净流入-净额": "f62",
    "主力净流入-净占比": "f184", "超大单净流入-净额": "f66",
    "大单净流入-净额": "f72", "主力净流入最大股": "f204",
    "主力净流入最大股代码": "f205",
}


class EastmoneyClient:
    """Small, testable client for Eastmoney's AKShare-compatible delayed route."""

    def __init__(self, settings: MarketSettings = MARKET) -> None:
        self.settings = settings

    def _hosts(self, node: str) -> list[str]:
        defaults = (f"{node}.push2delay.eastmoney.com", "push2delay.eastmoney.com")
        return list(dict.fromkeys((*self.settings.eastmoney_delay_hosts, *defaults)))

    @staticmethod
    def _session(trust_env: bool) -> requests.Session:
        session = requests.Session()
        session.trust_env = trust_env
        session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Connection": "keep-alive",
                "Referer": "https://quote.eastmoney.com/center/",
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.0.0 Safari/537.36"
                ),
            }
        )
        return session

    @staticmethod
    def _frame(rows: list[dict[str, Any]], mapping: dict[str, str]) -> pd.DataFrame:
        return pd.DataFrame(
            [{column: row.get(field) for column, field in mapping.items()} for row in rows]
        )

    @staticmethod
    def _request_page(
        url: str,
        session: requests.Session,
        params: dict[str, str],
        page: int,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        remaining = deadline - time.monotonic() if deadline is not None else 24
        if remaining <= 0:
            raise RuntimeError("东方财富分页行情获取超时")
        response = session.get(
            url,
            params={**params, "pn": str(page), "pz": "100"},
            timeout=(min(6, remaining / 2), min(18, remaining / 2)),
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("diff"), list):
            raise RuntimeError("东方财富备用线路返回了无效数据")
        return data

    def fetch_pages(self, node: str, params: dict[str, str]) -> list[dict[str, Any]]:
        urls = [f"https://{host}{API_PATH}" for host in self._hosts(node)]
        routes = [(url, False) for url in urls] + [
            (url, True) for url in urls if requests.utils.get_environ_proxies(url)
        ]
        deadline = time.monotonic() + 60
        last_error: Exception | None = None
        for index, (url, trust_env) in enumerate(routes):
            if time.monotonic() >= deadline:
                raise RuntimeError("东方财富分页行情获取超时") from last_error
            session = self._session(trust_env)
            try:
                # A usable first page does not prove the route can supply a
                # complete snapshot. Restart at page one on the next route;
                # never combine pages from hosts with potentially different data.
                return self._fetch_route(
                    url, session, params, deadline=deadline,
                    page_attempts=1 if index < len(routes) - 1 else 3,
                )
            except (requests.RequestException, ValueError, RuntimeError) as error:
                last_error = error
            finally:
                session.close()
        raise RuntimeError(f"东方财富备用线路连接失败：{last_error or '未知错误'}") from last_error

    def _fetch_route(
        self, url: str, session: requests.Session, params: dict[str, str],
        *, deadline: float, page_attempts: int,
    ) -> list[dict[str, Any]]:
        first_payload = self._request_page(url, session, params, 1, deadline=deadline)
        rows = list(first_payload["diff"])
        if not rows:
            raise RuntimeError("东方财富备用线路没有返回行情")
        total = int(first_payload.get("total") or 0)
        if total > 20_000 or total < len(rows):
            raise RuntimeError("东方财富备用线路分页总数异常")
        identities: set[str] = set()
        check_identity = "f12" in params.get("fields", "").split(",")

        def check_page(items: list[dict[str, Any]]) -> None:
            for row in items:
                if not isinstance(row, dict):
                    raise RuntimeError("东方财富备用线路分页格式异常")
                if check_identity:
                    identity = str(row.get("f12") or "")
                    if not identity or identity in identities:
                        raise RuntimeError("东方财富备用线路存在无效代码或重复分页")
                    identities.add(identity)

        check_page(rows)
        page_count = max(1, math.ceil(total / max(len(rows), 1)))
        for page in range(2, page_count + 1):
            if time.monotonic() >= deadline:
                raise RuntimeError("东方财富分页行情获取超时")
            if self.settings.eastmoney_page_delay_seconds:
                jitter = random.uniform(
                    0, min(self.settings.eastmoney_page_delay_seconds / 2, 0.2),
                )
                time.sleep(self.settings.eastmoney_page_delay_seconds + jitter)
            page_error: Exception | None = None
            for attempt in range(page_attempts):
                if time.monotonic() >= deadline:
                    raise RuntimeError("东方财富分页行情获取超时")
                try:
                    payload = self._request_page(url, session, params, page, deadline=deadline)
                    if not payload["diff"]:
                        raise RuntimeError("分页提前结束，行情数据不完整")
                    page_error = None
                    break
                except (requests.RequestException, ValueError, RuntimeError) as error:
                    page_error = error
                    # Do not spend three read timeouts on a failed route while
                    # another route is still available within the shared budget.
                    if attempt + 1 < page_attempts:
                        time.sleep(min(0.35 * (attempt + 1), max(0, deadline - time.monotonic())))
            if page_error is not None:
                raise RuntimeError(f"东方财富备用线路第 {page} 页获取失败：{page_error}") from page_error
            if int(payload.get("total") or 0) != total:
                raise RuntimeError("东方财富备用线路分页总数发生变化，请重新获取")
            check_page(payload["diff"])
            rows.extend(payload["diff"])
        if len(rows) != total:
            raise RuntimeError("东方财富备用线路返回了不完整行情")
        return rows

    def spot_frame(self) -> pd.DataFrame:
        params = {
            **COMMON_PARAMS,
            "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
            "fields": ",".join(SPOT_FIELD_MAP.values()),
        }
        return self._frame(self.fetch_pages("82", params), SPOT_FIELD_MAP)

    def concept_name_frame(self) -> pd.DataFrame:
        params = {
            **COMMON_PARAMS,
            "fs": "m:90 t:3 f:!50",
            "fields": ",".join(CONCEPT_FIELD_MAP.values()),
        }
        return self._frame(self.fetch_pages("79", params), CONCEPT_FIELD_MAP)

    def industry_name_frame(self) -> pd.DataFrame:
        params = {
            **COMMON_PARAMS,
            "fs": "m:90 t:2 f:!50",
            "fields": ",".join(CONCEPT_FIELD_MAP.values()),
        }
        return self._frame(self.fetch_pages("79", params), CONCEPT_FIELD_MAP)

    def sector_fund_flow_frame(self, sector_type: str) -> pd.DataFrame:
        if sector_type not in {"industry", "concept"}:
            raise ValueError("sector_type 必须是 industry 或 concept")
        params = {
            **COMMON_PARAMS,
            "fid": "f62",
            "fid0": "f62",
            "stat": "1",
            "fs": f"m:90 t:{'2' if sector_type == 'industry' else '3'}",
            "fields": ",".join(("f12", *SECTOR_FUND_FLOW_FIELD_MAP.values())),
        }
        return self._frame(self.fetch_pages("79", params), SECTOR_FUND_FLOW_FIELD_MAP)

    def _trend_rows(self, secid: str) -> list[str]:
        trend_params = {
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
            "ndays": "2",
            "iscr": "0",
            "iscca": "0",
        }
        return self._history_rows("stock/trends2/get", trend_params, "trends")

    def _history_rows(self, path: str, params: dict[str, str], key: str) -> list[str]:
        # One budget across hosts and proxy routes replaces minutes of retries
        # per enrichment. A failed host must not starve independent fallbacks.
        urls = [f"https://{host}/api/qt/{path}" for host in (
            "push2his.eastmoney.com", "91.push2his.eastmoney.com", "7.push2his.eastmoney.com",
        )]
        routes = [(url, False) for url in urls] + [
            (url, True) for url in urls if requests.utils.get_environ_proxies(url)
        ]
        deadline = time.monotonic() + 25
        reason = "没有返回有效数据"
        for url, trust_env in routes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "请求等待超时"
                break
            session = self._session(trust_env)
            try:
                response = session.get(url, params=params, timeout=(min(3, remaining / 2), min(8, remaining / 2)))
                response.raise_for_status()
                payload = response.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                rows = data.get(key) if isinstance(data, dict) else None
                if not isinstance(rows, list) or not rows or not all(isinstance(row, str) for row in rows):
                    raise ValueError("invalid history rows")
                expected_code = params["secid"].split(".", 1)[1]
                if data.get("code") is not None and str(data["code"]) != expected_code:
                    raise ValueError("wrong history symbol")
                return rows
            except requests.Timeout:
                reason = "请求等待超时"
            except requests.ConnectionError:
                reason = "连接中断或网络不可达"
            except (requests.RequestException, ValueError):
                reason = "没有返回有效数据"
            finally:
                session.close()
        raise RuntimeError(f"东方财富历史行情暂不可用：{reason}")

    @staticmethod
    def _turnover_points(rows: list[str]) -> list[tuple[str, str, float]]:
        points: list[tuple[str, str, float]] = []
        for item in rows:
            values = item.split(",")
            if len(values) < 7:
                continue
            timestamp = values[0]
            if len(timestamp) < 16:
                continue
            try:
                amount = float(values[6])
            except (TypeError, ValueError):
                continue
            if math.isfinite(amount) and amount >= 0:
                points.append((timestamp[:10], timestamp[11:16], amount))
        return points

    def sector_history_frame(self, code: str) -> pd.DataFrame:
        normalized = str(code).strip().upper()
        if not normalized.startswith("BK") or not normalized[2:].isdigit():
            raise ValueError("板块代码格式不正确")
        points = self._turnover_points(self._trend_rows(f"90.{normalized}"))
        amount_by_date: dict[str, float] = {}
        for trade_date, _, amount in points:
            amount_by_date[trade_date] = amount_by_date.get(trade_date, 0.0) + amount
        if len(amount_by_date) < 2:
            raise RuntimeError("东方财富板块分时历史缺少前一交易日")
        return pd.DataFrame(
            [{"日期": date_key, "成交额": amount_by_date[date_key]} for date_key in sorted(amount_by_date)]
        )

    def index_intraday_turnover_points(self, secid: str) -> list[tuple[str, str, float]]:
        if secid not in {"1.000001", "0.399106"}:
            raise ValueError("指数代码不支持")
        points = self._turnover_points(self._trend_rows(secid))
        if not points:
            raise RuntimeError("东方财富指数分时历史没有有效成交额")
        return points

    @staticmethod
    def market_intraday_pair_from_points(
        points_by_index: dict[str, list[tuple[str, str, float]]],
        trade_date: str,
        cutoff_time: str,
    ) -> dict[str, Any]:
        normalized_date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
        if len(points_by_index) < 2:
            raise RuntimeError("沪深指数分时历史不完整")
        common_dates = set.intersection(*(
            {point[0] for point in points}
            for points in points_by_index.values()
        ))
        if normalized_date not in common_dates:
            raise RuntimeError("沪深指数分时历史缺少当前交易日")
        previous_date = max(
            (date_key for date_key in common_dates if date_key < normalized_date),
            default=None,
        )
        if previous_date is None:
            raise RuntimeError("沪深指数分时历史缺少前一交易日")

        available_times: list[set[str]] = []
        for points in points_by_index.values():
            for comparison_date in (normalized_date, previous_date):
                available_times.append({minute for date_key, minute, _ in points
                                        if date_key == comparison_date and minute <= cutoff_time})
        common_times = set.intersection(*available_times)
        if not common_times:
            raise RuntimeError("沪深指数分时历史没有共同对比时点")
        effective_time = max(common_times)

        current_turnover = 0.0
        previous_turnover = 0.0
        for points in points_by_index.values():
            current_points = [
                amount for date_key, minute, amount in points
                if date_key == normalized_date and minute <= effective_time
            ]
            previous_points = [
                amount for date_key, minute, amount in points
                if date_key == previous_date and minute <= effective_time
            ]
            if not current_points or not previous_points:
                raise RuntimeError("沪深指数分时历史在指定时点没有完整数据")
            current_turnover += sum(current_points)
            previous_turnover += sum(previous_points)

        return {
            "date": trade_date,
            "previousDate": previous_date.replace("-", ""),
            "comparisonTime": effective_time,
            "currentTurnover": current_turnover,
            "previousTurnover": previous_turnover,
        }

    def market_intraday_turnover_pair(self, trade_date: str, cutoff_time: str) -> dict[str, Any]:
        if len(trade_date) != 8 or not trade_date.isdigit():
            raise ValueError("交易日期格式不正确")
        if len(cutoff_time) != 5 or cutoff_time[2] != ":":
            raise ValueError("对比时间格式不正确")

        points_by_index = {
            secid: self.index_intraday_turnover_points(secid)
            for secid in ("1.000001", "0.399106")
        }
        return self.market_intraday_pair_from_points(points_by_index, trade_date, cutoff_time)

    def market_fund_flow_frame(self) -> pd.DataFrame:
        params = {
            "lmt": "0",
            "klt": "101",
            "secid": "1.000001",
            "secid2": "0.399001",
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
            "ut": "b2884a393a59ad64002292a3e90d46a5",
        }
        klines = self._history_rows("stock/fflow/daykline/get", params, "klines")

        columns = [
            "日期", "主力净流入-净额", "小单净流入-净额", "中单净流入-净额",
            "大单净流入-净额", "超大单净流入-净额", "主力净流入-净占比",
            "小单净流入-净占比", "中单净流入-净占比", "大单净流入-净占比",
            "超大单净流入-净占比", "上证-收盘价", "上证-涨跌幅", "深证-收盘价",
            "深证-涨跌幅",
        ]
        parsed = [item.split(",") for item in klines]
        if any(len(item) != len(columns) for item in parsed):
            raise RuntimeError("东方财富大盘资金流字段结构已变化")
        return pd.DataFrame(parsed, columns=columns)

    def concept_constituent_frame(self, code: str) -> pd.DataFrame:
        params = {
            **COMMON_PARAMS,
            "fs": f"b:{code} f:!50",
            "fields": ",".join(CONSTITUENT_FIELD_MAP.values()),
        }
        return self._frame(self.fetch_pages("29", params), CONSTITUENT_FIELD_MAP)

    def stock_history(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        """Direct Eastmoney forward-adjusted stock history bypassing broken proxies."""
        normalized = str(symbol or "").strip().zfill(6)
        if not re.fullmatch(r"\d{6}", normalized):
            raise ValueError("股票代码格式不正确")
        secid = f"{'1' if normalized.startswith('6') else '0'}.{normalized}"
        klines = self._history_rows(
            "stock/kline/get",
            {
                "secid": secid,
                "klt": "101",
                "fqt": "1",
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "beg": start.strftime("%Y%m%d"),
                "end": end.strftime("%Y%m%d"),
            },
            "klines",
        )
        start_iso, end_iso = start.isoformat(), end.isoformat()
        by_day: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        for raw in klines:
            fields = raw.split(",")
            if len(fields) < 9:
                continue
            try:
                day = date.fromisoformat(fields[0][:10]).isoformat()
            except ValueError:
                continue
            if not start_iso <= day <= end_iso:
                continue
            opening = number_or_none(fields[1])
            close = number_or_none(fields[2])
            high = number_or_none(fields[3])
            low = number_or_none(fields[4])
            if None in (opening, close, high, low) or min(opening, close, high, low) <= 0:
                continue
            if high < max(opening, close) or low > min(opening, close):
                continue
            raw_vol = number_or_none(fields[5])
            amount = number_or_none(fields[6])
            turnover_rate = number_or_none(fields[10]) if len(fields) > 10 else None
            bar = {
                "date": day.replace("-", ""),
                "open": opening,
                "high": high,
                "low": low,
                "close": close,
                "pctChg": number_or_none(fields[8]),
                "vol": raw_vol * 100.0 if raw_vol is not None and raw_vol >= 0 else None,
                "amount": amount if amount is not None and amount >= 0 else None,
                "turnoverRate": turnover_rate if turnover_rate is not None and turnover_rate >= 0 else None,
            }
            if day in by_day and by_day[day] != bar:
                conflicts.add(day)
            by_day[day] = bar
        return [by_day[day] for day in sorted(by_day) if day not in conflicts]

    def dividend_yield(self, symbol: str, latest_close: float | None = None) -> float | None:
        """Compute trailing 12-month cash dividend yield from Eastmoney DataCenter."""
        normalized = str(symbol or "").strip().zfill(6)
        close = number_or_none(latest_close)
        if not re.fullmatch(r"\d{6}", normalized) or close is None or close <= 0:
            return None
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params = {
            "sortColumns": "EX_DIVIDEND_DATE",
            "sortTypes": "-1",
            "pageSize": "5",
            "pageNumber": "1",
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "SECURITY_CODE,EX_DIVIDEND_DATE,PRETAX_BONUS_RMB",
            "filter": f'(SECURITY_CODE="{normalized}")',
        }
        routes = [False] + ([True] if requests.utils.get_environ_proxies(url) else [])
        for trust_env in routes:
            session = self._session(trust_env)
            try:
                response = session.get(url, params=params, timeout=(3.0, 6.0))
                response.raise_for_status()
                payload = response.json()
                result = payload.get("result") if isinstance(payload, dict) else None
                rows = result.get("data") if isinstance(result, dict) else None
                if not isinstance(rows, list):
                    return None
                cutoff = (date.today() - timedelta(days=365)).isoformat()
                total_per_share = 0.0
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    ex_date = str(row.get("EX_DIVIDEND_DATE") or "")[:10]
                    bonus_per_10 = number_or_none(row.get("PRETAX_BONUS_RMB"))
                    if ex_date >= cutoff and bonus_per_10 is not None and bonus_per_10 > 0:
                        total_per_share += bonus_per_10 / 10.0
                return round(total_per_share / close * 100.0, 2)
            except (requests.RequestException, ValueError):
                continue
            finally:
                session.close()
        return None
