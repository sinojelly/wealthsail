"""Text inference and metadata for registered API providers."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx


_MESSAGES = {
    "AI_NOT_CONFIGURED": "尚未配置 API Key。",
    "AI_PARAMS_INVALID": "模型参数不在允许范围内。",
    "AI_CAPABILITY_UNSUPPORTED": "所选服务商或模型不支持此项能力。",
    "AI_PROVIDER_AUTH_FAILED": "服务商拒绝了凭据，请检查 API Key 及其权限。",
    "AI_RATE_LIMITED": "服务商调用达到速率限制。",
    "AI_QUOTA_EXHAUSTED": "服务商额度或余额不足。",
    "AI_PROVIDER_UNAVAILABLE": "服务商暂时不可用。",
    "AI_PROVIDER_REJECTED": "服务商拒绝了当前请求。",
    "AI_MODEL_MISMATCH": "服务商返回了未获准的替代模型。",
    "AI_OUTPUT_INCOMPLETE": "服务商返回的回答不完整。",
    "AI_OUTPUT_INVALID": "服务商返回了无法处理的结果。",
    "AI_REFUSED": "服务商拒绝回答此请求。",
    "AI_STREAM_INTERRUPTED": "推理流在收到服务商终态之前中断。",
}


class ProviderError(Exception):
    """Public error data selected from application-owned values."""

    def __init__(
        self, code: str, *, uncertain: bool = False,
        model: str | None = None, usage: dict[str, int] | None = None,
        retry_after: int | None = None,
    ) -> None:
        self.code = code
        self.message = _MESSAGES[code]
        self.uncertain = uncertain
        self.model = model
        self.usage = usage
        self.retry_after = retry_after
        super().__init__(self.message)


@dataclass(frozen=True)
class _Parameter:
    name: str
    type: str
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] = ()

    def describe(self) -> dict:
        result = {"name": self.name, "type": self.type}
        if self.choices:
            return {**result, "choices": list(self.choices)}
        return {**result, "min": self.minimum, "max": self.maximum}


@dataclass(frozen=True)
class _Provider:
    label: str
    origin: str
    inference_path: str
    models_path: str
    models: dict[str, tuple[_Parameter, ...]]
    account_path: str | None = None


_TOKEN_LIMIT = _Parameter("maxOutputTokens", "integer", 16, 32768)
_DEFAULT_OUTPUT_TOKENS = 4096
_TIMEOUT = _Parameter("timeoutSeconds", "integer", 5, 900)
_TEMPERATURE = _Parameter("temperature", "number", 0, 2)
_TOP_P = _Parameter("topP", "number", 0, 1)
_GPT_EFFORT = _Parameter("reasoningEffort", "enum", choices=("minimal", "low", "medium", "high"))
_DEEPSEEK_EFFORT = _Parameter("reasoningEffort", "enum", choices=("none", "low", "high", "max"))
_SAMPLING = (_TOKEN_LIMIT, _TIMEOUT, _TEMPERATURE, _TOP_P)

_PROVIDERS = {
    "openai": _Provider(
        "OpenAI", "https://api.openai.com", "/v1/responses", "/v1/models",
        models={
            "gpt-4.1": _SAMPLING,
            "gpt-4.1-mini": _SAMPLING,
            "gpt-4.1-nano": _SAMPLING,
            "gpt-5": (_TOKEN_LIMIT, _TIMEOUT, _GPT_EFFORT),
            "gpt-5-mini": (_TOKEN_LIMIT, _TIMEOUT, _GPT_EFFORT),
            "gpt-5-nano": (_TOKEN_LIMIT, _TIMEOUT, _GPT_EFFORT),
        },
    ),
    "deepseek": _Provider(
        "DeepSeek", "https://api.deepseek.com", "/chat/completions", "/models",
        models={
            "deepseek-flash": (*_SAMPLING, _DEEPSEEK_EFFORT),
            "deepseek-v4-pro": (*_SAMPLING, _DEEPSEEK_EFFORT),
        },
        account_path="/user/balance",
    ),
}


def _provider(provider_code: str) -> _Provider:
    if provider_code not in _PROVIDERS:
        raise ProviderError("AI_CAPABILITY_UNSUPPORTED")
    return _PROVIDERS[provider_code]


def catalog() -> dict:
    """Describe tested API models and their accepted configuration fields."""
    providers = []
    for code, provider in _PROVIDERS.items():
        models = [
            {"id": model, "label": model, "parameters": [param.describe() for param in parameters]}
            for model, parameters in provider.models.items()
        ]
        supported = {
            param.name: param.describe()
            for parameters in provider.models.values()
            for param in parameters
        }
        providers.append({
            "providerCode": code, "mode": "API_KEY", "label": provider.label,
            "models": models, "parameters": list(supported.values()),
        })
    return {"providers": providers}


def validate_params(provider_code: str, model_id: str, params: dict) -> dict:
    parameters = _provider(provider_code).models.get(model_id)
    if parameters is None:
        raise ProviderError("AI_CAPABILITY_UNSUPPORTED")
    accepted = {item.name: item for item in parameters}
    result = {}
    for name, value in params.items():
        parameter = accepted.get(name)
        if parameter is None:
            raise ProviderError("AI_CAPABILITY_UNSUPPORTED")
        if value is None:
            continue
        if parameter.type == "enum":
            valid = isinstance(value, str) and value in parameter.choices
        else:
            number_types = (int,) if parameter.type == "integer" else (int, float)
            valid = type(value) in number_types and parameter.minimum <= value <= parameter.maximum
        if not valid:
            raise ProviderError("AI_PARAMS_INVALID")
        result[name] = value
    if provider_code == "deepseek" and ("temperature" in result or "topP" in result):
        if result.get("reasoningEffort") != "none":
            raise ProviderError("AI_CAPABILITY_UNSUPPORTED")
    return result


def _input_payload(
    provider_code: str, model_id: str, params: dict, system_prompt: str, user_prompt: str,
    *, stream: bool, json_mode: bool,
) -> dict:
    if json_mode:
        system_prompt = f"{system_prompt}\n请返回合法 JSON 对象。"
    payload: dict[str, Any] = {"model": model_id, "stream": stream}
    if "temperature" in params:
        payload["temperature"] = params["temperature"]
    if "topP" in params:
        payload["top_p"] = params["topP"]
    max_tokens = params.get("maxOutputTokens", _DEFAULT_OUTPUT_TOKENS)
    effort = params.get("reasoningEffort")
    if provider_code == "openai":
        payload.update(instructions=system_prompt, input=user_prompt, store=False)
        payload["max_output_tokens"] = max_tokens
        if effort:
            payload["reasoning"] = {"effort": effort}
        if json_mode:
            payload["text"] = {"format": {"type": "json_object"}}
        return payload

    payload["messages"] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    payload["max_tokens"] = max_tokens
    if effort == "none":
        payload["thinking"] = {"type": "disabled"}
    elif effort:
        payload["reasoning_effort"] = effort
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if stream:
        payload["stream_options"] = {"include_usage": True}
    return payload


_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_SAFE_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,119}")
_CURRENCY = re.compile(r"[A-Z]{3}")


def _client(credential: str, timeout: int) -> httpx.AsyncClient:
    if (
        not credential or len(credential) > 1024
        or not credential.isascii() or any(c.isspace() or not c.isprintable() for c in credential)
    ):
        raise ProviderError("AI_NOT_CONFIGURED")
    return httpx.AsyncClient(
        headers={"Authorization": f"Bearer {credential}", "Accept": "application/json"},
        timeout=httpx.Timeout(timeout, connect=min(10, timeout), pool=min(5, timeout)),
        follow_redirects=False,
        trust_env=False,
    )


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _array(value: object) -> list:
    return value if isinstance(value, list) else []


def _model(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_MODEL.fullmatch(value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000_000 else None


def _reported_usage(provider_code: str, raw: object) -> dict[str, int] | None:
    body = _object(raw)
    if provider_code == "openai":
        counters = {
            "prompt_tokens": body.get("input_tokens"),
            "completion_tokens": body.get("output_tokens"),
            "cached_input_tokens": _object(body.get("input_tokens_details")).get("cached_tokens"),
            "reasoning_output_tokens": _object(body.get("output_tokens_details")).get("reasoning_tokens"),
        }
    else:
        counters = {
            "prompt_tokens": body.get("prompt_tokens"),
            "completion_tokens": body.get("completion_tokens"),
            "cached_input_tokens": body.get("prompt_cache_hit_tokens"),
            "reasoning_output_tokens": _object(body.get("completion_tokens_details")).get("reasoning_tokens"),
        }
    counters["total_tokens"] = body.get("total_tokens")
    usage = {name: count for name, value in counters.items() if (count := _count(value)) is not None}
    for part, whole in (("cached_input_tokens", "prompt_tokens"), ("reasoning_output_tokens", "completion_tokens")):
        if part in usage and whole in usage and usage[part] > usage[whole]:
            usage.pop(part)
    if "total_tokens" not in usage and "prompt_tokens" in usage and "completion_tokens" in usage:
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage or None


def _metadata(provider_code: str, body: dict) -> dict:
    return {"model": _model(body.get("model")), "usage": _reported_usage(provider_code, body.get("usage"))}


def _check_model(provider_code: str, requested: str, metadata: dict) -> None:
    observed = metadata["model"]
    if observed is None or observed == requested:
        return
    if provider_code == "openai" and re.fullmatch(fr"{re.escape(requested)}-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}", observed):
        return
    raise ProviderError("AI_MODEL_MISMATCH", **metadata)


async def _json_body(response: httpx.Response, *, limit: int = _MAX_RESPONSE_BYTES) -> dict:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise ProviderError("AI_OUTPUT_INVALID")
        body.extend(chunk)
    try:
        decoded = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise ProviderError("AI_OUTPUT_INVALID") from None
    if not isinstance(decoded, dict):
        raise ProviderError("AI_OUTPUT_INVALID")
    return decoded


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After", "")
    if re.fullmatch(r"[0-9]{1,4}", value):
        return min(int(value), 3600)
    return None


async def _status(response: httpx.Response, *, inference: bool) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    if status in (401, 403):
        code = "AI_PROVIDER_AUTH_FAILED"
    elif status == 402:
        code = "AI_QUOTA_EXHAUSTED"
    elif status == 429:
        code = "AI_RATE_LIMITED"
        try:
            error = _object((await _json_body(response, limit=8192)).get("error"))
            if error.get("code") == "insufficient_quota":
                code = "AI_QUOTA_EXHAUSTED"
        except ProviderError:
            pass
    elif status >= 500 or 300 <= status < 400:
        code = "AI_PROVIDER_UNAVAILABLE"
    else:
        code = "AI_PROVIDER_REJECTED"
    raise ProviderError(
        code, retry_after=_retry_after(response),
        uncertain=inference and (status >= 500 or status == 408),
    )


def _transport_failure(error: BaseException, *, inference: bool) -> ProviderError:
    before_send = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    return ProviderError("AI_PROVIDER_UNAVAILABLE", uncertain=inference and not before_send)


async def _request_json(
    provider: _Provider, path: str, credential: str, *, timeout: int = 10, payload: dict | None = None,
) -> dict:
    try:
        async with asyncio.timeout(timeout):
            async with _client(credential, timeout) as client:
                method = "GET" if payload is None else "POST"
                async with client.stream(method, provider.origin + path, json=payload) as response:
                    await _status(response, inference=payload is not None)
                    return await _json_body(response)
    except (httpx.HTTPError, TimeoutError) as error:
        raise _transport_failure(error, inference=payload is not None) from None


def _openai_text(body: dict, meta: dict, *, require_content: bool = True) -> str:
    status = body.get("status")
    if status == "incomplete":
        raise ProviderError("AI_OUTPUT_INCOMPLETE", **meta)
    if status != "completed":
        raise ProviderError("AI_PROVIDER_REJECTED", **meta)
    segments = []
    for item in _array(body.get("output")):
        message = _object(item)
        if message.get("type") != "message" or message.get("role") != "assistant":
            continue
        for part in _array(message.get("content")):
            content = _object(part)
            if content.get("type") == "refusal":
                raise ProviderError("AI_REFUSED", **meta)
            if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                segments.append(content["text"])
    text = "".join(segments)
    if require_content and not text.strip():
        raise ProviderError("AI_OUTPUT_INVALID", **meta)
    return text


def _first_choice(body: dict) -> dict:
    choices = _array(body.get("choices"))
    return _object(choices[0]) if choices else {}


def _deepseek_finish(reason: object, meta: dict) -> None:
    if reason == "length":
        raise ProviderError("AI_OUTPUT_INCOMPLETE", **meta)
    if reason == "content_filter":
        raise ProviderError("AI_REFUSED", **meta)
    if reason != "stop":
        raise ProviderError("AI_OUTPUT_INVALID", **meta)


async def complete(
    provider_code: str, *, credential: str, model_id: str, params: dict,
    system_prompt: str, user_prompt: str, json_mode: bool = False,
) -> dict:
    normalized = validate_params(provider_code, model_id, params)
    provider = _provider(provider_code)
    payload = _input_payload(
        provider_code, model_id, normalized, system_prompt, user_prompt, stream=False, json_mode=json_mode,
    )
    body = await _request_json(
        provider, provider.inference_path, credential, timeout=normalized.get("timeoutSeconds", 90), payload=payload,
    )
    meta = _metadata(provider_code, body)
    _check_model(provider_code, model_id, meta)
    if provider_code == "openai":
        content = _openai_text(body, meta)
    else:
        choice = _first_choice(body)
        _deepseek_finish(choice.get("finish_reason"), meta)
        content = _object(choice.get("message")).get("content")
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("AI_OUTPUT_INVALID", **meta)
    if json_mode:
        try:
            decoded = json.loads(content)
        except (ValueError, RecursionError):
            raise ProviderError("AI_OUTPUT_INVALID", **meta) from None
        if not isinstance(decoded, dict):
            raise ProviderError("AI_OUTPUT_INVALID", **meta)
    return {"content": content, **meta}


async def _sse(response: httpx.Response, deadline: float) -> AsyncIterator[dict | str]:
    lines = response.aiter_lines().__aiter__()
    data: list[str] = []
    size = 0
    async with aclosing(lines):
        while True:
            try:
                line = await asyncio.wait_for(lines.__anext__(), _remaining(deadline))
            except StopAsyncIteration:
                break
            if not line:
                if not data:
                    continue
                body = "\n".join(data)
                data.clear()
                size = 0
                if body == "[DONE]":
                    yield body
                    return
                try:
                    event = json.loads(body)
                except (ValueError, RecursionError):
                    raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True) from None
                if isinstance(event, dict):
                    yield event
                continue
            if line.startswith("data:"):
                part = line[5:].removeprefix(" ")
                size += len(part)
                if size > _MAX_RESPONSE_BYTES:
                    raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True)
                data.append(part)


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - asyncio.get_running_loop().time())


async def _openai_stream(events: AsyncIterator[dict | str], model_id: str) -> AsyncIterator[dict]:
    has_content = False
    refused = False
    async for event in events:
        if not isinstance(event, dict):
            break
        kind = event.get("type")
        if kind in ("response.created", "response.in_progress"):
            _check_model("openai", model_id, _metadata("openai", _object(event.get("response"))))
        elif kind == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                has_content = has_content or bool(delta.strip())
                yield {"delta": delta}
        elif kind in ("response.refusal.delta", "response.refusal.done"):
            refused = True
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            body = _object(event.get("response"))
            meta = _metadata("openai", body)
            _check_model("openai", model_id, meta)
            if refused:
                raise ProviderError("AI_REFUSED", **meta)
            if kind == "response.incomplete":
                raise ProviderError("AI_OUTPUT_INCOMPLETE", **meta)
            if kind == "response.failed":
                raise ProviderError("AI_PROVIDER_REJECTED", **meta)
            text = _openai_text(body, meta, require_content=not has_content)
            if not has_content:
                yield {"delta": text}
            yield {"done": True, **meta}
            return
        elif kind == "error":
            raise ProviderError("AI_PROVIDER_UNAVAILABLE", uncertain=True)
    raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True)


async def _deepseek_stream(events: AsyncIterator[dict | str], model_id: str) -> AsyncIterator[dict]:
    meta: dict[str, Any] = {"model": None, "usage": None}
    finish_reason = None
    has_content = False
    try:
        async for event in events:
            if event == "[DONE]":
                _deepseek_finish(finish_reason, meta)
                if not has_content:
                    raise ProviderError("AI_OUTPUT_INVALID", **meta)
                yield {"done": True, **meta}
                return
            if not isinstance(event, dict):
                continue
            for name, value in _metadata("deepseek", event).items():
                if value is not None:
                    meta[name] = value
            _check_model("deepseek", model_id, meta)
            if "error" in event:
                raise ProviderError("AI_PROVIDER_UNAVAILABLE", uncertain=True, **meta)
            choice = _first_choice(event)
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
            delta = _object(choice.get("delta")).get("content")
            if isinstance(delta, str) and delta:
                has_content = has_content or bool(delta.strip())
                yield {"delta": delta}
    except (httpx.HTTPError, TimeoutError):
        raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True, **meta) from None
    except ProviderError as error:
        if error.usage is None and meta["usage"] is not None:
            error.usage = meta["usage"]
        if error.model is None and meta["model"] is not None:
            error.model = meta["model"]
        raise
    raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True, **meta)


async def stream(
    provider_code: str, *, credential: str, model_id: str, params: dict,
    system_prompt: str, user_prompt: str,
) -> AsyncIterator[dict]:
    normalized = validate_params(provider_code, model_id, params)
    provider = _provider(provider_code)
    payload = _input_payload(
        provider_code, model_id, normalized, system_prompt, user_prompt, stream=True, json_mode=False,
    )
    timeout = normalized.get("timeoutSeconds", 90 if provider_code == "openai" else 180)
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        async with _client(credential, timeout) as client:
            request = client.build_request(
                "POST", provider.origin + provider.inference_path,
                json=payload, headers={"Accept": "text/event-stream"},
            )
            response = await asyncio.wait_for(client.send(request, stream=True), _remaining(deadline))
            try:
                await asyncio.wait_for(_status(response, inference=True), _remaining(deadline))
                if response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/event-stream":
                    raise ProviderError("AI_STREAM_INTERRUPTED", uncertain=True)
                async with aclosing(_sse(response, deadline)) as events:
                    generate = _openai_stream if provider_code == "openai" else _deepseek_stream
                    async with aclosing(generate(events, model_id)) as items:
                        async for item in items:
                            yield item
            finally:
                await response.aclose()
    except (httpx.HTTPError, TimeoutError) as error:
        raise _transport_failure(error, inference=True) from None


async def probe(provider_code: str, *, credential: str) -> dict:
    provider = _provider(provider_code)
    result = await _request_json(provider, provider.models_path, credential)
    if not isinstance(result.get("data"), list):
        raise ProviderError("AI_OUTPUT_INVALID")
    found = {_model(_object(item).get("id")) for item in result["data"]}
    return {
        "status": "READY",
        "models": [{"id": value, "label": value} for value in provider.models if value in found],
    }


def _amount(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        return None
    try:
        return format(Decimal(value), "f")
    except InvalidOperation:
        return None


def _balance(body: dict) -> list[dict]:
    if not isinstance(body.get("balance_infos"), list):
        raise ProviderError("AI_OUTPUT_INVALID")
    balances = []
    for value in body["balance_infos"]:
        row = _object(value)
        currency = row.get("currency")
        if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
            continue
        total = _amount(row.get("total_balance"))
        if total is not None:
            balances.append({
                "currency": currency, "total": total,
                "granted": _amount(row.get("granted_balance")),
                "toppedUp": _amount(row.get("topped_up_balance")),
            })
    if body["balance_infos"] and not balances:
        raise ProviderError("AI_OUTPUT_INVALID")
    return balances


async def account(provider_code: str, *, credential: str) -> dict:
    provider = _provider(provider_code)
    snapshot = {
        "status": "UNAVAILABLE", "providerCode": provider_code,
        "authStatus": "UNAVAILABLE", "observedAt": datetime.now(timezone.utc).isoformat(),
        "balanceStatus": "UNSUPPORTED" if provider.account_path is None else "UNAVAILABLE",
        "balances": [], "quotaWindows": [], "rateLimitWindows": [], "limitations": [],
    }
    try:
        models = await probe(provider_code, credential=credential)
    except ProviderError as error:
        snapshot["limitations"] = [error.code]
        if error.code == "AI_PROVIDER_AUTH_FAILED":
            snapshot["authStatus"] = "REJECTED"
        return snapshot
    snapshot.update(status="READY", authStatus="READY", models=models["models"])
    if provider.account_path is None:
        snapshot["limitations"] = ["PROVIDER_BALANCE_UNSUPPORTED"]
        return snapshot
    try:
        balance = await _request_json(provider, provider.account_path, credential)
        snapshot.update(balanceStatus="READY", balances=_balance(balance))
        if type(balance.get("is_available")) is bool:
            snapshot["inferenceAvailable"] = balance["is_available"]
    except ProviderError as error:
        snapshot["limitations"] = [error.code]
    return snapshot
