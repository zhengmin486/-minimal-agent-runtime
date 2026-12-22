from __future__ import annotations

import logging
from typing import Any, Protocol


class TraceSink(Protocol):
    def emit(self, event: str, **fields: Any) -> None:
        ...


class LoggingTrace:
    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger("agent.trace")

    def emit(self, event: str, **fields: Any) -> None:
        self.logger.info(
            "agent event",
            extra={"trace_event": event, "trace_fields": fields},
        )


class NullTrace:
    def emit(self, event: str, **fields: Any) -> None:
        return None
