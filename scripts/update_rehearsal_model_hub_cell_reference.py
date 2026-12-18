"""Synthetic dataset-cell history for the update rehearsal's source PostgreSQL.

Seeds a dedicated Dataset, typed Columns (manual/evaluation, prompt, api_call,
conditional across Completed/PartialCompleted/Failed/Running statuses),
ordered Rows, and Cells spanning normal pass, normal error, and legacy failed
``status='pass'`` cells carrying ``{"response_status": 400}`` as both JSON
strings and dicts alongside legacy error text.
"""

from __future__ import annotations

import time
from collections import Counter

MODEL_HUB_CELL_REFERENCE_MODELS = {("model_hub", "Cell"): "model_hub_cell"}
CHUNK_ROWS = 2500
COLUMNS_PER_DATASET = 10

# Reviewed field inventories on supported source releases and dev (no target-only fields).
DATASET_FIELDS = [
    "id",
    "created_at",
    "updated_at",
    "deleted",
    "deleted_at",
    "source",
    "name",
    "column_order",
    "organization",
    "workspace",
    "model_type",
    "column_config",
    "dataset_config",
    "synthetic_dataset_config",
    "eval_reasons",
    "eval_reason_last_updated",
    "eval_reason_status",
    "user",
]
COLUMN_FIELDS = [
    "id",
    "created_at",
    "updated_at",
    "deleted",
    "deleted_at",
    "name",
    "data_type",
    "dataset",
    "source",
    "source_id",
    "metadata",
    "status",
]
ROW_FIELDS = [
    "id",
    "created_at",
    "updated_at",
    "deleted",
    "deleted_at",
    "dataset",
    "order",
    "metadata",
]
CELL_FIELDS = [
    "id",
    "created_at",
    "updated_at",
    "deleted",
    "deleted_at",
    "dataset",
    "column",
    "row",
    "value",
    "value_infos",
    "feedback_info",
    "status",
    "column_metadata",
    "prompt_tokens",
    "completion_tokens",
    "response_time",
]

# Column specs (name, source, data_type, status):
# Covers mixed API/conditional columns plus standard eval/prompt/extract columns.
COLUMN_SPECS = (
    ("prompt_input", "run_prompt", "text", "Completed"),
    ("expected_answer", "evaluation", "json", "Completed"),
    ("api_enrichment_mixed", "api_call", "json", "Completed"),
    ("api_enrichment_all_legacy_fail", "api_call", "json", "Completed"),
    ("conditional_branch", "conditional", "json", "PartialCompleted"),
    ("api_running_job", "api_call", "json", "Running"),
    ("api_failed_job", "api_call", "json", "Failed"),
    ("structured_output", "extracted_json", "json", "Completed"),
    ("conditional_completed", "conditional", "json", "Completed"),
    ("eval_score", "evaluation", "float", "Completed"),
)

COHORTS = ("pass", "error", "legacy_fail_json_str", "legacy_fail_dict")


def cell_cohort(ordinal):
    col_idx = ordinal % COLUMNS_PER_DATASET
    row_idx = ordinal // COLUMNS_PER_DATASET
    if col_idx == 3:
        return "legacy_fail_json_str" if row_idx % 2 == 0 else "legacy_fail_dict"
    if col_idx in (2, 4, 8):
        mod = row_idx % 6
        if mod == 0:
            return "legacy_fail_json_str"
        if mod == 1:
            return "legacy_fail_dict"
        if mod == 2:
            return "error"
        return "pass"
    if col_idx == 6:
        return "error" if row_idx % 2 == 0 else "pass"
    return "error" if ordinal % 15 == 0 else "pass"


def model_hub_cell_reference_plan(rows):
    cycles, tail = divmod(rows, 60)
    per_cycle = Counter(cell_cohort(index) for index in range(60))
    plan = {name: per_cycle[name] * cycles for name in COHORTS}
    for ordinal in range(tail):
        plan[cell_cohort(ordinal)] += 1
    return plan


