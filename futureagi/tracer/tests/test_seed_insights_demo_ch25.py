"""The Insights demo seed on a real ClickHouse (the v2 schema in a database of
its own): the transcript drawer, its endpoint and the example cards read the
seeded spans; the hub filter, Split by under it and the Topics dims agree
with each unit's reading; the Ask runs' sample is the app's own and its
summary counts the answers derived from the readings; a reset of a
``--span-units`` run with a new ``--end``, or with no spans, leaves nothing of
the run before; a reset of a run of every unit writes a new copy of each
project, which every span rollup counts once.

It skips when no test ClickHouse is named, like the other live ClickHouse
modules."""

from __future__ import annotations

import dataclasses
import json
import time
from collections import Counter
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from rest_framework import status

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.management.commands import _insights_demo_ask as demo_ask
from tracer.management.commands import _insights_demo_spans as demo_spans
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicAssignment, TopicSessionFact
from tracer.services.clickhouse.v2 import collector_tombstones, trace_writer
from tracer.services.clickhouse.v2.query_service import (
    V2AnalyticsQueryService,
    reset_v2_query_client,
)
from tracer.services.topics import scope, transcript, unit_data
from tracer.services.why.collectors import eval as eval_lane
from tracer.tests._topics import switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.tests.test_seed_insights_demo import _end
from tracer.views.topics.sessions import _example_cards, pick_examples

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SCALE = 0.01
SPAN_UNITS = 150
SUMMARY = "/tracer/instant-eval/summary/"
TRANSCRIPT = "/tracer/topics/transcript/"
SPLIT = "/tracer/topics/split/"
PLAN_TIER = {"key": "plan_tier", "type": "attribute", "value_type": "string"}
CHANNEL = {"key": "channel", "type": "attribute", "value_type": "string"}


@pytest.fixture(scope="module")
def ch_database():
    """One owned database with the repo's v2 schema."""
    with _ch_test_owned_database("test_seed_insights_demo_") as database:
        _ch_test_apply_v2_schema(database)
        yield database


def _reset_why_eval_table_cache() -> None:
    """Drop per-process eval hash-column probes across ClickHouse DB switches."""
    eval_lane._present.clear()
    eval_lane._absent_until.clear()


@pytest.fixture
def clickhouse(ch_database, settings):
    """Every reader and writer pointed at the owned database."""
    with _ch_test_native_client(database=ch_database) as native:
        connection = native.connection
        host, port = connection.host, connection.port
        user, password = connection.user, connection.password
    reset_v2_query_client()
    trace_writer._reset_client()
    _reset_why_eval_table_cache()
    settings.CLICKHOUSE_V2 = {
        "CH25_HOST": host,
        "CH25_TCP_PORT": port,
        "CH25_HTTP_PORT": _ch_test_http_port().port,
        "CH25_DATABASE": ch_database,
        "CH25_USER": user,
        "CH25_PASSWORD": password,
        "CH25_SERVER_ENFORCED_READONLY": False,
    }
    cache.clear()
    try:
        yield V2AnalyticsQueryService()
    finally:
        reset_v2_query_client()
        trace_writer._reset_client()
        _reset_why_eval_table_cache()
        cache.clear()


@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


@pytest.fixture(autouse=True)
def _jev_allowed():
    with patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False):
        yield


def _seed(organization, workspace, **options) -> str:
    out = StringIO()
    options.setdefault("scale", SCALE)
    options.setdefault("end", _end())
    options.setdefault("span_units", SPAN_UNITS)
    # The map's vectors and layout are covered in test_seed_insights_demo.
    options.setdefault("map_units", 0)
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        stdout=out,
        **options,
    )
    return out.getvalue()


def _project(organization, workspace, key="support") -> str:
    return str(seed.project_id(organization.id, workspace.id, key))


