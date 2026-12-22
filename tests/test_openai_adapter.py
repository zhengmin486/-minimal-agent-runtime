import pytest

from app.llm.openai_compatible import (
    LLMConfigurationError,
    OpenAICompatibleClient,
    normalize_endpoint,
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


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeHTTPClient:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def post(self, *args, **kwargs):
        return FakeResponse(self.payload)


def test_adapter_parses_model_requested_tool_call(monkeypatch):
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
                                "arguments": '{"expression": "1 + 1"}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    monkeypatch.setattr(
        "app.llm.openai_compatible.httpx.Client",
        lambda **kwargs: FakeHTTPClient(payload),
    )
    client = OpenAICompatibleClient(
        base_url="https://example.invalid/v1",
        api_key="test-key",
        model="test-model",
    )

    turn = client.complete(messages=[], tools=[])

    assert turn.tool_calls[0].id == "call-1"
    assert turn.tool_calls[0].name == "calculator"
    assert turn.tool_calls[0].arguments == {"expression": "1 + 1"}


def test_adapter_rejects_non_object_tool_arguments(monkeypatch):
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
                                "arguments": '["not", "an", "object"]',
                            },
                        }
                    ],
                }
            }
        ]
    }
    monkeypatch.setattr(
        "app.llm.openai_compatible.httpx.Client",
        lambda **kwargs: FakeHTTPClient(payload),
    )
    client = OpenAICompatibleClient(
        base_url="https://example.invalid/v1",
        api_key="test-key",
        model="test-model",
    )

    from app.llm.openai_compatible import LLMRequestError

    with pytest.raises(LLMRequestError, match="tool arguments"):
        client.complete(messages=[], tools=[])
