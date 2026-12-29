"""Split by, the service (tracer/services/topics/split.py).

Rules, value groups, cell math, blocked states, the suggested ranking and its
copy, and parity with measures.value(). Live facts are written through the
store; report runs (the bridge) are read through a patched store.report_facts
and unit data, so their sessions need no ClickHouse.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.topics import TopicSessionFact, TopicStatus
from tracer.services.topics import measures as topic_measures
from tracer.services.topics import split as split_service
from tracer.services.topics import store
from tracer.tests._topics import live, topic
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WINDOW = (NOW - timedelta(days=7), NOW)
REFUND = "c-refund"
LOGIN = "c-login"


# ── Fixtures ────────────────────────────────────────────────────────────────
def report_run(project, categories=None):
    config = InsightConfig.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name="Usage",
        question="What do users want?",
        lens="usage",
        unit="sessions",
    )
    return InsightRun.objects.create(
        config=config,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        unit="sessions",
        status="completed",
        scope={"window": [WINDOW[0].isoformat(), WINDOW[1].isoformat()]},
        result={
            "categories": categories
            or [
                {"id": REFUND, "name": "Refund status", "level": 1},
                {"id": LOGIN, "name": "Login help", "level": 1},
            ]
        },
    )


class Bridge:
    """A report run's kept sessions: report facts plus their attributes."""

    def __init__(self, monkeypatch):
        self.facts = []
        self.attrs = {}
        monkeypatch.setattr(store, "report_facts", self._report_facts)
        monkeypatch.setattr(split_service, "_bridge_unit_data", self._unit_data)

    def _report_facts(self, run, lens):
        return [dict(fact) for fact in self.facts]

    def _unit_data(self, project, ids, window, reader):
        if reader != "attrs_for_units":
            return {}
        return {unit_id: dict(self.attrs.get(unit_id, {})) for unit_id in ids}

    def add(self, topic_id, n, resolved, attrs=None, **fields):
        """``n`` sessions in ``topic_id`` with ``attrs``; the first
        ``resolved`` of them resolved, the rest unresolved."""
        ids = []
        for i in range(n):
            unit_id = str(uuid.uuid4())
            self.facts.append(
                {
                    "unit_id": unit_id,
                    "started_at": NOW - timedelta(hours=1),
                    "outcome": "resolved" if i < resolved else "unresolved",
                    "sentiment": None,
                    "feeling": "",
                    "failure_present": False,
                    "signals": {},
                    "metrics": dict(fields.get("metrics") or {}),
                    "attrs": {},
                    "evals": {},
                    "topic_id": topic_id,
                    "sub_topic_id": None,
                }
            )
            if attrs is not None:
                self.attrs[unit_id] = dict(attrs)
            ids.append(unit_id)
        return ids


def bridge_split(
    project,
    run,
    key,
    *,
    kind="attribute",
    label="",
    measure="resolution_rate",
    filters=None,
    unit_ids=None,
):
    return split_service.split(
        project,
        lens="want",
        prop={"key": key, "type": kind, "value_type": "string", "label": label},
        measure_id=measure,
        window=WINDOW,
        unit_ids=unit_ids,
        topic_ids=None,
        source="insights_report",
        run_id=str(run.id),
        filters=filters or [],
    )


def bridge_suggest(project, run, measure="resolution_rate"):
    return split_service.suggest(
        project,
        lens="want",
        measure_id=measure,
        window=WINDOW,
        unit_ids=None,
        source="insights_report",
        run_id=str(run.id),
        topic_id=None,
    )