def _counted(service, project_id: str) -> dict:
    """What each span rollup counts for a project, and beside it (``*_live``)
    the same read from its live spans, with the rows every table holds."""

    def one(sql: str) -> dict:
        (row,) = service.execute_ch_query(sql, {"project": project_id}).data
        return {key: int(value) for key, value in row.items()}

    mine = "WHERE project_id = %(project)s"
    live = f"FROM spans FINAL {mine} AND is_deleted = 0"
    return {
        **one(
            "SELECT countMerge(n) AS hourly_spans, "
            "sumMerge(total_tokens_sum) AS hourly_tokens "
            f"FROM spans_hourly_rollup {mine}"
        ),
        **one(
            "SELECT countMerge(span_count) AS session_spans, "
            "uniqExact(trace_session_id) AS sessions "
            f"FROM spans_per_session {mine}"
        ),
        **one(
            "SELECT uniqExactMerge(uniq_traces_state) AS traces "
            f"FROM trace_count_rollup {mine}"
        ),
        **one(
            "SELECT count() AS hourly_spans_live, "
            "sum(toInt64(ifNull(total_tokens, 0))) AS hourly_tokens_live, "
            "countIf(trace_session_id IS NOT NULL) AS session_spans_live, "
            "uniqExact(trace_session_id) AS sessions_live, "
            f"uniqExactIf(trace_id, parent_span_id = '') AS traces_live {live}"
        ),
        **{
            f"{table}_rows": one(f"SELECT count() AS n FROM {table} {mine}")["n"]
            for table in ("spans", "traces", "trace_sessions", "end_users")
        },
    }


def _counts_one_run(counted: dict) -> bool:
    """Whether each rollup counts what the live spans hold, once."""
    names = [key for key in counted if f"{key}_live" in counted]
    assert len(names) == 5
    return all(counted[name] == counted[f"{name}_live"] for name in names)


def _spanned(service, project_id: str, column: str) -> set[str]:
    """The project's units with live root spans: ``trace_session_id`` for
    sessions, ``trace_id`` for traces."""
    rows = service.execute_ch_query(
        f"SELECT DISTINCT toString({column}) AS unit FROM spans FINAL "
        "WHERE project_id = %(project)s AND is_deleted = 0 "
        "AND parent_span_id = ''",
        {"project": project_id},
    ).data
    return {str(row["unit"]) for row in rows if row["unit"]}


def _live_traces(service, project_id: str) -> list[str]:
    """The project's traces with a live span."""
    rows = service.execute_ch_query(
        "SELECT DISTINCT trace_id FROM spans FINAL "
        "WHERE project_id = %(project)s AND is_deleted = 0",
        {"project": project_id},
    ).data
    return sorted(str(row["trace_id"]) for row in rows)


def _evidence_fact(project_id: str, topic_key: str) -> TopicSessionFact:
    """The unit a topic's root cause cites: always one with spans."""
    topic = Topic._base_manager.get(
        pk=seed.seed_id(project_id, "topic", "want", topic_key)
    )
    unit_id = topic.root_cause["evidence"][0]["unit_id"]
    return TopicSessionFact._base_manager.get(project_id=project_id, unit_id=unit_id)


def test_transcripts_read_each_units_own_turns(organization, workspace, clickhouse):
    _seed(organization, workspace)
    support = _project(organization, workspace)
    fact = _evidence_fact(support, "refund-status")
    loaded = transcript.load_turns(support, "sessions", [fact.unit_id])
    text = loaded[transcript.canonical_unit_id("sessions", fact.unit_id)]
    turns = transcript.parse_turns(
        text["content"], unit="sessions", broke_turn=fact.broke_turn
    )
    ask, reply, broke = transcript.ask_and_reply(turns)
    assert ask == fact.lens_readings["want"]["answer"]
    quote = next(q["quote"] for q in fact.quotes if q["turn"] == fact.broke_turn)
    assert (reply, broke) == (quote, fact.broke_turn)
    assert len(text["trace_ids"]) == fact.metrics["turns"]
    # The release's broke turn called the refund tool, which says pending.
    tools = [m for m in turns if m["role"] == "tool" and m["turn"] == broke]
    assert any("pending_settlement" in m["text"] for m in tools)

    coding = _project(organization, workspace, "coding")
    failed = (
        TopicSessionFact._base_manager.filter(
            project_id=coding, unit_id__in=_spanned(clickhouse, coding, "trace_id")
        )
        .exclude(broke_turn=None)
        .first()
    )
    assert failed is not None
    text = transcript.load_turns(coding, "traces", [failed.unit_id])[failed.unit_id]
    turns = transcript.parse_turns(text["content"], unit="traces", broke_turn=1)
    assert [m["text"] for m in turns if m["broke"]] == [failed.quotes[1]["quote"]]


