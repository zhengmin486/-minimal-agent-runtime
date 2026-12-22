from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.agent.models import AssistantTurn, ToolCall
from app.llm.base import LLMConfigurationError, LLMRequestError


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}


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


def _extract_content(raw_content: Any) -> str | None:
    if raw_content is None:
        return None
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for part in raw_content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return str(raw_content)


def _extract_reasoning(raw_message: dict[str, Any]) -> str | None:
    # DeepSeek/Qwen style providers use reasoning_content; some compatible
    # gateways use reasoning. Both are treated as the model's thinking trace.
    for key in ("reasoning_content", "reasoning"):
        value = raw_message.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _parse_tool_call(raw_call: Any, index: int) -> ToolCall:
    """Normalize one tool call; malformed arguments are kept as an error.

    A broken argument payload is not a transport failure: the runtime turns
    ``argument_error`` into a tool result so the model can see what went wrong
    and retry, instead of failing the whole turn.
    """
    if not isinstance(raw_call, dict):
        return ToolCall(
            id=f"call_{index}",
            name="",
            arguments={},
            argument_error="Tool call entry is not an object",
        )

    call_id = str(raw_call.get("id") or f"call_{index}")
    function = raw_call.get("function")
    if not isinstance(function, dict):
        function = {}
    name = str(function.get("name") or "")
    raw_arguments = function.get("arguments", "{}")

    argument_error: str | None = None
    if not name:
        argument_error = "Tool call is missing a function name"

    parsed: dict[str, Any] = {}
    if isinstance(raw_arguments, str):
        text = raw_arguments.strip()
        try:
            candidate = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            candidate = {}
            argument_error = argument_error or f"Invalid JSON arguments: {exc.msg}"
        if isinstance(candidate, dict):
            parsed = candidate
        else:
            argument_error = argument_error or "Tool arguments must be a JSON object"
        raw_text = raw_arguments
    elif isinstance(raw_arguments, dict):
        parsed = raw_arguments
        raw_text = json.dumps(raw_arguments, ensure_ascii=False, default=str)
    else:
        argument_error = argument_error or "Tool arguments must be a JSON object"
        raw_text = ""

    return ToolCall(
        id=call_id,
        name=name,
        arguments=parsed,
        argument_error=argument_error,
        raw_arguments=raw_text,
    )


def parse_chat_completion(data: Any) -> AssistantTurn:
    """Turn a chat-completions payload into a normalized AssistantTurn."""
    try:
        raw_message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMRequestError(f"Unexpected LLM response format: {exc}") from exc
    if not isinstance(raw_message, dict):
        raise LLMRequestError(
            "Unexpected LLM response format: message is not an object"
        )

    raw_tool_calls = raw_message.get("tool_calls")
    if raw_tool_calls is None:
        raw_tool_calls = []
    if not isinstance(raw_tool_calls, list):
        raise LLMRequestError(
            "Unexpected LLM response format: tool_calls is not a list"
        )

    return AssistantTurn(
        content=_extract_content(raw_message.get("content")),
        tool_calls=[
            _parse_tool_call(raw_call, index)
            for index, raw_call in enumerate(raw_tool_calls)
        ],
        reasoning=_extract_reasoning(raw_message),
    )


class OpenAICompatibleClient:
    """Small adapter for OpenAI-compatible /chat/completions endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 45.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self.endpoint = normalize_endpoint(base_url)
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds

    def _post(self, payload: dict[str, Any]) -> Any:
        attempts = self.max_retries + 1
        host = (urlsplit(self.endpoint).hostname or "").lower()
        for attempt in range(attempts):
            try:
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
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise LLMRequestError(
                            f"LLM provider returned invalid JSON: {exc}"
                        ) from exc
            except httpx.HTTPStatusError as exc:
                detail = redact_sensitive(exc.response.text[:500], self.api_key)
                error = LLMRequestError(
                    f"LLM provider returned HTTP {exc.response.status_code}: {detail}",
                    status_code=exc.response.status_code,
                )
                if (
                    exc.response.status_code not in _RETRYABLE_STATUS_CODES
                    or attempt == attempts - 1
                ):
                    raise error from exc
            except httpx.HTTPError as exc:
                detail = redact_sensitive(str(exc), self.api_key)
                error = LLMRequestError(f"LLM request failed: {detail}")
                if attempt == attempts - 1:
                    raise error from exc
            time.sleep(self.backoff_seconds * (2**attempt))
        raise LLMRequestError("LLM request failed after retries")  # pragma: no cover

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

        data = self._post(payload)
        return parse_chat_completion(data)
