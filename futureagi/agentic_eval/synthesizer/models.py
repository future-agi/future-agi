"""Data models for synthesized evaluation rows and pipeline results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SYNTHETIC_ROW_SOURCE = "synthetic"


@dataclass
class SynthesisRow:
    """Single synthesized row matching {input, expected, context, metadata}."""

    input: str
    expected: str | None = None
    context: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    source: str = SYNTHETIC_ROW_SOURCE

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this row."""
        return {
            "input": self.input,
            "expected": self.expected,
            "context": list(self.context),
            "metadata": dict(self.metadata),
            "source": self.source,
        }

    def to_dataset_row(
        self,
        *,
        input_column: str = "input",
        expected_column: str = "expected",
        context_column: str = "context",
    ) -> dict[str, Any]:
        """Convert into a dataset insertion payload carrying synthetic provenance."""
        cells: dict[str, Any] = {
            input_column: self.input,
            expected_column: self.expected,
            context_column: list(self.context),
        }
        return {
            "cells": cells,
            "source": self.source,
            "synthesis_metadata": dict(self.metadata),
        }


@dataclass
class SynthesisResult:
    """Output produced by running a SynthesisPipeline."""

    rows: list[SynthesisRow]
    source_type: str
    evolutions_applied: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.rows)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [row.to_dict() for row in self.rows]