def test_the_transcript_endpoint_opens_a_seeded_session(
    topics_on, auth_client, organization, workspace, clickhouse
):
    _seed(organization, workspace)
    support = _project(organization, workspace)
    fact = _evidence_fact(support, "refund-status")
    response = auth_client.get(
        TRANSCRIPT, {"project_id": support, "unit_id": fact.unit_id, "lens": "want"}
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["links"]["trace_url"]
    assert result["topic"]["name"] == "Refund status"
    labels = [chip["label"] for chip in result["chips"]]
    assert "Plan tier" in labels and "Prompt version" in labels
    broke = [m for m in result["turns"] if m["broke"]]
    assert [m["turn"] for m in broke] == [fact.broke_turn]


def test_example_cards_are_read_from_the_spans(organization, workspace, clickhouse):
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project(organization, workspace)
    project = Project._base_manager.get(pk=support)
    checked = 0
    for topic in seed.SUPPORT.want:
        # The cards' pool: the topic's newest units this week.
        rows = TopicAssignment._base_manager.filter(
            project_id=support,
            lens="want",
            topic_id=seed.seed_id(support, "topic", "want", topic.key),
            started_at__gte=end - timedelta(days=7),
        ).select_related("fact")
        pool = rows.order_by("-started_at", "-id")[:200]
        picks = pick_examples([row.fact for row in pool])
        if not picks:
            # At this scale "Other" can have no unit this week.
            continue
        checked += 1
        loaded = transcript.load_turns(support, "sessions", [f.unit_id for f in picks])
        # Every topic's cards open the newest units, and each has its text.
        assert {f.unit_id for f in picks} <= set(loaded)
        for fact, card in zip(
            picks, _example_cards(project, "sessions", picks), strict=True
        ):
            turns = transcript.parse_turns(
                loaded[fact.unit_id]["content"], broke_turn=fact.broke_turn
            )
            ask, reply, _ = transcript.ask_and_reply(turns)
            assert card["ask"] == transcript.cut(ask, 200)
            assert card["broke_reply"] == transcript.cut(reply, 200)
    assert checked >= len(seed.SUPPORT.want) - 1


def test_filters_and_dims_agree_with_each_reading(
    topics_on, auth_client, organization, workspace, clickhouse
):
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project(organization, workspace)
    window = (end - timedelta(days=7), end)
    spanned = _spanned(clickhouse, support, "trace_session_id")
    facts = {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(
            project_id=support, unit_id__in=spanned
        )
    }
    business = {
        unit_id
        for unit_id, fact in facts.items()
        if fact.attrs.get("plan_tier") == "business"
    }
    assert business
    plan_filter = {
        "column_id": "plan_tier",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "business",
        },
    }
    matched = scope.matching_unit_ids(support, "sessions", [plan_filter], window)
    assert matched == business

    # E14 under that filter reads only the matched sessions. Split by the
    # filtered key, it keeps one value, so there is nothing to split.
    body = {
        "project_id": support,
        "start": window[0].isoformat(),
        "end": window[1].isoformat(),
        "filters": [plan_filter],
    }
    by_plan = auth_client.post(SPLIT, {**body, "property": PLAN_TIER}, format="json")
    assert by_plan.status_code == status.HTTP_200_OK, by_plan.content
    result = by_plan.json()["result"]
    assert result["blocked"]["reason"] == "single_value_filter"
    assert "(business)" in result["blocked"]["message"]
    assert result["sessions_total"] == len(business)
    # Split by channel, each value counts only the business sessions.
    by_channel = auth_client.post(SPLIT, {**body, "property": CHANNEL}, format="json")
    assert by_channel.status_code == status.HTTP_200_OK, by_channel.content
    result = by_channel.json()["result"]
    assert result["blocked"] is None
    assert result["sessions_total"] == len(business)
    channels = Counter(facts[unit_id].attrs["channel"] for unit_id in business)
    counted = {value["label"]: value["sessions"] for value in result["values"]}
    assert counted == dict(channels)

    sample = sorted(facts)[:60]
    dims = unit_data.attrs_for_units(support, "sessions", sample, window)
    assert set(dims) == set(sample)
    for unit_id, found in dims.items():
        attrs = facts[unit_id].attrs
        for key in ("channel", "plan_tier", "country", "language"):
            assert found[key] == attrs[key]
        assert found["prompt_version"] == attrs["prompt_version"]
        assert found["model"] == attrs["model"]


