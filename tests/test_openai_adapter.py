import pytest

from app.llm.openai_compatible import (
    LLMConfigurationError,
    OpenAICompatibleClient,
)


def test_adapter_requires_api_key():
    client = OpenAICompatibleClient(
        base_url="https://example.invalid/v1",
        api_key="",
        model="test-model",
    )

    with pytest.raises(LLMConfigurationError):
        client.complete(messages=[], tools=[])
