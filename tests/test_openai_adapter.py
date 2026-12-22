from __future__ import annotations

import httpx
import pytest

from app.llm.base import LLMConfigurationError, LLMRequestError
from app.llm.openai_compatible import (
    OpenAICompatibleClient,
    normalize_endpoint,
    parse_chat_completion,
    redact_sensitive,
)


def test_adapter_requires_api_key():
    client = OpenAICompatibleClient(
        base_url="https://example.invalid/v1",
        api_key="",
        model="test-model",
    )

    with pytest.raises(LLMConfigurationError):
        client.complete(messages=[], tools=[])


def test_endpoint_normalization_and_loopback_http_exception():
    assert normalize_endpoint("https://api.example.com/v1") == (
        "https://api.example.com/v1/chat/completions"
    )
    assert normalize_endpoint("http://127.0.0.1:9000/v1") == (
        "http://127.0.0.1:9000/v1/chat/completions"
    )
    assert normalize_endpoint(
        "https://api.example.com/v1/chat/completions"
    ) == "https://api.example.com/v1/chat/completions"


def test_endpoint_rejects_insecure_remote_http_and_embedded_credentials():
    with pytest.raises(LLMConfigurationError, match="Plain HTTP"):
        normalize_endpoint("http://api.example.com/v1")
    with pytest.raises(LLMConfigurationError, match="credentials"):
        normalize_endpoint("https://user:password@example.com/v1")


def test_redaction_hides_configured_and_common_api_keys():
    text = redact_sensitive(
        "configured=secret-value leaked=sk-1234567890123456",
        "secret-value",
    )
    assert "secret-value" not in text
    assert "sk-1234567890123456" not in text
    assert "***" in text


def test_parse_chat_completion_reads_content_reasoning_and_tool_calls():
    payload = {
        "choices": [
            {
                "message": {
                    "content": "Let me calculate.",
                    "reasoning_content": "The user wants arithmetic.",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "calculator",
                                "arguments": '{"expression": "1 + 1"}',
                            },
                        }
                    ],
                }
            }
        ]
    }

    turn = parse_chat_completion(payload)

    assert turn.content == "Let me calculate."
    assert turn.reasoning == "The user wants arithmetic."
    call = turn.tool_calls[0]
    assert call.id == "call-1"
    assert call.name == "calculator"
    assert call.arguments == {"expression": "1 + 1"}
    assert call.argument_error is None
    assert call.raw_arguments == '{"expression": "1 + 1"}'


def test_parse_chat_completion_accepts_content_blocks():
    payload = {
        "choices": [
            {
                "message": {
                    "content": [
                        {"type": "text", "text": "hello "},
                        {"type": "text", "text": "world"},
                    ]
                }
            }
        ]
    }

    turn = parse_chat_completion(payload)

    assert turn.content == "hello world"


def test_parse_chat_completion_keeps_malformed_arguments_as_error():
    payload = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "calculator",
                                "arguments": '{"expression": ',
                            },
                        }
                    ],
                }
            }
        ]
    }

    call = parse_chat_completion(payload).tool_calls[0]

    assert call.arguments == {}
    assert call.argument_error
    assert "Invalid JSON arguments" in call.argument_error
    assert call.raw_arguments == '{"expression": '


def test_parse_chat_completion_keeps_non_object_arguments_as_error():
    payload = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "calculator",
                                "arguments": '["not", "an", "object"]',
                            },
                        }
                    ]
                }
            }
        ]
    }

    call = parse_chat_completion(payload).tool_calls[0]

    assert call.arguments == {}
    assert call.argument_error == "Tool arguments must be a JSON object"


