from __future__ import annotations

import random
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import requests

from .config import CHINA_TZ
from .market_numbers import number_or_none


def _stock_market_info(symbol: str) -> tuple[str, str, str, str]:
    """Return (ts_code, exchange, market, tencent_prefix) for a 6-digit A-share symbol."""
    if symbol.startswith("6"):
        return f"{symbol}.SH", "SSE", "科创板" if symbol.startswith(("688", "689")) else "主板", "sh"
    if symbol.startswith(("0", "3")):
        return f"{symbol}.SZ", "SZSE", "创业板" if symbol.startswith("30") else "主板", "sz"
    return f"{symbol}.BJ", "BSE", "北交所", "bj"


def tencent_code(value: str) -> tuple[str, str]:
    """Convert '600519.SH', '600519', or 'sh600519' into ('sh600519', '600519')."""
    raw = str(value or "").strip()
    if "." in raw:
        symbol, suffix = raw.split(".", 1)
        symbol = symbol.zfill(6)
        prefix = suffix.strip().lower()
        if prefix in {"sh", "sz", "bj"} and re.fullmatch(r"\d{6}", symbol):
            return f"{prefix}{symbol}", symbol
        raise ValueError(f"不支持的股票代码格式：{value}")
    lower = raw.lower()
    if re.fullmatch(r"(?:sh|sz|bj)\d{6}", lower):
        return lower, lower[2:]
    symbol = raw.zfill(6)
    if re.fullmatch(r"\d{6}", symbol):
        _, _, _, prefix = _stock_market_info(symbol)
        return f"{prefix}{symbol}", symbol
    raise ValueError(f"不支持的股票代码格式：{value}")


def _is_star_symbol(symbol: str) -> bool:
    return symbol.startswith(("688", "689"))


