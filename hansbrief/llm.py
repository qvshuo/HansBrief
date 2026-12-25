from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from hansbrief.config import AppConfig, LLM_RETRY_LIMIT, LLMProfile
from hansbrief.db import Database, json_dumps, utc_now_iso

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)

_GENERAL_REQUEST_LOCK = threading.Lock()
_STREAM_READ_TIMEOUT = 600
_TEST_READ_TIMEOUT = 120


class LLMError(RuntimeError):
    pass


class LLMTimeoutError(LLMError):
    pass


class LLMLengthError(LLMError):
    pass


class LLMContextLengthError(LLMLengthError):
    pass


_CONTEXT_ERROR_PATTERNS = (
    "context_length",
    "context length",
    "maximum context",
    "context window",
    "too many tokens",
    "token limit",
    "input is too long",
    "exceeds the maximum",
    "exceeds maximum",
    "prompt is too long",
)


def _is_context_length_error(status_code: int, text: str) -> bool:
    if status_code != 400:
        return False
    low = (text or "").lower()
    return any(pat in low for pat in _CONTEXT_ERROR_PATTERNS)


def _describe_http_status(status: int) -> str:
    if status in {401, 403}:
        return "API 密钥无效或无权限"
    if status == 404:
        return "接口地址或模型名称无效"
    if status == 429:
        return "请求过于频繁，请稍后重试"
    if status >= 500:
        return "模型服务暂时不可用，请稍后重试"
    return f"模型接口返回异常（HTTP {status}）"


def _describe_request_error(exc: Exception | None) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return _describe_http_status(exc.response.status_code)
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "无法连接到模型接口，请检查接口地址与网络"
    return "模型请求失败，请检查接口地址与网络"


def extract_json_payload(text: str) -> Any:
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("模型未返回有效内容")

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


