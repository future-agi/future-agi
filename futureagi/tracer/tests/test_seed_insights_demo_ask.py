"""The demo seed's Ask runs: support-agent's two, saved as the Ask page saves
a question, sampled by the app's own sampler over the spanned sessions, and
answered from each session's own reading, so Ask, Topics and the transcripts
agree; then the release topic's check, which leads back to the explanation,
and coding-agent's question about its traces. Postgres only: the spans go to
``FakeClickHouse`` and the sampler reads them there
(``test_seed_insights_demo_spans``)."""

import copy
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.utils.jev_templates import validate_jev_template_save
from tracer.management.commands import _insights_demo_ask as demo_ask
from tracer.management.commands import _insights_demo_scenarios as scenarios
from tracer.management.commands import _insights_demo_spans as demo_spans
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicSessionFact
from tracer.services.instant_eval_rows import RUN_MARKER
from tracer.tests import test_seed_insights_demo_spans as spans_tests
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.tests.test_seed_insights_demo import _end

pytestmark = pytest.mark.django_db

# The spans cases' fixtures: a fresh cache, Jev allowed, the fake ClickHouse
# and the Ask sampler over its spans.
_fresh_cache = spans_tests._fresh_cache
_jev_allowed = spans_tests._jev_allowed
clickhouse = spans_tests.clickhouse
sampler = spans_tests.sampler
_seed = spans_tests._seed
_project_ids = spans_tests._project_ids

RUNS = "/tracer/instant-eval/runs/"
SUMMARY = "/tracer/instant-eval/summary/"
ROWS = "/tracer/instant-eval/rows/"
QUESTIONS = {question.key: question for question in demo_ask.QUESTIONS}
HANDOFF = {topic.name for topic in seed.SUPPORT.want if topic.handoff}
TOPIC_KEYS = {topic.name: topic.key for topic in seed.SUPPORT.want}


def _tasks(support) -> dict:
    return {key: seed.ask_id(support, key, "task") for key in seed.ASK_KEYS}


def _facts(support) -> dict:
    return {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(project_id=support)
    }


def _topic(fact) -> str:
    return fact.lens_readings["want"]["label"]


def _resolved(fact) -> bool:
    return fact.outcome == "resolved" or (
        fact.outcome == "escalated" and _topic(fact) in HANDOFF
    )


def _expected(key: str, fact) -> str:
    if key == "resolve":
        return "Yes" if _resolved(fact) else "No"
    return demo_ask.category(TOPIC_KEYS[_topic(fact)])


# ── The answers' rules ──────────────────────────────────────────────────────
def test_answers_are_fixed_per_unit_and_follow_its_reading():
    resolve, reason = QUESTIONS["resolve"], QUESTIONS["reason"]
    handover = {
        "unit_id": "a1",
        "outcome": "escalated",
        "handoff": True,
        "topic": "talk-human",
        "topic_name": "Talk to a human",
        "release_failure": False,
    }
    label, score, why = demo_ask.answer(resolve, handover)
    assert (label, why) == ("Yes", demo_ask.HANDOFF_REASON)
    assert demo_ask.answer(resolve, handover) == (label, score, why)
    refund = {
        **handover,
        "outcome": "unresolved",
        "handoff": False,
        "topic": "refund-status",
        "topic_name": "Refund status",
        "release_failure": True,
    }
    label, _, why = demo_ask.answer(resolve, refund)
    assert (label, why) == ("No", demo_ask.NO_REASONS["release"])
    handed_off_unasked = {**refund, "outcome": "escalated", "release_failure": False}
    assert demo_ask.answer(resolve, handed_off_unasked)[0] == "No"
    label, _, why = demo_ask.answer(reason, refund)
    assert label == "Refunds and returns"
    expected = (
        'Jev put it under "Refunds and returns": the user asked about refund status.'
    )
    assert why == expected

    assert demo_ask.category("track-order") == "Where is my order"
    assert demo_ask.category("change-address") == "Where is my order"
    assert demo_ask.category("cancel-sub") == "Refunds and returns"
    assert demo_ask.category("login") == "Account and login"
    assert demo_ask.category("promo-code") == "Billing and payment"
    assert demo_ask.category("product-questions") == "Something else"

    scores = [
        demo_ask.confidence({"unit_id": f"u{i}", "outcome": "resolved"}, "resolve")
        for i in range(500)
    ]
    assert all(0.62 <= score <= 0.98 for score in scores)
    partial = [
        demo_ask.confidence(
            {"unit_id": f"u{i}", "outcome": "partially_resolved"}, "resolve"
        )
        for i in range(500)
    ]
    assert all(0.45 <= score <= 0.7 for score in partial)
    # Some partial answers read unsure (under 0.6), none of the rest do.
    assert any(score < 0.6 for score in partial)


