"""Execute production prompt-metric SQL against the Django PostgreSQL test database.

Only query definitions are loaded via AST. SQL, filter validation, and query execution
are production code; no SQL expressions are rewritten or mocked. Real application rows
are seeded through the ORM and rolled back by the `db` fixture.
"""

import __future__
import ast
from datetime import datetime, timezone
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest


BACKEND = Path(__file__).resolve().parents[2]
PROMPT_ID = uuid4()
OTHER_PROMPT_ID = uuid4()
VERSION_IDS = {
    name: uuid4()
    for name in ("mixed", "cheap", "unknown", "tokenless", "other-prompt")
}
# Keep the case names used by the assertions while exercising real UUID columns.
VERSION_NAMES = {str(version_id): name for name, version_id in VERSION_IDS.items()}


def _load_definitions(path, names, namespace, *, methods=None):
    tree = ast.parse(path.read_text(), filename=str(path))
    selected = []
    for node in tree.body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if name not in names:
            continue
        if isinstance(node, ast.ClassDef) and methods is not None and name in methods:
            node.body = [
                child for child in node.body
                if getattr(child, "name", None) in methods[name]
            ]
        selected.append(node)
    exec(
        compile(
            ast.Module(body=selected, type_ignores=[]),
            str(path),
            "exec",
            flags=__future__.annotations.compiler_flag,
        ),
        namespace,
    )


@pytest.fixture
def queries(monkeypatch):
    from enum import Enum

    sql = ModuleType("model_hub.utils.SQL_queries")
    _load_definitions(
        BACKEND / "model_hub/utils/SQL_queries.py",
        {"MODEL_COST_CALCULATION_SQL", "prompt_metrics_cte_base_query"},
        sql.__dict__,
    )
    # The old filter imports the shared rate table inside its method.
    monkeypatch.setitem(sys.modules, sql.__name__, sql)
    namespace = {"Enum": Enum, **sql.__dict__}
    _load_definitions(
        BACKEND / "tracer/utils/filters.py",
        {"ColType", "normalize_filter_item", "FilterEngine"},
        namespace,
        methods={
            "FilterEngine": {
                "_normalize_filter_params",
                "_validate_and_convert_filter_value",
                "get_sql_filter_conditions_for_cte_system_metrics",
                "get_sql_filter_conditions_for_cte_eval_metrics",
            }
        },
    )
    _load_definitions(
        BACKEND / "model_hub/queries/prompt/prompt_metrics.py",
        {
            "_PROMPT_METRIC_SYSTEM_FILTER_IDS",
            "_PROMPT_METRIC_NUMERIC_FILTER_IDS",
            "_PROMPT_METRIC_DATETIME_FILTER_IDS",
            "_PROMPT_METRIC_UUID_FILTER_IDS",
            "_PROMPT_METRIC_SYSTEM_SQL_EXPRESSIONS",
            "PROMPT_NUMERIC_FILTER_OPS",
            "PROMPT_AGGREGATE_TEXT_FILTER_OPS",
            "PROMPT_UUID_FILTER_OPS",
            "_prompt_metric_eval_filter_ids",
            "get_prompt_aggregate_filter_contract",
            "_validated_prompt_aggregate_filter",
            "_validate_prompt_metric_filters",
            "_prompt_metric_system_having",
            "fetch_prompt_metrics_query_sql_cte",
        },
        namespace,
    )
    namespace["logger"] = logging.getLogger(__name__)
    return namespace


@pytest.fixture
def postgres(db):
    """Use the real PostgreSQL tables inside Django's rolled-back test transaction."""
    from django.db import connection

    return connection