ROWS = (
    f"\nCHUNK_ROWS = {CHUNK_ROWS}\nCOLUMNS_PER_DATASET = {COLUMNS_PER_DATASET}\n"
    f"COLUMN_SPECS = {COLUMN_SPECS!r}\nCOHORTS = {COHORTS!r}\n"
    + """
import json
import uuid
from datetime import datetime, timedelta, timezone

LEGACY_FAIL_INFO = {"response_status": 400}
LEGACY_FAIL_JSON = json.dumps(LEGACY_FAIL_INFO)
LEGACY_ERROR_TEXTS = (
    "401 Client Error: Unauthorized for url: https://token:secret@api.example/v1/enrich",
    "HTTPSConnectionPool(host='internal.example', port=443): Read timed out.",
    "SSLError: CERTIFICATE_VERIFY_FAILED connecting to api.example",
    "The selected secret was not found.",
)

def exact_values(fields, values):
    return tuple(
        json.dumps(value, sort_keys=True, allow_nan=False)
        if f.get_internal_type() == "JSONField"
        else value
        for f, value in zip(fields, values)
    )

namespace = uuid.uuid5(
    uuid.NAMESPACE_URL, "futureagi-qualification-model-hub-cell:" + a["namespace"]
)
dataset_id = uuid.uuid5(namespace, "dataset")

def identity(kind, *parts):
    return uuid.uuid5(namespace, ":".join(str(part) for part in (kind,) + parts))

column_ids = [identity("column", idx) for idx in range(COLUMNS_PER_DATASET)]

def cell_cohort(ordinal):
    col_idx = ordinal % COLUMNS_PER_DATASET
    row_idx = ordinal // COLUMNS_PER_DATASET
    if col_idx == 3:
        return "legacy_fail_json_str" if row_idx % 2 == 0 else "legacy_fail_dict"
    if col_idx in (2, 4, 8):
        mod = row_idx % 6
        if mod == 0:
            return "legacy_fail_json_str"
        if mod == 1:
            return "legacy_fail_dict"
        if mod == 2:
            return "error"
        return "pass"
    if col_idx == 6:
        return "error" if row_idx % 2 == 0 else "pass"
    return "error" if ordinal % 15 == 0 else "pass"

def history(when):
    return dict(created_at=when, updated_at=when, deleted=False, deleted_at=None)

def roots():
    when = datetime(2025, 1, 1, tzinfo=timezone.utc)
    base = history(when)
    datasets = [
        dict(
            base,
            id=dataset_id,
            source="build",
            name="Qualification Dataset Cells " + namespace.hex[:12],
            column_order=[str(cid) for cid in column_ids],
            organization_id=uuid.UUID(a["organization_id"]),
            workspace_id=uuid.UUID(a["workspace_id"]),
            model_type="GenerativeLLM",
            column_config={"reference": True},
            dataset_config={"qualification_reference": "model_hub_cell"},
            synthetic_dataset_config={},
            eval_reasons=[],
            eval_reason_last_updated=None,
            eval_reason_status="pending",
            user_id=None,
        )
    ]
    columns = []
    for idx, (col_name, source, data_type, status) in enumerate(COLUMN_SPECS):
        columns.append(
            dict(
                base,
                id=column_ids[idx],
                name=col_name,
                data_type=data_type,
                dataset_id=dataset_id,
                source=source,
                source_id=f"ref-source-{idx}",
                metadata={"qualification_col": idx},
                status=status,
            )
        )
    return dict(Dataset=datasets, Column=columns)

def payloads(start, stop):
    when = datetime(2025, 1, 2, tzinfo=timezone.utc) + timedelta(
        hours=(start // CHUNK_ROWS) % 8760
    )
    base = history(when)
    rows = []
    cells = []
    seen_rows = set()
    for ordinal in range(start, stop):
        row_idx = ordinal // COLUMNS_PER_DATASET
        col_idx = ordinal % COLUMNS_PER_DATASET
        row_pk = identity("row", row_idx)
        if row_idx not in seen_rows:
            seen_rows.add(row_idx)
            rows.append(
                dict(
                    base,
                    id=row_pk,
                    dataset_id=dataset_id,
                    order=row_idx,
                    metadata={"qualification_row": row_idx},
                )
            )
        cohort = cell_cohort(ordinal)
        if cohort == "legacy_fail_json_str":
            status = "pass"
            value = LEGACY_ERROR_TEXTS[ordinal % len(LEGACY_ERROR_TEXTS)]
            value_infos = LEGACY_FAIL_JSON
            prompt_tokens, completion_tokens, response_time = None, None, None
        elif cohort == "legacy_fail_dict":
            status = "pass"
            value = LEGACY_ERROR_TEXTS[ordinal % len(LEGACY_ERROR_TEXTS)]
            value_infos = dict(LEGACY_FAIL_INFO)
            prompt_tokens, completion_tokens, response_time = None, None, None
        elif cohort == "error":
            status = "error"
            value = None
            value_infos = {
                "reason": "The API returned HTTP 429.",
                "error_code": "http_error",
                "response_status": 429,
            }
            prompt_tokens, completion_tokens, response_time = None, None, None
        else:
            status = "pass"
            value = f"Sample cell output {row_idx}:{col_idx}"
            value_infos = []
            prompt_tokens = 100 + (ordinal % 50)
            completion_tokens = 40 + (ordinal % 25)
            response_time = 0.25 + (ordinal % 10) * 0.05
        cells.append(
            dict(
                base,
                id=identity("cell", ordinal),
                dataset_id=dataset_id,
                column_id=column_ids[col_idx],
                row_id=row_pk,
                value=value,
                value_infos=value_infos,
                feedback_info={},
                status=status,
                column_metadata={},
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                response_time=response_time,
            )
        )
    return dict(Row=rows, Cell=cells)
"""
)

