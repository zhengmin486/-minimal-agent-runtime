from __future__ import annotations

import json
from typing import Any

import httpx

from app.agent.models import AssistantTurn, ToolCall


class LLMConfigurationError(RuntimeError):
    pass


class LLMRequestError(RuntimeError):
    pass


class OpenAICompatibleClient:
    """Small adapter for OpenAI-compatible /chat/completions endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 45.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AssistantTurn:
        if not self.api_key:
            raise LLMConfigurationError(
                "LLM_API_KEY is not configured; set it in the environment."
            )

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:500]
            raise LLMRequestError(
                f"LLM provider returned HTTP {exc.response.status_code}: {detail}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMRequestError(f"LLM request failed: {exc}") from exc

        try:
            raw_message = data["choices"][0]["message"]
            tool_calls: list[ToolCall] = []
            for raw_call in raw_message.get("tool_calls") or []:
                function = raw_call["function"]
                raw_arguments = function.get("arguments", "{}")
                arguments = (
                    json.loads(raw_arguments)
                    if isinstance(raw_arguments, str)
                    else raw_arguments
                )
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be a JSON object")
                tool_calls.append(
                    ToolCall(
                        id=str(raw_call["id"]),
                        name=str(function["name"]),
                        arguments=arguments,
                    )
                )

            content = raw_message.get("content")
            if content is not None and not isinstance(content, str):
                content = str(content)
            return AssistantTurn(content=content, tool_calls=tool_calls)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMRequestError(
                f"Unexpected LLM response format: {exc}"
            ) from exc
