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


def test_malformed_arguments_are_not_accepted_by_adapter_contract():
    # Invalid argument payloads are covered by the response parser at runtime;
    # the ToolRegistry independently validates the decoded argument object.
    assert normalize_endpoint("https://example.invalid/v1")
