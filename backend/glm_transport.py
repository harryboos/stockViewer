"""Bounded GLM/DeepSeek research streaming; keep the legacy module import stable."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from .forecast_limits import QUEUE_TIMEOUT_SECONDS, STREAM_IDLE_SECONDS

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
MAX_CONTENT_CHARS = 256_000
MAX_DEEPSEEK_CONTENT_CHARS = 1_048_576
MAX_EVENT_CHARS = 64_000
TRANSIENT_CODES = {"1200", "1230", "1234", "1302", "1305"}
ERROR_MESSAGES = {
    "1113": "GLM 账户余额不足，请检查账户余额",
    "1211": "GLM 模型不可用，请检查接口地址与模型权限",
    "1261": "预测材料超过 GLM 上下文限制",
    "1301": "GLM 未通过内容审核，本次未生成预测",
    "1302": "GLM 请求达到速率限制，请稍后重试",
    "1305": "GLM 高峰期服务繁忙，请稍后重试",
    "1308": "GLM 使用额度已达上限，请等待额度恢复",
    "1309": "GLM 套餐已到期，请检查账户套餐",
    "1310": "GLM 周或月使用额度已达上限，请等待额度恢复",
    "1311": "GLM 套餐尚未开放该模型权限",
    "1313": "GLM 账户使用受限，请检查账户状态",
    "1314": "GLM 企业套餐已失效，请联系账户管理员",
    "1315": "GLM 密钥不适用于当前接口，请检查密钥类型",
    **{str(code): "GLM 使用额度或消费额度已达上限，请检查账户额度" for code in range(1316, 1322)},
}


def provider_label(provider: str) -> str:
    if provider not in ("glm", "deepseek"):
        raise ValueError("不支持的研究模型来源")
    return "DeepSeek" if provider == "deepseek" else "GLM"


def content_limit(provider: str) -> int:
    return MAX_DEEPSEEK_CONTENT_CHARS if provider == "deepseek" else MAX_CONTENT_CHARS


class RequestFailure(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def response_failure(response: httpx.Response, body: Any, provider: str = "glm") -> RequestFailure:
    detail = body.get("error") if isinstance(body, dict) else None
    raw_code = str(detail.get("code", "")) if isinstance(detail, dict) else ""
    # Never expose provider response text: it may echo prompts or credentials.
    code = raw_code if raw_code.isascii() and raw_code.isdigit() and len(raw_code) <= 6 else ""
    status = response.status_code
    if provider == "deepseek":
        message = {400: "DeepSeek 请求格式不正确，请检查接口配置", 401: "DeepSeek 密钥验证失败，请检查密钥",
                   402: "DeepSeek 账户余额不足，请检查账户余额", 403: "DeepSeek 接口或模型无访问权限，请检查账户权限",
                   422: "DeepSeek 请求参数不符合要求，请检查模型配置", 429: "DeepSeek 请求达到速率限制，请稍后重试",
                   500: "DeepSeek 服务暂不可用，请稍后重试", 503: "DeepSeek 高峰期服务繁忙，请稍后重试"}.get(
                       status, "DeepSeek 服务暂不可用，请稍后重试" if status >= 500 else "DeepSeek 请求被拒绝，请检查接口配置")
        # DeepSeek uses symbolic error codes too; a nonempty code must not
        # disable safe retries for an explicit HTTP overload rejection.
        return RequestFailure(f"{message}（HTTP {status}）", retryable=status in (429, 500, 502, 503, 504),
                              retry_after=retry_after_seconds(response.headers.get("retry-after")))
    message = ERROR_MESSAGES.get(code)
    if message is None:
        message = ("GLM 密钥验证失败，请检查密钥" if status == 401 else
                   "GLM 接口或模型无访问权限，请检查账户权限" if status == 403 else
                   "GLM 高峰期服务繁忙，请稍后重试" if status == 429 or status >= 500 else
                   "GLM 请求被拒绝，请检查接口配置")
    retryable = code in TRANSIENT_CODES or (not raw_code and status in (429, 500, 502, 503, 504))
    suffix = f"HTTP {status}" + (f"，错误码 {code}" if code else "")
    return RequestFailure(f"{message}（{suffix}）", retryable=retryable,
                          retry_after=retry_after_seconds(response.headers.get("retry-after")))


def check_finish(reason: Any, provider: str = "glm") -> None:
    if reason == "stop":
        return
    label = provider_label(provider)
    message = {
        "length": f"{label} 输出达到长度上限，预测未完整生成",
        "model_context_window_exceeded": f"预测材料超过 {label} 上下文限制",
        "sensitive": f"{label} 未通过内容审核，本次未生成预测",
        "content_filter": f"{label} 未通过内容审核，本次未生成预测",
        "network_error": f"{label} 推理过程中断，请稍后重新生成",
        "aborted": f"{label} 推理过程中断，请稍后重新生成",
        "insufficient_system_resource": f"{label} 计算资源暂不可用，预测未完整生成",
    }.get(reason if isinstance(reason, str) else "", f"{label} 响应未完整结束，请稍后重新生成")
    raise RequestFailure(message)


async def read_json(response: httpx.Response, provider: str = "glm") -> Any:
    content = bytearray()
    async for chunk in response.aiter_bytes():
        content.extend(chunk)
        if len(content) > content_limit(provider) * 4:
            raise RequestFailure(f"{provider_label(provider)} 响应超出安全长度，本次未生成预测")
    try:
        return json.loads(content)
    except (ValueError, UnicodeDecodeError) as error:
        raise RequestFailure(f"{provider_label(provider)} 接口返回了无法解析的数据") from error


async def bounded_lines(response: httpx.Response, provider: str = "glm") -> AsyncIterator[str]:
    """Enforce the event limit before a malformed upstream can buffer a huge line."""
    pending = ""
    async for chunk in response.aiter_text():
        pending += chunk
        consumed = 0
        # Keep a trailing CR until the next chunk, so a split CRLF is one newline.
        for ending in re.finditer(r"\r\n|\n|\r(?!$)", pending):
            line = pending[consumed:ending.start()]
            if len(line) > MAX_EVENT_CHARS + len("data: "):
                raise RequestFailure(f"{provider_label(provider)} 响应片段超出安全长度")
            yield line
            consumed = ending.end()
        pending = pending[consumed:]
        if len(pending) > MAX_EVENT_CHARS + len("data: "):
            raise RequestFailure(f"{provider_label(provider)} 响应片段超出安全长度")
    if pending:
        yield pending.removesuffix("\r")


async def read_stream(response: httpx.Response, progress: Callable[[str], Awaitable[None]],
                      provider: str = "glm", begin_generation: Callable[[], None] | None = None) -> dict[str, Any]:
    parts: list[str] = []
    content_size = 0
    event: list[str] = []
    event_size = 0
    label = provider_label(provider)
    async for line in bounded_lines(response, provider):
        if line.startswith("data:"):
            text = line[5:].lstrip(" ")
            event.append(text)
            event_size += len(text) + 1
            if event_size > MAX_EVENT_CHARS:
                raise RequestFailure(f"{label} 响应片段超出安全长度")
        elif line == "" and event:
            text = "\n".join(event)
            event, event_size = [], 0
            if text == "[DONE]":
                break  # A stream must also contain an explicit successful finish.
            try:
                chunk = json.loads(text)
                if not isinstance(chunk, dict):
                    raise ValueError("invalid chunk")
                if chunk.get("error") is not None:
                    failure = response_failure(response, chunk, provider)
                    failure.retryable = False  # A 200 stream has already been accepted.
                    raise failure
                choices = chunk.get("choices")
                if choices is None:
                    choices = []
                if not isinstance(choices, list):
                    raise ValueError("invalid choices")
                for choice in choices:
                    if choice.get("index", 0) != 0:
                        continue
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    finish = choice.get("finish_reason")
                    has_finish = finish not in (None, "")
                    if begin_generation and (content or delta.get("reasoning_content") or has_finish):
                        begin_generation()
                        begin_generation = None
                    # Reasoning chunks keep the connection active; never retain or log them.
                    if content:
                        await progress("正在整理预测报告")
                    elif delta.get("reasoning_content") and not parts:
                        await progress(f"{label} MAX 深度推理中")
                    if content is not None:
                        if not isinstance(content, str):
                            raise ValueError("invalid content")
                        content_size += len(content)
                        if content_size > content_limit(provider):
                            raise RequestFailure(f"{label} 响应超出安全长度，本次未生成预测")
                        if content:
                            parts.append(content)
                    if has_finish:
                        check_finish(finish, provider)
                        return {"choices": [{"message": {"content": "".join(parts)}, "finish_reason": finish}]}
            except (ValueError, TypeError, AttributeError) as error:
                raise RequestFailure(f"{label} 流式响应格式异常，本次未生成预测") from error
    raise RequestFailure(f"{label} 连接提前结束，预测未完整生成，请稍后重试")


async def post_research(url: str, headers: dict[str, str], payload: dict[str, Any], *,
                        timeout_seconds: float, provider: str = "glm") -> dict[str, Any]:
    """Give an accepted generation its full budget, independently of bounded queue retries."""
    from .research_jobs import ai_token, record_ai_stage
    loop = asyncio.get_running_loop()
    started = loop.time()
    queue_deadline = started + QUEUE_TIMEOUT_SECONDS
    phase = "queue"
    previous_stage = None
    label = provider_label(provider)

    async def progress(label: str, *, call: bool = False) -> None:
        nonlocal previous_stage
        if label == previous_stage and not call:
            return
        previous_stage = label
        logger.info("forecast_%s_stage phase=%s elapsed=%.1fs", provider, label, loop.time() - started)
        if ai_token.get():
            await asyncio.to_thread(record_ai_stage, ai_token.get(), label, call=call)

    try:
        # Queueing has a separate budget. DeepSeek starts its generation clock
        # on the first model output; GLM starts on successful response headers.
        async with asyncio.timeout_at(queue_deadline) as deadline:
            def begin_generation() -> None:
                nonlocal phase
                phase = "generation"
                deadline.reschedule(loop.time() + timeout_seconds)

            async with httpx.AsyncClient(timeout=httpx.Timeout(STREAM_IDLE_SECONDS, connect=20.0, write=30.0, pool=20.0)) as client:
                for attempt in range(1, MAX_ATTEMPTS + 1):
                    accepted_response = False
                    try:
                        await progress(f"等待 {label} 接入 · 第 {attempt} 次请求", call=True)
                        async with client.stream("POST", url, headers=headers, json={**payload, "stream": True}) as response:
                            if response.status_code >= 400:
                                try:
                                    body = await read_json(response, provider)
                                except (RequestFailure, httpx.HTTPError):
                                    body = None  # Gateways may send HTML or drop the body on 429/502/503.
                                raise response_failure(response, body, provider)
                            accepted_response = True
                            if "text/event-stream" in response.headers.get("content-type", "").lower():
                                if provider == "deepseek":
                                    # DeepSeek can send HTTP 200 and keep-alives
                                    # while queued. Only real model output starts
                                    # generation's independent time budget.
                                    await progress(f"{label} 已接入，等待推理开始")
                                    return await read_stream(response, progress, provider, begin_generation)
                                begin_generation()
                                await progress(f"{label} 已接入，等待分析输出")
                                return await read_stream(response, progress, provider)
                            # Some compatible gateways ignore stream=True and return normal JSON.
                            begin_generation()
                            await progress(f"{label} 已接入，等待分析输出")
                            body = await read_json(response, provider)
                            if isinstance(body, dict) and body.get("error") is not None:
                                raise response_failure(response, body, provider)
                            try:
                                choice = body["choices"][0]
                                check_finish(choice.get("finish_reason"), provider)
                                content = choice["message"]["content"]
                                if not isinstance(content, str):
                                    raise TypeError("invalid content")
                            except (KeyError, IndexError, TypeError, AttributeError) as error:
                                raise RequestFailure(f"{label} 未返回完整预测结果") from error
                            # Compatible non-stream gateways may return reasoning
                            # alongside content. Drop it before leaving transport.
                            return {"choices": [{"message": {"content": content}, "finish_reason": choice["finish_reason"]}]}
                    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
                        failure = RequestFailure(
                            f"{label} 连接中断，预测未完整生成，请稍后重新生成" if accepted_response else
                            f"{label} 连接建立失败，请稍后重试", retryable=not accepted_response)
                        failure.__cause__ = error
                    except RequestFailure as error:
                        failure = error
                    except httpx.ReadTimeout as error:
                        raise RequestFailure(f"{label} 连接等待超时（连续 {STREAM_IDLE_SECONDS // 60} 分钟未收到数据），本次未自动重复调用，请稍后重试") from error
                    except httpx.TimeoutException as error:
                        raise RequestFailure(f"{label} 请求传输超时，本次未自动重复调用，请稍后重试") from error
                    except httpx.HTTPError as error:
                        raise RequestFailure(f"{label} 连接中断，预测未完整生成，请稍后重新生成") from error
                    if not failure.retryable or attempt == MAX_ATTEMPTS:
                        raise failure
                    # A compatible JSON endpoint can also explicitly reject with a
                    # transient business error. Return to the original queue budget.
                    phase = "queue"
                    deadline.reschedule(queue_deadline)
                    delay = max(5 * 2 ** (attempt - 1) + random.uniform(0, 1), failure.retry_after or 0)
                    remaining = queue_deadline - loop.time()
                    if delay + 20 >= remaining:
                        raise failure  # Honor Retry-After; never retry earlier to fit our budget.
                    logger.warning("forecast_%s_retry attempt=%s/%s delay=%.1fs reason=%s",
                                   provider, attempt, MAX_ATTEMPTS, delay, failure)
                    await progress(f"高峰排队 · {delay:.0f} 秒后重试（第 {attempt + 1} 次）")
                    await asyncio.sleep(delay)
    except TimeoutError as error:
        message = (f"{label} 高峰接入等待超时（超过 {QUEUE_TIMEOUT_SECONDS / 60:g} 分钟），请稍后重试" if phase == "queue" else
                   f"{label} MAX 分析超时（超过 {timeout_seconds / 60:g} 分钟），尚未返回完整报告，请稍后重试")
        raise RequestFailure(message) from error
    raise AssertionError("unreachable")
