"""SKILL correlation contracts. Execute only on the cloud test stack.

The integration cases use an isolated owned database and the production adapter,
not a Python approximation of the SQL's row or anti-membership semantics.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from rest_framework.exceptions import ValidationError

from tracer.serializers.filters import (
    FilterListField,
    filter_list_field,
    skill_filter_list_field,
)
from tracer.services.trajectdb.query_builders.filters import ClickHouseFilterBuilderV2
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
END = START + timedelta(hours=1)
SKILL = "22222222-2222-4222-8222-222222222222"
VERSION = "11111111-1111-4111-8111-111111111111"
OTHER_VERSION = "33333333-3333-4333-8333-333333333333"
PROJECT = "44444444-4444-4444-8444-444444444444"
DIGEST = "sha256:" + "a" * 64


def skill(column, value, op="equals", group=0):
    return {
        "column_id": "skill." + column,
        "group": group,
        "filter_config": {
            "col_type": "SKILL",
            "filter_type": "number" if column == "version" else "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def test_shared_field_requires_opt_in_for_skill_groups():
    plain = filter_list_field()
    extended = skill_filter_list_field()
    payload = [skill("version_id", VERSION)]
    assert "group" not in plain.Meta.swagger_schema_fields["items"]["properties"]
    with pytest.raises(ValidationError, match="Unknown filter item keys: group"):
        plain.run_validation(payload)
    assert "group" in extended.Meta.swagger_schema_fields["items"]["properties"]
    assert extended.run_validation(payload) == payload


def compile_filters(items, *, project=PROJECT, mode="trace", **kwargs):
    return ClickHouseFilterBuilderV2(
        project_id=project,
        query_mode=mode,
        **kwargs,
    ).translate(items)


def assert_skill_span_source(sql, *, groups=1, failed=False):
    sql = " ".join(sql.split())
    assert sql.count("skill_load_keys AS (") == groups
    assert sql.count("AND name = 'skill.load'") == groups
    assert "argMax(attrs_string['fi.skill.name'], _version) AS skill_name" in sql
    assert "argMax(is_deleted, _version) AS latest_deleted" in sql
    assert "WHERE latest_deleted = 0 AND latest_name = 'skill.load'" in sql
    outcome = (
        "status = 'ERROR' AND skill_version_id = ''"
        if failed
        else "skill_version_id != '' AND status != 'ERROR'"
    )
    assert outcome in sql


@pytest.mark.parametrize(
    "items",
    [
        [skill("version_id", VERSION)],
        [skill("id", SKILL), skill("version", 3)],
        [skill("name", "refund"), skill("version", [2, 3], "in")],
        [skill("id", SKILL), skill("version", 3, "gte")],
        [skill("load_result", "failed"), skill("name", "refund")],
        [skill("agent", "")],
        [skill("evidence", ["delivered", "agent_read", "declared"], "in")],
        [skill("binding_id", SKILL), skill("root_status", "error")],
    ],
)
def test_serializer_preserves_canonical_items_and_saved_view_round_trip(items):
    field = FilterListField()
    validated = field.run_validation(items)
    assert field.run_validation(json.loads(json.dumps(validated))) == items


@pytest.mark.parametrize(
    "items",
    [
        [skill("version", 3)],
        [skill("id", SKILL, group=1), skill("version", 3)],
        [skill("id", SKILL), skill("version", True)],
        [skill("id", SKILL), skill("version", "3")],
        [skill("id", SKILL), skill("version", 0)],
        [skill("id", SKILL), skill("version", 4294967296)],
        [skill("version_id", [], "in")],
        [skill("version_id", VERSION, group=True)],
        [skill("version_id", VERSION, group=-1)],
        [skill("version_id", VERSION, group=1.5)],
        [skill("load_result", "unknown")],
        [skill("load_result", "failed"), skill("load_result", "loaded")],
        [skill("root_status", "error")],
        [skill("evidence", ["used"], "in")],
        [skill("name", "x", "not_contains")],
        [skill("version_id); DROP TABLE spans", VERSION)],
    ],
)
def test_invalid_skill_shapes_are_rejected(items):
    with pytest.raises(ValidationError):
        FilterListField().run_validation(items)


def test_same_group_is_one_source_and_separate_groups_are_separate_sources():
    items = [skill("id", SKILL), skill("version", 3), skill("agent", "A")]
    sql, params = compile_filters(items)
    assert_skill_span_source(sql)
    assert "skill_id = " in sql and "skill_version = " in sql and "agent_name = " in sql
    assert SKILL in params.values() and 3 in params.values() and "A" in params.values()
    sql, _ = compile_filters(items + [skill("name", "tone", group=1)])
    assert_skill_span_source(sql, groups=2)


def test_negative_means_absence_and_values_are_bound():
    value = "x' OR 1 = 1 --"
    sql, params = compile_filters([skill("version_id", [value], "not_in")])
    assert "(toUUID(%(project_id)s), trace_id) NOT IN" in sql
    assert value not in sql and (value,) in params.values()
    assert_skill_span_source(sql)
    assert "(project_id, trace_id, id) IN" in sql
    assert "start_time < fromUnixTimestamp64Micro(%(skill_window_end_us)s)" in sql


def test_only_sampled_skill_filters_reference_sampling_source():
    sampled, _ = compile_filters([skill("name", "refund")], table="sampling_source")
    live, _ = compile_filters([skill("name", "refund")])
    assert "(project_id, trace_id, span_id, live_version) IN" in sampled
    assert "SELECT project_id, trace_id, id, _version FROM sampling_source" in sampled
    assert "FROM dependency_source" in sampled
    assert "FROM sampling_source" not in live and "FROM dependency_source" not in live


# B7 kill switch (SKILLS_LOAD_VIA_DENYLIST): a denied via leaves every reader.
DENIED_VIA_SQL = (
    "load_via NOT IN ('host.codex', 'lock')",
    "attrs_string['fi.skill.load.via'] NOT IN ('host.codex', 'lock')",
)


def test_sampled_load_via_denial_judges_the_admitted_winner(settings):
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["lock", "host.codex"]}
    sampled, _ = compile_filters([skill("name", "refund")], table="sampling_source")
    sampled = " ".join(sampled.split())
    assert "FROM dependency_source" in sampled
    # Sampled keys are nominated without the via; the final WHERE judges the
    # winning revision's via right after its sampling admission check.
    assert (
        "SELECT project_id, trace_id, id, _version FROM sampling_source) "
        "AND load_via NOT IN ('host.codex', 'lock')"
    ) in sampled


def trace_id(label):
    # Migration 015 derives trace_name through a UUID-keyed dictionary.
    # Keep labels readable in tests while inserting production-shaped IDs.
    return str(uuid5(NAMESPACE_URL, "skill-filter-test:" + label))


def trace_ids(*labels):
    return {trace_id(label) for label in labels}


def span_row(project, trace, *, version=VERSION, agent="A", **overrides):
    return {
        "project_id": project,
        "trace_id": trace_id(trace),
        "id": uuid4().hex[:16],
        "parent_span_id": "root",
        "name": "skill.load",
        "status": "OK",
        "observation_type": "unknown",
        "service_name": "support",
        "start_time": START,
        "end_time": START + timedelta(milliseconds=5),
        "created_at": START,
        "updated_at": START,
        "span_attributes": {
            "fi.skill.id": SKILL,
            "fi.skill.version_id": version,
            "fi.skill.version": 3 if version == VERSION else 2,
            "fi.skill.name": "refund",
            "fi.skill.digest": DIGEST,
            "fi.skill.load.evidence": "delivered",
            "gen_ai.agent.name": agent,
            "fi.context.binding_id": SKILL,
            "fi.skills.version_ids": [version],
        },
        **overrides,
    }


def insert_rows(client, rows):
    seed_spans(rows, client=client, version_from_created_at=True)




















def _date_filter(op, value):
    return {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": op,
            "filter_value": value,
        },
    }


def test_canonical_root_replay_starts_from_this_trace_batch_or_load_cohort():
    filters = [skill("version_id", VERSION), skill("root_status", "error")]
    for kwargs in ({"candidate_ids_param": "candidate_trace_ids"}, {}):
        sql, _ = compile_filters(filters, **kwargs)
        assert "skill_root_keys AS (" in sql
        seed, replay = sql.split("skill_root_keys AS (", 1)[1].split(
            "), skill_root_days AS", 1
        )
        if kwargs:
            assert "trace_id IN %(candidate_trace_ids)s" in seed
        else:
            assert "skill_version_id = %(skill_1)s" in seed
        assert "trace_id IN (SELECT trace_id FROM skill_root_keys)" in replay
        assert (
            "toDate(rev.start_time) IN (SELECT revision_day FROM skill_root_days)"
            in replay
        )


def _assert_list_witness_matches(client, project, org_scope, filters, roots):
    from tracer.services.trajectdb.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )
    from tracer.services.trajectdb.query_builders.span_list import (
        SpanListQueryBuilderV2,
    )

    scope = {"project_ids": [project]} if org_scope else {"project_id": project}
    seeds = [{**root, "session_id": root["trace_session_id"]} for root in roots]
    for builder, column in (
        (TraceListQueryBuilderV2, "trace_id"),
        (SpanListQueryBuilderV2, "id"),
        (SessionListQueryBuilderV2, "session_id"),
    ):
        sql, params = builder(
            **scope, filters=filters
        ).build_filter_match_query_from_seed_rows(seeds)
        # Mirror the native driver's datetime escaping for every bind, including
        # namespaced organization branches, while exercising the real SQL over HTTP.
        params = {
            key: value.replace(microsecond=0) if isinstance(value, datetime) else value
            for key, value in params.items()
        }
        assert {
            str(row[column])
            for row in client.query(sql, parameters=params).named_results()
        } == {seeds[0][column]}, (builder.__name__, org_scope)


@pytest.fixture
def request_clock(monkeypatch):
    from tracer.services.trajectdb.query_builders import base

    class Clock(datetime):
        now_value = END.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return cls.fromisoformat(cls.now_value.isoformat())

    monkeypatch.setattr(base, "datetime", Clock)
    return Clock


def _request_and_load(project, label, when):
    root = span_row(
        project,
        label,
        name="request",
        parent_span_id="",
        span_attributes={},
        resource_attributes={"service.name": "support"},
    )
    return [
        root,
        span_row(
            project,
            label,
            parent_span_id=root["id"],
            start_time=when,
            end_time=when + timedelta(milliseconds=5),
        ),
    ]


def via_row(project, label, via, **overrides):
    row = span_row(project, label, **overrides)
    row["span_attributes"] = {**row["span_attributes"], "fi.skill.load.via": via}
    return row


def failed_via_row(project, label, via):
    return span_row(
        project,
        label,
        status="ERROR",
        span_attributes={
            "fi.skill.name": "refund",
            "fi.skill.load.via": via,
            "error.type": "integrity",
            "gen_ai.agent.name": "A",
        },
    )


def _closed_row_ids(client, project, items, *, row_type):
    from tracer.models.eval_task import EvalTask
    from tracer.services.eval_tasks.sampling.policy import validate_policy
    from tracer.services.eval_tasks.sampling.query import READ_SETTINGS, SamplingQuery

    task = EvalTask(project_id=project, row_type=row_type, filters={"filters": items})
    policy = validate_policy(
        {
            "version": 1,
            "mode": "closed",
            "sampling_unit": {"spans": "span", "traces": "trace"}[row_type],
            "window": {"start": START.isoformat(), "end": END.isoformat()},
        },
        row_type=row_type,
        now=END,
    )
    sql, params = SamplingQuery(task, policy, "v1", END).rows()
    return {
        row[0]
        for row in client.query(
            sql, parameters=params, settings=READ_SETTINGS
        ).result_rows
    }


def _scope_filters(version=VERSION):
    return [
        _date_filter("between", [START.isoformat(), END.isoformat()]),
        skill("in_scope", version),
    ]


def _scope_span(project, label, *, when=START, stamped=True, **kwargs):
    return span_row(
        project,
        label,
        name="llm.chat",
        observation_type="llm",
        resource_attributes={"service.name": "support"},
        start_time=when,
        end_time=when + timedelta(milliseconds=5),
        created_at=when,
        updated_at=when,
        span_attributes={"fi.skills.version_ids": [VERSION]} if stamped else {},
        **kwargs,
    )


def _insert_legacy_scope_rows(client, rows):
    columns = ("project_id", "trace_id", "id", "name", "start_time", "created_at")
    client.insert(
        "spans",
        [
            (
                *(row[key] for key in columns),
                json.dumps(row["span_attributes"]),
                int(row.get("deleted", False)),
                int(row["created_at"].timestamp()),
            )
            for row in rows
        ],
        column_names=[
            *columns,
            "span_attributes_raw",
            "_peerdb_is_deleted",
            "_peerdb_version",
        ],
    )


class _StaleSpanMatch(AssertionError):
    """Only the documented stale match should xfail, not a SQL or fixture error."""


def _insert_span_scores(client, config, scores):
    client.insert(
        "tracer_eval_logger_v2",
        [
            (uuid4(), config, span["trace_id"], span["id"], value, when, when)
            for span, value, when in scores
        ],
        column_names=[
            "id",
            "custom_eval_config_id",
            "trace_id",
            "observation_span_id",
            "output_float",
            "created_at",
            "updated_at",
        ],
    )


def _excluded_minutes(start, end):
    return _date_filter(
        "not_between",
        [(START + timedelta(minutes=m)).isoformat() for m in (start, end)],
    )


def _export_span_csv(auth_client, query):
    import csv
    import io

    response = auth_client.get("/tracer/observation-span/get_spans_export_data/", query)
    assert response.status_code == 200, getattr(response, "data", None)
    body = (
        b"".join(response.streaming_content) if response.streaming else response.content
    )
    return list(csv.reader(io.StringIO(body.decode())))


def _cohort_load_seeds(normalized):
    start = "SELECT DISTINCT project_id, trace_id, id FROM spans "
    seeds = [start + sql.split(" LIMIT ", 1)[0] for sql in normalized.split(start)[1:]]
    assert seeds
    return seeds


def _scan_indexes(node):
    yield from node.get("Indexes", [])
    for child in node.get("Plans", []):
        yield from _scan_indexes(child)