class LLMClient:
    def __init__(
        self,
        db: Database,
        config: AppConfig,
        transport: httpx.BaseTransport | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self._transport = transport
        self._stop_event = stop_event
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _get_http_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    transport=self._transport,
                    limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            if self._client is not None:
                try:
                    self._client.close()
                finally:
                    self._client = None

    def _sleep_interruptible(self, seconds: float) -> None:
        if self._stop_event is not None:
            if self._stop_event.wait(seconds):
                raise LLMError("任务已取消")
        else:
            time.sleep(seconds)

    def _cache_key(
        self,
        task_name: str,
        profile: LLMProfile,
        prompt_version: str,
        messages: list[dict[str, str]],
        cache_hint: str,
        json_mode: bool,
    ) -> str:
        payload = {
            "task": task_name,
            "base_url": profile.base_url,
            "model": profile.model,
            "prompt_version": prompt_version,
            "temperature": profile.temperature,
            "extra_params": profile.extra_params,
            "json_mode": json_mode,
            "cache_hint": cache_hint,
            "messages": messages,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _get_cached(self, cache_key: str) -> tuple[str, str | None] | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT response_text, parsed_json FROM llm_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if not row:
            return None
        return row["response_text"], row["parsed_json"]

    def _save_cache(
        self,
        *,
        cache_key: str,
        task_name: str,
        model: str,
        prompt_version: str,
        response_text: str,
        parsed_json: str | None,
        prompt_tokens: int | None,
        completion_tokens: int | None,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO llm_cache (
                    cache_key, task_name, model, prompt_version, response_text,
                    parsed_json, prompt_tokens, completion_tokens, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    task_name,
                    model,
                    prompt_version,
                    response_text,
                    parsed_json,
                    prompt_tokens,
                    completion_tokens,
                    utc_now_iso(),
                ),
            )

    def _request_chat_completion(
        self,
        profile: LLMProfile,
        messages: list[dict[str, str]],
        json_mode: bool,
        *,
        serial: bool,
        on_stream_progress: Callable[[int, int], None] | None = None,
        timeout_override: int | None = None,
    ) -> tuple[str, int | None, int | None]:
        api_key = profile.api_key
        if not profile.base_url or not api_key:
            raise LLMError("请先前往「设置」填写 API 密钥")

        url = f"{profile.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        payload: dict[str, Any] = {
            "model": profile.model,
            "messages": messages,
            "temperature": profile.temperature,
            **profile.extra_params,
        }
        if "stream" not in payload:
            payload["stream"] = True
        if json_mode and "response_format" not in payload:
            payload["response_format"] = {"type": "json_object"}

        retries = LLM_RETRY_LIMIT
        delay = 1.5
        read_timeout = timeout_override or _STREAM_READ_TIMEOUT
        req_timeout = httpx.Timeout(connect=30.0, read=float(read_timeout), write=60.0, pool=30.0)
        client = self._get_http_client()
        transient_attempts = 0
        retried_without_response_format = False
        retried_without_stream = False

        def _extract_text(raw_val: Any) -> str:
            if isinstance(raw_val, str):
                return raw_val
            if isinstance(raw_val, list):
                return "".join(
                    part.get("text", "")
                    for part in raw_val
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
            return ""

        while True:
            if self._stop_event is not None and self._stop_event.is_set():
                raise LLMError("任务已取消")
            try:
                with (
                    _GENERAL_REQUEST_LOCK if serial else nullcontext(),
                    client.stream("POST", url, headers=headers, json=payload, timeout=req_timeout) as response,
                ):
                    if response.status_code >= 400:
                        response.read()
                        err_text = response.text

                        if (
                            response.status_code == 400
                            and payload.get("stream") is True
                            and not retried_without_stream
                            and "stream" in err_text.lower()
                        ):
                            payload["stream"] = False
                            retried_without_stream = True
                            continue

                        if (
                            response.status_code == 400
                            and json_mode
                            and "response_format" in payload
                            and not retried_without_response_format
                            and "response_format" in err_text.lower()
                        ):
                            payload.pop("response_format", None)
                            retried_without_response_format = True
                            continue

                        if response.status_code in {429, 500, 502, 503, 504}:
                            raise httpx.HTTPStatusError(
                                f"Retryable status {response.status_code}",
                                request=response.request,
                                response=response,
                            )

                        if _is_context_length_error(response.status_code, err_text):
                            raise LLMContextLengthError("内容过长，超出模型上下文限制")

                        raise LLMError(_describe_http_status(response.status_code))

                    content_type = (response.headers.get("content-type") or "").lower()
                    finish_reason: str | None = None
                    p_tokens: int | None = None
                    c_tokens: int | None = None

                    if "text/event-stream" in content_type:
                        content_parts: list[str] = []
                        content_chars = 0
                        thinking_chars = 0
                        last_emit = 0.0
                        done = False
                        for line in response.iter_lines():
                            if self._stop_event is not None and self._stop_event.is_set():
                                raise LLMError("任务已取消")
                            stripped = line.strip()
                            if not stripped or stripped.startswith(":"):
                                continue
                            if not stripped.startswith("data:"):
                                continue
                            raw_chunk = stripped[5:].strip()
                            if raw_chunk == "[DONE]":
                                done = True
                                break
                            chunk_obj = json.loads(raw_chunk)
                            if not isinstance(chunk_obj, dict) or chunk_obj.get("error"):
                                raise LLMError("模型流式响应异常")
                            usage_obj = chunk_obj.get("usage")
                            if isinstance(usage_obj, dict):
                                if usage_obj.get("prompt_tokens") is not None:
                                    p_tokens = usage_obj.get("prompt_tokens")
                                if usage_obj.get("completion_tokens") is not None:
                                    c_tokens = usage_obj.get("completion_tokens")
                            choices_arr = chunk_obj.get("choices")
                            if not isinstance(choices_arr, list) or not choices_arr:
                                continue
                            ch0 = choices_arr[0] or {}
                            if ch0.get("finish_reason") is not None:
                                finish_reason = ch0.get("finish_reason")
                            delta = ch0.get("delta") or {}
                            piece = _extract_text(delta.get("content"))
                            if piece:
                                content_parts.append(piece)
                                content_chars += len(piece)
                            reason_piece = _extract_text(
                                delta.get("reasoning_content") or delta.get("reasoning")
                            )
                            if reason_piece:
                                thinking_chars += len(reason_piece)
                            if on_stream_progress is not None and (content_chars or thinking_chars):
                                now_m = time.monotonic()
                                if now_m - last_emit >= 1.0:
                                    last_emit = now_m
                                    try:
                                        on_stream_progress(content_chars, thinking_chars)
                                    except Exception:
                                        pass
                        if not done and not finish_reason:
                            raise LLMError("模型流式响应提前结束")
                        content = "".join(content_parts).strip()
                    else:
                        response.read()
                        data = response.json()
                        choices = data.get("choices") if isinstance(data, dict) else None
                        if not isinstance(choices, list) or not choices:
                            raise LLMError("模型未返回有效内容")
                        choice = choices[0] or {}
                        finish_reason = choice.get("finish_reason")
                        message = choice.get("message") or {}
                        content = _extract_text(message.get("content")).strip()
                        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                        p_tokens = usage.get("prompt_tokens")
                        c_tokens = usage.get("completion_tokens")

                if finish_reason == "length":
                    raise LLMLengthError("模型输出被截断")

                if finish_reason in {"error", "content_filter"}:
                    raise LLMError("模型未能完整返回内容")
                if not content:
                    raise LLMError("模型未返回有效内容")

                return (content, p_tokens, c_tokens)

            except httpx.ReadTimeout as exc:
                raise LLMTimeoutError(f"模型响应超时（{read_timeout} 秒）") from exc

            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.HTTPStatusError,
            ) as exc:
                if transient_attempts < retries:
                    logger.warning(
                        "LLM transient failure (attempt %s/%s), retrying in %.1fs: %s",
                        transient_attempts + 1,
                        retries + 1,
                        delay,
                        exc,
                    )
                    transient_attempts += 1
                    self._sleep_interruptible(delay)
                    delay = min(delay * 2, 16.0)
                    continue
                raise LLMError(_describe_request_error(exc)) from exc

            except LLMError:
                raise

            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                raise LLMError("模型返回格式异常，请稍后重试") from exc


    def _complete(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        prompt_version: str,
        schema_cls: type[TModel] | None = None,
        context: dict[str, Any] | None = None,
        cache_hint: str = "",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[Any, bool]:
        json_mode = schema_cls is not None
        profile = self.config.llm.get_profile(task_name)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        key = self._cache_key(
            task_name, profile, prompt_version, messages, cache_hint, json_mode=json_mode
        )
        cached = self._get_cached(key)
        if cached is not None:
            raw_text, parsed_json = cached
            if schema_cls is None:
                if raw_text:
                    return raw_text, True
            else:
                try:
                    raw_obj = json.loads(parsed_json) if parsed_json else extract_json_payload(raw_text)
                    return schema_cls.model_validate(raw_obj, context=context), True
                except Exception:
                    pass

        for attempt in range(2):
            raw_text, p_tokens, c_tokens = self._request_chat_completion(
                profile, messages, json_mode=json_mode, serial=profile is self.config.llm.general,
                on_stream_progress=on_progress,
            )
            if schema_cls is None:
                result = raw_text
                parsed_str = None
                break
            try:
                result = schema_cls.model_validate(extract_json_payload(raw_text), context=context)
                parsed_str = json_dumps(result.model_dump(mode="json"))
                break
            except ValidationError as exc:
                errors = exc.errors(include_input=False)
                if all(error["type"] == "missing" for error in errors):
                    fields = "、".join(sorted({str(error["loc"][-1]) for error in errors}))
                    problem = "模型遗漏了必填字段"
                    feedback = f"{problem} {fields}"
                elif len(errors) == 1 and errors[0]["type"] == "model_feedback":
                    problem = errors[0]["msg"]
                    feedback = f"{problem}。{errors[0]['ctx']['hint']}"
                else:
                    raise LLMError("模型返回格式异常，请稍后重试") from exc
                logger.warning("%s 第 %d 次响应异常：%s", task_name, attempt + 1, feedback)
                if attempt:
                    raise LLMError(f"重试后仍未通过校验：{problem}，请稍后重试") from None
                messages[-1]["content"] += f"\n\n上次输出有误：{feedback}。请逐项核对，重新输出完整 JSON。"
            except ValueError as exc:
                raise LLMError("模型返回格式异常，请稍后重试") from exc

        self._save_cache(
            cache_key=key,
            task_name=task_name,
            model=profile.model,
            prompt_version=prompt_version,
            response_text=raw_text,
            parsed_json=parsed_str,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
        )
        return result, False

    def complete_json(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        prompt_version: str,
        schema_cls: type[TModel],
        context: dict[str, Any] | None = None,
        cache_hint: str = "",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[TModel, bool]:
        return self._complete(
            task_name=task_name,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            prompt_version=prompt_version,
            schema_cls=schema_cls,
            context=context,
            cache_hint=cache_hint,
            on_progress=on_progress,
        )

    def complete_text(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        prompt_version: str,
        cache_hint: str = "",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[str, bool]:
        return self._complete(
            task_name=task_name,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            prompt_version=prompt_version,
            cache_hint=cache_hint,
            on_progress=on_progress,
        )

    def test_profile(
        self, profile_name: str, *, override_profile: LLMProfile | None = None
    ) -> dict[str, Any]:
        if override_profile is not None:
            profile = override_profile
        elif profile_name == "general":
            profile = self.config.llm.general
        elif profile_name == "translate":
            profile = self.config.llm.translate
        else:
            raise LLMError("未知的模型配置")
        text, _, _ = self._request_chat_completion(
            profile,
            [{"role": "user", "content": "Reply with OK."}],
            json_mode=False,
            serial=profile_name == "general",
            timeout_override=_TEST_READ_TIMEOUT,
        )
        return {"ok": True, "model": profile.model, "reply": text[:80]}
