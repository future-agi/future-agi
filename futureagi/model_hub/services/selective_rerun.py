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

from django.db.models import Exists, OuterRef, Q

from model_hub.models.choices import CellStatus, StatusType
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.generated_input_snapshot import GeneratedInputSnapshot
from model_hub.models.run_prompt import RunPrompter

# Prompt settings the runner never reads: derived variables are extracted from
# finished outputs, and the rest is the model list row the picker copies in (the
# model itself is hashed from the prompt). The create form saves the whole row,
# the edit form rebuilds a few keys of it, and prices or availability move, so
# hashing them would mark unchanged rows as changed.
NON_EXECUTION_PROMPT_SETTINGS = frozenset(
    {
        "derived_variables",
        "best_for",
        "credentialMode",
        "credential_mode",
        "cutoff",
        "isAvailable",
        "is_available",
        "label",
        "latency",
        "logoUrl",
        "logo_url",
        "mode",
        "modelName",
        "model_name",
        "model_type",
        "payer",
        "pricing",
        "provider",
        "providers",
        "rate_limits",
        "type",
        "use_case",
        "value",
    }
)

# The runner reads these from the prompt, then from its run_prompt_config.
PROMPT_OR_CONFIG_SETTINGS = (
    "temperature",
    "frequency_penalty",
    "presence_penalty",
    "top_p",
    "response_format",
)

# Jinja and mustache tags, then f-string fields.
TEMPLATE_TAGS = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{[^{}]+\}", re.DOTALL)

FAILED_CELL_STATUSES = (CellStatus.ERROR.value, "fail", "failed")

# Rows hashed per query, so a large dataset is never read in one statement.
FINGERPRINT_BATCH_SIZE = 1000


def generation_config(column):
    """Return the execution settings that decide a Run Prompt row's output."""
    prompt = RunPrompter.objects.get(id=column.source_id, dataset_id=column.dataset_id)
    settings = prompt.run_prompt_config or {}
    config: dict[str, object] = {
        "model": prompt.model,
        "messages": prompt.messages,
        "tool_choice": prompt.tool_choice,
        "output_format": prompt.output_format,
        "tools": sorted(
            json.dumps(tool.as_openai_tool(), sort_keys=True, default=str)
            for tool in prompt.tools.all()
        ),
        # An unset key and an empty one send the same request.
        "run_prompt_config": {
            key: value
            for key, value in settings.items()
            if key not in NON_EXECUTION_PROMPT_SETTINGS
            and key not in PROMPT_OR_CONFIG_SETTINGS
            and value not in (None, "")
        },
    }
    for name in PROMPT_OR_CONFIG_SETTINGS:
        value = getattr(prompt, name)
        value = settings.get(name) if value is None else value
        # A saved 1 is read back from the prompt's float column as 1.0.
        config[name] = float(value) if isinstance(value, int) else value
    return config


def _strings(value):
    """Yield every string inside a JSON value as written, without escapes."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _referenced_columns(column, messages):
    """Return the ids of the columns the prompt's templates can read."""
    text = "\n".join(_strings(messages))
    templates = " ".join(TEMPLATE_TAGS.findall(text))
    return [
        pk
        for pk, name in Column.objects.filter(
            dataset_id=column.dataset_id, deleted=False
        )
        .exclude(id=column.id)
        .values_list("id", "name")
        if str(pk) in text
        or str(pk).replace("-", "_") in text
        or re.search(r"(?<!\w)" + re.escape(name.split(".")[0]) + r"(?!\w)", templates)
    ]


def input_fingerprints(column, row_ids):
    """Hash inputs before execution; never infer changes from bulk-write timestamps."""
    config = generation_config(column)
    inputs: dict[str, list[list[object]]] = {str(row_id): [] for row_id in row_ids}
    cells = (
        Cell.objects.filter(
            dataset_id=column.dataset_id,
            row_id__in=list(inputs),
            column_id__in=_referenced_columns(column, config["messages"]),
            deleted=False,
        )
        .order_by("column_id", "id")
        .values_list("row_id", "column_id", "column__data_type", "value")
    )
    for row_id, column_id, data_type, value in cells:
        inputs[str(row_id)].append([str(column_id), data_type, value])
    return {
        row_id: "sha256:"
        + hashlib.sha256(
            json.dumps(
                [config, row_inputs],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        for row_id, row_inputs in inputs.items()
    }


def _changed_rows(column, row_ids):
    """Return the rows whose inputs differ from those of their stored output."""
    changed = []
    for start in range(0, len(row_ids), FINGERPRINT_BATCH_SIZE):
        batch = row_ids[start : start + FINGERPRINT_BATCH_SIZE]
        previous = {
            str(row_id): fingerprint
            for row_id, fingerprint in GeneratedInputSnapshot.objects.filter(
                column=column, row_id__in=batch
            ).values_list("row_id", "fingerprint")
        }
        current = input_fingerprints(column, batch)
        changed += [
            row_id for row_id in batch if previous.get(row_id) != current[row_id]
        ]
    return changed


def selected_rows(column, scope):
    """Return the ids of the live rows a rerun with ``scope`` must regenerate."""
    rows = Row.objects.filter(dataset_id=column.dataset_id, deleted=False).order_by(
        "order", "id"
    )
    if scope == "failed":
        rows = rows.filter(
            id__in=Cell.objects.filter(
                dataset_id=column.dataset_id,
                column=column,
                deleted=False,
                status__in=FAILED_CELL_STATUSES,
            ).values("row_id")
        )
    row_ids = [str(pk) for pk in rows.values_list("id", flat=True)]
    return _changed_rows(column, row_ids) if scope == "changed" else row_ids


def unfinished_rows(column, prompt):
    """Return live rows still waiting for a result from ``prompt``'s last run.

    An edit supersedes the run in progress, so a partial rerun must take over
    the rows that run had not finished. A running prompt creates output cells
    as rows finish, so while it runs a row without a value is unfinished too.
    Call this before the edit resets the prompt's queued rows.
    """
    rows = Row.objects.filter(dataset_id=column.dataset_id, deleted=False)
    cells = Cell.objects.filter(
        dataset_id=column.dataset_id,
        column=column,
        row_id=OuterRef("id"),
        deleted=False,
    )
    unfinished = Q(
        Exists(
            cells.filter(
                status__in=[CellStatus.RUNNING.value, StatusType.RUNNING.value]
            )
        )
    )
    if prompt.status == StatusType.RUNNING.value:
        pending = Q(Exists(cells.filter(value__isnull=True))) | ~Q(Exists(cells))
        if prompt.queued_row_ids is not None:
            pending &= Q(id__in=prompt.queued_row_ids)
        unfinished |= pending
    return [
        str(pk)
        for pk in rows.filter(unfinished)
        .order_by("order", "id")
        .values_list("id", flat=True)
    ]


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
