"""Trace drawer skill rows: one row per agent's load, its batches merged."""

from types import SimpleNamespace

from tracer.services.trace_skills import _skill_rows

CATALOG = {
    "version": SimpleNamespace(
        pk="version",
        skill_id="skill",
        skill=SimpleNamespace(name="refund-policy"),
        number=3,
        digest="digest",
    )
}


def load(span_id, agent, **kwargs):
    return {
        "trace_id": "trace",
        "span_id": span_id,
        "skill_id": "skill",
        "skill_version_id": "version",
        "skill_digest": "digest",
        "requested_label": "production",
        "requested_version": 0,
        "service_name": "svc",
        "agent_name": agent,
        "evidence": "delivered",
        "root_file": False,
        **kwargs,
    }


def test_two_agents_loading_one_skill_keep_their_own_rows():
    rows = _skill_rows(
        [
            load("planner-root", "planner", root_file=True),
            load("worker", "worker"),
            load("planner-batch", "planner"),
        ],
        CATALOG,
        "project",
    )
    by_agent = {row["agent"]: row for row in rows}
    assert list(by_agent) == ["planner", "worker"]
    planner, worker = by_agent["planner"], by_agent["worker"]
    # The planner's two file-read batches are one load, not two.
    assert planner["span_ids"] == ["planner-root", "planner-batch"]
    assert planner["root_file"] is True and planner["loads"] == 1
    assert planner["agent_key"] == ["project", "svc", "planner"]
    assert worker["span_ids"] == ["worker"]
    assert worker["root_file"] is False and worker["loads"] == 1
    assert worker["agent_key"] == ["project", "svc", "worker"]
    for row in rows:
        assert row["name"] == "refund-policy" and row["version"] == 3
        assert row["digest_status"] == "verified"


def test_repeat_loads_by_one_agent_are_one_logical_load():
    rows = _skill_rows(
        [
            load("first", "worker", root_file=True),
            load("second", "worker", root_file=True),
            load("third", "worker", root_file=True),
        ],
        CATALOG,
        "project",
    )
    # Load spans carry no per-load id, so the row counts one logical load and
    # keeps every load span in order.
    assert [(row["agent"], row["loads"], row["span_ids"]) for row in rows] == [
        ("worker", 1, ["first", "second", "third"]),
    ]
    assert rows[0]["root_file"] is True


def test_a_different_request_by_the_same_agent_keeps_its_row():
    rows = _skill_rows(
        [load("first", "worker"), load("canary", "worker", requested_label="canary")],
        CATALOG,
        "project",
    )
    assert [(row["requested_label"], row["span_ids"]) for row in rows] == [
        ("production", ["first"]),
        ("canary", ["canary"]),
    ]