COMMON = (
    ROWS
    + """
from collections import Counter
from django.apps import apps
from django.db import connection, transaction

models = {
    name: apps.get_model("model_hub", name)
    for name in ("Dataset", "Column", "Row", "Cell")
}

def queryset(kind):
    return models[kind].all_objects.order_by()

def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind, objects, expected):
    fields = value_fields(kind)
    stored = queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list(
        "pk", *(f.attname for f in fields)
    )
    actual = {row[0]: exact_values(fields, row[1:]) for row in stored}
    assert actual == expected, "model_hub_cell_reference: incompatible existing " + kind

def instances(rows):
    return {kind: [models[kind](**row) for row in data] for kind, data in rows.items()}

def values(kind, objects):
    fields = value_fields(kind)
    return {
        o.pk: exact_values(fields, (getattr(o, f.attname) for f in fields))
        for o in objects
    }

def write_chunk(rows):
    children = instances(rows)
    with transaction.atomic():
        counts = [
            queryset(kind).filter(pk__in=[o.pk for o in objects]).count()
            for kind, objects in children.items()
        ]
        fresh = not any(counts)
        assert fresh or counts == [
            len(objects) for objects in children.values()
        ], "model_hub_cell_reference: partial atomic chunk"
        for kind, objects in children.items():
            expected = values(kind, objects)
            if fresh:
                queryset(kind).bulk_create(objects, batch_size=250)
                fixes = [
                    models[kind](
                        pk=row["id"],
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                    )
                    for row in rows[kind]
                ]
                queryset(kind).bulk_update(fixes, ["created_at", "updated_at"], batch_size=250)
            matching(kind, objects, expected)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")

def bounds():
    start, stop = a["start"], a["stop"]
    assert (
        type(start) is int and type(stop) is int and 0 <= start < stop <= a["rows"]
    ), "model_hub_cell_reference: invalid bounds"
    assert (
        start % CHUNK_ROWS == 0 and stop == min(start + CHUNK_ROWS, a["rows"])
    ), "model_hub_cell_reference: invalid chunk"
    return start, stop
"""
)

PREPARE = (
    COMMON
    + "\nDATASET_FIELDS = "
    + repr(DATASET_FIELDS)
    + "\nCOLUMN_FIELDS = "
    + repr(COLUMN_FIELDS)
    + "\nROW_FIELDS = "
    + repr(ROW_FIELDS)
    + "\nCELL_FIELDS = "
    + repr(CELL_FIELDS)
    + """
assert connection.vendor == "postgresql", "model_hub_cell_reference: PostgreSQL required"
tables = dict(
    Dataset="model_hub_dataset",
    Column="model_hub_column",
    Row="model_hub_row",
    Cell="model_hub_cell",
)
expected_fields = dict(
    Dataset=set(DATASET_FIELDS),
    Column=set(COLUMN_FIELDS),
    Row=set(ROW_FIELDS),
    Cell=set(CELL_FIELDS),
)
constraints = {}
with connection.cursor() as cursor:
    for kind, model in models.items():
        table = tables[kind]
        fields = model._meta.concrete_fields
        assert (
            model._meta.managed and model._meta.db_table == table
        ), "model_hub_cell_reference: table drift " + kind
        assert (
            model._meta.pk.name == "id"
            and model._meta.pk.get_internal_type() == "UUIDField"
        ), "model_hub_cell_reference: pk drift " + kind
        columns = {c.name for c in connection.introspection.get_table_description(cursor, table)}
        mapped = {f.column for f in fields}
        assert mapped <= columns, "model_hub_cell_reference: missing physical column " + kind
        assert (
            expected_fields[kind] <= {f.name for f in fields} and mapped == columns
        ), "model_hub_cell_reference: source inventory drift " + kind
        constraints[kind] = connection.introspection.get_constraints(cursor, table)
        assert model._meta.pk.column in {
            c for key in constraints[kind].values() if key["primary_key"] for c in key["columns"]
        }, "model_hub_cell_reference: physical pk drift " + kind

for fname, parent in (("column", "Column"), ("row", "Row"), ("dataset", "Dataset")):
    field = models["Cell"]._meta.get_field(fname)
    assert (
        field.many_to_one and field.db_constraint and field.remote_field.model == models[parent]
    ), "model_hub_cell_reference: relation drift " + fname
    assert any(
        c.get("foreign_key") == (tables[parent], field.target_field.column)
        and c["columns"] == [field.column]
        for c in constraints["Cell"].values()
    ), "model_hub_cell_reference: physical FK drift " + fname

assert {"pass", "error"} <= {
    value for value, _label in models["Cell"]._meta.get_field("status").flatchoices
}, "model_hub_cell_reference: cell status choice drift"
assert {"api_call", "conditional", "evaluation", "run_prompt", "extracted_json"} <= {
    value for value, _label in models["Column"]._meta.get_field("source").flatchoices
}, "model_hub_cell_reference: column source choice drift"

Workspace = apps.get_model("accounts", "Workspace")
assert Workspace.all_objects.filter(
    pk=a["workspace_id"],
    organization_id=a["organization_id"],
    deleted=False,
    is_active=True,
).exists(), "model_hub_cell_reference: source workspace mismatch"

instances(payloads(0, min(COLUMNS_PER_DATASET * 2, a["rows"])))
write_chunk(roots())
print(json.dumps(dict(ready=True)))
"""
)

