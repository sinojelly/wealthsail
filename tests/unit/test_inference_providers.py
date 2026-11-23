import json

import httpx
import pytest

from backend.inference import providers


@pytest.fixture
def upstream(monkeypatch):
    original_client = httpx.AsyncClient

    def install(handler):
        requests = []

        async def handle(request):
            requests.append(request)
            return handler(request)

        def client(*args, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            return original_client(*args, **kwargs, transport=httpx.MockTransport(handle))

        monkeypatch.setattr(providers.httpx, "AsyncClient", client)
        return requests

    return install


def _events(*events):
    body = "".join(
        f"data: {event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)}\r\n\r\n"
        for event in events
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def _args(model_id, params=None):
    return {
        "credential": "fixture-credential",
        "model_id": model_id,
        "params": params or {},
        "system_prompt": "只回答行情。",
        "user_prompt": "情况如何？",
    }


@pytest.mark.asyncio
async def test_openai_complete_uses_responses_and_real_usage(upstream):
    requests = upstream(lambda _: httpx.Response(200, json={
        "status": "completed",
        "model": "gpt-4.1-mini-2025-04-14",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"trend":"up"}'},
            ]},
        ],
        "usage": {
            "input_tokens": 24, "output_tokens": 10, "total_tokens": 34,
            "input_tokens_details": {"cached_tokens": 8},
            "output_tokens_details": {"reasoning_tokens": 2},
        },
    }))
    result = await providers.complete(
        "openai", **_args("gpt-4.1-mini", {"maxOutputTokens": 96, "temperature": 0.25}),
        json_mode=True,
    )

    assert str(requests[0].url) == "https://api.openai.com/v1/responses"
    assert requests[0].headers["authorization"] == "Bearer fixture-credential"
    assert json.loads(requests[0].content) == {
        "model": "gpt-4.1-mini", "instructions": "只回答行情。\n请返回合法 JSON 对象。",
        "input": "情况如何？", "max_output_tokens": 96, "temperature": 0.25,
        "store": False, "stream": False, "text": {"format": {"type": "json_object"}},
    }
    assert result == {
        "content": '{"trend":"up"}', "model": "gpt-4.1-mini-2025-04-14",
        "usage": {"prompt_tokens": 24, "completion_tokens": 10, "total_tokens": 34,
                  "cached_input_tokens": 8, "reasoning_output_tokens": 2},
    }


@pytest.mark.asyncio
async def test_openai_stream_emits_only_answer_and_provider_terminal(upstream):
    requests = upstream(lambda _: _events(
        {"type": "response.output_text.delta", "delta": "东方"},
        {"type": "response.reasoning_summary_text.delta", "delta": "private"},
        {"type": "response.output_text.delta", "delta": "市场"},
        {"type": "response.completed", "response": {
            "status": "completed", "model": "gpt-5-mini", "usage": {
                "input_tokens": 12, "output_tokens": 5, "total_tokens": 17,
            },
        }},
    ))
    result = [item async for item in providers.stream(
        "openai", **_args("gpt-5-mini", {"reasoningEffort": "low"}),
    )]

    payload = json.loads(requests[0].content)
    assert payload["reasoning"] == {"effort": "low"}
    assert payload["max_output_tokens"] == 4096
    assert result == [
        {"delta": "东方"}, {"delta": "市场"},
        {"done": True, "model": "gpt-5-mini", "usage": {
            "prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
        }},
    ]


