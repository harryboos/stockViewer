"""Independent Sina Finance real-time batch quote fallback."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any

import requests

from .config import CHINA_TZ
from .market_numbers import number_or_none
from .tencent import _stock_market_info, tencent_code


class SinaClient:
    """Fast, independent real-time batch stock quote client using hq.sinajs.cn."""

    HQ_URL = "https://hq.sinajs.cn/list="

    @staticmethod
    def _session(trust_env: bool) -> requests.Session:
        session = requests.Session()
        session.trust_env = trust_env
        session.headers.update(
            {
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": "https://finance.sina.com.cn/",
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.0.0 Safari/537.36"
                ),
            }
        )
        return session

    def _request_text(self, url: str, *, deadline: float) -> str:
        last_error: Exception | None = None
        routes = [False] + ([True] if requests.utils.get_environ_proxies(url) else [])
        for trust_env in routes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("新浪实时行情请求超时")
            session = self._session(trust_env)
            try:
                response = session.get(url, timeout=(min(4.0, remaining / 2), min(8.0, remaining / 2)))
                response.raise_for_status()
                response.encoding = "gb18030"
                return response.text
            except requests.RequestException as error:
                last_error = error
            finally:
                session.close()
        raise RuntimeError(f"新浪实时行情连接失败：{last_error or '未知错误'}")

    @staticmethod
    def _positive_or_none(value: Any) -> float | None:
        number = number_or_none(value)
        return number if number is not None and number > 0 else None

    @classmethod
    def _parse_line(cls, line: str, fetched_at: str) -> dict[str, Any] | None:
        match = re.search(r'var\s+hq_str_((?:sh|sz|bj)\d{6})="([^"]+)"', line)
        if not match:
            return None
        prefixed, body = match.group(1), match.group(2)
        parts = body.split(",")
        if len(parts) < 32:
            return None
        symbol = prefixed[2:]
        name = parts[0].strip()
        close = cls._positive_or_none(parts[3])
        if not name or close is None:
            return None

        raw_date, raw_time = parts[30].strip(), parts[31].strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date) or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", raw_time):
            return None
        try:
            quoted_at = datetime.fromisoformat(f"{raw_date}T{raw_time}").replace(tzinfo=CHINA_TZ)
        except ValueError:
            return None
        if quoted_at > datetime.now(CHINA_TZ) + timedelta(minutes=5):
            return None

        ts_code, exchange, market, _ = _stock_market_info(symbol)
        opening = cls._positive_or_none(parts[1])
        pre_close = cls._positive_or_none(parts[2])
        high = cls._positive_or_none(parts[4])
        low = cls._positive_or_none(parts[5])
        vol = number_or_none(parts[8])
        if vol is not None and vol < 0:
            vol = None
        amount = number_or_none(parts[9])
        if amount is not None and amount < 0:
            amount = None

        change = round(close - pre_close, 4) if pre_close is not None else None
        pct_chg = round((close / pre_close - 1.0) * 100.0, 2) if pre_close is not None else None
        amplitude = (
            round((high - low) / pre_close * 100.0, 2)
            if high is not None and low is not None and pre_close is not None
            else None
        )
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
            "open": opening,
            "high": high,
            "low": low,
            "close": close,
            "preClose": pre_close,
            "change": change,
            "pctChg": pct_chg,
            # Sina hq.sinajs.cn already reports exact shares and exact yuan across SH/SZ/STAR/BSE.
            "vol": vol,
            "amount": amount,
            "turnoverRate": None,
            "volumeRatio": None,
            "amplitude": amplitude,
            "peTtm": None,
            "pb": None,
            "totalMv": None,
            "floatMv": None,
            "source": "新浪财经 · 实时行情",
            "fetchedAt": fetched_at,
        }

    def batch_quotes(self, codes: list[str]) -> list[dict[str, Any]]:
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
        deadline = time.monotonic() + 16.0
        rows: list[dict[str, Any]] = []
        for index in range(0, len(ordered), 60):
            chunk = ordered[index:index + 60]
            text = self._request_text(f"{self.HQ_URL}{','.join(chunk)}", deadline=deadline)
            for line in text.splitlines():
                parsed = self._parse_line(line, fetched_at)
                if parsed is not None:
                    rows.append(parsed)
        if not rows:
            raise RuntimeError("新浪批量实时行情没有返回有效数据")
        return rows
