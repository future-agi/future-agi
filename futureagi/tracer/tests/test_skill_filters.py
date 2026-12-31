"""SKILL filters: what the API takes, and which traces they keep.

The reads run on the TrajectDB of the settings, over a project of their own.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from rest_framework.exceptions import ValidationError

from tracer.serializers.filters import (
    FilterListField,
    filter_list_field,
    skill_filter_list_field,
)
from tracer.services import instant_eval_rows as rows_service
from tracer.services.trajectdb.query_builders import trace_view_helpers
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
END = START + timedelta(hours=1)
SKILL = "22222222-2222-4222-8222-222222222222"
VERSION = "11111111-1111-4111-8111-111111111111"
OTHER_VERSION = "33333333-3333-4333-8333-333333333333"
UNPUBLISHED = "55555555-5555-4555-8555-555555555555"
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


# -- what the API takes ----------------------------------------------------------


def test_shared_field_requires_opt_in_for_skill_groups():
    plain = filter_list_field()
    extended = skill_filter_list_field()
    payload = [skill("version_id", VERSION)]
    assert "group" not in plain.Meta.swagger_schema_fields["items"]["properties"]
    with pytest.raises(ValidationError, match="Unknown filter item keys: group"):
        plain.run_validation(payload)
    assert "group" in extended.Meta.swagger_schema_fields["items"]["properties"]
    assert extended.run_validation(payload) == payload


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


# -- which traces they keep ------------------------------------------------------


def _load(version, *, agent="A", via="", name="refund", failed=False):
    """The attributes of a ``skill.load`` span."""
    told = {
        "fi.skill.name": name,
        "gen_ai.agent.name": agent,
        **({"fi.skill.load.via": via} if via else {}),
    }
    if failed:
        return {**told, "error.type": "integrity"}
    return {
        **told,
        "fi.skill.id": SKILL,
        "fi.skill.version_id": version,
        "fi.skill.version": 3 if version == VERSION else 2,
        "fi.skill.digest": DIGEST,
        "fi.skill.load.evidence": "delivered",
        "fi.context.binding_id": SKILL,
    }


LOADS = {
    "v3 by A": [_load(VERSION)],
    "v3 by B": [_load(VERSION, agent="B", via="host.codex")],
    "v2 by A": [_load(OTHER_VERSION)],
    # The version of one load and the agent of another.
    "v3 by B, v2 by A": [_load(VERSION, agent="B"), _load(OTHER_VERSION)],
    "failed": [_load(None, failed=True)],
    "never published": [_load(UNPUBLISHED)],
    "none": [],
}
PUBLISHED = {"v3 by A", "v3 by B", "v2 by A", "v3 by B, v2 by A"}
IS_V3 = {"v3 by A", "v3 by B", "v3 by B, v2 by A"}


@pytest.fixture
def stored(monkeypatch):
    """A trace for each of ``LOADS``; the root of ``v3 by B`` failed."""
    monkeypatch.setattr(
        trace_view_helpers,
        "verified_skill_identities",
        lambda _project: [(SKILL, one, DIGEST) for one in (VERSION, OTHER_VERSION)],
    )
    pid = str(uuid4())
    spans = []
    for name, loads in LOADS.items():
        common = {"project_id": pid, "trace_id": f"{pid}-{name}"}
        root = f"{pid}-{name}-root"
        spans.append(
            {
                **common,
                "id": root,
                "name": "request",
                "observation_type": "agent",
                "status": "ERROR" if name == "v3 by B" else "OK",
                "start_time": START,
                "end_time": START + timedelta(seconds=1),
            }
        )
        for index, attributes in enumerate(loads):
            spans.append(
                {
                    **common,
                    "id": f"{root}-load-{index}",
                    "parent_span_id": root,
                    "name": "skill.load",
                    "observation_type": "unknown",
                    "status": "ERROR" if name == "failed" else "OK",
                    "start_time": START,
                    "end_time": START + timedelta(milliseconds=5),
                    "span_attributes": attributes,
                }
            )
    seed_spans(spans)
    return pid


def _kept(pid, *items):
    window = {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(hours=1)).isoformat(),
                END.isoformat(),
            ],
        },
    }
    view = rows_service.view_rows(pid, "traces", [*items, window])
    batches = view.id_batches(deadline=rows_service.view_deadline())
    return {one.removeprefix(f"{pid}-") for ids in batches for one in ids}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "items, kept",
    [
        ([skill("name", "refund")], PUBLISHED),
        ([skill("version_id", VERSION)], IS_V3),
        ([skill("id", SKILL), skill("version", 3, "gte")], IS_V3),
        # One group is of one load; two groups may be of two.
        ([skill("version_id", VERSION), skill("agent", "A")], {"v3 by A"}),
        (
            [skill("version_id", VERSION), skill("agent", "A", group=1)],
            {"v3 by A", "v3 by B, v2 by A"},
        ),
        # A negation is of the whole trace: it holds of one that loaded nothing.
        ([skill("version_id", [VERSION], "not_in")], set(LOADS) - IS_V3),
        ([skill("version_id", ["x' OR 1 = 1 --"], "in")], set()),
        ([skill("load_result", "failed"), skill("name", "refund")], {"failed"}),
        ([skill("version_id", VERSION), skill("root_status", "error")], {"v3 by B"}),
    ],
)
def test_the_traces_a_skill_filter_keeps(stored, items, kept):
    assert _kept(stored, *items) == kept
    assert _kept(str(uuid4()), *items) == set()


@pytest.mark.django_db
def test_a_denied_way_of_loading_is_no_load(stored, settings):
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["lock", "host.codex"]}
    assert _kept(stored, skill("name", "refund")) == PUBLISHED - {"v3 by B"}