def test_the_release_check_splits_by_the_version_its_origin_names(
    auth_client, organization, workspace, clickhouse, settings
):
    # Ask's split by version on, as the demo is seeded with it.
    settings.ASK_VERSION_SPLIT = True
    _seed(organization, workspace)
    support = _project(organization, workspace)
    task_id = seed.ask_id(support, demo_ask.REFUND_CHECK.key, "task")
    origin = demo_ask.why_origin(support)
    response = auth_client.get(
        SUMMARY,
        {
            "project_id": support,
            "eval_task_id": str(task_id),
            "tz": "UTC",
            "split": json.dumps(
                {"by": "prompt_version", "value": origin["split"]["value"]}
            ),
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    summary = response.json()["result"]
    assert summary["scope"]["origin"] == origin
    split = summary["split"]
    # Every row kept the version its spans ran, which the origin names.
    assert split["available"] is True
    assert split["with"]["n"] > 0 and split["without"]["n"] > 0
    assert split["with"]["n"] + split["without"]["n"] == summary["total"]
    config_id = str(seed.ask_id(support, demo_ask.REFUND_CHECK.key, "config"))

    def yes_share(side):
        answers = side["answers"][config_id]
        answered = sum(n for label, n in answers.items() if label in ("Yes", "No"))
        return answers.get("Yes", 0) / answered

    # The release's own failure ("Yes") is on its version only.
    assert yes_share(split["with"]) > yes_share(split["without"]) == 0


def test_the_ask_summary_counts_the_real_sample(
    auth_client, organization, workspace, clickhouse
):
    _seed(organization, workspace)
    support = _project(organization, workspace)
    facts = {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(project_id=support)
    }
    spanned = _spanned(clickhouse, support, "trace_session_id")
    handoff = {topic.key for topic in seed.SUPPORT.want if topic.handoff}
    names = {topic.name: topic.key for topic in seed.SUPPORT.want}
    for question in demo_ask.QUESTIONS:
        task_id = seed.ask_id(support, question.key, "task")
        run = InstantEvalRun.objects.get(eval_task_id=task_id)
        rows = list(
            InstantEvalRow.objects.filter(task_id=task_id).values_list(
                "row_id", flat=True
            )
        )
        assert rows and set(rows) <= spanned
        assert len(rows) == run.rows_requested

        def label(unit_id, key=question.key):
            fact = facts[unit_id]
            topic = names[fact.lens_readings["want"]["label"]]
            if key == "reason":
                return demo_ask.category(topic)
            yes = fact.outcome == "resolved" or (
                fact.outcome == "escalated" and topic in handoff
            )
            return "Yes" if yes else "No"

        response = auth_client.get(
            SUMMARY,
            {"project_id": support, "eval_task_id": str(task_id), "tz": "UTC"},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        summary = response.json()["result"]
        config_id = str(seed.ask_id(support, question.key, "config"))
        # The summary always lists the sessions Jev could not answer, here 0.
        assert summary["counts"][config_id] == {
            **Counter(map(label, rows)),
            "__error__": 0,
        }
        assert (summary["total"], summary["answered"], summary["pending"]) == (
            len(rows),
            len(rows),
            0,
        )


def test_a_new_end_leaves_nothing_of_the_run_before(
    organization, workspace, clickhouse
):
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project(organization, workspace)
    old_units = _spanned(clickhouse, support, "trace_session_id")
    old_traces = _live_traces(clickhouse, support)
    assert old_units and old_traces

    out = _seed(organization, workspace, end=end - timedelta(days=1), reset=True)
    assert "tombstoned" in out
    assert collector_tombstones.live_span_counts(support, old_traces) == {}
    unit = sorted(old_units)[0]
    assert transcript.load_turns(support, "sessions", [unit]) == {}
    new_units = _spanned(clickhouse, support, "trace_session_id")
    assert new_units and not new_units & old_units

    # The same --end again writes nothing.
    again = _seed(organization, workspace, end=end - timedelta(days=1), reset=True)
    assert "ClickHouse got 0 spans" in again
    assert _spanned(clickhouse, support, "trace_session_id") == new_units

    # A reset to no spans takes this run's rows out too, in both projects.
    coding = _project(organization, workspace, "coding")
    live = {key: _live_traces(clickhouse, key) for key in (support, coding)}
    assert all(live.values())
    out = _seed(organization, workspace, end=end, reset=True, span_units=0)
    assert "nothing written (--span-units 0)" in out
    for project_id, trace_ids in live.items():
        assert collector_tombstones.live_span_counts(project_id, trace_ids) == {}
        assert not _live_traces(clickhouse, project_id)
    assert not _spanned(clickhouse, support, "trace_session_id")


OWN_SPANS = 7


def _own_project(organization, workspace, at) -> str:
    """A project of the workspace's own, with one trace of ``OWN_SPANS``
    spans in ClickHouse, a second apart from ``at``."""
    from model_hub.models.ai_model import AIModel

    project = Project.no_workspace_objects.create(
        name="My own agent",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    root = demo_spans.span_id(project.pk, "own", 0)
    plan = demo_spans.Plan(project, seed.SUPPORT, [])
    plan.spans = [
        demo_spans._span(
            project,
            id=demo_spans.span_id(project.pk, "own", n),
            trace_id=demo_spans.trace_id(project.pk, "own", 1),
            parent_span_id=root if n else "",
            trace_session_id=str(seed.seed_id(project.pk, "own-session")),
            trace_name="own",
            name="own",
            observation_type="llm",
            latency_ms=1000,
            start_time=at + timedelta(seconds=n),
            end_time=at + timedelta(seconds=n + 1),
        )
        for n in range(OWN_SPANS)
    ]
    with demo_spans._client() as client:
        types = demo_spans._span_types(client)
        demo_spans._write_plan(
            client, plan, demo_spans.SMALL_BUDGET, time.time_ns(), types
        )
    return str(project.pk)


def test_a_reset_of_every_unit_is_counted_once_by_each_rollup(
    organization, workspace, clickhouse
):
    """The span rollups never subtract, so the reset writes a new project id
    rather than the same one again: each rollup counts one run for it, and
    the rows of the retired copy and of another project are as they were."""
    end = _end()
    own = _own_project(organization, workspace, end - timedelta(days=2))

    # One process, so the writer uses this test's database.
    budget = dataclasses.replace(demo_spans.SMALL_BUDGET, pause=0.0)
    with patch.object(demo_spans, "budget_for", return_value=budget):
        _seed(organization, workspace, end=end, span_units=None)
        old = {
            key: _project(organization, workspace, key) for key in demo_spans.SPANNED
        }
        first = {key: _counted(clickhouse, old[key]) for key in old}
        others = _counted(clickhouse, own)
        assert others["hourly_spans"] == OWN_SPANS
        for counted in first.values():
            assert counted["hourly_spans"] and _counts_one_run(counted)

        _seed(organization, workspace, end=end, span_units=None, reset=True)

    for spec in seed.PROJECTS:
        if spec.key not in demo_spans.SPANNED:
            continue
        copy = seed.newest_copy(spec, organization, workspace)
        assert str(copy.pk) != old[spec.key] and not copy.deleted
        counted = _counted(clickhouse, str(copy.pk))
        # The same run again: the same numbers, not twice them.
        assert _counts_one_run(counted)
        assert counted == first[spec.key]
        retired = Project._base_manager.get(pk=old[spec.key])
        assert retired.deleted
        assert _counted(clickhouse, old[spec.key]) == first[spec.key]
    assert _counted(clickhouse, own) == others


def test_clickhouse_fixture_clears_why_eval_table_cache(request):
    """Pre-seeded per-process eval table probes do not leak across DB switches."""
    eval_lane._present.add("tracer_eval_logger")
    eval_lane._absent_until["tracer_eval_logger_v2"] = float("inf")
    entered = False

    def _check_teardown() -> None:
        try:
            if entered:
                assert not eval_lane._present
                assert not eval_lane._absent_until
        finally:
            _reset_why_eval_table_cache()

    request.addfinalizer(_check_teardown)
    service = request.getfixturevalue("clickhouse")
    entered = True

    assert "tracer_eval_logger" not in eval_lane._present
    assert "tracer_eval_logger_v2" not in eval_lane._absent_until
    seen_rows: list[list[dict]] = []

    def _run_probe(sql: str, params: dict) -> list[dict]:
        rows = service.execute_ch_query(sql, params).data
        seen_rows.append(rows)
        return rows

    assert not eval_lane._has_hash_column("tracer_eval_logger", _run_probe)
    assert len(seen_rows) == 1
    assert int(seen_rows[0][0]["n"]) == 0
    assert "tracer_eval_logger" in eval_lane._absent_until
    eval_lane._present.add("tracer_eval_logger_v2")
