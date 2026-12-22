"""Typed registry of compliance framework evaluation presets."""

from __future__ import annotations

import math
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _validate_threshold(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("fail_threshold must be a finite number in [0.0, 1.0].")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError("fail_threshold must be a finite number in [0.0, 1.0].")
    return numeric


class PresetCategory(BaseModel):
    """Single compliance evaluation category and its clause mappings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    description: str = ""
    clauses: tuple[str, ...] = ()
    eval_names: tuple[str, ...] = ()
    fail_threshold: float | None = None
    risk_tier: str = ""

    @field_validator("id", "name")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must be a non-empty string.")
        return cleaned

    @field_validator("clauses", "eval_names", mode="before")
    @classmethod
    def _normalize_string_tuple(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise ValueError("Expected a list of strings.")
        cleaned = tuple(str(item).strip() for item in value if str(item).strip())
        return cleaned

    @field_validator("fail_threshold", mode="before")
    @classmethod
    def _validate_optional_threshold(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _validate_threshold(value)


class CompliancePreset(BaseModel):
    """Schema-validated compliance framework preset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    version: str
    description: str = ""
    fail_threshold: float
    profiles: dict[str, float] = Field(default_factory=dict)
    categories: tuple[PresetCategory, ...]

    @field_validator("id", "name", "version")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must be a non-empty string.")
        return cleaned

    @field_validator("fail_threshold", mode="before")
    @classmethod
    def _validate_default_threshold(cls, value: Any) -> float:
        return _validate_threshold(value)

    @field_validator("profiles", mode="before")
    @classmethod
    def _validate_profiles(cls, value: Any) -> dict[str, float]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("profiles must be a mapping.")
        validated: dict[str, float] = {}
        for key, threshold in value.items():
            cleaned = str(key).strip()
            if not cleaned:
                raise ValueError("Profile name must be non-empty.")
            validated[cleaned] = _validate_threshold(threshold)
        return validated

    @model_validator(mode="after")
    def _validate_categories(self) -> CompliancePreset:
        if not self.categories:
            raise ValueError("CompliancePreset must define at least one category.")
        seen: set[str] = set()
        for category in self.categories:
            if category.id in seen:
                raise ValueError(
                    f"Duplicate category id {category.id!r} in preset {self.id!r}."
                )
            seen.add(category.id)
        return self

    def effective_threshold(
        self,
        category_id: str | None = None,
        profile: str | None = None,
    ) -> float:
        """Return the effective failure-rate threshold for a category/profile."""
        if category_id is not None:
            for category in self.categories:
                if category.id == category_id and category.fail_threshold is not None:
                    return category.fail_threshold
        if profile is not None:
            if profile not in self.profiles:
                raise KeyError(f"Unknown profile {profile!r} for preset {self.id!r}.")
            return self.profiles[profile]
        return self.fail_threshold


def load_presets(presets_dir: Path | None = None) -> dict[str, CompliancePreset]:
    """Load and validate all YAML compliance presets from ``presets_dir``."""
    directory = presets_dir or Path(__file__).resolve().parent
    loaded: dict[str, CompliancePreset] = {}
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(
                f"Compliance preset file {path.name!r} must contain a YAML mapping."
            )
        preset = CompliancePreset.model_validate(raw)
        if preset.id in loaded:
            raise ValueError(f"Duplicate compliance preset id {preset.id!r}.")
        loaded[preset.id] = preset
    return dict(sorted(loaded.items()))


PRESET_REGISTRY: MappingProxyType[str, CompliancePreset] = MappingProxyType(
    load_presets()
)


def get_preset(preset_id: str) -> CompliancePreset:
    """Return a registered compliance preset by id, raising KeyError if unknown."""
    key = preset_id.strip()
    if key not in PRESET_REGISTRY:
        raise KeyError(f"Unknown compliance preset: {preset_id!r}")
    return PRESET_REGISTRY[key]


def list_presets() -> list[CompliancePreset]:
    """Return all registered compliance presets in deterministic id order."""
    return list(PRESET_REGISTRY.values())


def map_eval_to_clauses(
    eval_name: str,
    preset_id: str | None = None,
) -> dict[str, list[str]]:
    """Map an evaluation name to sorted framework clauses across presets."""
    target = eval_name.strip().lower()
    if not target:
        return {}
    presets = [get_preset(preset_id)] if preset_id is not None else list_presets()
    mapping: dict[str, list[str]] = {}
    for preset in presets:
        clauses: list[str] = []
        seen: set[str] = set()
        for category in preset.categories:
            normalized_evals = {name.lower() for name in category.eval_names}
            if target not in normalized_evals:
                continue
            for clause in category.clauses:
                if clause not in seen:
                    seen.add(clause)
                    clauses.append(clause)
        if clauses:
            mapping[preset.id] = clauses
    return mapping


__all__ = [
    "CompliancePreset",
    "PRESET_REGISTRY",
    "PresetCategory",
    "get_preset",
    "list_presets",
    "load_presets",
    "map_eval_to_clauses",
]