class TencentClient:
    """Tencent quote and history client for A-share stocks and market indices."""

    RANK_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
    QT_URL = "https://qt.gtimg.cn/q="
    KLINE_URLS = (
        "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
        "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get",
    )
    INDEX_DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"

    def __init__(self) -> None:
        self._rank_lock = threading.Lock()
        self._rank_cache: list[dict[str, Any]] = []
        self._rank_fetched_at = 0.0
        self._dividend_lock = threading.Lock()
        self._dividend_cache: dict[str, tuple[float, float | None]] = {}

    @staticmethod
    def _session(trust_env: bool) -> requests.Session:
        session = requests.Session()
        session.trust_env = trust_env
        session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Connection": "keep-alive",
                "Referer": "https://gu.qq.com/",
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.0.0 Safari/537.36"
                ),
            }
        )
        return session

    def _request_json(
        self,
        url: str,
        params: dict[str, Any],
        *,
        post_json: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        # Server-side proxy variables are a frequent source of broken finance
        # requests. Prefer a direct connection, and only try the environment as
        # the final compatibility route.
        routes = [(False, 3)] + ([(True, 1)] if requests.utils.get_environ_proxies(url) else [])
        for trust_env, attempts in routes:
            session = self._session(trust_env)
            try:
                for attempt in range(attempts):
                    remaining = deadline - time.monotonic() if deadline is not None else 40
                    if remaining <= 0:
                        raise RuntimeError("腾讯全市场行情获取超时")
                    timeout = (min(5, remaining / 2), min(15, remaining / 2))
                    try:
                        response = (
                            session.post(url, json=params, timeout=timeout)
                            if post_json
                            else session.get(url, params=params, timeout=timeout)
                        )
                        response.raise_for_status()
                        payload = response.json()
                        if not isinstance(payload, dict):
                            raise RuntimeError("腾讯行情返回了无效数据")
                        if payload.get("code") not in (None, 0):
                            raise RuntimeError(str(payload.get("msg") or "腾讯行情返回错误"))
                        return payload
                    except (requests.RequestException, ValueError, RuntimeError) as error:
                        last_error = error
                        if attempt + 1 < attempts:
                            delay = 0.3 * (attempt + 1) + random.uniform(0, 0.15)
                            if deadline is not None:
                                delay = min(delay, max(0.0, deadline - time.monotonic()))
                            if delay > 0:
                                time.sleep(delay)
            finally:
                session.close()
        raise RuntimeError(f"腾讯行情连接失败：{last_error or '未知错误'}")

    @staticmethod
    def _find_dict_rows(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            return value
        if isinstance(value, dict):
            for key in ("rank_list", "list", "rank", "items", "data"):
                rows = TencentClient._find_dict_rows(value.get(key)) if key in value else []
                if rows:
                    return rows
            for child in value.values():
                rows = TencentClient._find_dict_rows(child)
                if rows:
                    return rows
        return []

    @staticmethod
    def _find_total(value: Any) -> int | None:
        if isinstance(value, dict):
            for key in ("total", "total_num", "totalCount", "count"):
                raw = value.get(key)
                try:
                    total = int(raw)
                except (TypeError, ValueError):
                    continue
                if total > 0:
                    return total
            for child in value.values():
                total = TencentClient._find_total(child)
                if total is not None:
                    return total
        return None

    def fetch_rank_rows(self) -> list[dict[str, Any]]:
        # Quotes and fund flow share this complete snapshot within one refresh.
        with self._rank_lock:
            if self._rank_cache and time.monotonic() - self._rank_fetched_at < 60:
                return self._rank_cache
            rows = self._fetch_rank_rows()
            self._rank_cache = rows
            self._rank_fetched_at = time.monotonic()
            return rows

    def _fetch_rank_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        codes: set[str] = set()
        page_size = 200
        total: int | None = None
        deadline = time.monotonic() + 60
        for offset in range(0, 10_000, page_size):
            payload = self._request_json(
                self.RANK_URL,
                {
                    "_appver": "11.17.0",
                    "board_code": "aStock",
                    "sort_type": "price",
                    "direct": "down",
                    "offset": offset,
                    "count": page_size,
                },
                deadline=deadline,
            )
            page_rows = self._find_dict_rows(payload)
            if not page_rows:
                if offset == 0:
                    raise RuntimeError("腾讯 A 股排行没有返回有效数据")
                break
            rows.extend(page_rows)
            page_total = self._find_total(payload)
            if page_total is None or (total is not None and page_total != total):
                raise RuntimeError("腾讯 A 股排行总数缺失或发生变化，无法汇总完整行情")
            total = page_total
            if len(page_rows) < page_size or (total is not None and len(rows) >= total):
                break
            time.sleep(0.06)
        if not rows:
            raise RuntimeError("腾讯 A 股排行没有返回有效数据")
        if total is not None and len(rows) < total:
            raise RuntimeError("腾讯 A 股排行返回了不完整数据，无法汇总全市场资金流")
        for row in rows:
            code = str(row.get("code", ""))
            if not re.fullmatch(r"(?:sh|sz|bj)\d{6}", code) or code in codes:
                raise RuntimeError("腾讯 A 股排行存在无效代码或重复分页，无法汇总完整行情")
            codes.add(code)
        if len(rows) != total:
            raise RuntimeError("腾讯 A 股排行返回数量与总数不一致")
        return rows

    def _quote_timestamp(self) -> float:
        """The rank feed has no date; anchor it to this provider's index quote."""
        last_error: Exception | None = None
        url = "https://qt.gtimg.cn/q=sh000001"
        routes = [False] + ([True] if requests.utils.get_environ_proxies(url) else [])
        for trust_env in routes:
            session = self._session(trust_env)
            try:
                response = session.get(url, timeout=(4, 8))
                response.raise_for_status()
                match = re.search(r'v_sh000001="([^"]+)"', response.text)
                fields = match.group(1).split("~") if match else []
                if len(fields) <= 30 or not re.fullmatch(r"\d{14}", fields[30]):
                    raise RuntimeError("腾讯指数行情缺少交易日期")
                return datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=CHINA_TZ).timestamp()
            except (requests.RequestException, ValueError, RuntimeError) as error:
                last_error = error
            finally:
                session.close()
        raise RuntimeError(f"腾讯行情日期获取失败：{last_error}")

    def spot_frame(self) -> pd.DataFrame:
        rows = self.fetch_rank_rows()
        quoted_at = self._quote_timestamp()
        fields = {"名称": "name", "最新价": "zxj", "涨跌幅": "zdf", "涨跌额": "zd",
                  "成交量": "volume", "换手率": "hsl", "量比": "lb", "振幅": "zf",
                  "市盈率-TTM": "pe_ttm", "市净率": "pn",
                  "5日涨跌幅": "zdf_d5", "10日涨跌幅": "zdf_d10",
                  "20日涨跌幅": "zdf_d20", "60日涨跌幅": "zdf_d60"}
        normalized = []
        for row in rows:
            item = {key: row.get(field) for key, field in fields.items()}
            item.update({"代码": row["code"][2:], "行情时间": quoted_at})
            # Tencent's volume is in lots, turnover/zljlr in 万元 and market caps in 亿元.
            for key, field, scale in (("成交额", "turnover", 10_000),
                                      ("主力净流入", "zljlr", 10_000),
                                      ("总市值", "zsz", 100_000_000),
                                      ("流通市值", "ltsz", 100_000_000)):
                number = self._number(row.get(field))
                item[key] = number * scale if number is not None else None
            price, change = self._number(row.get("zxj")), self._number(row.get("zd"))
            item["昨收"] = price - change if price is not None and change is not None else None
            normalized.append(item)
        return pd.DataFrame(normalized)

    _number = staticmethod(number_or_none)

    def market_fund_flow_snapshot(self, trade_date: str) -> dict[str, Any]:
        rows = self.fetch_rank_rows()
        turnover = 0.0
        main_net_total = 0.0
        valid = 0
        for row in rows:
            amount = self._number(row.get("turnover"))
            net = self._number(row.get("zljlr"))
            if net is None:
                continue
            valid += 1
            main_net_total += net
            turnover += max(amount or 0.0, 0.0)
        if not valid:
            raise RuntimeError("腾讯逐股资金流没有返回有效数据")
        # The rank endpoint reports monetary fields in 万元.
        scale = 10_000.0
        main_net = main_net_total * scale
        return {
            "date": trade_date,
            "shClose": None,
            "shPctChg": None,
            "szClose": None,
            "szPctChg": None,
            "mainNetInflow": main_net,
            "mainNetInflowRatio": main_net / (turnover * scale) * 100 if turnover else None,
            "superLargeNetInflow": None,
            "largeNetInflow": None,
            "source": "腾讯证券逐股资金汇总",
        }

    @staticmethod
    def _day_series(payload: dict[str, Any], code: str) -> list[dict[str, Any]]:
        data = payload.get("data")
        stock_data = data.get(code) if isinstance(data, dict) else None
        days = (
            stock_data.get("day") or stock_data.get("data")
            if isinstance(stock_data, dict)
            else None
        )
        if not isinstance(days, list):
            return []
        return [item for item in days if isinstance(item, dict)]

    @staticmethod
    def _cumulative_points(day: dict[str, Any]) -> list[tuple[str, float]]:
        result: list[tuple[str, float]] = []
        rows = day.get("data")
        if not isinstance(rows, list):
            return result
        for raw in rows:
            values = str(raw).split()
            if len(values) < 4 or len(values[0]) != 4:
                continue
            amount = TencentClient._number(values[3])
            if amount is not None and amount >= 0:
                result.append((f"{values[0][:2]}:{values[0][2:]}", amount))
        return sorted(result, key=lambda point: point[0])

    def _index_days(self, code: str) -> list[dict[str, Any]]:
        payload = self._request_json(
            self.INDEX_DAY_URL,
            {"code": code, "qfq": "", "start": "", "num": "-5"},
        )
        days = self._day_series(payload, code)
        if not days:
            raise RuntimeError(f"腾讯指数 {code} 没有返回分时历史")
        return days

    def index_intraday_turnover_pair(self, trade_date: str, cutoff_time: str) -> dict[str, Any]:
        if len(trade_date) != 8 or not trade_date.isdigit():
            raise ValueError("交易日期格式不正确")
        if len(cutoff_time) != 5 or cutoff_time[2] != ":":
            raise ValueError("对比时间格式不正确")

        days_by_index = {code: self._index_days(code) for code in ("sh000001", "sz399106")}
        by_index: dict[str, dict[str, list[tuple[str, float]]]] = {}
        for code, days in days_by_index.items():
            by_index[code] = {
                str(day.get("date") or "").replace("-", "")[:8]: self._cumulative_points(day)
                for day in days
            }
        common_dates = set.intersection(*(set(days) for days in by_index.values()))
        if trade_date not in common_dates:
            raise RuntimeError("腾讯沪深指数分时历史缺少当前交易日")
        previous_date = max((item for item in common_dates if item < trade_date), default=None)
        if previous_date is None:
            raise RuntimeError("腾讯沪深指数分时历史缺少前一交易日")

        available_times: list[set[str]] = []
        for days in by_index.values():
            for comparison_date in (trade_date, previous_date):
                available_times.append({minute for minute, _ in days[comparison_date] if minute <= cutoff_time})
        common_times = set.intersection(*available_times)
        if not common_times:
            raise RuntimeError("腾讯沪深指数没有共同对比时点")
        effective_time = max(common_times)

        current_turnover = 0.0
        previous_turnover = 0.0
        for days in by_index.values():
            current_values = [amount for minute, amount in days[trade_date] if minute <= effective_time]
            previous_values = [amount for minute, amount in days[previous_date] if minute <= effective_time]
            if not current_values or not previous_values:
                raise RuntimeError("腾讯沪深指数在指定时点没有完整数据")
            # Tencent's fourth field is cumulative amount, not a per-minute delta.
            current_turnover += current_values[-1]
            previous_turnover += previous_values[-1]

        return {
            "date": trade_date,
            "previousDate": previous_date,
            "comparisonTime": effective_time,
            "currentTurnover": current_turnover,
            "previousTurnover": previous_turnover,
        }

    def _request_text(self, url: str, *, deadline: float | None = None) -> str:
        last_error: Exception | None = None
        routes = [(False, 2)] + ([(True, 1)] if requests.utils.get_environ_proxies(url) else [])
        for trust_env, attempts in routes:
            session = self._session(trust_env)
            try:
                for attempt in range(attempts):
                    remaining = deadline - time.monotonic() if deadline is not None else 15.0
                    if remaining <= 0:
                        raise RuntimeError("腾讯实时行情请求超时")
                    timeout = (min(4.0, remaining / 2), min(8.0, remaining / 2))
                    try:
                        response = session.get(url, timeout=timeout)
                        response.raise_for_status()
                        response.encoding = "gb18030"
                        return response.text
                    except requests.RequestException as error:
                        last_error = error
                        if attempt + 1 < attempts:
                            delay = min(0.25 * (attempt + 1), max(0.0, (deadline - time.monotonic()) if deadline else 0.5))
                            if delay > 0:
                                time.sleep(delay)
            finally:
                session.close()
        raise RuntimeError(f"腾讯实时行情连接失败：{last_error or '未知错误'}")

    def _remember_dividend(self, symbol: str, value: float | None) -> None:
        with self._dividend_lock:
            self._dividend_cache[symbol] = (time.monotonic(), value)
            if len(self._dividend_cache) > 2048:
                oldest = min(self._dividend_cache, key=lambda key: self._dividend_cache[key][0])
                del self._dividend_cache[oldest]

    def cached_dividend_yield(self, symbol: str, ttl: float = 900.0) -> tuple[bool, float | None]:
        with self._dividend_lock:
            entry = self._dividend_cache.get(symbol)
            if entry and time.monotonic() - entry[0] < ttl:
                return True, entry[1]
        return False, None

    @staticmethod
    def _positive_or_none(value: Any) -> float | None:
        number = number_or_none(value)
        return number if number is not None and number > 0 else None

    def _parse_qt_line(self, line: str, fetched_at: str) -> dict[str, Any] | None:
        match = re.search(r'v_((?:sh|sz|bj)\d{6})="([^"]+)"', line)
        if not match:
            return None
        prefixed, body = match.group(1), match.group(2)
        parts = body.split("~")
        symbol = prefixed[2:]
        if len(parts) < 50 or parts[2].strip() != symbol:
            return None
        name = parts[1].strip()
        close = self._positive_or_none(parts[3])
        if not name or close is None:
            return None
        raw_stamp = parts[30].strip()
        if not re.fullmatch(r"\d{14}", raw_stamp):
            return None
        try:
            quoted_at = datetime.strptime(raw_stamp, "%Y%m%d%H%M%S").replace(tzinfo=CHINA_TZ)
        except ValueError:
            return None
        if quoted_at > datetime.now(CHINA_TZ) + timedelta(minutes=5):
            return None

        ts_code, exchange, market, _ = _stock_market_info(symbol)
        raw_vol = self._number(parts[6])
        vol = None
        if raw_vol is not None and raw_vol >= 0:
            # STAR market (688/689) quotes report volume in shares; all other boards use lots.
            vol = raw_vol if _is_star_symbol(symbol) else raw_vol * 100.0

        amount: float | None = None
        if "/" in parts[35]:
            summary_parts = parts[35].split("/")
            if len(summary_parts) >= 3:
                exact_amount = self._number(summary_parts[2])
                if exact_amount is not None and exact_amount >= 0:
                    amount = exact_amount
        if amount is None and len(parts) > 57:
            wan_exact = self._number(parts[57])
            if wan_exact is not None and wan_exact >= 0:
                amount = wan_exact * 10_000.0
        if amount is None:
            wan_amount = self._number(parts[37])
            if wan_amount is not None and wan_amount >= 0:
                amount = wan_amount * 10_000.0

        float_mv = self._positive_or_none(parts[44])
        total_mv = self._positive_or_none(parts[45])
        dividend_yield: float | None = None
        if len(parts) > 64 and parts[61].strip() == "GP-A":
            dv = self._number(parts[64])
            if dv is not None and 0 <= dv <= 100:
                dividend_yield = dv
        self._remember_dividend(symbol, dividend_yield)

        return {
            "tsCode": ts_code,
            "symbol": symbol,
            "name": name,
            "area": None,
            "industry": None,
            "market": market,
            "exchange": exchange,
            "listDate": None,
            "tradeDate": quoted_at.strftime("%Y%m%d"),
            "quoteTime": quoted_at.strftime("%H:%M"),
            "open": self._positive_or_none(parts[5]),
            "high": self._positive_or_none(parts[33]),
            "low": self._positive_or_none(parts[34]),
            "close": close,
            "preClose": self._positive_or_none(parts[4]),
            "change": self._number(parts[31]),
            "pctChg": self._number(parts[32]),
            "vol": vol,
            "amount": amount,
            "turnoverRate": self._number(parts[38]),
            "volumeRatio": self._number(parts[49]),
            "amplitude": self._number(parts[43]),
            "peTtm": self._number(parts[39]),
            "pb": self._number(parts[46]),
            "totalMv": total_mv * 100_000_000.0 if total_mv is not None else None,
            "floatMv": float_mv * 100_000_000.0 if float_mv is not None else None,
            "dividendYield": dividend_yield,
            "source": "腾讯证券 · 实时行情",
            "fetchedAt": fetched_at,
        }

    def qt_quotes(self, codes: list[str]) -> list[dict[str, Any]]:
        """Fetch real-time batch quotes via qt.gtimg.cn (up to 60 symbols per HTTP request)."""
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in codes:
            try:
                prefixed, _ = tencent_code(raw)
            except ValueError:
                continue
            if prefixed not in seen:
                seen.add(prefixed)
                ordered.append(prefixed)
        if not ordered:
            return []
        fetched_at = datetime.now(CHINA_TZ).isoformat(timespec="seconds")
        deadline = time.monotonic() + 20.0
        rows: list[dict[str, Any]] = []
        for index in range(0, len(ordered), 60):
            chunk = ordered[index:index + 60]
            text = self._request_text(f"{self.QT_URL}{','.join(chunk)}", deadline=deadline)
            for line in text.splitlines():
                parsed = self._parse_qt_line(line, fetched_at)
                if parsed is not None:
                    rows.append(parsed)
        if not rows:
            raise RuntimeError("腾讯批量实时行情没有返回有效数据")
        return rows

    def dividend_yield(self, symbol: str) -> float | None:
        _, normalized = tencent_code(symbol)
        hit, cached = self.cached_dividend_yield(normalized)
        if hit:
            return cached
        quotes = self.qt_quotes([normalized])
        return quotes[0].get("dividendYield") if quotes else None

    def _kline_payload(self, code: str, start: date, end: date, adjust: str) -> dict[str, Any]:
        limit = min(max((end - start).days, 120), 1000)
        param = f"{code},day,{start.isoformat()},{end.isoformat()},{limit},{adjust}"
        deadline = time.monotonic() + 16.0
        last_error: Exception | None = None
        for url in self.KLINE_URLS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                payload = self._request_json(url, {"param": param}, deadline=deadline)
                outer = payload.get("data")
                stock_data = outer.get(code) if isinstance(outer, dict) else None
                if not isinstance(stock_data, dict):
                    raise RuntimeError("腾讯日线返回结构异常")
                return stock_data
            except RuntimeError as error:
                last_error = error
        raise RuntimeError(f"腾讯日线获取失败：{last_error or '未知错误'}")

    def stock_history(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        """Fetch forward-adjusted (qfq) A-share daily OHLCV bars for SH/SZ/STAR/BSE."""
        code, normalized = tencent_code(symbol)
        stock_data = self._kline_payload(code, start, end, "qfq")
        raw_bars = stock_data.get("qfqday") or stock_data.get("day") or []
        if not isinstance(raw_bars, list):
            raise RuntimeError("腾讯日线数据格式异常")

        by_day: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        star = _is_star_symbol(normalized)
        for raw in raw_bars:
            if not isinstance(raw, list) or len(raw) < 6:
                continue
            try:
                day = date.fromisoformat(str(raw[0])[:10]).isoformat()
            except ValueError:
                continue
            opening = self._positive_or_none(raw[1])
            close = self._positive_or_none(raw[2])
            high = self._positive_or_none(raw[3])
            low = self._positive_or_none(raw[4])
            if None in (opening, close, high, low):
                continue
            if high < max(opening, close) or low > min(opening, close):
                continue
            raw_vol = self._number(raw[5])
            vol = (raw_vol if star else raw_vol * 100.0) if raw_vol is not None and raw_vol >= 0 else None
            turnover_rate = self._number(raw[7]) if len(raw) > 7 else None
            if turnover_rate is not None and turnover_rate < 0:
                turnover_rate = None
            raw_amount = self._number(raw[8]) if len(raw) > 8 else None
            amount = raw_amount * 10_000.0 if raw_amount is not None and raw_amount >= 0 else None
            bar = {
                "date": day.replace("-", ""),
                "open": opening,
                "high": high,
                "low": low,
                "close": close,
                "vol": vol,
                "amount": amount,
                "turnoverRate": turnover_rate,
            }
            if day in by_day and by_day[day] != bar:
                conflicts.add(day)
            by_day[day] = bar

        ordered_days = [day for day in sorted(by_day) if day not in conflicts]
        start_iso, end_iso = start.isoformat(), end.isoformat()
        result: list[dict[str, Any]] = []
        previous_close: float | None = None
        for day in ordered_days:
            bar = by_day[day]
            pct_chg = (
                round((bar["close"] / previous_close - 1.0) * 100.0, 4)
                if previous_close is not None and previous_close > 0
                else None
            )
            previous_close = bar["close"]
            if start_iso <= day <= end_iso:
                result.append({**bar, "pctChg": pct_chg})
        return result

    def index_turnover_history(self, start: date, end: date) -> list[dict[str, Any]]:
        """Fetch combined Shanghai + Shenzhen daily index turnover from Tencent klines."""
        start_iso, end_iso = start.isoformat(), end.isoformat()
        by_index: list[dict[str, float]] = []
        for code in ("sh000001", "sz399106"):
            stock_data = self._kline_payload(code, start, end, "")
            raw_bars = stock_data.get("day") or []
            if not isinstance(raw_bars, list):
                raise RuntimeError(f"腾讯指数 {code} 日线格式异常")
            by_date: dict[str, float] = {}
            for raw in raw_bars:
                if not isinstance(raw, list) or len(raw) <= 8:
                    continue
                try:
                    day = date.fromisoformat(str(raw[0])[:10]).isoformat()
                except ValueError:
                    continue
                if not start_iso <= day <= end_iso:
                    continue
                amount_wan = self._number(raw[8])
                if amount_wan is not None and amount_wan >= 0:
                    by_date[day.replace("-", "")] = amount_wan * 10_000.0
            by_index.append(by_date)
        common_dates = set(by_index[0]) & set(by_index[1])
        if not common_dates:
            raise RuntimeError("腾讯沪深指数没有返回有效量能历史")
        return [
            {"date": key, "turnover": by_index[0][key] + by_index[1][key]}
            for key in sorted(common_dates)
        ][-20:]
