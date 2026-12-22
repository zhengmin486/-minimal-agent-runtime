from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.agent.models import AssistantTurn, ToolCall


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class LLMConfigurationError(RuntimeError):
    pass


class LLMRequestError(RuntimeError):
    pass


def normalize_endpoint(base_url: str) -> str:
    """Validate provider URL and return a chat-completions endpoint.

    This extracts the URL safety boundary used by ACC's standalone runtime,
    without importing ACC's CLI or persistence kernel.
    """
    base = (base_url or "").strip()
    if not base:
        raise LLMConfigurationError("LLM_BASE_URL is empty")
    try:
        parts = urlsplit(base)
        hostname = parts.hostname
    except ValueError as exc:
        raise LLMConfigurationError(f"Invalid LLM_BASE_URL: {exc}") from exc

    if parts.scheme.lower() not in {"http", "https"} or not hostname:
        raise LLMConfigurationError("LLM_BASE_URL must be an absolute HTTP(S) URL")
    if parts.username or parts.password:
        raise LLMConfigurationError(
            "Do not embed credentials in LLM_BASE_URL; use LLM_API_KEY"
        )
    if parts.query or parts.fragment:
        raise LLMConfigurationError(
            "LLM_BASE_URL must not contain a query string or fragment"
        )
    if parts.scheme.lower() == "http" and hostname.lower() not in _LOOPBACK_HOSTS:
        raise LLMConfigurationError(
            "Plain HTTP is allowed only for localhost/loopback model endpoints"
        )

    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, "", ""))


def redact_sensitive(text: str, secret: str) -> str:
    """Redact the configured key and common sk- prefixed tokens."""
    result = str(text or "")
    if secret and len(secret) >= 3:
        result = result.replace(secret, "***")
    return re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "sk-***", result)


class OpenAICompatibleClient:
    """Small adapter for OpenAI-compatible /chat/completions endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 45.0,
    ) -> None:
        self.endpoint = normalize_endpoint(base_url)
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
            host = (urlsplit(self.endpoint).hostname or "").lower()
            with httpx.Client(
                timeout=self.timeout,
                trust_env=host not in _LOOPBACK_HOSTS,
            ) as client:
                response = client.post(
                    self.endpoint,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            detail = redact_sensitive(exc.response.text[:500], self.api_key)
            raise LLMRequestError(
                f"LLM provider returned HTTP {exc.response.status_code}: {detail}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            detail = redact_sensitive(str(exc), self.api_key)
            raise LLMRequestError(f"LLM request failed: {detail}") from exc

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