def test_only_the_resolution_question_is_compared_with_topics():
    assert demo_ask.ask_origin(QUESTIONS["resolve"]) == {
        "kind": "ask",
        "check": "resolution",
    }
    assert demo_ask.ask_origin(QUESTIONS["reason"]) is None


def test_the_release_check_and_the_coding_question_follow_each_reading():
    check, tests = demo_ask.REFUND_CHECK, demo_ask.TESTS
    broke = {
        "unit_id": "r1",
        "outcome": "unresolved",
        "release_failure": True,
        "topic": "refund-status",
        "topic_name": "Refund status",
    }
    label, _, why = demo_ask.answer(check, broke)
    assert (label, why) == ("Yes", demo_ask.CLAIMED_REASON)
    kept = {**broke, "outcome": "resolved", "release_failure": False}
    label, _, why = demo_ask.answer(check, kept)
    assert label == "No" and why in demo_ask.MATCHED_REASONS
    assert demo_ask.answer(check, kept) == demo_ask.answer(check, kept)

    claimed = {
        "unit_id": "c1",
        "outcome": "resolved",
        "short_key": demo_ask.UNVERIFIED,
        "topic": "fix-test",
        "topic_name": "Fix a failing test",
    }
    label, _, why = demo_ask.answer(tests, claimed)
    assert (label, why) == ("No", demo_ask.UNTESTED_REASON)
    label, _, why = demo_ask.answer(tests, {**claimed, "short_key": "wrong-file"})
    assert label == "Yes" and why in demo_ask.TESTED_REASONS

    # A trace is read whole, as the Ask page reads one.
    whole = tests.text + "\n\nTrace:\n{{whole_trace}}"
    assert demo_ask.instructions(tests.text, "traces") == whole
    config, _ = demo_ask.template_config(tests)
    assert config["required_keys"] == ["whole_trace"]
    # The seed resets them by these keys.
    assert {
        (question.project, question.key) for question in demo_ask.MORE_QUESTIONS
    } == set(seed.MORE_ASK_KEYS)


def test_the_release_checks_origin_is_one_the_start_keeps():
    from tracer.views.instant_eval_scale import (
        InstantEvalOriginSerializer,
        clean_origin,
    )

    project_pk = seed.seed_id("a project")
    origin = demo_ask.ask_origin(demo_ask.REFUND_CHECK, project_pk)
    checked = InstantEvalOriginSerializer(data=origin)
    assert checked.is_valid(), checked.errors
    assert clean_origin(checked.validated_data) == origin
    explanation = seed.explanation_id(project_pk)
    href = f"/dashboard/insights/{project_pk}/reports/why/{explanation}"
    assert (origin["kind"], origin["href"]) == ("why", href)
    template = seed.prompt_template_id(project_pk)
    assert origin["split"] == {
        "by": "prompt_version",
        "value": str(seed.prompt_version_id(template, "v2.4")),
        "label": "Prompt v2.4",
    }
    # "Yes" to the check is what went wrong.
    assert origin["problem"] == "Yes"
    assert demo_ask.ask_origin(demo_ask.REFUND_CHECK) is None


