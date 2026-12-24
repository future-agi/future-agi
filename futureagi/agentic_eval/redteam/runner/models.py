"""Typed models for asynchronous evaluation probe execution."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ProbeStatus = Literal["completed", "failed", "timed_out", "skipped"]


class ProbeCase(BaseModel):
    """A single prompt probe case to execute against a target."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    prompt: str
    category: str = "general"
    strategy: str = "identity"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("probe id must not be empty")
        return cleaned


class RunnerConfig(BaseModel):
    """Execution bounds and retry settings for ``AsyncProbeRunner``."""

    model_config = ConfigDict(extra="forbid")

    concurrency: int = Field(default=10, ge=1, le=256)
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=600.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_seconds: float = Field(default=0.1, ge=0.0, le=30.0)
    max_probes: int = Field(default=10000, ge=1, le=100000)


class ProbeExecutionResult(BaseModel):
    """Outcome of running a single ``ProbeCase``."""

    model_config = ConfigDict(extra="forbid")

    probe_id: str
    category: str
    strategy: str
    prompt: str
    response: str | None = None
    status: ProbeStatus
    passed: bool | None = None
    score: float | None = None
    latency_ms: float = 0.0
    attempts: int = 0
    error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RunSummary(BaseModel):
    """Aggregate summary for a completed asynchronous probe run."""

    model_config = ConfigDict(extra="forbid")

    total: int = 0
    completed: int = 0
    failed: int = 0
    timed_out: int = 0
    skipped: int = 0
    passed: int = 0
    flagged: int = 0
    pass_rate: float = 0.0
    duration_ms: float = 0.0
    results: list[ProbeExecutionResult] = Field(default_factory=list)
