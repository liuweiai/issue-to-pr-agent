"""Durable, deterministic dispatch limits and a common tool result protocol."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .core import AgentError, PolicyError


@dataclass(frozen=True)
class ControlPolicy:
    max_iterations: int = 24
    failure_limit: int = 3
    reflection_limit: int = 2
    deduplicate: bool = True

    def __post_init__(self):
        if not (1 <= self.max_iterations <= 100 and 1 <= self.failure_limit <= 5
                and 0 <= self.reflection_limit <= 2):
            raise PolicyError("invalid execution limits")


@dataclass(frozen=True)
class ToolError:
    error_type: str
    message: str
    retryable: bool = False
    retry_after: int | None = None

    def packet(self):
        return {"status": "failed", "error_type": self.error_type, "message": self.message,
                "retryable": self.retryable, "retry_after": self.retry_after}


@dataclass(frozen=True)
class ToolResult:
    value: Any = None
    error: ToolError | None = None


class ControlStop(AgentError):
    pass


def tool_error(exc):
    status = getattr(exc, "status", None)
    retry_after = getattr(exc, "retry_after", None)
    if status == 429:
        kind, retry = "RateLimited", True
    elif status in {401, 403}:
        kind, retry = "PermissionDenied", False
    elif isinstance(status, int) and status >= 500:
        kind, retry = "ServiceUnavailable", True
    elif status is not None:
        kind, retry = "UpstreamRejected", False
    elif isinstance(exc, TimeoutError):
        kind, retry = "Timeout", True
    elif isinstance(exc, PolicyError):
        kind, retry = "PolicyViolation", False
    elif isinstance(exc, (OSError, AgentError)):
        kind = getattr(exc, "error_type", "ToolUnavailable")
        retry = getattr(exc, "retryable", True)
    else:
        kind, retry = "UnexpectedToolError", False
    message = str(exc)[:800] if isinstance(exc, (AgentError, OSError)) else type(exc).__name__
    return ToolError(kind, message, retry, retry_after)


def queue_wait_ms(created):
    enqueued = datetime.fromisoformat(created)
    return max(0, round((datetime.now(timezone.utc) - enqueued).total_seconds() * 1000))


def trace_timing(spans):
    totals = {"queue_ms": 0, "model_ms": 0, "retrieval_ms": 0, "tool_ms": 0,
              "validation_ms": 0, "publication_ms": 0, "reflections": 0, "breakers": 0}
    categories = {"model": "model_ms", "search_repository": "retrieval_ms",
                  "pytest": "validation_ms", "issue_check": "validation_ms", "publish_pr": "publication_ms"}
    for span in spans:
        step = span["step"]
        if step == "queue":
            totals["queue_ms"] += span["data"]["wait_ms"]
        elif step == "tool.result":
            totals["tool_ms"] += span["duration_ms"]
            bucket = categories.get(span["data"]["tool"])
            if bucket:
                totals[bucket] += span["duration_ms"]
        elif step == "reflection":
            totals["reflections"] += 1
        elif step == "circuit_breaker":
            totals["breakers"] += 1
    return totals