CHUNK = (
    COMMON
    + """
print(json.dumps(dict(skipped=write_chunk(payloads(*bounds())))))
"""
)

VERIFY = (
    COMMON
    + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    chunk_rows = payloads(start, stop)
    children = instances(chunk_rows)
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    if start == 0:
        for kind, objects in instances(roots()).items():
            matching(kind, objects, values(kind, objects))
    stored_cells = queryset("Cell").filter(
        pk__in=[o.pk for o in children["Cell"]]
    ).values_list("status", "value_infos")
    cohorts = Counter()
    for status, raw_infos in stored_cells:
        if status == "error":
            cohorts["error"] += 1
        elif status == "pass" and isinstance(raw_infos, str):
            try:
                parsed = json.loads(raw_infos)
            except (ValueError, TypeError):
                parsed = None
            cohorts["legacy_fail_json_str" if parsed == LEGACY_FAIL_INFO else "pass"] += 1
        elif status == "pass" and raw_infos == LEGACY_FAIL_INFO:
            cohorts["legacy_fail_dict"] += 1
        elif status == "pass":
            cohorts["pass"] += 1
print(json.dumps(dict(cohorts={name: count for name, count in cohorts.items() if count})))
"""
)


def _requirement(producer):
    def require(ok):
        if not ok:
            raise producer.ManualRelease("high_volume_reference_unavailable")

    return require


def _verify(driver, arguments, *, prefix, require):
    totals = dict.fromkeys(COHORTS, 0)
    for start in range(0, arguments["rows"], CHUNK_ROWS):
        result = driver.app_python(
            prefix + VERIFY,
            dict(
                arguments,
                start=start,
                stop=min(start + CHUNK_ROWS, arguments["rows"]),
            ),
        )
        require(isinstance(result, dict) and isinstance(result.get("cohorts"), dict))
        for name, count in result["cohorts"].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
    require(totals == model_hub_cell_reference_plan(arguments["rows"]))
    return totals


def verify_model_hub_cell_reference(driver, *, prefix, producer):
    """Recheck a successfully seeded Cell fixture without changing any source row."""
    require = _requirement(producer)
    arguments = getattr(driver, "_model_hub_cell_reference", None)
    require(arguments is not None)
    return _verify(driver, arguments, prefix=prefix, require=require)


def seed_model_hub_cell_reference(driver, rows, *, prefix, producer):
    require = _requirement(producer)
    require(type(rows) is int and 100000 <= rows <= 100000000)
    namespaces = getattr(getattr(driver, "witnesses", None), "namespaces", None)
    require(isinstance(namespaces, dict))
    source = namespaces.get("source")
    require(isinstance(source, dict) and isinstance(source.get("headers"), dict))
    arguments = {
        "namespace": source.get("namespace"),
        "organization_id": source["headers"].get("X-Organization-Id"),
        "workspace_id": source["headers"].get("X-Workspace-Id"),
    }
    # Never forward credentials or the full headers to the product operation.
    require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
    arguments["rows"] = rows
    complete = getattr(driver, "_model_hub_cell_reference", None)
    if complete is not None:
        require(complete == arguments)
        verify_model_hub_cell_reference(driver, prefix=prefix, producer=producer)
        return
    require(driver.app_python(prefix + PREPARE, arguments) == {"ready": True})
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(
            prefix + CHUNK,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)),
        )
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get("skipped")) is bool)
    cohorts = _verify(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, "corpus", None) is not None:
        driver.corpus.setdefault("reference_seed_operations", []).append(
            {
                "table": MODEL_HUB_CELL_REFERENCE_MODELS[("model_hub", "Cell")],
                "operation": "model_hub_cell_reference_fixture",
                "version": 1,
                "requested_rows": rows,
                "chunks": len(chunk_seconds),
                "chunk_seconds": chunk_seconds,
                "counts": {"model_hub_cell": rows},
                "cohorts": cohorts,
            }
        )
    driver._model_hub_cell_reference = arguments