def wire(column, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def live_fact(project, owner, *, lens="want", attrs=None, evals=None, **fields):
    started = NOW - timedelta(hours=1)
    row = {
        "user_id": "",
        "started_at": started,
        "last_seen_at": started,
        "summary": "A session",
        "lens_readings": {},
        "outcome": "resolved",
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": {},
        "attrs": attrs or {},
        "evals": evals or {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started,
    }
    row.update(fields)
    fact = store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)
    store.assign(
        project,
        lens,
        fact,
        str(owner.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return fact


def live_split(project, key, *, kind="attribute", label="", measure="resolution_rate"):
    return split_service.split(
        project,
        lens="want",
        prop={"key": key, "type": kind, "value_type": "string", "label": label},
        measure_id=measure,
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=[],
    )


def by_v(result):
    return {value["v"]: value for value in result["values"]}


def row_of(result, topic_id):
    return next(row for row in result["rows"] if row["topic_id"] == topic_id)


def cell_of(row, v):
    return next(cell for cell in row["cells"] if cell["v"] == v)


# ── eligible() ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "prop, reason",
    [
        ({"key": "trace_id", "type": "system"}, split_service.ID_REASON),
        ({"key": "session.id", "type": "attribute"}, split_service.ID_REASON),
        ({"key": "gen_ai.tool.call.id", "type": "attribute"}, split_service.ID_REASON),
        ({"key": "llm.response_id", "type": "attribute"}, split_service.ID_REASON),
        (
            {"key": "tags", "type": "attribute", "value_type": "array"},
            split_service.LIST_REASON,
        ),
        ({"key": "annotator", "type": "annotation"}, split_service.LIST_REASON),
        (
            {"key": "signup", "type": "attribute", "value_type": "date"},
            split_service.DATE_REASON,
        ),
        (
            {"key": "note", "type": "annotation", "value_type": "text"},
            split_service.TEXT_REASON,
        ),
        (
            {"key": "latency", "type": "system", "value_type": "number"},
            split_service.METRIC_REASON,
        ),
        (
            {"key": "cfg-1", "type": "eval", "value_type": "number"},
            split_service.METRIC_REASON,
        ),
        (
            {"key": "stars", "type": "annotation", "value_type": "number"},
            split_service.METRIC_REASON,
        ),
    ],
)
def test_properties_that_cannot_split_say_why(prop, reason):
    assert split_service.eligible(prop) == (False, reason)


@pytest.mark.parametrize(
    "prop",
    [
        {"key": "user_id", "type": "system"},
        {"key": "user.id", "type": "attribute"},
        {"key": "model", "type": "system", "value_type": "string"},
        {"key": "plan_tier", "type": "attribute"},
        {"key": "retries", "type": "attribute", "value_type": "number"},
        {"key": "is_beta", "type": "attribute", "value_type": "bool"},
        {"key": "cfg-1", "type": "eval", "value_type": "string"},
        {"key": "label-1", "type": "annotation", "value_type": "string"},
    ],
)
def test_groups_users_and_attribute_numbers_split(prop):
    assert split_service.eligible(prop) == (True, None)


def test_the_id_reason_comes_before_any_other():
    assert split_service.eligible(
        {"key": "trace_id", "type": "system", "value_type": "array"}
    ) == (False, split_service.ID_REASON)


@pytest.mark.parametrize(
    "prop",
    [
        {"key": "fi.skill.files_read.path", "type": "attribute"},
        {"key": "fi.skill", "type": "attribute"},
        {"key": "fi", "type": "system"},
        {"key": "fi.skill.files_read.path", "type": "annotation"},
    ],
)
def test_a_skill_file_read_key_cannot_split(prop):
    assert split_service.eligible(prop) == (False, RESERVED_KEY_MESSAGE)


@pytest.mark.parametrize("key", ["fi.skill", "fi.skill.files_read.dropped_count"])
def test_a_skill_file_read_measure_reads_no_attribute(key):
    # Handled as any id split does not know: measures.value() refuses it.
    measure = split_service._measure(f"attr:{key}", split_service.LIVE)
    assert measure.fallback is True
    assert measure.needs is None
    plain = split_service._measure("attr:retries", split_service.LIVE)
    assert plain.needs == ("attrs", "retries")


def test_a_numeric_attribute_measure_reads_a_relative_gap(observe_project):
    # The project's catalog knows tokens is a number (a score): its gaps are
    # relative ("↓33%"), never rate points.
    from django.utils import timezone

    now = timezone.now()
    refunds = topic(observe_project, "Refund status")
    for i in range(120):
        big = i % 2 == 0
        live_fact(
            observe_project,
            refunds,
            attrs={"tokens": 1500.0 if big else 1000.0, "tier": "a" if big else "b"},
            started_at=now - timedelta(minutes=i + 1),
        )

    measure = split_service._measure(
        "attr:tokens", split_service.LIVE, observe_project, "want"
    )
    unit = topic_measures.describe(observe_project, "attr:tokens", "want")["unit"]
    assert measure.unit == unit == "score"
    assert measure.clear == split_service.WORSE_RELATIVE

    items = split_service.suggest(
        observe_project,
        lens="want",
        measure_id="attr:tokens",
        window=(now - timedelta(days=7), now),
        unit_ids=None,
        source="live",
        run_id=None,
        topic_id=None,
    )
    assert items
    for item in items:
        assert item["gap_label"].endswith("%")
        assert " points " not in item["why"]
        assert "% " in item["why"]


def test_split_values_are_read_without_skill_file_read_evidence():
    path = "/srv/skills/pdf-tools/SKILL.md"
    read = split_service._read_spec({"key": "agent.fi.skill", "type": "attribute"})
    stored = json.dumps({"name": "pdf-tools", "files_read": {"path": path}})

    assert split_service._read_value(read, [stored]) == '{"name": "pdf-tools"}'
    # A reserved annotation label is not read; the key itself still is.
    annotation = split_service._read_spec(
        {"key": "quality", "type": "annotation", "label": "fi.skill.files_read.path"}
    )
    assert annotation.keys == ("annotation.quality",)


# ── Value groups ────────────────────────────────────────────────────────────
def test_more_than_ten_values_fold_into_other(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    for i in range(10):
        bridge.add(REFUND, 20, 20, {"region": f"r{i:02d}"})
    # The two smallest values fold; all of them ended badly.
    bridge.add(REFUND, 18, 0, {"region": "r10"})
    bridge.add(REFUND, 18, 0, {"region": "r11"})

    result = bridge_split(observe_project, run, "region")

    assert result["blocked"] is None
    assert result["property"]["kind"] == "topN"
    assert result["property"]["distinct"] == 12
    assert result["note"] == "Top 10 of 12 values · rest in Other"
    values = result["values"]
    assert len(values) == 11
    assert [v["v"] for v in values[:10]] == [f"r{i:02d}" for i in range(10)]
    other = values[-1]
    assert other == {
        "v": "__other__",
        "label": "Other",
        "sessions": 36,
        "is_other": True,
        "is_unset": False,
        "cut": None,
    }
    folded = cell_of(row_of(result, REFUND), "__other__")
    # 36 sessions, all unresolved against a fully resolved rest: never flagged.
    assert folded["value"] == 0.0
    assert folded["worse"] is False
    assert row_of(result, REFUND)["quiet"] is True


def test_sessions_without_a_value_go_to_not_set_last(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 50, 40, {"plan_tier": "free"})
    bridge.add(REFUND, 30, 20, {})
    bridge.add(REFUND, 60, 50, {"plan_tier": "business"})

    result = bridge_split(observe_project, run, "plan_tier")

    values = result["values"]
    assert [v["v"] for v in values] == ["business", "free", "__unset__"]
    assert values[-1]["label"] == "Not set"
    assert values[-1]["is_unset"] is True
    assert values[-1]["sessions"] == 30


def test_numbers_split_at_quartiles_with_a_point_mass_at_zero(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 30, 30, {"cache_tokens": 0})
    for tokens in range(1, 71):
        bridge.add(REFUND, 1, 1, {"cache_tokens": tokens * 10})

    result = bridge_split(observe_project, run, "cache_tokens")

    assert result["property"]["kind"] == "buckets"
    assert result["property"]["value_type"] == "number"
    first = result["values"][0]
    assert first["v"] == "q0"
    assert first["label"] == "None"
    assert first["sessions"] == 30
    assert first["cut"] == {"lo": 0.0, "hi": 0.0}
    labels = [v["label"] for v in result["values"][1:]]
    assert labels
    assert not any(label.startswith("< 0") for label in labels)
    assert all("–" in label or label.startswith("≥ ") for label in labels)
    assert sum(v["sessions"] for v in result["values"]) == 100


def test_numbers_without_a_point_mass_start_below_the_first_quartile(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    for i in range(1, 121):
        bridge.add(REFUND, 1, 1, {"retries": i})

    result = bridge_split(observe_project, run, "retries")

    labels = [v["label"] for v in result["values"]]
    assert labels[0].startswith("< ")
    assert labels[-1].startswith("≥ ")
    assert all("–" in label for label in labels[1:-1])
    assert result["values"][0]["cut"]["lo"] is None


def test_whole_number_ranges_never_name_the_same_number_twice(
    observe_project, monkeypatch
):
    # Turn number: 1 for most sessions, then 2 to 9. The range that ends
    # before 5 reads "2–4" beside "≥ 5", not "2–5".
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    for turns, n in ((1, 70), (2, 8), (3, 8), (4, 3), (5, 15), (9, 16)):
        bridge.add(REFUND, n, n, {"turns": turns})

    result = bridge_split(observe_project, run, "turns")

    assert [(v["label"], v["sessions"]) for v in result["values"]] == [
        ("1", 70),
        ("2–4", 19),
        ("≥ 5", 31),
    ]


@pytest.mark.parametrize(
    "lo, hi, whole, label",
    [
        (2, 5, True, "2–4"),
        (2, 3, True, "2"),
        (None, 2.75, True, "< 3"),
        (2.75, 4.5, True, "3–4"),
        (6.25, None, True, "≥ 7"),
        (2, 5, False, "2–5"),
        (None, 0.5, False, "< 0.5"),
        (0.5, None, False, "≥ 0.5"),
    ],
)
def test_a_range_is_named_by_what_it_holds(lo, hi, whole, label):
    assert split_service.range_label(lo, hi, split_service._fmt_num, whole) == label


def test_quartile_labels_shorten_big_numbers():
    assert split_service._fmt_num(1_250_000) == "1.2M"
    assert split_service._fmt_num(12_340) == "12.3k"
    assert split_service._fmt_num(1_250) == "1,250"
    assert split_service._fmt_num(3.14159) == "3.14"
    assert split_service._fmt_num(2.0) == "2"


def test_a_tool_name_split_counts_each_session_under_its_most_called_tool(
    observe_project,
):
    refunds = topic(observe_project, "Refund status")
    for _ in range(3):
        live_fact(observe_project, refunds, attrs={"tool_name": "search"})
    live_fact(observe_project, refunds, attrs={"tool_name": "refund_api"})

    result = live_split(observe_project, "tool.name")

    assert result["rule"] == "most_called"
    assert by_v(result)["search"]["sessions"] == 3
    assert by_v(result)["refund_api"]["sessions"] == 1
    assert row_of(result, str(refunds.id))["sessions"] == 4


def test_an_eval_split_reads_its_label_or_passed_and_failed(observe_project):
    refunds = topic(observe_project, "Refund status")
    config_id = str(uuid.uuid4())
    for passed in (True, True, False):
        live_fact(
            observe_project,
            refunds,
            evals={config_id: {"passed": passed, "score": None, "label": None}},
        )

    result = live_split(observe_project, config_id, kind="eval", label="Tone")

    assert result["rule"] == "session"
    assert by_v(result)["Passed"]["sessions"] == 2
    assert by_v(result)["Failed"]["sessions"] == 1
    assert result["property"]["label"] == "Tone"


def test_other_properties_read_the_last_root_span(observe_project):
    refunds = topic(observe_project, "Refund status")
    live_fact(observe_project, refunds, attrs={"plan_tier": "free"})
    assert live_split(observe_project, "plan_tier")["rule"] == "last_root_span"


# ── Cells and rows ──────────────────────────────────────────────────────────
def test_a_value_clearly_worse_than_the_rest_of_its_topic_is_flagged(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 22, {"prompt_version": "v2.4"})
    bridge.add(REFUND, 100, 91, {"prompt_version": "v2.3"})

    result = bridge_split(observe_project, run, "prompt_version", kind="system")

    assert result["property"]["label"] == "Prompt version"
    row = row_of(result, REFUND)
    worse = cell_of(row, "v2.4")
    assert worse["value"] == pytest.approx(0.55)
    assert worse["worse"] is True
    assert worse["too_few"] is False
    assert row["gap"] == pytest.approx(-0.36, abs=1e-4)
    assert row["gap_label"] == "↓36"
    assert row["quiet"] is False
    assert cell_of(row, "v2.3")["worse"] is False


def test_a_gap_on_fewer_than_thirty_sessions_is_not_flagged(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 29, 16, {"prompt_version": "v2.4"})
    bridge.add(REFUND, 100, 91, {"prompt_version": "v2.3"})

    result = bridge_split(observe_project, run, "prompt_version", kind="system")

    cell = cell_of(row_of(result, REFUND), "v2.4")
    assert cell["too_few"] is True
    assert cell["worse"] is False
    assert row_of(result, REFUND)["quiet"] is True


def test_other_measures_use_a_relative_gap(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(
        REFUND, 40, 40, {"model": "big"}, metrics={"cost_usd": 0.115, "latency_ms": 900}
    )
    bridge.add(
        REFUND,
        100,
        100,
        {"model": "small"},
        metrics={"cost_usd": 0.1, "latency_ms": 900},
    )

    result = bridge_split(
        observe_project, run, "model", kind="system", measure="cost_per_session"
    )

    row = row_of(result, REFUND)
    assert cell_of(row, "big")["worse"] is True
    assert row["gap_label"] == "↓15%"


def test_a_value_is_better_only_beside_more_than_two_named_values(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 50, 45, {"region": "eu"})
    bridge.add(REFUND, 50, 39, {"region": "us"})
    bridge.add(REFUND, 50, 40, {"region": "apac"})
    bridge.add(REFUND, 50, 39, {"region": "latam"})
    bridge.add(LOGIN, 50, 45, {"region": "eu"})
    bridge.add(LOGIN, 50, 39, {"region": "us"})

    result = bridge_split(observe_project, run, "region")

    assert cell_of(row_of(result, REFUND), "eu")["better"] is True
    # Two values: the second is only the rest of the first.
    assert cell_of(row_of(result, LOGIN), "eu")["better"] is False


def test_quiet_rows_follow_clear_rows_with_their_spread(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 22, {"prompt_version": "v2.4"})
    bridge.add(REFUND, 100, 91, {"prompt_version": "v2.3"})
    bridge.add(LOGIN, 100, 84, {"prompt_version": "v2.4"})
    bridge.add(LOGIN, 100, 89, {"prompt_version": "v2.3"})

    result = bridge_split(observe_project, run, "prompt_version", kind="system")

    assert [row["topic_id"] for row in result["rows"]] == [REFUND, LOGIN]
    quiet = row_of(result, LOGIN)
    assert quiet["quiet"] is True
    assert quiet["gap"] is None
    assert quiet["gap_label"] == "5-point spread"
    assert result["quiet_count"] == 1
    assert result["sessions_total"] == 340


def test_a_filter_on_the_split_key_keeps_only_its_values(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 30, {"plan_tier": "business"})
    bridge.add(REFUND, 40, 35, {"plan_tier": "enterprise"})
    bridge.add(REFUND, 40, 20, {"plan_tier": "free"})

    result = bridge_split(
        observe_project,
        run,
        "plan_tier",
        filters=[wire("plan_tier", "in", ["business", "enterprise"])],
    )

    assert result["blocked"] is None
    assert set(by_v(result)) == {"business", "enterprise"}
    assert result["note"] == "Filtered to 2 values of plan_tier"
    assert result["sessions_total"] == 80


def test_a_filter_keeping_one_value_of_the_split_key_blocks_the_split(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 60, 30, {"plan_tier": "business"})
    bridge.add(REFUND, 60, 50, {"plan_tier": "free"})

    result = bridge_split(
        observe_project,
        run,
        "plan_tier",
        filters=[wire("plan_tier", "in", ["business"])],
    )

    assert result["blocked"]["reason"] == "single_value_filter"
    assert result["blocked"]["message"] == (
        "Your filter keeps one plan_tier value (business), so there is nothing to split."
    )


def test_an_alias_filter_keeping_one_model_blocks_a_model_split(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    base = {"model": "gpt-5.1-mini", "provider": "openai"}
    bridge.add(REFUND, 50, 25, {**base, "plan_tier": "business"})
    bridge.add(REFUND, 60, 54, {**base, "plan_tier": "free"})

    result = bridge_split(
        observe_project,
        run,
        "model",
        kind="system",
        filters=[wire("provider", "in", ["openai"])],
    )

    blocked = result["blocked"]
    assert blocked["reason"] == "single_value_filter"
    assert blocked["message"] == (
        "Your filter keeps one Model value (gpt-5.1-mini), so there is nothing to split."
    )
    keys = [s["key"] for s in blocked["suggestions"]]
    assert keys == ["plan_tier"]
    assert not {"model", "provider"} & set(keys)


# A filter keeping one Model value offered only Prompt version, the one key
# with a clear gap, though Channel and Country still varied.
def test_a_blocked_live_split_suggests_up_to_three_keys_that_still_vary(
    observe_project,
):
    refunds = topic(observe_project, "Refund status")
    for i in range(90):
        live_fact(
            observe_project,
            refunds,
            attrs={
                "model": "gpt-5.1-mini",
                "plan_tier": ["free", "business"][i % 2],
                "region": ["us", "uk", "de"][i % 3],
                "team": ["a", "b"][i % 2],
                "one_value": "same",
            },
        )

    result = split_service.split(
        observe_project,
        lens="want",
        prop={"key": "model", "type": "system", "value_type": "string", "label": ""},
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=[wire("model", "in", ["gpt-5.1-mini"])],
    )

    blocked = result["blocked"]
    assert blocked["reason"] == "single_value_filter"
    keys = [s["key"] for s in blocked["suggestions"]]
    assert sorted(keys) == ["plan_tier", "region", "team"]
    assert all(s["label"] for s in blocked["suggestions"])


def test_a_property_no_session_records_is_blocked(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 120, 100, {"plan_tier": "free"})

    result = bridge_split(observe_project, run, "missing_key")

    assert result["blocked"]["reason"] == "no_values"
    assert result["blocked"]["message"] == (
        "No values of missing_key are recorded on these sessions."
    )
    assert result["rows"] == []


def test_a_report_sample_below_the_floor_is_blocked(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 99, 80, {"plan_tier": "free"})

    result = bridge_split(observe_project, run, "plan_tier")

    assert result["blocked"] == {
        "reason": "below_floor",
        "message": "Needs 100 sessions in the sample",
        "suggestions": [],
    }
    assert result["floor"] == 100

    bridge.add(REFUND, 1, 1, {"plan_tier": "free"})
    assert bridge_split(observe_project, run, "plan_tier")["blocked"] is None


def test_the_floor_counts_the_filtered_sample(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    kept = bridge.add(REFUND, 60, 50, {"plan_tier": "free"})
    bridge.add(REFUND, 60, 50, {"plan_tier": "free"})

    result = bridge_split(observe_project, run, "plan_tier", unit_ids=set(kept))

    assert result["blocked"]["reason"] == "below_floor"


def test_an_ineligible_property_is_refused(observe_project, monkeypatch):
    run = report_run(observe_project)
    Bridge(monkeypatch).add(REFUND, 120, 100, {"trace_id": "t"})

    result = bridge_split(observe_project, run, "trace_id", kind="system")

    assert result["blocked"]["reason"] == "ineligible"
    assert result["blocked"]["message"] == "Per-session ID: can’t be split"


def test_the_result_has_exactly_the_contract_keys(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 60, 50, {"plan_tier": "free"})
    bridge.add(REFUND, 60, 30, {"plan_tier": "business"})

    result = bridge_split(observe_project, run, "plan_tier")

    assert set(result) == {
        "property",
        "rule",
        "note",
        "values",
        "rows",
        "other",
        "quiet_count",
        "sessions_total",
        "floor",
        "blocked",
    }
    assert set(result["property"]) == {
        "key",
        "label",
        "type",
        "value_type",
        "kind",
        "distinct",
    }
    assert set(result["rows"][0]) == {
        "topic_id",
        "sessions",
        "value",
        "gap",
        "gap_label",
        "quiet",
        "cells",
    }
    assert set(result["rows"][0]["cells"][0]) == {
        "v",
        "sessions",
        "measured",
        "value",
        "worse",
        "better",
        "too_few",
    }


# ── Suggested ───────────────────────────────────────────────────────────────
def suggest_fixture(bridge):
    # plan_tier: business 50% against free 90% (40 points);
    # region: eu 65% against us 75% (10 points); device: one value only.
    bridge.add(
        REFUND, 50, 20, {"plan_tier": "business", "region": "eu", "device": "ios"}
    )
    bridge.add(
        REFUND, 50, 30, {"plan_tier": "business", "region": "us", "device": "ios"}
    )
    bridge.add(REFUND, 50, 45, {"plan_tier": "free", "region": "eu", "device": "ios"})
    bridge.add(REFUND, 50, 45, {"plan_tier": "free", "region": "us", "device": "ios"})


def test_suggestions_rank_by_how_much_they_explain(observe_project, monkeypatch):
    run = report_run(observe_project)
    suggest_fixture(Bridge(monkeypatch))

    items = bridge_suggest(observe_project, run)

    assert [item["key"] for item in items] == ["plan_tier", "region"]
    assert items[0]["key"] == "plan_tier"
    assert items[0]["top"] is True
    assert all(item["top"] is False for item in items[1:])
    assert "device" not in [item["key"] for item in items]
    assert items[0]["type"] == "attribute"
    assert items[0]["topic_id"] == REFUND
    assert items[0]["gap_label"] == "↓40"
    # A raw key with no product name reads in sentence case, in the menu and
    # in the reason next to it alike.
    assert items[0]["why"] == "Plan tier = business is 40 points lower on Refund status"
    assert [item["label"] for item in items] == ["Plan tier", "Region"]
    # How many values each holds ("Plan tier · 2 values" in New grouping).
    assert [item["distinct"] for item in items] == [2, 2]
    # The worst group's own value and the rest of its topic's, for a card
    # that draws the one against the other (business 50% vs free 90%).
    assert items[0]["group_value"] == pytest.approx(0.5)
    assert items[0]["rest_value"] == pytest.approx(0.9)


def test_property_labels_are_sentence_case():
    assert split_service.property_label("prompt_version") == "Prompt version"
    assert split_service.property_label("service_version") == "Service version"
    assert split_service.property_label("language") == "Language"
    assert split_service.property_label("metadata.plan_tier") == "Plan tier"
    # Initialisms keep their capitals.
    assert split_service.property_label("ide") == "IDE"
    assert split_service.property_label("metadata.repo_url") == "Repo URL"


def test_system_fields_use_their_name_in_the_reason(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 22, {"prompt_version": "v2.4"})
    bridge.add(REFUND, 100, 91, {"prompt_version": "v2.3"})

    (item,) = bridge_suggest(observe_project, run)

    assert item["type"] == "system"
    # Sentence case, as every other attribute name.
    assert item["label"] == "Prompt version"
    assert item["why"] == "Prompt version = v2.4 is 36 points lower on Refund status"


def test_a_lower_is_better_measure_reads_higher(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 40, {"route": "slow"}, metrics={"cost_usd": 0.13})
    bridge.add(REFUND, 100, 100, {"route": "fast"}, metrics={"cost_usd": 0.1})

    (item,) = bridge_suggest(observe_project, run, measure="cost_per_session")

    assert item["gap_label"] == "↑30%"
    assert item["why"] == "Route = slow is 30% higher on Refund status"


def test_many_valued_and_annotation_keys_are_never_suggested(
    observe_project, monkeypatch
):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    for i in range(12):
        bridge.add(REFUND, 12, 0 if i == 0 else 12, {"customer": f"c{i}"})
    bridge.add(LOGIN, 40, 10, {"annotation.Quality": "bad"})
    bridge.add(LOGIN, 60, 55, {"annotation.Quality": "good"})

    assert bridge_suggest(observe_project, run) == []


def test_skill_file_read_keys_are_never_suggested(observe_project, monkeypatch):
    # fi.skill groups the sessions exactly as plan_tier does, so it would tie
    # with it and come first by key.
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 22, {"fi.skill": True, "plan_tier": "business"})
    bridge.add(REFUND, 100, 91, {"fi.skill": False, "plan_tier": "free"})

    items = bridge_suggest(observe_project, run)

    assert [item["key"] for item in items] == ["plan_tier"]


def test_ties_are_ordered_by_key(observe_project, monkeypatch):
    run = report_run(observe_project)
    bridge = Bridge(monkeypatch)
    bridge.add(REFUND, 40, 20, {"zone": "a", "area": "a"})
    bridge.add(REFUND, 100, 90, {"zone": "b", "area": "b"})

    items = bridge_suggest(observe_project, run)

    assert [item["key"] for item in items] == ["area", "zone"]
    assert items == bridge_suggest(observe_project, run)


# ── Parity with measures.value() ────────────────────────────────────────────
PARITY_MEASURES = (
    "resolution_rate",
    "ended_badly",
    "escalation_rate",
    "unresolved_rate",
    "error_share",
    "cost_per_session",
    "latency_p50",
    "latency_p95",
    "sentiment_avg",
    "signal_reasked",
    "signal_corrected",
    "signal_left_mid",
    "signal_asked_human",
    "frustrated_share",
    "satisfied_share",
    "confused_share",
)


@pytest.mark.parametrize("measure_id", PARITY_MEASURES)
def test_a_split_row_matches_measures_value(observe_project, measure_id):
    from tracer.models.topics import TopicSessionFact
    from tracer.services.topics import measures

    refunds = topic(observe_project, "Refund status")
    outcomes = [
        "resolved",
        "partially_resolved",
        "escalated",
        "unresolved",
        "abandoned",
        "unclear",
    ]
    feelings = ["satisfied", "neutral", "confused", "frustrated", ""]
    for i in range(23):
        live_fact(
            observe_project,
            refunds,
            attrs={"env": "prod"},
            outcome=outcomes[i % len(outcomes)],
            sentiment=(i % 5) + 1 if i % 4 else None,
            feeling=feelings[i % len(feelings)],
            failure_present=i % 3 == 0,
            signals={
                "reasked": i % 2,
                "corrected": int(i % 3 == 0),
                "left_mid": int(i % 5 == 0),
                "asked_human": int(i % 7 == 0),
            },
            metrics={
                "cost_usd": 0.01 * (i + 1),
                "latency_ms": 100 + 37 * i,
                "error_count": i % 4,
            },
        )

    result = live_split(observe_project, "env", measure=measure_id)
    expected, measured = measures.reading(
        measure_id,
        TopicSessionFact.objects.filter(project=observe_project, deleted=False),
    )

    row = row_of(result, str(refunds.id))
    assert expected is not None
    assert row["value"] == pytest.approx(round(float(expected), 4), abs=1e-9)
    # And over as many sessions: not those with no sentiment, or no feeling.
    [cell] = row["cells"]
    assert (cell["sessions"], cell["measured"]) == (23, measured)
    assert (measured < 23) == (
        measure_id == "sentiment_avg"
        or measure_id in ("frustrated_share", "satisfied_share", "confused_share")
    )


# ── Many properties over one read ───────────────────────────────────────────
def prop_of(key, kind="attribute", value_type="string"):
    return {"key": key, "type": kind, "value_type": value_type, "label": ""}


BATCH_PROPS = [
    prop_of("prompt_version", "system"),
    prop_of("plan_tier"),
    prop_of("retries", value_type="number"),
    prop_of("missing_key"),
]


def test_a_batch_split_equals_the_split_of_each_property(observe_project):
    refunds = topic(observe_project, "Refund status")
    login = topic(observe_project, "Login")
    for i in range(90):
        live_fact(
            observe_project,
            refunds if i % 2 else login,
            attrs={
                "prompt_version": "v2.4" if i % 3 else "v2.3",
                "plan_tier": ["free", "business", "team"][i % 3],
                "retries": i % 5,
            },
            outcome="resolved" if i % 4 else "unresolved",
        )

    batch = split_service.read_batch(
        observe_project,
        lens="want",
        props=BATCH_PROPS,
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
    )

    assert batch.size == 90
    for prop in BATCH_PROPS:
        alone = live_split(observe_project, prop["key"], kind=prop["type"])
        together = split_service.split_batch(batch, prop=prop, filters=[])
        if alone["blocked"] is None:
            assert together == alone
        else:
            # A batch split suggests no other property.
            assert together["blocked"]["reason"] == alone["blocked"]["reason"]
            assert together["blocked"]["message"] == alone["blocked"]["message"]
            assert together["blocked"]["suggestions"] == []


def test_the_joined_read_equals_the_newest_units_read(observe_project, monkeypatch):
    """Read unit by unit (as a measure only measures.value() computes is), a
    scope within the limit is read in one join; a larger one by its newest
    assignments, then their facts. With the limit at the scope's size, both
    read every unit: the splits are the same."""
    monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    refunds = topic(observe_project, "Refund status")
    login = topic(observe_project, "Login")
    for i in range(60):
        live_fact(
            observe_project,
            refunds if i % 2 else login,
            attrs={"plan_tier": ["free", "business", "team"][i % 3], "retries": i % 4},
            outcome="resolved" if i % 3 else "unresolved",
            metrics={"cost_usd": 0.01 * (i + 1)},
        )
    joined = live_split(observe_project, "plan_tier")
    joined_cost = live_split(observe_project, "plan_tier", measure="cost_per_session")
    joined_batch = split_service.read_batch(
        observe_project,
        lens="want",
        props=BATCH_PROPS,
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=[str(refunds.id)],
    )

    calls = []
    real = split_service._fact_topics

    def counted(*args, **kwargs):
        calls.append(kwargs["limit"])
        return real(*args, **kwargs)

    monkeypatch.setattr(split_service, "_joined_rows", lambda *a, **k: None)
    monkeypatch.setattr(split_service, "_fact_topics", counted)
    assert live_split(observe_project, "plan_tier") == joined
    assert (
        live_split(observe_project, "plan_tier", measure="cost_per_session")
        == joined_cost
    )
    by_assignments = split_service.read_batch(
        observe_project,
        lens="want",
        props=BATCH_PROPS,
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=[str(refunds.id)],
    )
    assert calls, "the newest-units path was read"
    assert len(joined_batch.units) == len(by_assignments.units) == 30

    def keyed(batch):
        return sorted(
            (unit["unit_id"], unit["topic_id"], unit["m"]) for unit in batch.units
        )

    assert keyed(joined_batch) == keyed(by_assignments)
    for prop in BATCH_PROPS:
        assert split_service.split_batch(
            joined_batch, prop=prop, filters=[]
        ) == split_service.split_batch(by_assignments, prop=prop, filters=[])


def test_a_scope_over_the_limit_reads_its_newest_units(observe_project, monkeypatch):
    refunds = topic(observe_project, "Refund status")
    for i in range(12):
        live_fact(
            observe_project,
            refunds,
            attrs={"plan_tier": "free" if i % 2 else "team"},
            started_at=NOW - timedelta(hours=1 + i),
        )
    monkeypatch.setattr(split_service, "SPLIT_MAX_UNITS", 5)
    result = live_split(observe_project, "plan_tier")
    assert result["sessions_total"] == 5


# ── Grouped reads equal unit reads ──────────────────────────────────────────
GROUPED_MEASURES = (
    "resolution_rate",
    "ended_badly",
    "error_share",
    "cost_per_session",
    "latency_p50",
    "latency_p95",
    "sentiment_avg",
    "signal_reasked",
    "frustrated_share",
    "eval:cfg-tone",
    "attr:beta",
)
PARITY_PROPS = [
    prop_of("region"),
    prop_of("beta"),
    prop_of("retries", value_type="number"),
    prop_of("mixed"),
    prop_of("blank"),
    prop_of("cfg-tone", "eval"),
]


def parity_facts(project):
    """Units holding every kind of value a split groups: text with more than
    ten values (some padded), booleans, numbers with a mass at zero, numbers
    beside text, empty text, an eval's label and pass, units without the
    key, and every kind of measure reading (numbers stored as text too)."""
    refunds = topic(project, "Refund status")
    login = topic(project, "Login")
    outcomes = [
        "resolved",
        "partially_resolved",
        "escalated",
        "unresolved",
        "abandoned",
        "unclear",
    ]
    feelings = ["satisfied", "neutral", "confused", "frustrated", ""]
    for i in range(150):
        attrs = {
            "region": f"r{i % 13:02d}" if i % 11 else f" r{i % 13:02d} ",
            "beta": bool(i % 3),
            "retries": 0 if i % 4 == 0 else (i % 9) * 1.5,
            "mixed": "7" if i % 5 == 0 else i % 3,
            "blank": "" if i % 6 == 0 else "x",
        }
        if i % 7 == 0:
            del attrs["region"], attrs["retries"]
        evals = {
            "cfg-tone": {
                "passed": i % 4 != 0,
                "score": (i % 10) / 10,
                "label": "Kind" if i % 6 == 0 else "",
            }
        }
        metrics = {
            "cost_usd": 0.01 * (i % 17) + 0.003,
            "latency_ms": 100 + 37 * (i % 23),
            "error_count": i % 4,
        }
        if i % 10 == 0:
            metrics = {"cost_usd": "0.5", "error_count": "2"}
        live_fact(
            project,
            refunds if i % 2 else login,
            attrs=attrs,
            evals={} if i % 9 == 0 else evals,
            outcome=outcomes[i % len(outcomes)],
            sentiment=(i % 5) - 2 if i % 4 else None,
            feeling=feelings[i % len(feelings)],
            failure_present=i % 3 == 0,
            signals={"reasked": i % 2},
            metrics=metrics,
            started_at=NOW - timedelta(minutes=i + 1),
        )
    return refunds, login


def parity_reads(project, measure_id, topic_ids, filters=()):
    """Every parity property split on its own and from one batch."""
    alone = [
        split_service.split(
            project,
            lens="want",
            prop=prop,
            measure_id=measure_id,
            window=WINDOW,
            unit_ids=None,
            topic_ids=topic_ids,
            source="live",
            run_id=None,
            filters=list(filters),
        )
        for prop in PARITY_PROPS
    ]
    batch = split_service.read_batch(
        project,
        lens="want",
        props=PARITY_PROPS,
        measure_id=measure_id,
        window=WINDOW,
        unit_ids=None,
        topic_ids=topic_ids,
    )
    together = [
        split_service.split_batch(batch, prop=prop, filters=list(filters))
        for prop in PARITY_PROPS
    ]
    return alone, together, batch.size


@pytest.mark.parametrize("measure_id", GROUPED_MEASURES)
def test_a_grouped_read_equals_the_units_read_one_by_one(
    observe_project, monkeypatch, measure_id
):
    """The units counted by topic, value and reading in the database split
    exactly as the units read one by one: every value, cell and row."""
    refunds, _ = parity_facts(observe_project)
    scopes = [
        (None, ()),
        ([str(refunds.id)], ()),
        (None, (wire("region", "in", ["r01", "r02", "r03"]),)),
    ]
    grouped = [parity_reads(observe_project, measure_id, t, f) for t, f in scopes]
    assert grouped[0][2] == 150
    assert any(r["blocked"] is None for r in grouped[0][0])

    monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    one_by_one = [parity_reads(observe_project, measure_id, t, f) for t, f in scopes]
    assert grouped == one_by_one


@pytest.mark.parametrize("one_by_one", [False, True], ids=["grouped", "one-by-one"])
def test_a_split_of_the_whole_lens_counts_the_sessions_in_no_topic(
    observe_project, monkeypatch, one_by_one
):
    """The unsorted sessions and a hidden topic's are in the values' counts and
    in a row of their own, whichever read counts them; none of its values is
    called out, and a page that splits one topic has no such row."""
    project = observe_project
    live(project)
    if one_by_one:
        monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    refunds = topic(project, "Refunds")
    hidden = topic(project, "Old topic", status=TopicStatus.HIDDEN)
    for owner, country, resolved, unresolved in (
        (refunds, "US", 30, 10),
        (refunds, "DE", 5, 35),
        (hidden, "RU", 2, 0),
        (None, "RU", 0, 90),
        (None, "US", 40, 0),
        (None, "DE", 40, 0),
    ):
        for outcome, n in (("resolved", resolved), ("unresolved", unresolved)):
            for _ in range(n):
                fact = live_fact(
                    project, refunds, attrs={"country": country}, outcome=outcome
                )
                store.assign(
                    project,
                    "want",
                    fact,
                    str(owner.id) if owner else None,
                    assigned_by="human",
                    taxonomy_version=1,
                )

    def split(**kwargs):
        return split_service.split(
            project,
            lens="want",
            prop={"key": "country", "type": "attribute", "value_type": "string"},
            measure_id="resolution_rate",
            window=WINDOW,
            unit_ids=None,
            source="live",
            run_id=None,
            filters=[],
            **kwargs,
        )

    result = split(topic_ids=None, with_other=True)
    assert [(v["v"], v["sessions"]) for v in result["values"]] == [
        ("RU", 92),
        ("DE", 80),
        ("US", 80),
    ]
    assert result["sessions_total"] == 252
    (row,) = result["rows"]
    assert row["topic_id"] == str(refunds.id) and row["sessions"] == 80
    assert cell_of(row, "DE")["worse"]
    other = result["other"]
    assert other["sessions"] == 172 and other["quiet"] and other["gap"] is None
    assert cell_of(other, "RU")["value"] == pytest.approx(2 / 92, abs=1e-4)
    assert not any(cell["worse"] or cell["better"] for cell in other["cells"])

    one = split(topic_ids=[str(refunds.id)], with_other=True)
    assert one["other"] is None and one["sessions_total"] == 80
    # Who is hit hardest and the suggestions read the topics alone.
    assert split(topic_ids=None)["other"] is None

    # A lens with an Other topic of its own counts them there.
    own = topic(project, "other")
    result = split(topic_ids=None, with_other=True)
    assert result["other"] is None
    assert row_of(result, str(own.id))["sessions"] == 172


@pytest.mark.parametrize("one_by_one", [False, True], ids=["grouped", "one-by-one"])
def test_sessions_in_no_topic_take_no_place_from_the_topics(
    observe_project, monkeypatch, one_by_one
):
    """Each has the limit to itself: a topic's row is the same with and without
    the sessions in no topic beside it, however many and however new they are,
    and the note says which of the two was cut."""
    project = observe_project
    live(project)
    if one_by_one:
        monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    refunds = topic(project, "Refunds")

    def add(n, hours, placed):
        for i in range(n):
            fact = live_fact(
                project,
                refunds,
                attrs={"country": "US" if i % 2 else "DE"},
                outcome="resolved" if i % 4 else "unresolved",
                started_at=NOW - timedelta(hours=hours, minutes=i),
            )
            if not placed:
                store.assign(
                    project,
                    "want",
                    fact,
                    None,
                    assigned_by="human",
                    taxonomy_version=1,
                )

    add(40, 48, placed=True)
    add(60, 1, placed=False)

    def split(**kwargs):
        return split_service.split(
            project,
            lens="want",
            prop={"key": "country", "type": "attribute", "value_type": "string"},
            measure_id="resolution_rate",
            window=WINDOW,
            unit_ids=None,
            topic_ids=None,
            source="live",
            run_id=None,
            filters=[],
            **kwargs,
        )

    def seen(limit):
        monkeypatch.setattr(split_service, "SPLIT_MAX_UNITS", limit)
        alone, both = split(), split(with_other=True)
        assert row_of(both, str(refunds.id)) == row_of(alone, str(refunds.id))
        return (
            row_of(both, str(refunds.id))["sessions"],
            both["other"]["sessions"],
            both["sessions_total"],
            both["note"],
        )

    assert seen(60) == (40, 60, 100, None)
    assert seen(50) == (40, 50, 90, "Other: newest 50 sessions only")
    assert seen(30) == (
        30,
        30,
        60,
        "Topics and Other: newest 30 sessions of each only",
    )
    add(30, 72, placed=True)
    assert seen(60) == (60, 60, 120, "Topics: newest 60 sessions only")


def sdk_vote(i: int, down: bool) -> tuple[str, object]:
    return "thumbs_down", down


def annotation_vote(i: int, down: bool) -> tuple[str, object]:
    """A thumbs annotation's vote, as a word or as a yes/no (true is up)."""
    if i // 6 % 2:
        return "annotation.thumbs", "down" if down else "up"
    return "annotation.thumbs", not down


def thumbs_facts(project, vote=sdk_vote):
    """Units of two topics and three plans, four in five holding a vote:
    ``{(topic id, plan): their fact ids}``."""
    owners = [topic(project, "Refund status"), topic(project, "Login")]
    cells = defaultdict(list)
    for i in range(72):
        owner, plan = owners[i % 2], ["free", "business", "team"][i // 2 % 3]
        attrs: dict[str, object] = {"plan_tier": plan}
        if i % 5:
            key, held = vote(i, i % 7 < 3)
            attrs[key] = held
        fact = live_fact(project, owner, attrs=attrs)
        cells[(str(owner.id), plan)].append(fact.id)
    return cells


def units_read_one_by_one(*args, **kwargs):
    raise AssertionError("the units were read one by one")


def test_the_thumbs_down_rate_is_counted_in_the_database(observe_project, monkeypatch):
    """It reads the project's thumbs-down attribute: every value is what
    measures.value() gives over that value's own facts, in one grouped read."""
    cells = thumbs_facts(observe_project)
    monkeypatch.setattr(split_service, "_load_live", units_read_one_by_one)
    monkeypatch.setattr(split_service, "_joined_rows", units_read_one_by_one)

    result = live_split(observe_project, "plan_tier", measure="thumbs_down_rate")

    assert result["sessions_total"] == 72
    for (topic_id, plan), ids in cells.items():
        cell = cell_of(row_of(result, topic_id), plan)
        facts = TopicSessionFact.objects.filter(id__in=ids)
        expected = topic_measures.value("thumbs_down_rate", facts)
        assert expected is not None
        assert cell["value"] == pytest.approx(expected, abs=5e-5)
        assert cell["sessions"] == len(ids)
    # Many properties over one read (Who is hit hardest) read the same.
    batch = split_service.read_batch(
        observe_project,
        lens="want",
        props=[prop_of("plan_tier")],
        measure_id="thumbs_down_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
    )
    together = split_service.split_batch(batch, prop=prop_of("plan_tier"), filters=[])
    assert together["rows"] == result["rows"]


def test_annotation_thumbs_votes_are_counted_in_the_database(
    observe_project, monkeypatch
):
    """Words and yes/no votes of a thumbs annotation (true is up): every
    value is measures.value() over its own facts, grouped or one by one."""
    cells = thumbs_facts(observe_project, vote=annotation_vote)
    with monkeypatch.context() as patched:
        patched.setattr(split_service, "_load_live", units_read_one_by_one)
        patched.setattr(split_service, "_joined_rows", units_read_one_by_one)
        result = live_split(observe_project, "plan_tier", measure="thumbs_down_rate")

    assert result["sessions_total"] == 72
    for (topic_id, plan), ids in cells.items():
        cell = cell_of(row_of(result, topic_id), plan)
        facts = TopicSessionFact.objects.filter(id__in=ids)
        expected = topic_measures.value("thumbs_down_rate", facts)
        assert expected is not None
        assert cell["value"] == pytest.approx(expected, abs=5e-5)
        assert cell["sessions"] == len(ids)

    monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    one_by_one = live_split(observe_project, "plan_tier", measure="thumbs_down_rate")
    assert one_by_one["rows"] == result["rows"]


def test_an_asked_thumbs_id_reads_no_votes(observe_project, monkeypatch):
    """Only the id the thumbs-down rate resolves to reads annotation votes."""
    thumbs_facts(observe_project, vote=annotation_vote)
    monkeypatch.setattr(split_service, "_load_live", units_read_one_by_one)
    result = live_split(
        observe_project, "plan_tier", measure="thumbs:annotation.thumbs"
    )
    assert result["sessions_total"] == 72
    for row in result["rows"]:
        assert row["value"] is None
        assert all(cell["value"] is None for cell in row["cells"])


def test_a_higher_thumbs_down_rate_is_worse_whatever_its_key(observe_project):
    """The measure keeps its own direction: an annotation named only
    "thumbs" would read as higher is better on its own."""
    refunds = topic(observe_project, "Refund status")
    for i in range(80):
        down = i % 2 == 0
        live_fact(
            observe_project,
            refunds,
            attrs={
                "plan_tier": "free" if down else "team",
                "annotation.thumbs": "down" if down else "up",
            },
        )
    result = live_split(observe_project, "plan_tier", measure="thumbs_down_rate")
    row = row_of(result, str(refunds.id))
    assert cell_of(row, "free")["worse"] and not cell_of(row, "team")["worse"]


@pytest.mark.parametrize(
    "measure",
    ["thumbs_down_rate", "custom:measure", "attr:fi", "thumbs:annotation.thumbs"],
)
def test_a_measure_no_unit_has_a_reading_of_still_counts_the_units(
    observe_project, monkeypatch, measure
):
    """No thumbs-down attribute, an id measures.py refuses, a key never read
    back: the units are counted by value in the database, each value null."""
    refunds = topic(observe_project, "Refund status")
    for i in range(6):
        live_fact(
            observe_project, refunds, attrs={"plan_tier": ["free", "team"][i % 2]}
        )
    monkeypatch.setattr(split_service, "_load_live", units_read_one_by_one)
    result = live_split(observe_project, "plan_tier", measure=measure)
    row = row_of(result, str(refunds.id))
    assert (row["sessions"], row["value"], row["quiet"]) == (6, None, True)
    assert [(c["sessions"], c["value"]) for c in row["cells"]] == [(3, None)] * 2


def test_a_grouped_scope_over_the_limit_reads_the_same_newest_units(
    observe_project, monkeypatch
):
    parity_facts(observe_project)
    monkeypatch.setattr(split_service, "SPLIT_MAX_UNITS", 40)
    grouped = parity_reads(observe_project, "resolution_rate", None)
    assert grouped[2] == 40
    assert grouped[0][0]["note"].startswith("Newest 40 sessions only")

    monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    assert parity_reads(observe_project, "resolution_rate", None) == grouped


def test_a_live_suggestion_reads_the_gap_split_view_shows(observe_project, monkeypatch):
    """Suggested on live Topics names the keys its newest units hold, and
    reads each key's gap on every unit a split of it reads: a gap only the
    newest units show is no suggestion, and a suggestion's gap is the
    split's."""
    monkeypatch.setattr(split_service, "SUGGEST_MAX_UNITS", 60)
    refunds = topic(observe_project, "Refund status")
    # The newest 60: Hindi on v2.4, none resolved; English on v2.3, all.
    for i in range(60):
        hindi = i % 2 == 0
        live_fact(
            observe_project,
            refunds,
            attrs={
                "language": "hi" if hindi else "en",
                "prompt_version": "v2.4" if hindi else "v2.3",
            },
            outcome="unresolved" if hindi else "resolved",
            started_at=NOW - timedelta(minutes=i + 1),
        )
    # Older, all on v2.3: over every unit Hindi and English both resolve 50%.
    for i in range(340):
        hindi = i % 2 == 0
        resolved = i // 2 < (100 if hindi else 70)
        live_fact(
            observe_project,
            refunds,
            attrs={"language": "hi" if hindi else "en", "prompt_version": "v2.3"},
            outcome="resolved" if resolved else "unresolved",
            started_at=NOW - timedelta(hours=2, minutes=i),
        )

    items = split_service.suggest(
        observe_project,
        lens="want",
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        source="live",
        run_id=None,
        topic_id=None,
    )

    assert [item["key"] for item in items] == ["prompt_version"]
    # Among the newest 60 units it holds two values.
    assert items[0]["distinct"] == 2
    row = row_of(live_split(observe_project, "prompt_version"), str(refunds.id))
    assert items[0]["gap"] == row["gap"]
    assert items[0]["gap_label"] == row["gap_label"]
    assert row_of(live_split(observe_project, "language"), str(refunds.id))["quiet"]


def test_the_picker_lists_every_attribute_the_units_hold(observe_project):
    """The keys the scope's newest units hold, most held first, typed, with
    the server's own split keys left out: the picker's Attributes lists them
    whatever the property catalog holds."""
    refunds = topic(observe_project, "Refund status")
    for i in range(6):
        live_fact(
            observe_project,
            refunds,
            attrs={
                "language": "hi" if i % 2 else "en",
                "turns": i,
                **({"vip": True} if i < 2 else {}),
                "prompt_version": "v2.4",
            },
        )

    keys = split_service.attribute_keys(
        observe_project, lens="want", window=WINDOW, unit_ids=None
    )

    assert keys == [
        {"key": "language", "value_type": "string", "distinct": 2, "units": 6},
        {"key": "turns", "value_type": "number", "distinct": 6, "units": 6},
        {"key": "vip", "value_type": "bool", "distinct": 1, "units": 2},
    ]
    # Read from every unit and not cut short: every key the units hold.
    read, whole = split_service.attribute_keys_read(
        observe_project, lens="want", window=WINDOW, unit_ids=None
    )
    assert read == keys
    assert whole is True


def test_attribute_keys_cut_short_are_not_whole(observe_project, monkeypatch):
    """A key list read from the newest units only, or cut at its cap, may
    leave out keys older units hold, which a split (reading up to
    SPLIT_MAX_UNITS) would find: such a list is not whole."""
    refunds = topic(observe_project, "Refund status")
    for i in range(6):
        live_fact(
            observe_project,
            refunds,
            attrs={"language": "en", "turns": i, "vip": True},
        )

    monkeypatch.setattr(split_service, "SUGGEST_MAX_UNITS", 4)
    keys, whole = split_service.attribute_keys_read(
        observe_project, lens="want", window=WINDOW, unit_ids=None
    )
    assert [item["key"] for item in keys] == ["language", "turns", "vip"]
    assert whole is False


def test_attribute_keys_at_their_cap_are_not_whole(observe_project, monkeypatch):
    refunds = topic(observe_project, "Refund status")
    for i in range(3):
        live_fact(
            observe_project,
            refunds,
            attrs={"language": "en", "turns": i, "vip": True},
        )

    monkeypatch.setattr(split_service, "ATTRIBUTE_KEYS_MAX", 2)
    keys, whole = split_service.attribute_keys_read(
        observe_project, lens="want", window=WINDOW, unit_ids=None
    )
    assert [item["key"] for item in keys] == ["language", "turns"]
    assert whole is False


def test_grouped_reads_hold_no_skill_file_read_evidence(observe_project):
    """The picker's keys and a live split, both grouped reads: a key whose
    values are never read back is never listed, and each value is read
    without the evidence, so one that reads as nothing is not set."""
    refunds = topic(observe_project, "Refund status")
    path = "/srv/skills/pdf-tools/SKILL.md"
    # Cut short, so nothing of it can be shown free of evidence.
    cut_short = '{"files_read": {"path": "' + path + '"'
    named = json.dumps({"name": "pdf-tools", "files_read": {"path": path}})
    for i in range(6):
        live_fact(
            observe_project,
            refunds,
            attrs={
                "language": "hi" if i % 2 else "en",
                "fi.skill": "pdf-tools",
                "fi.skill.files_read.dropped_count": i,
                "agent.fi.skill": cut_short if i < 2 else named if i < 4 else "",
            },
        )

    keys = split_service.attribute_keys(
        observe_project, lens="want", window=WINDOW, unit_ids=None
    )
    result = live_split(observe_project, "agent.fi.skill")

    assert keys == [
        {"key": "language", "value_type": "string", "distinct": 2, "units": 6},
        {"key": "agent.fi.skill", "value_type": "string", "distinct": 1, "units": 2},
    ]
    assert path not in json.dumps(result)
    values = by_v(result)
    assert values['{"name": "pdf-tools"}']["sessions"] == 2
    assert values[split_service.UNSET]["sessions"] == 4


def test_counted_readings_average_as_the_readings_one_by_one():
    measure = split_service._measure("cost_per_session", "live")
    readings = [0.1, 0.2, 0.3, None, None, 2, 2, 2, 0.30000000000000004]
    pairs = [(0.1, 1), (0.2, 1), (0.3, 1), (None, 2), (2, 3), (0.30000000000000004, 1)]
    assert split_service._aggregate_counted(measure, pairs) == split_service._aggregate(
        measure, readings
    )
    p95 = split_service._measure("latency_p95", "live")
    assert split_service._aggregate_counted(p95, pairs) == split_service._aggregate(
        p95, readings
    )


def test_a_batch_refuses_a_property_it_did_not_read(observe_project):
    batch = split_service.read_batch(
        observe_project,
        lens="want",
        props=[prop_of("plan_tier")],
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
    )
    with pytest.raises(LookupError):
        split_service.split_batch(batch, prop=prop_of("region"), filters=[])
    blocked = split_service.split_batch(
        batch, prop={"key": "trace_id", "type": "system"}, filters=[]
    )
    assert blocked["blocked"]["reason"] == "ineligible"


# ── unit_values() ───────────────────────────────────────────────────────────
def test_unit_values_read_facts_then_unit_data(observe_project, monkeypatch):
    from tracer.services.topics import unit_data

    refunds = topic(observe_project, "Refund status")
    config_id = str(uuid.uuid4())
    fact = live_fact(
        observe_project,
        refunds,
        attrs={"tool_name": "search", "annotation.Quality": "good"},
        evals={config_id: {"passed": False, "score": None, "label": None}},
    )
    report_only = str(uuid.uuid4())
    calls = []

    def attrs_for_units(project_id, unit, ids, window):
        calls.append(list(ids))
        assert window[1] - window[0] == timedelta(days=30)
        return {report_only: {"tool_name": "refund_api"}}

    monkeypatch.setattr(unit_data, "attrs_for_units", attrs_for_units)

    values = split_service.unit_values(
        observe_project, "sessions", [fact.unit_id, report_only], "tool.name"
    )
    assert values == {fact.unit_id: "search", report_only: "refund_api"}
    assert calls == [[report_only]]

    assert split_service.unit_values(
        observe_project, "sessions", [fact.unit_id], f"eval:{config_id}"
    ) == {fact.unit_id: "Failed"}
    assert split_service.unit_values(
        observe_project, "sessions", [fact.unit_id], "annotation:Quality"
    ) == {fact.unit_id: "good"}
