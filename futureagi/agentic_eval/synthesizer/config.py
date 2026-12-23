"""Pydantic configuration for test-data synthesis pipelines."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_SYNTHESIS_COUNT = 10_000


class SynthesisConfig(BaseModel):
    """Configuration controlling a synthesis run."""

    model_config = ConfigDict(extra="forbid")

    source_type: str = Field(..., min_length=1, max_length=64)
    source_config: dict[str, Any] = Field(default_factory=dict)
    evolutions: list[str] = Field(default_factory=list)
    count: int = Field(default=10, ge=1, le=MAX_SYNTHESIS_COUNT)
    persona: str | None = Field(default=None, max_length=256)
    language: str = Field(default="en", min_length=2, max_length=32)
    deduplicate: bool = True
    seed: int | None = None

    @field_validator("source_type")
    @classmethod
    def _normalize_source_type(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("source_type must not be blank")
        return cleaned

    @field_validator("language")
    @classmethod
    def _normalize_language(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("language must be at least 2 characters")
        return cleaned

    @field_validator("evolutions")
    @classmethod
    def _validate_evolutions(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                raise ValueError("evolution names must not be blank")
            normalized.append(cleaned)
        return normalized
