"""The demo seed's two Ask runs on support-agent: saved as the Ask page saves
a question, sampled by the app's own sampler over the spanned sessions, and
answered from each session's own reading, so Ask, Topics and the transcripts
agree. Postgres only: the spans go to ``FakeClickHouse`` and the sampler
reads them there (``test_seed_insights_demo_spans``)."""

import copy
import re
from collections import Counter
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.utils.jev_templates import validate_jev_template_save
from tracer.management.commands import _insights_demo_ask as demo_ask
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.models.topics import TopicSessionFact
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
    assert set(by_task) == {str(task_id) for task_id in tasks.values()}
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


def test_no_ask_run_without_spans(organization, workspace, clickhouse):
    _seed(organization, workspace, span_units=0)
    support = _project_ids(organization, workspace)["support"]
    assert not EvalTask._base_manager.filter(project_id=support).exists()
    templates = [seed.ask_id(support, key, "template") for key in seed.ASK_KEYS]
    assert not EvalTemplate.no_workspace_objects.filter(pk__in=templates).exists()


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
    # All or nothing: no question, config or task of either run is left.
    assert not EvalTask._base_manager.filter(project_id=support).exists()
    assert not CustomEvalConfig._base_manager.filter(project_id=support).exists()
    templates = [seed.ask_id(support, key, "template") for key in seed.ASK_KEYS]
    assert not EvalTemplate.no_workspace_objects.filter(pk__in=templates).exists()