@pytest.mark.asyncio
async def test_deepseek_stream_keeps_usage_from_final_choice_chunk(upstream):
    requests = upstream(lambda _: _events(
        {"model": "deepseek-flash", "choices": [{"delta": {"reasoning_content": "hidden"}}]},
        {"model": "deepseek-flash", "choices": [{"delta": {"content": "回答"}}]},
        {"model": "deepseek-flash", "choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14,
                   "prompt_cache_hit_tokens": 6}},
        "[DONE]",
    ))
    result = [item async for item in providers.stream(
        "deepseek", **_args("deepseek-flash", {"maxOutputTokens": 128, "reasoningEffort": "none"}),
    )]

    assert str(requests[0].url) == "https://api.deepseek.com/chat/completions"
    payload = json.loads(requests[0].content)
    assert payload["max_tokens"] == 128
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["stream_options"] == {"include_usage": True}
    assert result == [{"delta": "回答"}, {
        "done": True, "model": "deepseek-flash",
        "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14, "cached_input_tokens": 6},
    }]


@pytest.mark.asyncio
async def test_deepseek_complete_preserves_missing_usage(upstream):
    requests = upstream(lambda _: httpx.Response(200, json={
        "model": "deepseek-flash",
        "choices": [{"finish_reason": "stop", "message": {"content": '{"trend":"flat"}'}}],
    }))

    result = await providers.complete("deepseek", **_args("deepseek-flash"), json_mode=True)

    assert result == {"content": '{"trend":"flat"}', "model": "deepseek-flash", "usage": None}
    payload = json.loads(requests[0].content)
    assert payload["max_tokens"] == 4096
    assert payload["response_format"] == {"type": "json_object"}
    assert "JSON" in payload["messages"][0]["content"]


@pytest.mark.asyncio
async def test_openai_stream_truncation_is_uncertain(upstream):
    upstream(lambda _: _events({"type": "response.output_text.delta", "delta": "部分"}))
    events = providers.stream("openai", **_args("gpt-4.1-mini"))

    assert await events.__anext__() == {"delta": "部分"}
    with pytest.raises(providers.ProviderError) as raised:
        await events.__anext__()
    assert raised.value.code == "AI_STREAM_INTERRUPTED"
    assert raised.value.uncertain is True


@pytest.mark.asyncio
async def test_explicit_incomplete_retains_model_and_tokens(upstream):
    upstream(lambda _: _events({
        "type": "response.incomplete", "response": {
            "status": "incomplete", "model": "gpt-4.1-mini",
            "usage": {"input_tokens": 24, "output_tokens": 32},
        },
    }))

    with pytest.raises(providers.ProviderError) as raised:
        async for _ in providers.stream("openai", **_args("gpt-4.1-mini")):
            pass
    assert raised.value.code == "AI_OUTPUT_INCOMPLETE"
    assert raised.value.uncertain is False
    assert raised.value.model == "gpt-4.1-mini"
    assert raised.value.usage == {"prompt_tokens": 24, "completion_tokens": 32, "total_tokens": 56}


@pytest.mark.asyncio
async def test_openai_unapproved_model_substitution_preserves_usage_as_error(upstream):
    upstream(lambda _: httpx.Response(200, json={
        "status": "completed",
        "model": "gpt-4.1-nano",
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "完成"},
        ]}],
        "usage": {"input_tokens": 12, "output_tokens": 5},
    }))

    with pytest.raises(providers.ProviderError) as raised:
        await providers.complete("openai", **_args("gpt-4.1-mini"))
    assert raised.value.code == "AI_MODEL_MISMATCH"
    assert raised.value.model == "gpt-4.1-nano"
    assert raised.value.usage == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}