def test_parse_chat_completion_rejects_unexpected_shape():
    with pytest.raises(LLMRequestError, match="Unexpected LLM response format"):
        parse_chat_completion({"choices": []})
    with pytest.raises(LLMRequestError, match="Unexpected LLM response format"):
        parse_chat_completion({"choices": [{"message": {"tool_calls": "nope"}}]})


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request(
                "POST",
                "https://example.invalid/v1/chat/completions",
            )
            response = httpx.Response(
                self.status_code,
                request=request,
                text=self.text,
            )
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=request,
                response=response,
            )

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeHTTPClient:
    def __init__(self, responses, calls=None):
        # Share the lists with the test so retries pop the next response and
        # every attempt is recorded in one place.
        self.responses = responses
        self.calls = calls if calls is not None else []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def post(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def install_fake_http(monkeypatch, responses):
    calls = []
    holder = {"calls": calls}

    def factory(**kwargs):
        client = FakeHTTPClient(responses, calls)
        holder["client"] = client
        return client

    monkeypatch.setattr("app.llm.openai_compatible.httpx.Client", factory)
    return holder


def make_client(**overrides):
    options = {
        "base_url": "https://example.invalid/v1",
        "api_key": "test-key",
        "model": "test-model",
        "max_retries": 2,
        "backoff_seconds": 0,
    }
    options.update(overrides)
    return OpenAICompatibleClient(**options)


def test_client_completes_and_sends_tool_schemas(monkeypatch):
    payload = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "reasoning_content": "need arithmetic",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "calculator",
                                "arguments": '{"expression": "1 + 1"}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    holder = install_fake_http(monkeypatch, [FakeResponse(payload=payload)])
    client = make_client()

    turn = client.complete(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "calculator"}}],
    )

    assert turn.reasoning == "need arithmetic"
    assert turn.tool_calls[0].arguments == {"expression": "1 + 1"}
    sent = holder["calls"][0]["kwargs"]["json"]
    assert sent["tool_choice"] == "auto"
    assert sent["tools"][0]["function"]["name"] == "calculator"


def test_client_retries_retryable_status_then_succeeds(monkeypatch):
    ok_payload = {"choices": [{"message": {"content": "ok"}}]}
    responses = [
        FakeResponse(status_code=429, text="rate limited"),
        FakeResponse(payload=ok_payload),
    ]
    holder = install_fake_http(monkeypatch, responses)
    client = make_client()

    turn = client.complete(messages=[], tools=[])

    assert turn.content == "ok"
    assert len(holder["calls"]) == 2


def test_client_does_not_retry_non_retryable_status_and_redacts(monkeypatch):
    responses = [
        FakeResponse(status_code=401, text="bad key sk-1234567890123456"),
    ]
    holder = install_fake_http(monkeypatch, responses)
    client = make_client(max_retries=3)

    with pytest.raises(LLMRequestError, match="HTTP 401") as excinfo:
        client.complete(messages=[], tools=[])

    assert len(holder["calls"]) == 1
    assert excinfo.value.status_code == 401
    assert "sk-1234567890123456" not in str(excinfo.value)


def test_client_gives_up_after_retries(monkeypatch):
    responses = [
        FakeResponse(status_code=503, text="unavailable") for _ in range(3)
    ]
    holder = install_fake_http(monkeypatch, responses)
    client = make_client(max_retries=2)

    with pytest.raises(LLMRequestError, match="HTTP 503"):
        client.complete(messages=[], tools=[])

    assert len(holder["calls"]) == 3


def test_client_retries_transport_errors(monkeypatch):
    ok_payload = {"choices": [{"message": {"content": "recovered"}}]}
    responses = [
        httpx.ConnectError("connection refused"),
        FakeResponse(payload=ok_payload),
    ]
    install_fake_http(monkeypatch, responses)
    client = make_client()

    turn = client.complete(messages=[], tools=[])

    assert turn.content == "recovered"


def test_client_reports_invalid_json(monkeypatch):
    install_fake_http(monkeypatch, [FakeResponse(payload=ValueError("not json"))])
    client = make_client()

    with pytest.raises(LLMRequestError, match="invalid JSON"):
        client.complete(messages=[], tools=[])
