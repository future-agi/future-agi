"""Server-selected row scopes and durable generation-input fingerprints.

A fingerprint is a digest of what one row's generation consumed: the column's
execution settings plus the row's referenced input cells. A Run Prompt edit
saved with scope "changed" re-runs only rows whose current fingerprint differs
from the one stored when their output was written, so unchanged rows are not
called (or billed) again.

No snapshot means the output predates input tracking, so "changed" includes it.
Snapshots contain only digests, never copies of prompt content or credentials.
"""

import hashlib
import json
import re

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.generated_input_snapshot import GeneratedInputSnapshot

RERUN_SCOPES = ("all", "changed", "failed")

# Prompt settings the runner never reads. Derived variables are extracted from
# generated outputs after rows are selected; the others are model-picker display
# values. Hashing them would mark unchanged rows as changed.
NON_EXECUTION_PROMPT_SETTINGS = frozenset(
    {"derived_variables", "logoUrl", "isAvailable"}
)

FAILED_CELL_STATUSES = (CellStatus.ERROR.value, "fail", "failed")


def generation_config(column):
    """Return the execution settings that decide a row's generated output."""
    if column.source == SourceChoices.RUN_PROMPT.value:
        from model_hub.models.run_prompt import RunPrompter

        prompt = RunPrompter.objects.get(
            id=column.source_id, dataset_id=column.dataset_id
        )
        fields = (
            "model",
            "messages",
            "temperature",
            "frequency_penalty",
            "presence_penalty",
            "max_tokens",
            "top_p",
            "response_format",
            "tool_choice",
            "output_format",
            "run_prompt_config",
        )
        config = {field: getattr(prompt, field) for field in fields}
        config["run_prompt_config"] = {
            key: value
            for key, value in (prompt.run_prompt_config or {}).items()
            if key not in NON_EXECUTION_PROMPT_SETTINGS
        }
        config["tools"] = sorted(
            str(pk) for pk in prompt.tools.values_list("pk", flat=True)
        )
        return config
    return {
        key: value
        for key, value in (column.metadata or {}).items()
        if key != "concurrency"
    }


def input_fingerprints(column, row_ids=None):
    """Hash inputs before execution; never infer changes from bulk-write timestamps."""
    rows = Row.objects.filter(dataset_id=column.dataset_id, deleted=False)
    if row_ids is not None:
        rows = rows.filter(id__in=row_ids)
    values = {str(pk): [] for pk in rows.values_list("id", flat=True)}
    config = generation_config(column)
    columns = Column.objects.filter(
        dataset_id=column.dataset_id, deleted=False
    ).exclude(id=column.id)
    if config.get("column_id"):
        columns = columns.filter(id=config["column_id"])
    else:
        # UUID references also occur outside templates (conditional branch inputs).
        # Named inputs may use Jinja expressions, mustache sections or f-strings.
        # Keep non-ASCII names readable so they match their template references.
        text = json.dumps(config, sort_keys=True, default=str, ensure_ascii=False)
        templates = " ".join(re.findall(r"\{[^}]+\}", text))
        dependencies = [
            str(pk)
            for pk, name in columns.values_list("id", "name")
            if str(pk) in text
            or str(pk).replace("-", "_") in text
            or re.search(
                r"(?<![\w])" + re.escape(name.split(".")[0]) + r"(?![\w])", templates
            )
        ]
        columns = columns.filter(id__in=dependencies)
    inputs = (
        Cell.objects.filter(
            dataset_id=column.dataset_id,
            row_id__in=values,
            row__deleted=False,
            column__in=columns,
            deleted=False,
        )
        .order_by("column_id", "id")
        .values_list("row_id", "column_id", "value")
    )
    for row_id, column_id, value in inputs:
        values[str(row_id)].append([str(column_id), value])
    return {
        row_id: "sha256:"
        + hashlib.sha256(
            json.dumps(
                [config, inputs], sort_keys=True, separators=(",", ":"), default=str
            ).encode()
        ).hexdigest()
        for row_id, inputs in values.items()
    }


def selected_rows(column, scope):
    """Return the ids of the live rows a rerun with ``scope`` must regenerate."""
    rows = Row.objects.filter(dataset_id=column.dataset_id, deleted=False).order_by(
        "order", "id"
    )
    if scope == "failed":
        return list(
            map(
                str,
                rows.filter(
                    id__in=Cell.objects.filter(
                        dataset_id=column.dataset_id,
                        column=column,
                        deleted=False,
                        status__in=FAILED_CELL_STATUSES,
                    ).values("row_id")
                ).values_list("id", flat=True),
            )
        )
    if scope == "changed":
        current = input_fingerprints(column)
        previous = {
            str(row): value
            for row, value in GeneratedInputSnapshot.objects.filter(
                column=column,
                row__dataset_id=column.dataset_id,
                row__deleted=False,
            ).values_list("row_id", "fingerprint")
        }
        return [
            str(pk)
            for pk in rows.values_list("id", flat=True)
            if previous.get(str(pk)) != current[str(pk)]
        ]
    return list(map(str, rows.values_list("id", flat=True)))


def unfinished_rows(column):
    """Return live rows whose output cell is still waiting for a result.

    An edit supersedes the run in progress, so a partial rerun must take over
    the cells that run had not finished; otherwise they stay RUNNING.
    """
    return list(
        map(
            str,
            Cell.objects.filter(
                dataset_id=column.dataset_id,
                column=column,
                row__deleted=False,
                deleted=False,
                status__in=[CellStatus.RUNNING.value, StatusType.RUNNING.value],
            )
            .values_list("row_id", flat=True)
            .distinct(),
        )
    )


def save_fingerprints(column, fingerprints):
    """Record the inputs of outputs that were actually written."""
    # An interrupted worker must not acknowledge inputs it never produced output for.
    completed = set(
        map(
            str,
            Cell.objects.filter(
                column=column,
                dataset_id=column.dataset_id,
                row__dataset_id=column.dataset_id,
                row__deleted=False,
                row_id__in=fingerprints,
                deleted=False,
            )
            .exclude(status__in=[CellStatus.RUNNING.value, StatusType.RUNNING.value])
            .values_list("row_id", flat=True),
        )
    )
    GeneratedInputSnapshot.objects.bulk_create(
        [
            GeneratedInputSnapshot(
                column=column, row_id=row_id, fingerprint=fingerprint
            )
            for row_id, fingerprint in fingerprints.items()
            if row_id in completed
        ],
        update_conflicts=True,
        unique_fields=["column", "row"],
        update_fields=["fingerprint"],
    )