@pytest.mark.asyncio
async def test_openai_stream_releases_upstream_when_caller_stops(upstream):
    class FragmentedStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            data = 'data: {"type":"response.output_text.delta","delta":"回答"}\n\n'.encode()
            yield data[:52]
            yield data[52:]
            pytest.fail("caller stopped before reading the next event")

        async def aclose(self):
            self.closed = True

    body = FragmentedStream()
    upstream(lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body))

    events = providers.stream("openai", **_args("gpt-4.1-mini"))
    assert await events.__anext__() == {"delta": "回答"}
    await events.aclose()
    assert body.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [
    (401, "AI_PROVIDER_AUTH_FAILED"), (429, "AI_RATE_LIMITED"), (503, "AI_PROVIDER_UNAVAILABLE"),
    (302, "AI_PROVIDER_UNAVAILABLE"),
])
async def test_provider_failures_are_sanitized_without_retry_or_redirect(upstream, status, code):
    requests = upstream(lambda _: httpx.Response(
        status, headers={"location": "https://example.invalid/credentials", "retry-after": "3"},
        json={"error": {"message": "fixture-credential and private prompt"}},
    ))

    with pytest.raises(providers.ProviderError) as raised:
        await providers.complete("openai", **_args("gpt-4.1-mini"))
    assert raised.value.code == code
    assert "fixture-credential" not in str(raised.value)
    assert "private prompt" not in str(raised.value)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_openai_probe_and_account_only_read_model_metadata(upstream):
    requests = upstream(lambda _: httpx.Response(200, json={"data": [
        {"id": "gpt-4.1-mini"}, {"id": "text-embedding-3-large"},
    ]}))

    result = await providers.probe("openai", credential="fixture-credential")
    snapshot = await providers.account("openai", credential="fixture-credential")

    assert result == {"status": "READY", "models": [{"id": "gpt-4.1-mini", "label": "gpt-4.1-mini"}]}
    assert [(r.method, r.url.path) for r in requests] == [("GET", "/v1/models"), ("GET", "/v1/models")]
    assert snapshot["authStatus"] == "READY"
    assert snapshot["balanceStatus"] == "UNSUPPORTED"
    assert snapshot["balances"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("balance_status", [200, 503])
async def test_deepseek_balance_and_auth_have_independent_states(upstream, balance_status):
    def respond(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        return httpx.Response(balance_status, json={
            "is_available": True,
            "balance_infos": [
                {"currency": "CNY", "total_balance": "1.250", "granted_balance": "1.000", "topped_up_balance": "0.250"},
                {"currency": "USD", "total_balance": "0.00"},
            ],
        })

    requests = upstream(respond)
    result = await providers.account("deepseek", credential="fixture-credential")

    assert [(r.method, r.url.path) for r in requests] == [("GET", "/models"), ("GET", "/user/balance")]
    assert result["authStatus"] == "READY"
    if balance_status == 200:
        assert result["balanceStatus"] == "READY"
        assert [(item["currency"], item["total"]) for item in result["balances"]] == [
            ("CNY", "1.250"), ("USD", "0.00"),
        ]
    else:
        assert result["balanceStatus"] == "UNAVAILABLE"
        assert result["balances"] == []


@pytest.mark.parametrize(("provider", "model", "params"), [
    ("openai", "gpt-5-mini", {"temperature": 0.7}),
    ("openai", "gpt-4.1-mini", {"temperature": float("nan")}),
    ("openai", "gpt-4.1-mini", {"maxOutputTokens": True}),
    ("openai", "gpt-4.1-mini", {"baseUrl": "https://example.invalid"}),
    ("deepseek", "deepseek-flash", {"temperature": 0.7}),
    ("deepseek", "not-supported", {}),
])
def test_param_validation_rejects_unsafe_or_unsupported_parameters(provider, model, params):
    with pytest.raises(providers.ProviderError) as raised:
        providers.validate_params(provider, model, params)
    assert raised.value.code in {"AI_PARAMS_INVALID", "AI_CAPABILITY_UNSUPPORTED"}


def test_catalog_exposes_distinct_model_capabilities():
    supported = {entry["providerCode"]: entry for entry in providers.catalog()["providers"]}

    assert sorted(supported) == ["deepseek", "openai"]
    models = {entry["id"]: entry for entry in supported["openai"]["models"]}
    parameters = {model: {p["name"] for p in entry["parameters"]} for model, entry in models.items()}
    assert "temperature" in parameters["gpt-4.1-mini"]
    assert "temperature" not in parameters["gpt-5-mini"]
    assert "reasoningEffort" in parameters["gpt-5-mini"]
