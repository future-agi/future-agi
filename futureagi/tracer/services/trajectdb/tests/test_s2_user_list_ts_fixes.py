"""The Users list row of a user without a type, and the users chart with filters.

TrajectDB 1.14.8 refuses a statement with more than 32 set operations (code 62);
1.14.2 has no such limit. So the limit is also checked on the SQL itself, which
fails on any engine when the statement of the chosen users is repeated.

    TRAJECTDB_BINARY=... pytest tracer/services/trajectdb/tests/test_s2_user_list_ts_fixes.py
"""

# ruff: noqa: E402 - Django is set up before the imports that need it
from __future__ import annotations

import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.trajectdb.query_builders.graph_charts import matching_owners
from tracer.services.trajectdb.query_builders.tests.live_server import (
    BINARY,
    trajectdb,
)
from tracer.services.trajectdb.query_builders.user_list import UserListQueryBuilder
from tracer.services.trajectdb.query_builders.user_time_series import (
    UserTimeSeriesQueryBuilder,
)
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row

live = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

MAX_SET_OPERATIONS = 32
DAY = timedelta(days=1)
DAY_1 = datetime(2026, 12, 1, tzinfo=UTC)
DAY_2 = DAY_1 + DAY
AT = DAY_1 + timedelta(hours=10)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"s2-user-list-ts/{name}"))


ORG, PROJECT = uid("org"), uid("project")
CROSSING, TYPED, NEXT_DAY, UNTYPED = (
    uid(name) for name in ("crossing", "typed", "next-day", "untyped")
)


def leaf(
    column: str, op: str, value: Any, kind: str = "text", source: str = "SYSTEM_METRIC"
) -> dict[str, Any]:
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
            "col_type": source,
        },
    }


WINDOW = leaf(
    "created_at",
    "between",
    ["2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z"],
    "datetime",
)
NAME = leaf("user_id", "in", ["crossing"])
COST = leaf("total_cost", "greater_than", 0, "number")
ATTRIBUTE = leaf("tier", "in", ["west"], source="SPAN_ATTRIBUTE")
LATENCY = leaf("avg_trace_latency", "greater_than", 0, "number")
DAYS = leaf("num_active_days", "greater_than", 0, "number")
SESSIONS = leaf("num_sessions", "greater_than", 0, "number")
LABELS = [uid(f"label-{number}") for number in range(3)]
SIX_LABELS = [*LABELS, *(uid(f"label-{number}") for number in range(3, 6))]
MIA, NOA = uid("mia"), uid("noa")


def scored(label: str, **parts: Any) -> dict[str, Any]:
    return leaf(label, "equals", parts, "score", "ANNOTATION")


def rated(label: str, rating: int, **parts: Any) -> dict[str, Any]:
    answer = {"filter_type": "number", "filter_op": "equals", "filter_value": rating}
    return scored(label, answer=[answer], **parts)


THREE_SCORES = [scored(label, source_type="trace") for label in LABELS]

FILTER_CASES = {
    "three-scores": THREE_SCORES,
    "three-negated-labels": [
        leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in LABELS
    ],
    "three-negated-labels-and-latency": [
        *[leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in LABELS],
        LATENCY,
    ],
    "three-negated-labels-and-every-metric": [
        *[leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in LABELS],
        COST,
        ATTRIBUTE,
        LATENCY,
        DAYS,
        SESSIONS,
    ],
    "five-negated-labels-and-latency": [
        *[leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in SIX_LABELS[:5]],
        LATENCY,
    ],
    "six-negated-labels-and-latency": [
        *[leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in SIX_LABELS],
        LATENCY,
    ],
    "six-negated-labels-and-every-metric": [
        *[leaf(label, "not_equals", 5, "number", "ANNOTATION") for label in SIX_LABELS],
        COST,
        ATTRIBUTE,
        LATENCY,
        DAYS,
        SESSIONS,
    ],
    "three-scores-and-attribute": [*THREE_SCORES, ATTRIBUTE],
    "name": [NAME],
    "cost": [COST],
    "attribute": [ATTRIBUTE],
    "latency": [LATENCY],
    "active-days": [DAYS],
    "sessions": [SESSIONS],
    "cost-and-attribute": [COST, ATTRIBUTE],
    "every-metric": [COST, ATTRIBUTE, LATENCY, DAYS, SESSIONS],
}


