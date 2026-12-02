"""Typed worker bindings for native Temporal workloads."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from .contracts import Context


@dataclass(frozen=True)
class ActivityContext:
    context: Context | None
    workflow_id: str
    workflow_run_id: str
    idempotency_key: str
    response: Any = None


@dataclass(frozen=True)
class Replace:
    """Replace a field that ordinarily merges concurrent updates."""

    value: Any


@dataclass(frozen=True)
class Workload:
    """Bind activity implementations and the existing typed workload state."""

    kind: str
    state: type
    steps: Mapping[str, Callable]
    input: type | None = None
    output: type | None = None
    desk_timeout: timedelta = timedelta(minutes=30)
    revisions: int = 0
    verifiers: tuple[Any, ...] = field(default=(), repr=False)
    metadata: dict[str, Any] | None = None
