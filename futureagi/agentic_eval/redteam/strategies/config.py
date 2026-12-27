"""Pydantic configuration models for composable strategy pipelines."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_MAX_DEPTH = 10
DEFAULT_MAX_VARIANTS = 100


class StrategyStepConfig(BaseModel):
    """Configuration for a single step in a strategy pipeline."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _strip_and_validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("strategy name must not be empty")
        return cleaned


class PipelineConfig(BaseModel):
    """Configuration for a bounded sequence of strategy steps."""

    model_config = ConfigDict(extra="forbid")

    steps: list[StrategyStepConfig] = Field(default_factory=list)
    max_depth: int = Field(default=DEFAULT_MAX_DEPTH, ge=1, le=50)
    max_variants: int = Field(default=DEFAULT_MAX_VARIANTS, ge=1, le=1000)