@pytest.fixture
def seeded_db(postgres, organization, workspace, user):
    from model_hub.models.ai_model import AIModel
    from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    project = Project.objects.create(
        name="Stored-cost prompt metrics",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="Stored-cost prompt metrics")
    label = PromptLabel.objects.create(
        name="production",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
    )
    prompt = PromptTemplate.objects.create(
        id=PROMPT_ID,
        name="prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_prompt = PromptTemplate.objects.create(
        id=OTHER_PROMPT_ID,
        name="other",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    versions = {
        name: PromptVersion.objects.create(
            id=version_id,
            original_template=other_prompt if name == "other-prompt" else prompt,
            template_version=name,
        )
        for name, version_id in VERSION_IDS.items()
    }
    spans = [
        # The custom stored price differs dramatically from the catalog fallback.
        ("mixed", "org/custom-model", 1000, 1000, 1.25),
        ("mixed", "gpt-4o", 2000, 2000, 0.25),
        ("mixed", "gpt-4o", 0, 0, 0.0),
        ("mixed", "gpt-4o", None, None, None),
        # Expensive by the old catalog but cheap by its reported cost.
        ("cheap", "gpt-4", 100000, 100000, 0.01),
        ("unknown", "gpt-4", 1000, 1000, None),
        ("tokenless", "org/custom-model", None, None, 0.3751236),
        ("other-prompt", "gpt-4", 1000, 1000, 100),
    ]
    span_ids = []
    for index, (version, model, prompt_tokens, completion_tokens, cost) in enumerate(spans):
        span = ObservationSpan.objects.create(
            id=f"{trace.id}-{index}",
            name=f"Stored-cost span {index}",
            observation_type="llm",
            project=project,
            trace=trace,
            prompt_version=versions[version],
            prompt_label=label,
            latency_ms=10,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost=cost,
        )
        span_ids.append(span.id)
    # auto_now_add overrides insert timestamps, so restore the original fixture date via ORM.
    created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    PromptVersion.objects.filter(id__in=VERSION_IDS.values()).update(created_at=created_at)
    ObservationSpan.objects.filter(id__in=span_ids).update(created_at=created_at)
    yield postgres


def _fetch(queries, db, filters=()):
    queries["connection"] = db
    return queries["fetch_prompt_metrics_query_sql_cte"](
        SimpleNamespace(id=PROMPT_ID), [], filters,
    )


def _cost_filter(operation, value):
    return [{
        "column_id": "avg_cost",
        "filter_config": {
            "filter_type": "number", "filter_op": operation, "filter_value": value,
        },
    }]


def test_prompt_average_uses_stored_cost_and_excludes_null(queries, seeded_db):
    rows, count = _fetch(queries, seeded_db)
    by_version = {VERSION_NAMES[str(row["prompt_version_id"])]: row for row in rows}
    assert count == 4
    assert by_version["mixed"]["total_spans"] == 4
    assert float(by_version["mixed"]["row_avg_cost"]) == pytest.approx(0.5)
    assert float(by_version["cheap"]["row_avg_cost"]) == pytest.approx(0.01)


def test_stored_cost_does_not_require_token_counts_and_rounds_to_six_places(queries, seeded_db):
    rows, _ = _fetch(queries, seeded_db)
    row = next(
        row for row in rows
        if VERSION_NAMES[str(row["prompt_version_id"])] == "tokenless"
    )
    assert float(row["row_avg_cost"]) == pytest.approx(0.375124, abs=1e-9)


def test_cost_matches_token_null_averaging_convention(queries, seeded_db):
    rows, _ = _fetch(queries, seeded_db)
    by_version = {VERSION_NAMES[str(row["prompt_version_id"])]: row for row in rows}
    # Null samples are excluded; genuine zeros participate in the denominator.
    assert float(by_version["mixed"]["avg_input_tokens"]) == 1000
    assert float(by_version["mixed"]["avg_output_tokens"]) == 1000
    # Existing token metrics coalesce only the final all-null aggregate to zero.
    assert float(by_version["tokenless"]["avg_input_tokens"]) == 0
    assert float(by_version["unknown"]["row_avg_cost"]) == 0


@pytest.mark.parametrize("compiler", ["endpoint", "shared_filter"])
@pytest.mark.parametrize(
    ("operation", "value", "expected"),
    [
        ("greater_than", 0.4, {"mixed"}),
        ("between", [0.3, 0.6], {"mixed", "tokenless"}),
        ("equals", 0, {"unknown"}),
    ],
)
def test_prompt_cost_filter_uses_stored_average(
    queries, seeded_db, compiler, operation, value, expected,
):
    filters = _cost_filter(operation, value)
    if compiler == "endpoint":
        rows, count = _fetch(queries, seeded_db, filters)
        actual = {VERSION_NAMES[str(row["prompt_version_id"])] for row in rows}
        assert count == len(expected)
    else:
        having, params = queries["FilterEngine"].get_sql_filter_conditions_for_cte_system_metrics(filters)
        sql = "WITH " + queries["prompt_metrics_cte_base_query"] + having
        sql += ") SELECT prompt_version_id FROM base"
        with seeded_db.cursor() as cursor:
            cursor.execute(sql, [PROMPT_ID, *params])
            actual = {VERSION_NAMES[str(row[0])] for row in cursor.fetchall()}
    assert actual == expected