# ── The seeded runs ─────────────────────────────────────────────────────────
def test_two_completed_runs_are_saved_as_the_ask_page_saves_them(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    out = _seed(organization, workspace, end=end)
    support = _project_ids(organization, workspace)["support"]
    tasks = _tasks(support)
    for key, task_id in tasks.items():
        question = QUESTIONS[key]
        task = EvalTask._base_manager.get(pk=task_id)
        assert task.name == f"Instant eval · {question.text}"
        assert task.filters[RUN_MARKER] is True
        assert task.filters["project_id"] == support
        assert task.status == EvalTaskStatus.COMPLETED
        assert task.row_type == "sessions"
        (config,) = task.evals.all()
        assert task.filters["instant_config_ids"] == [str(config.id)]
        # The resolution run says so, for its comparison with Topics.
        assert task.filters.get("instant_origin") == demo_ask.ask_origin(question)
        asked = config.config["instant_eval"]
        assert asked == {
            "question": question.text,
            "answer_type": question.answer_type,
            "labels": list(question.labels),
            "reads": "transcript_full",
            "unit": "sessions",
        }
        assert config.mapping == {"conversation": "transcript_full"}
        assert config.config["run_config"] == {"model": "jev-latest"}

        template = config.eval_template
        assert template.eval_tags == ["instant-eval"]
        assert template.model == "jev-latest"
        assert template.owner == "user"
        assert re.fullmatch(r"[a-z0-9-]+-\d{10}", template.name)
        rule = question.text + "\n\nConversation:\n{{conversation}}"
        assert template.config["rule_prompt"] == template.criteria == rule
        assert template.config["choices"] == list(question.labels)
        # It passes the check a create-v2 save runs.
        assert (
            validate_jev_template_save(
                copy.deepcopy(template.config),
                model=template.model,
                mapping_provided=True,
                choice_scores=template.choice_scores,
                multi_choice=False,
            )
            is None
        )
        version = EvalTemplateVersion.objects.get_default(template)
        assert version is not None and version.version_number == 1

        run = InstantEvalRun.objects.get(eval_task=task)
        assert run.answers_synced is True
        assert (run.unit, run.row_type) == ("sessions", "sessions")
        assert (run.date_preset, run.label) == ("7D", "Past 7D")
        assert abs(run.date_to - end) <= timedelta(minutes=1)
        assert abs(run.date_from - (end - timedelta(days=7))) <= timedelta(minutes=1)
        assert run.rows_requested == min(question.sample, run.population)
        assert run.hash_cursor
        rows = InstantEvalRow.objects.filter(task_id=task.id)
        assert rows.count() == run.rows_requested
        assert run.created_at <= end
    assert "Ask run" in out
    assert "Jev key" in out


def test_the_runs_say_who_started_them(
    organization, workspace, user, clickhouse, sampler
):
    """Seeded by organization (no --email), the runs name its owner as their
    starter, so a run's header can say who started it."""
    _seed(organization, workspace)
    support = _project_ids(organization, workspace)["support"]
    for task_id in _tasks(support).values():
        run = InstantEvalRun.objects.get(eval_task_id=task_id)
        assert run.created_by_id == user.id
    assert demo_ask.run_starter(organization, user) is user


def test_answers_follow_each_sampled_sessions_own_reading(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project_ids(organization, workspace)["support"]
    tasks = _tasks(support)
    facts = _facts(support)
    for key, task_id in tasks.items():
        answers = InstantEvalAnswer.objects.filter(task_id=task_id)
        rows = InstantEvalRow.objects.filter(task_id=task_id)
        assert answers.count() == rows.count() > 0
        for answer in answers.select_related("row"):
            fact = facts[answer.row.row_id]
            assert answer.label == _expected(key, fact)
            assert 0.45 <= answer.confidence <= 0.98
            assert answer.answered_at <= end

    task_ids = [str(task_id) for task_id in tasks.values()]
    loggers = EvalLogger._base_manager.filter(eval_task_id__in=task_ids)
    stored = InstantEvalRow.objects.filter(task_id__in=tasks.values())
    assert loggers.count() == stored.count()
    stamps = []
    for logger in loggers:
        assert logger.target_type == "session"
        assert logger.status == "completed"
        assert logger.eval_explanation
        assert logger.output_metadata["jev"]["confidence"] > 0
        stamps.append(logger.created_at)
    # Each run's answers landed over its last 41 seconds before --end.
    assert min(stamps) >= end - timedelta(minutes=2, seconds=demo_ask.RUN_SECONDS)
    assert max(stamps) <= end


def test_history_lists_both_runs_with_the_fact_derived_split(
    auth_client, organization, workspace, clickhouse, sampler
):
    _seed(organization, workspace)
    support = _project_ids(organization, workspace)["support"]
    tasks = _tasks(support)
    facts = _facts(support)
    runs = auth_client.get(RUNS, {"project_id": support}).json()["result"]["runs"]
    by_task = {run["task_id"]: run for run in runs}
    # Beside them, the check the change explanation asks of its topic and
    # "was it resolved?" asked of every one of that topic's sessions. The
    # live question is not a run, so History leaves it out.
    check = seed.ask_id(support, demo_ask.REFUND_CHECK.key, "task")
    every = seed.ask_id(support, demo_ask.RESOLVE_REFUND.key, "task")
    assert set(by_task) == {str(task_id) for task_id in [*tasks.values(), check, every]}
    for key, task_id in tasks.items():
        line = by_task[str(task_id)]
        stored = InstantEvalRow.objects.filter(task_id=task_id)
        rows = list(stored.values_list("row_id", flat=True))
        derived = Counter(_expected(key, facts[row]) for row in rows)
        config_id = str(seed.ask_id(support, key, "config"))
        assert line["counts"] == {config_id: dict(derived)}
        assert line["status"] == "completed"
        assert line["answered"] == line["rows"] == len(rows)
        assert line["pending"] == 0
        assert (line["unit"], line["reads"]) == ("sessions", "transcript_full")
        assert (line["date_preset"], line["label"]) == ("7D", "Past 7D")
        assert line["questions"] == [QUESTIONS[key].text]


def _run_read(auth_client, project_id, path, task_id, **params) -> dict:
    response = auth_client.get(
        path,
        {
            "project_id": project_id,
            "eval_task_id": str(task_id),
            "tz": "UTC",
            **params,
        },
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _selected(auth_client, project_id, task_id, **selection) -> int:
    """How many of a run's rows a selection reads, as a click on its numbers
    or its charts selects them in the answers table."""
    found = _run_read(auth_client, project_id, ROWS, task_id, page_size=1, **selection)
    return found["total"]


def test_a_reseeded_runs_numbers_are_its_own_rows(
    auth_client, organization, workspace, clickhouse, sampler
):
    """Every number a seeded run shows is what its rows give, after a reseed
    too. A reseed writes the same run ids again, and what the app counted for
    the runs before (kept for a day) is never read for these: History's card,
    the numbers row, the heatmap's hours and the answers table agree."""
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project_ids(organization, workspace)["support"]
    tasks = _tasks(support)
    before = {
        key: _run_read(auth_client, support, SUMMARY, task_id)
        for key, task_id in tasks.items()
    }
    reseeded = timezone.now()
    _seed(organization, workspace, end=end + timedelta(hours=1), reset=True)
    runs = auth_client.get(RUNS, {"project_id": support}).json()["result"]["runs"]
    by_task = {run["task_id"]: run for run in runs}
    for key, task_id in tasks.items():
        run = InstantEvalRun.objects.get(eval_task_id=task_id)
        # Its answers version starts where no earlier seeding's did.
        assert run.answers_version > demo_ask.first_answers_version(reseeded)
        s = _run_read(auth_client, support, SUMMARY, task_id)
        assert s["window"]["to"] != before[key]["window"]["to"]
        assert s["started_at"] == run.created_at.isoformat()
        assert s["sample"]["population"] == run.population
        config = str(seed.ask_id(support, key, "config"))
        counts = {label: n for label, n in s["counts"][config].items() if n}
        assert counts == by_task[str(task_id)]["counts"][config]
        stored = InstantEvalRow.objects.filter(task_id=task_id).count()
        assert s["total"] == stored == _selected(auth_client, support, task_id)
        for label, n in counts.items():
            picked = _selected(
                auth_client, support, task_id, config_id=config, answer=label
            )
            assert picked == n
        for cell in s["groups"]["day_hour"]:
            hour = f"day_hour:{cell['key']}"
            assert _selected(auth_client, support, task_id, group=hour) == cell["n"]


def test_a_reseed_starts_its_runs_answers_version_past_the_last_seedings():
    at = datetime(2026, 12, 19, 1, 38, tzinfo=UTC)
    later = demo_ask.first_answers_version(at + timedelta(seconds=1))
    assert later > demo_ask.first_answers_version(at) > 0
    # It fits the column for decades.
    assert demo_ask.first_answers_version(datetime(2090, 1, 1, tzinfo=UTC)) < 2**31


def test_the_release_check_reads_its_topic_and_leads_back_to_the_explanation(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    support = Project._base_manager.get(
        pk=_project_ids(organization, workspace)["support"]
    )
    check = demo_ask.REFUND_CHECK
    task = EvalTask._base_manager.get(pk=seed.ask_id(support.id, check.key, "task"))
    assert task.status == EvalTaskStatus.COMPLETED
    assert task.filters["instant_origin"] == demo_ask.why_origin(support.id)
    topic = demo_ask.topic_ref(support.id, seed.SUPPORT, "refund-status")
    assert task.filters["instant_topic"] == topic
    named = Topic._base_manager.filter(pk=topic["topic_id"], name="Refund status")
    assert named.exists()
    run = InstantEvalRun.objects.get(eval_task=task)
    assert (run.unit, run.label) == ("sessions", "Refund status")

    # The topic's spanned sessions this week, by id, and only those.
    facts = _facts(str(support.id))
    ids = task.filters["instant_ids"]
    assert ids and run.population == len(ids)
    stored = InstantEvalRow.objects.filter(task_id=task.id)
    rows = set(stored.values_list("row_id", flat=True))
    assert rows <= set(ids)
    assert len(rows) == run.rows_requested == min(check.sample, len(ids))
    since = end - timedelta(days=7, minutes=1)
    for row in rows:
        assert _topic(facts[row]) == "Refund status"
        assert facts[row].started_at >= since

    # Yes on the sessions the release broke, No on the rest.
    failure = seed.SUPPORT.release.failure
    answers = InstantEvalAnswer.objects.filter(task_id=task.id).select_related("row")
    labels = Counter()
    for answer in answers:
        fact = facts[answer.row.row_id]
        labels[answer.label] += 1
        assert answer.label == ("Yes" if fact.failure_mode == failure else "No")
    assert labels["Yes"] > 0 and labels["No"] > 0


def test_coding_agent_asks_its_traces_whether_the_tests_ran(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    coding = _project_ids(organization, workspace)["coding"]
    tests = demo_ask.TESTS
    task = EvalTask._base_manager.get(pk=seed.ask_id(coding, tests.key, "task"))
    assert task.name == f"Instant eval · {tests.text}"
    assert task.row_type == "traces"
    assert "instant_origin" not in task.filters
    (config,) = task.evals.all()
    assert config.mapping == {"whole_trace": "trace_tree"}
    assert config.config["instant_eval"]["unit"] == "traces"
    rule = demo_ask.instructions(tests.text, "traces")
    assert config.eval_template.config["rule_prompt"] == rule
    run = InstantEvalRun.objects.get(eval_task=task)
    assert (run.unit, run.row_type, run.label) == ("traces", "traces", "Past 7D")
    assert run.answers_synced is True
    # The week's spanned traces, handed over by id: only rows this seed wrote.
    spanned = {
        str(row["trace_id"])
        for row in clickhouse.live("spans")
        if str(row["project_id"]) == coding and not row["parent_span_id"]
    }
    ids = task.filters["instant_ids"]
    assert ids and set(ids) <= spanned and run.population == len(ids)
    stored = InstantEvalRow.objects.filter(task_id=task.id)
    assert set(stored.values_list("row_id", flat=True)) <= set(ids)

    facts = _facts(coding)
    untested = next(
        short.name for short in seed.CODING.short if short.key == demo_ask.UNVERIFIED
    )
    answers = InstantEvalAnswer.objects.filter(task_id=task.id).select_related("row")
    assert answers.count() == run.rows_requested > 0
    labels = Counter()
    for answer in answers:
        fact = facts[answer.row.row_id]
        labels[answer.label] += 1
        short = fact.lens_readings["short"]["label"]
        assert answer.label == ("No" if short == untested else "Yes")
    assert labels["Yes"] > 0 and labels["No"] > 0

    # Each answer is a trace's, anchored to its root span.
    loggers = EvalLogger._base_manager.filter(eval_task_id=str(task.id))
    assert loggers.count() == run.rows_requested
    for logger in loggers:
        assert logger.target_type == "trace"
        assert logger.trace_session_id is None
        assert logger.observation_span_id == demo_spans.span_id(
            coding, str(logger.trace_id), "root"
        )


def test_no_ask_run_without_spans(organization, workspace, clickhouse):
    _seed(organization, workspace, span_units=0)
    support = _project_ids(organization, workspace)["support"]
    assert not EvalTask._base_manager.filter(project_id=support).exists()
    templates = [seed.ask_id(support, key, "template") for key in seed.ASK_KEYS]
    assert not EvalTemplate.no_workspace_objects.filter(pk__in=templates).exists()


class _SpanArrivals:
    """The continuous answerer's ClickHouse, over the fake's spans: a read of
    the spans that arrived in a window answers by their ``_version``, as
    ``continuous_candidates`` asks it; every other read finds nothing.
    Keeps each statement's parameters and how many rows it returned."""

    def __init__(self, spans: list[dict]):
        self.spans = spans
        self.windows: list[tuple[int, int, int]] = []
        self.statements = 0

    def execute_ch_query(self, query, params, **_kwargs):
        self.statements += 1
        if "FROM spans" not in query or "arrival_floor_ns" not in params:
            return SimpleNamespace(data=[])
        floor, ceiling = params["arrival_floor_ns"], params["arrival_ceiling_ns"]
        rows = [
            {
                "trace_id": span["trace_id"],
                "id": span["id"],
                "start_us": int(span["start_time"].timestamp() * 1_000_000),
            }
            for span in self.spans
            if str(span["project_id"]) == params["project_id"]
            and floor <= int(span["_version"]) < ceiling
        ]
        self.windows.append((floor, ceiling, len(rows)))
        return SimpleNamespace(data=rows[: params.get("candidate_limit", len(rows))])


@pytest.mark.parametrize("copy_of", ["first", "reset"])
def test_the_live_question_starts_past_the_spans_it_answered(
    organization, workspace, clickhouse, sampler, copy_of
):
    """The seed writes its spans after its end. The live task's cursor starts
    past them, so the live answerer's first pass reads none of them, and each
    pass moves the cursor on. So it is on the new copy a reset writes."""
    from tracer.selectors.eval_tasks.continuous_candidates import _epoch_nanoseconds
    from tracer.services.eval_tasks import reconciler

    end = _end()
    _seed(organization, workspace, end=end)
    support = _project_ids(organization, workspace)["support"]
    if copy_of == "reset":
        # As a run that wrote every unit leaves it: the reset retires it.
        first = Project.objects.get(pk=support)
        demo_spans.record_runs(first, demo_spans.live_runs(first), every=True)
        _seed(organization, workspace, end=end, reset=True)
        support = _project_ids(organization, workspace)["support"]
        assert support != str(first.pk)
    written = clickhouse.written("spans")
    seeded = [span for span in written if str(span["project_id"]) == support]
    assert seeded
    newest = max(int(span["_version"]) for span in seeded)
    # At ``end`` the cursor sat below every one of them.
    assert _epoch_nanoseconds(end) < min(int(span["_version"]) for span in seeded)

    live = seed.ask_id(support, demo_ask.LIVE_KEY, "task")
    task = EvalTask._base_manager.get(pk=live)
    assert task.continuous_cursor >= end
    assert _epoch_nanoseconds(task.continuous_cursor) > newest
    first_cursor = task.continuous_cursor
    answered = EvalLogger.objects.filter(eval_task_id=str(task.id)).count()
    assert answered

    reads = _SpanArrivals(written)
    overlap = reconciler._CONTINUOUS_CURSOR_OVERLAP
    cursors = []
    with patch(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        return_value=reads,
    ):
        for minutes in (10, 20):
            later = timezone.now() + timedelta(minutes=minutes)
            clock = SimpleNamespace(now=lambda later=later: later)
            with patch.object(reconciler, "timezone", clock):
                result = reconciler.reconcile(EvalTask.objects.get(pk=task.pk))
            assert (result.created, result.requeued, result.dropped) == (0, 0, 0)
            task.refresh_from_db()
            cursors.append(task.continuous_cursor)
            assert task.continuous_cursor == later - overlap
    assert first_cursor < cursors[0] < cursors[1]
    # Each pass read one window of spans, above every seeded version, and it
    # held none of them: no rescan of the project.
    assert len(reads.windows) == 2
    assert all(floor > newest and found == 0 for floor, _, found in reads.windows)
    assert reads.statements <= 6
    assert EvalLogger.objects.filter(eval_task_id=str(task.id)).count() == answered


def test_a_refused_question_writes_no_ask_row_and_keeps_the_rest(
    organization, workspace, clickhouse, sampler
):
    with (
        patch("tfc.ee_gates.jev_available", return_value=False),
        pytest.raises(CommandError, match="Ask runs were not written") as refused,
    ):
        _seed(organization, workspace)
    assert "--reset --end" in str(refused.value)
    support = _project_ids(organization, workspace)["support"]
    assert TopicSessionFact._base_manager.filter(project_id=support).exists()
    assert clickhouse.written("spans")
    # All or nothing: no question, config or task of either run is left. The
    # evals the scenarios seed with the Topics rows stay.
    assert not EvalTask._base_manager.filter(project_id=support).exists()
    evals = [
        scenarios.eval_config_id(support, spec.key)
        for spec in scenarios.EVALS["support"]
    ]
    configs = CustomEvalConfig._base_manager.filter(project_id=support)
    assert not configs.exclude(pk__in=evals).exists()
    templates = [seed.ask_id(support, key, "template") for key in seed.ASK_KEYS]
    assert not EvalTemplate.no_workspace_objects.filter(pk__in=templates).exists()