def user_series(filters: list[dict[str, Any]], interval: str = "day"):
    """The statement as ``fetch_user_system_metric_graph_ch`` builds it."""
    users = matching_owners("user", PROJECT, [WINDOW, *filters], ORG) if filters else None
    builder = UserTimeSeriesQueryBuilder(
        PROJECT, [WINDOW, *filters], interval, users=users
    )
    return builder, users


def set_operations(sql: str) -> int:
    return len(re.findall(r"\b(?:UNION|INTERSECT|EXCEPT)\b", sql))


# -- SQL and rows, without a server -------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "shown"), [("", None), (None, None), ("email", "email")]
)
def test_user_without_a_type_has_no_type(stored, shown):
    row = {"user_id": "ann", "user_id_type": stored, "user_id_hash": "", "total_count": 1}
    shown_row = UserListQueryBuilder.format_rows([row])["table"][0]
    assert shown_row["user_id_type"] == shown
    assert shown_row["user_id_hash"] is None


@pytest.mark.parametrize("interval", ["hour", "day"])
@pytest.mark.parametrize("filters", FILTER_CASES.values(), ids=FILTER_CASES)
def test_chosen_users_are_written_once_and_fit_the_limit(filters, interval):
    builder, users = user_series(filters, interval)
    sql, params = builder.build()
    user_sql, user_params = users
    assert sql.count(user_sql) == 1
    assert set_operations(sql) <= MAX_SET_OPERATIONS
    assert user_params.items() <= params.items()


def test_unfiltered_series_names_no_chosen_users():
    sql, _ = user_series([])[0].build()
    assert "kept_users" not in sql
    assert set_operations(sql) <= MAX_SET_OPERATIONS


# -- On a real server ---------------------------------------------------------------------


def _span(trace: str, span_id: str, user: str, at: datetime, **fields: Any) -> dict:
    span = {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": PROJECT,
        "org_id": ORG,
        "trace_id": uid(trace),
        "id": span_id,
        "name": span_id,
        "observation_type": "llm",
        "start_time": at,
        "end_time": at + timedelta(seconds=1),
        "latency_ms": 1000,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "end_user_id": user,
        "cost": 1.0,
        "prompt_tokens": 3,
        "completion_tokens": 4,
        "total_tokens": 7,
        "span_attributes": {"tier": "west"},
        **fields,
    }
    return span_row(span, ingested_at_ns=epoch_ns(at))


def _score(label: str, trace: str, rating: int, annotator: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "deleted": False,
        "_peerdb_version": 1,
        "organization_id": ORG,
        "tracer_project_id": PROJECT,
        "trace_id": uid(trace),
        "label_id": label,
        "source_type": "trace",
        "score_source": "human",
        "annotator_id": annotator,
        "value": f'{{"rating": {rating}}}',
        "created_at": AT.isoformat(),
    }


@pytest.fixture(scope="module")
def db():
    with trajectdb("s2-user-list-ts") as client:
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(PROJECT, user, ORG, name, kind, None),
                    version_ns=5,
                    first_seen=AT,
                )
                for user, name, kind in (
                    (CROSSING, "crossing", "email"),
                    (TYPED, "typed", "email"),
                    (NEXT_DAY, "next-day", "phone"),
                    (UNTYPED, "untyped", None),
                )
            ],
        )
        client.insert_rows(
            "spans",
            [
                # One trace over two buckets counts where it starts.
                _span("t-crossing", "s1", CROSSING, AT),
                _span("t-crossing", "s2", CROSSING, AT + DAY, parent_span_id="s1"),
                _span("t-typed", "s3", TYPED, AT),
                _span("t-next-day", "s4", NEXT_DAY, AT + DAY),
                _span("t-untyped", "s5", UNTYPED, AT),
            ],
        )
        client.insert_rows(
            "pg_model_hub_score",
            [
                _score(label, trace, rating, annotator)
                for label, trace, rating, annotator in (
                    # Only the first user has a score of every label.
                    *((label, "t-crossing", 4, MIA) for label in SIX_LABELS),
                    (LABELS[0], "t-typed", 4, MIA),
                    (LABELS[0], "t-typed", 5, NOA),
                    (LABELS[1], "t-typed", 4, MIA),
                    (LABELS[2], "t-next-day", 4, MIA),
                )
            ],
        )
        yield client


