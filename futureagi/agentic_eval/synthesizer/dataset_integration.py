"""Dataset integration helpers for inserting synthesized rows."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from agentic_eval.synthesizer.exceptions import DatasetIntegrationError
from agentic_eval.synthesizer.models import SynthesisResult


@runtime_checkable
class DatasetRowWriter(Protocol):
    """Persistence boundary for inserting synthesized rows into a dataset."""

    def insert_rows(
        self,
        dataset_id: str,
        rows: list[dict[str, Any]],
    ) -> int:
        """Persist dataset row payloads and return the number of rows inserted."""
        ...


def build_dataset_rows(
    result: SynthesisResult,
    *,
    input_column: str = "input",
    expected_column: str = "expected",
    context_column: str = "context",
) -> list[dict[str, Any]]:
    """Convert a SynthesisResult into dataset row payloads marked as synthetic."""
    return [
        row.to_dataset_row(
            input_column=input_column,
            expected_column=expected_column,
            context_column=context_column,
        )
        for row in result.rows
    ]


def insert_synthesized_rows(
    dataset_id: str,
    result: SynthesisResult,
    writer: DatasetRowWriter,
    *,
    input_column: str = "input",
    expected_column: str = "expected",
    context_column: str = "context",
) -> int:
    """Insert synthesized rows into a target dataset via the supplied writer."""
    cleaned_id = dataset_id.strip()
    if not cleaned_id:
        raise DatasetIntegrationError("dataset_id must not be blank")
    payloads = build_dataset_rows(
        result,
        input_column=input_column,
        expected_column=expected_column,
        context_column=context_column,
    )
    if not payloads:
        return 0
    try:
        return int(writer.insert_rows(cleaned_id, payloads))
    except DatasetIntegrationError:
        raise
    except Exception as exc:
        raise DatasetIntegrationError(
            f"Failed to insert synthesized rows into dataset '{cleaned_id}': {exc}"
        ) from exc
