from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _int_setting(name: str, default: int, minimum: int) -> int:
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _float_setting(name: str, default: float, minimum: float) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    database_path: str
    max_tool_rounds: int
    max_context_messages: int
    max_context_tokens: int
    memory_top_k: int
    llm_max_retries: int
    llm_timeout: float
    workspace_root: str
    approval_ttl_seconds: int

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
            llm_api_key=os.getenv("LLM_API_KEY", ""),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
            database_path=os.getenv("DATABASE_PATH", "data/agent.db"),
            max_tool_rounds=_int_setting("MAX_TOOL_ROUNDS", 5, minimum=1),
            max_context_messages=_int_setting("MAX_CONTEXT_MESSAGES", 20, minimum=1),
            max_context_tokens=_int_setting("MAX_CONTEXT_TOKENS", 3000, minimum=100),
            memory_top_k=_int_setting("MEMORY_TOP_K", 3, minimum=1),
            llm_max_retries=_int_setting("LLM_MAX_RETRIES", 2, minimum=0),
            llm_timeout=_float_setting("LLM_TIMEOUT", 45.0, minimum=1.0),
            workspace_root=os.getenv("WORKSPACE_ROOT", "data/workspace"),
            approval_ttl_seconds=_int_setting("APPROVAL_TTL_SECONDS", 600, minimum=1),
        )