def _by_day(db, filters: list[dict[str, Any]]) -> dict[int, tuple[int, float, int]]:
    rows = db.query(*user_series(filters)[0].build()).as_dicts()
    return {
        int(row["time_bucket"]): (
            int(row["active_users"]),
            round(float(row["total_cost"]), 6),
            int(row["total_tokens"]),
        )
        for row in rows
    }


EVERYONE = {epoch_ns(DAY_1): (3, 4.0, 28), epoch_ns(DAY_2): (1, 1.0, 7)}


@live
def test_live_untyped_user_has_no_type(db):
    builder = UserListQueryBuilder(PROJECT, filters=[WINDOW], organization_id=ORG)
    listed = builder.format_rows(db.query(*builder.build()).as_dicts())
    assert {row["user_id"]: row["user_id_type"] for row in listed["table"]} == {
        "crossing": "email",
        "typed": "email",
        "next-day": "phone",
        "untyped": None,
    }
    assert listed["total_count"] == 4


@live
@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([], EVERYONE),
        ([COST], EVERYONE),
        ([ATTRIBUTE], EVERYONE),
        ([COST, ATTRIBUTE], EVERYONE),
        ([NAME], {epoch_ns(DAY_1): (1, 2.0, 14)}),
        ([leaf("user_id", "in", ["next-day"])], {epoch_ns(DAY_2): (1, 1.0, 7)}),
        ([leaf("user_id", "in", ["nobody"])], {}),
        # Each label is a filter of its own: every one of them must be met.
        (THREE_SCORES, {epoch_ns(DAY_1): (1, 2.0, 14)}),
        (THREE_SCORES[:2], {epoch_ns(DAY_1): (2, 3.0, 21)}),
        ([THREE_SCORES[2]], {epoch_ns(DAY_1): (1, 2.0, 14), epoch_ns(DAY_2): (1, 1.0, 7)}),
        # The parts of one filter are of one score: the 5 is by Noa, not by Mia.
        ([rated(LABELS[0], 5, annotator_id=NOA)], {epoch_ns(DAY_1): (1, 1.0, 7)}),
        ([rated(LABELS[0], 5, annotator_id=MIA)], {}),
        (FILTER_CASES["three-negated-labels-and-latency"], {epoch_ns(DAY_1): (1, 2.0, 14)}),
        (FILTER_CASES["five-negated-labels-and-latency"], {epoch_ns(DAY_1): (1, 2.0, 14)}),
        (FILTER_CASES["six-negated-labels-and-latency"], {epoch_ns(DAY_1): (1, 2.0, 14)}),
        (FILTER_CASES["three-negated-labels-and-every-metric"], {}),
    ],
    ids=[
        "none",
        "cost",
        "attribute",
        "both",
        "crossing",
        "one-bucket",
        "nobody",
        "three-labels",
        "two-labels",
        "one-label",
        "same-score",
        "other-score",
        "three-negated-and-latency",
        "five-negated-and-latency",
        "six-negated-and-latency",
        "three-negated-and-every-metric",
    ],
)
def test_live_series_of_the_chosen_users(db, filters, expected):
    assert _by_day(db, filters) == expected


@live
@pytest.mark.parametrize("interval", ["hour", "day", "week", "month"])
@pytest.mark.parametrize("filters", FILTER_CASES.values(), ids=FILTER_CASES)
def test_live_server_accepts_every_filter(db, filters, interval):
    db.query(*user_series(filters, interval)[0].build())
