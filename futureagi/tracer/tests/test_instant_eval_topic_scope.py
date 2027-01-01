"""Asking about a topic: POST /tracer/instant-eval/estimate/ and /start/ with
``topic``.

The server reads every unit Topics put in the topic (and in topics merged
into it) in the question's date window, so a run is not held to the ids a page
could hand over. Its ids are frozen into the run, which then samples, reads
more and reads every one as it does for rows handed over by id. The summary
names the topic instead of echoing its ids.
"""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_driver import Client
from clickhouse_driver.errors import ServerException
from django.test import override_settings
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.project import Project
from tracer.models.topics import TopicStatus
from tracer.selectors.eval_tasks.row_resolver import resolve_desired_rows
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_users as users_service
from tracer.services.clickhouse.external_id_sets import externalize_id_sets
from tracer.services.clickhouse.v2 import query_service
from tracer.services.instant_eval_topic_scope import TopicScope
from tracer.services.topics import store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_scale import (
    FakeView,
    _hash,
    _question,
    _read_everything,
    _summary,
)
from tracer.views import instant_eval_scale

pytestmark = pytest.mark.django_db

ESTIMATE = "/tracer/instant-eval/estimate/"
START = "/tracer/instant-eval/start/"
CONTROL = "/tracer/instant-eval/control/"
WINDOW = [
    {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-10-01T00:00:00Z", "2026-10-15T00:00:00Z"],
        },
    }
]
STATUS_FILTER = {
    "column_id": "status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
IN_WINDOW = datetime(2026, 10, 2, tzinfo=UTC)
BEFORE_WINDOW = datetime(2026, 9, 20, tzinfo=UTC)
# The hash read itself, kept before the fixture below stands in for it.
REAL_ROW_HASHES = rows_service.row_hashes
# The view's own count, kept before the fixture below refuses it.
REAL_COUNT_VIEW = users_service.count_view
REAL_COUNT_POPULATION = rows_service.count_population
# ClickHouse parses at most this many bytes of one statement by default.
MAX_QUERY_SIZE = 262_144


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    """Topics and Instant eval licensed and on, unbilled, with no ClickHouse:
    a topic is counted in Postgres, and its rows are hashed and read here."""
    switch_on(settings, monkeypatch, "instant_eval")
    monkeypatch.setattr(instant_eval_scale, "credits_per_answer", lambda org_id: None)

    def no_view_count(*args, **kwargs):
        raise AssertionError("A topic is never counted as a view.")

    monkeypatch.setattr(users_service, "count_view", no_view_count)
    monkeypatch.setattr(rows_service, "count_population", no_view_count)
    monkeypatch.setattr(
        rows_service,
        "row_hashes",
        lambda ids: {str(i): _hash(str(i)) for i in ids if i},
    )
    monkeypatch.setattr(rows_service, "read_facets", FakeView(0).facets)
    return settings


@pytest.fixture
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync",
        lambda task, **kw: calls.append(str(task.id)) or "wf",
    )
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.signal_pause_eval_task_workflow",
        lambda task_id: True,
    )
    # Tests run inside one transaction, so nothing ever commits.
    monkeypatch.setattr(
        instant_eval_scale.transaction, "on_commit", lambda fn, *a, **k: fn()
    )
    return calls


def _units(project, lens, into, n, *, at=IN_WINDOW, first=1):
    """``n`` sessions sorted into ``into`` (None is Other), an hour apart."""
    ids = []
    for i in range(n):
        unit_id = str(uuid.UUID(int=first + i))
        when = at + timedelta(hours=i)
        fact = store.upsert_fact(
            project,
            "sessions",
            unit_id,
            started_at=when,
            last_seen_at=when,
            read_at=when,
            summary="Asked where a refund is.",
        )
        store.assign(
            project,
            lens,
            fact,
            str(into.id) if into is not None else None,
            assigned_by="centroid",
            taxonomy_version=1,
        )
        ids.append(unit_id)
    return ids


@pytest.fixture
def refunds(observe_project):
    """A live Topics project: "Refund status" holds 12 sessions in the window
    and 2 before it, and a merged topic gave it one more. Another topic and
    Other hold sessions too."""
    live(observe_project, unit="sessions")
    refund = topic(observe_project, "Refund status", lens="want")
    old = topic(
        observe_project,
        "Refund delays",
        lens="want",
        status=TopicStatus.MERGED,
        merged_into=refund,
    )
    billing = topic(observe_project, "Billing", lens="want")
    ids = _units(observe_project, "want", refund, 12, first=1)
    _units(observe_project, "want", refund, 2, at=BEFORE_WINDOW, first=100)
    ids += _units(observe_project, "want", old, 1, first=200)
    _units(observe_project, "want", billing, 3, first=300)
    _units(observe_project, "want", None, 2, first=400)
    return refund, old, ids


def _body(project, refund, **extra):
    return {
        "project_id": str(project.id),
        "unit": "sessions",
        "filters": WINDOW,
        "topic": {"lens": "want", "topic_id": str(refund.id)},
        **extra,
    }


def _estimate(client, project, refund, **extra):
    return client.post(ESTIMATE, _body(project, refund, **extra), format="json")


def _start(client, project, refund, question, **extra):
    return client.post(
        START,
        _body(project, refund, config_ids=[str(question.id)], **extra),
        format="json",
    )


@pytest.fixture
def yes_no(observe_project, eval_template):
    return _question(observe_project, eval_template, "Was the refund explained?")


@override_settings(INSTANT_EVAL_MAX_ROWS=8)
def test_the_estimate_counts_every_session_of_the_topic_in_the_window(
    auth_client, observe_project, refunds, monkeypatch
):
    refund, _old, ids = refunds
    monkeypatch.setattr(instant_eval_scale, "DEFAULT_SAMPLE", 5)
    monkeypatch.setattr(instant_eval_scale, "SAMPLE_SIZES", (5, 10, 20))

    def no_ids(*args, **kwargs):
        raise AssertionError("An estimate counts a topic; it reads no ids.")

    monkeypatch.setattr(store, "unit_ids_for_topic", no_ids)

    response = _estimate(auth_client, observe_project, refund, sample_size=5)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    # More than one run reads, and more than any id list a page hands over.
    assert result["population"] == len(ids) == 13
    assert result["population"] > result["max_rows"]
    assert result["population_is_lower_bound"] is False
    # Sampled like a view, never read whole like rows handed over.
    assert result["default_sample_size"] == 5
    assert [c["sample_size"] for c in result["choices"]] == [5, 10, None]
    every = result["choices"][-1]
    assert every["rows_to_read"] == 13 and every["allowed"] is False
    assert result["rows_to_read"] == 5
    assert result["sample_error"] is None
    assert result["window"]["from"].startswith("2026-10-01")


def test_a_merged_topic_is_asked_about_as_the_topic_it_went_into(
    auth_client, observe_project, refunds
):
    _refund, old, ids = refunds
    response = _estimate(auth_client, observe_project, old)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["population"] == len(ids)


@override_settings(INSTANT_EVAL_CONFIRM_ROWS=10)
def test_a_start_reads_a_sample_of_every_session_of_the_topic(
    auth_client, observe_project, refunds, yes_no, started
):
    refund, _old, ids = refunds

    response = _start(auth_client, observe_project, refund, yes_no, sample_size=5)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["population"] == 13
    assert result["rows_requested"] == 5
    assert result["is_sample"] is True
    assert result["label"] == "Refund status"
    task = EvalTask.objects.get(id=result["task_id"])
    assert sorted(task.filters["instant_ids"]) == sorted(ids)
    assert task.filters["instant_topic"] == {
        "lens": "want",
        "topic_id": str(refund.id),
        "name": "Refund status",
    }
    run = InstantEvalRun.objects.get(eval_task=task)
    assert (run.sample_size, run.rows_requested, run.population) == (5, 5, 13)
    assert run.label == "Refund status"
    # The sample is the topic's sessions in hash order, as any hand-over's.
    picked = list(resolve_desired_rows(task).matched_ids)
    assert picked == sorted(ids, key=lambda i: (_hash(i), i))[:5]
    assert len(started) == 1

    # Every one of the 13 is past the confirm size: the server asks first.
    every = _start(auth_client, observe_project, refund, yes_no, sample_size=None)
    assert every.status_code == status.HTTP_409_CONFLICT, every.content
    assert every.json()["result"]["error_code"] == "INSTANT_EVAL_CONFIRM"
    assert every.json()["result"]["rows_to_read"] == 13
    assert EvalTask.objects.filter(project=observe_project).count() == 1


def test_a_second_start_of_one_step_is_handed_the_first_run(
    auth_client, observe_project, eval_template, refunds, yes_no, started
):
    """Two tabs that press Create eval together read the topic once, also
    when each saved the question as an evaluator of its own."""
    refund, *_ = refunds
    twin = CustomEvalConfig.objects.create(
        name=f"{yes_no.name} (2)",
        project=observe_project,
        eval_template=eval_template,
        config=yes_no.config,
        mapping=yes_no.mapping,
        filters={},
    )
    first = _start(
        auth_client, observe_project, refund, yes_no, sample_size=5, reuse_existing=True
    ).json()["result"]
    assert first["reused"] is False

    # Its slot is taken, by the very run that is handed back.
    with override_settings(INSTANT_EVAL_MAX_ACTIVE_PER_ORG=1):
        second = _start(
            auth_client,
            observe_project,
            refund,
            twin,
            sample_size=5,
            reuse_existing=True,
        )

    assert second.status_code == status.HTTP_200_OK, second.content
    result = second.json()["result"]
    assert (result["task_id"], result["reused"]) == (first["task_id"], True)
    # The live task that follows asks the first one's question.
    assert result["config_ids"] == [str(yes_no.id)]
    assert len(started) == 1


@override_settings(INSTANT_EVAL_MAX_ACTIVE_PER_ORG=10)
def test_only_the_same_step_is_handed_an_earlier_run(
    auth_client, observe_project, eval_template, refunds, yes_no, started
):
    refund, *_ = refunds
    other = _question(observe_project, eval_template, "Was the user thanked?")

    def start(question, **extra):
        body = {"sample_size": 5, "reuse_existing": True, **extra}
        response = _start(auth_client, observe_project, refund, question, **body)
        return response.json()["result"]["task_id"]

    first = start(yes_no)
    # Another question, another number of rows, and a start that asks for a
    # run of its own each read again.
    assert start(other) != first
    assert start(yes_no, sample_size=7) != first
    assert start(yes_no, reuse_existing=False) != first
    # A run someone stopped is not handed back.
    InstantEvalRun.objects.all().update(cancelled_at=IN_WINDOW)
    assert start(yes_no) != first


@override_settings(INSTANT_EVAL_MAX_ACTIVE_PER_ORG=10)
def test_a_question_reworded_past_what_a_runs_name_holds_is_asked_anew(
    auth_client, observe_project, eval_template, refunds, started
):
    """Two questions that differ only near the end have one name: the run of
    the first must not be taken for the second's."""
    refund, *_ = refunds
    start_of_both = f"Did the agent get this right? {'It is long. ' * 24}"

    def ask(ending):
        question = CustomEvalConfig.objects.create(
            name=f"{ending} {uuid.uuid4().hex[:6]}",
            project=observe_project,
            eval_template=eval_template,
            config={
                "instant_eval": {
                    "question": f"{start_of_both}{ending}",
                    "answer_type": "yes_no",
                    "labels": ["Yes", "No"],
                    "reads": "transcript",
                    "unit": "sessions",
                }
            },
            mapping={"transcript": "transcript"},
            filters={},
        )
        response = _start(
            auth_client,
            observe_project,
            refund,
            question,
            sample_size=5,
            reuse_existing=True,
        )
        return question, response.json()["result"]

    _, first = ask("It says pending.")
    reworded, second = ask("It says when the money arrives.")

    names = EvalTask.objects.filter(id__in=[first["task_id"], second["task_id"]])
    assert len(set(names.values_list("name", flat=True))) == 1
    assert (second["reused"], second["config_ids"]) == (False, [str(reworded.id)])
    assert second["task_id"] != first["task_id"]
    # The same words saved by somebody else are still handed the run.
    _, again = ask("It says pending.")
    assert (again["reused"], again["task_id"]) == (True, first["task_id"])


@override_settings(INSTANT_EVAL_MAX_ROWS=8)
def test_a_run_keeps_at_most_the_rows_one_run_reads_picked_by_hash_not_time(
    auth_client, observe_project, refunds, yes_no, started
):
    """A topic past what one run reads keeps the ids first in order of a hash
    of the unit id, not its newest units, so the run's sample spreads over
    the whole window it is reported against."""
    refund, _old, _ids = refunds
    response = _start(auth_client, observe_project, refund, yes_no, sample_size=5)
    assert response.status_code == status.HTTP_200_OK, response.content
    task = EvalTask.objects.get(id=response.json()["result"]["task_id"])
    window = (IN_WINDOW - timedelta(days=1), IN_WINDOW + timedelta(days=13))
    assigned = store.assignments(
        observe_project,
        "want",
        window=window,
        topic_ids=[str(refund.id)],
        include_other=False,
    )
    stored = [str(unit_id) for unit_id in assigned.values_list("unit_id", flat=True)]
    by_hash = sorted(stored, key=lambda i: (hashlib.md5(i.encode()).hexdigest(), i))
    assert len(stored) == 13
    assert sorted(task.filters["instant_ids"]) == sorted(by_hash[:8])
    assert response.json()["result"]["population"] == 13


TOPIC_ORIGIN = {
    "kind": "topic",
    "label": "Refund status",
    "href": "/dashboard/insights/p1/topics/want/t1",
    "check": "resolution",
    "split": {"by": "prompt_version", "value": "v-24", "label": "Prompt v2.4"},
    "problem": "",
    # What Track as topic names the Yes and the No conversations.
    "track": ["said done while pending", "status reported correctly"],
}


def test_a_start_keeps_where_the_question_came_from_and_the_summary_says_it(
    auth_client, observe_project, refunds, yes_no, started
):
    refund, _old, _ids = refunds
    response = _start(
        auth_client, observe_project, refund, yes_no, sample_size=5, origin=TOPIC_ORIGIN
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    task = EvalTask.objects.get(id=response.json()["result"]["task_id"])
    # Blanks are dropped; the rest is kept as said.
    kept = {key: value for key, value in TOPIC_ORIGIN.items() if value}
    assert task.filters["instant_origin"] == kept
    resolve_desired_rows(task)
    _read_everything(task)
    summary = _summary(auth_client, observe_project, task)
    assert summary["scope"]["origin"] == kept


def test_a_start_without_an_origin_keeps_none(
    auth_client, observe_project, refunds, yes_no, started
):
    refund, _old, _ids = refunds
    response = _start(auth_client, observe_project, refund, yes_no, sample_size=5)
    task = EvalTask.objects.get(id=response.json()["result"]["task_id"])
    assert "instant_origin" not in task.filters
    resolve_desired_rows(task)
    _read_everything(task)
    assert _summary(auth_client, observe_project, task)["scope"]["origin"] is None


@pytest.mark.parametrize(
    "origin, field",
    [
        ({**TOPIC_ORIGIN, "href": "https://example.com/topic"}, "href"),
        ({**TOPIC_ORIGIN, "href": "//example.com/topic"}, "href"),
        ({**TOPIC_ORIGIN, "href": "/\\example.com/topic"}, "href"),
        ({**TOPIC_ORIGIN, "href": "/\t/example.com/topic"}, "href"),
        ({**TOPIC_ORIGIN, "split": {"by": "prompt_version"}}, "split"),
        ({**TOPIC_ORIGIN, "split": {"by": "window"}}, "split"),
        ({**TOPIC_ORIGIN, "kind": "elsewhere"}, "kind"),
        ({**TOPIC_ORIGIN, "check": "tone"}, "check"),
        ({**TOPIC_ORIGIN, "track": ["said done while pending"]}, "track"),
        ({**TOPIC_ORIGIN, "track": ["a" * 61, "b"]}, "track"),
    ],
)
def test_an_origin_that_leads_out_of_the_app_or_cannot_be_split_is_refused(
    origin, field
):
    body = {
        "project_id": str(uuid.uuid4()),
        "unit": "sessions",
        "config_ids": [str(uuid.uuid4())],
        "origin": origin,
    }
    serializer = instant_eval_scale.InstantEvalStartRequestSerializer(data=body)
    assert not serializer.is_valid()
    assert field in serializer.errors["origin"]


def test_an_origin_is_kept_without_its_blanks():
    assert instant_eval_scale.clean_origin(None) is None
    said = {
        "kind": "why",
        "label": "The explanation",
        "href": "",
        "split": {"by": "window", "at": "2026-11-24T22:00:00Z", "value": ""},
        "problem": "Yes",
    }
    kept = instant_eval_scale.clean_origin(said)
    assert kept == {
        "kind": "why",
        "label": "The explanation",
        "split": {"by": "window", "at": "2026-11-24T22:00:00Z"},
        "problem": "Yes",
    }


def test_the_summary_names_the_topic_and_reading_more_reads_every_one(
    auth_client, observe_project, refunds, yes_no, started
):
    refund, _old, ids = refunds
    response = _start(auth_client, observe_project, refund, yes_no, sample_size=5)
    task = EvalTask.objects.get(id=response.json()["result"]["task_id"])
    resolve_desired_rows(task)
    _read_everything(task)

    summary = _summary(auth_client, observe_project, task)

    assert summary["scope"]["topic"] == {
        "lens": "want",
        "topic_id": str(refund.id),
        "name": "Refund status",
    }
    # Not every id of the topic on every read.
    assert summary["scope"]["ids"] is None
    assert summary["scope"]["sample_size"] == 5
    assert summary["sample"]["population"] == 13
    assert summary["sample"]["is_sample"] is True
    assert summary["sample"]["can_extend"] is True

    more = auth_client.post(
        CONTROL,
        {
            "project_id": str(observe_project.id),
            "eval_task_id": str(task.id),
            "action": "read_more",
        },
        format="json",
    )
    assert more.status_code == status.HTTP_200_OK, more.content
    assert more.json()["result"]["rows_requested"] == 13
    read = resolve_desired_rows(EvalTask.objects.get(id=task.id)).matched_ids
    assert sorted(read) == sorted(ids)

    # Asked again as the page asks it: the filters the server kept, and the
    # topic, read again as it stands now.
    again = _start(
        auth_client,
        observe_project,
        refund,
        yes_no,
        filters=summary["scope"]["filters"],
        sample_size=summary["scope"]["sample_size"],
    )
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"]["population"] == 13


class _NativeClickHouse:
    """ClickHouse as the native driver reaches it. Each statement is rendered
    with its parameters inline, as clickhouse_driver sends it, and refused
    past ``max_query_size`` (the server's default unless the read raises it),
    as ClickHouse refuses it. A hash read answers with the stand-in for
    cityHash64."""

    def __init__(self) -> None:
        self.client = Client("localhost")
        self.sizes: list[int] = []
        self.hashed: list[str] = []

    def __call__(self, **_kwargs: Any) -> _NativeClickHouse:
        # Stands in for the service class too: each read builds one.
        return self

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any],
        *,
        timeout_ms: int | None = None,
        settings: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        sql = self.client.substitute_params(
            query, params, self.client.connection.context
        )
        size = len(sql.encode("utf-8"))
        self.sizes.append(size)
        if size > int((settings or {}).get("max_query_size") or MAX_QUERY_SIZE):
            raise ServerException("Max query size exceeded", code=62)
        assert "cityHash64" in query, query[:200]
        ids = [str(i) for i in params["ids"]]
        self.hashed.extend(ids)
        return SimpleNamespace(data=[{"rid": i, "h": _hash(i)} for i in ids])


def test_a_topic_past_what_one_statement_holds_is_sampled_and_read_whole(
    auth_client, observe_project, refunds, yes_no, started, monkeypatch
):
    """The design's topic of 12,480 sessions. Its ids, written inline, are
    past what ClickHouse parses in one statement, so the run hashes them a
    part at a time: for the first sample, and again for Read all."""
    refund, _old, _ids = refunds
    units = [str(uuid.UUID(int=10_000 + i)) for i in range(12_480)]
    resolve = instant_eval_scale.resolve_topic_scope

    def big_topic(*args: Any, **kwargs: Any) -> TopicScope:
        # The real checks, then a topic as large as the design's.
        scope = resolve(*args, **kwargs)
        limit = int(kwargs["limit"])
        return dataclasses.replace(scope, unit_ids=units[:limit], count=len(units))

    monkeypatch.setattr(instant_eval_scale, "resolve_topic_scope", big_topic)
    # The real hash read and the real ClickHouse call, down to the driver.
    monkeypatch.setattr(rows_service, "row_hashes", REAL_ROW_HASHES)
    native = _NativeClickHouse()
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", native)

    response = _start(auth_client, observe_project, refund, yes_no, sample_size=1000)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["population"] == len(units)
    task = EvalTask.objects.get(id=response.json()["result"]["task_id"])
    assert len(task.filters["instant_ids"]) == len(units)
    in_hash_order = sorted(units, key=lambda i: (_hash(i), i))
    picked = list(resolve_desired_rows(task).matched_ids)
    assert picked == in_hash_order[:1000]
    # Every id hashed, over more than one statement, each one ClickHouse
    # parses.
    assert sorted(native.hashed) == sorted(units)
    assert len(native.sizes) > 1
    assert max(native.sizes) < MAX_QUERY_SIZE

    # Read all, as the control's read_more asks it: every one, the rest read
    # in hash order after the sample.
    InstantEvalRun.objects.filter(eval_task=task).update(rows_requested=len(units))
    EvalTask.objects.filter(id=task.id).update(spans_limit=len(units))
    read = list(resolve_desired_rows(EvalTask.objects.get(id=task.id)).matched_ids)
    assert read == in_hash_order
    assert max(native.sizes) < MAX_QUERY_SIZE


def test_another_projects_topic_is_not_found(
    auth_client, observe_project, organization, workspace, refunds
):
    other = Project.objects.create(
        name="Other project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(other, unit="sessions")
    theirs = topic(other, "Refund status", lens="want")
    response = _estimate(auth_client, observe_project, theirs)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == "topic_not_found"
    # Nor is a topic asked about in another lens.
    refund, _old, _ids = refunds
    response = auth_client.post(
        ESTIMATE,
        {
            **_body(observe_project, refund),
            "topic": {"lens": "short", "topic_id": str(refund.id)},
        },
        format="json",
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "topic_not_found"


def test_a_topic_of_a_project_elsewhere_is_not_found(
    auth_client, organization, user, workspace
):
    # A live Topics project with its own topic, in another workspace of the
    # organization: read without the request's workspace, it would count.
    other = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name=f"Other {uuid.uuid4().hex[:10]}",
            organization=organization,
            created_by=user,
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(other, unit="sessions")
    theirs = topic(other, "Refund status", lens="want")
    _units(other, "want", theirs, 1)

    response = _estimate(auth_client, other, theirs)

    # The project itself isn't found, before its topic is looked for.
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == "not_found"
    assert "Project not found" in response.content.decode()

    # The same project in the caller's workspace is counted.
    other.workspace = workspace
    other.save(update_fields=["workspace"])
    response = _estimate(auth_client, other, theirs)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["population"] == 1


def test_nothing_is_read_while_topics_is_off(
    auth_client, observe_project, refunds, yes_no, started, topics_on
):
    topics_on.TOPICS_TAB = False
    refund, _old, _ids = refunds
    estimate = _estimate(auth_client, observe_project, refund)
    assert estimate.status_code == status.HTTP_404_NOT_FOUND, estimate.content
    assert estimate.json()["code"] == "topics_off"
    start = _start(auth_client, observe_project, refund, yes_no, sample_size=5)
    assert start.status_code == status.HTTP_404_NOT_FOUND
    assert not EvalTask.objects.filter(project=observe_project).exists()
    assert not started


def test_a_topic_is_asked_about_in_the_unit_topics_counts(
    auth_client, observe_project, refunds, view_reads
):
    refund, _old, _ids = refunds
    # A voice project's Topics counts its calls (traces), whatever it saved:
    # a question about its sessions is refused in Topics' words.
    observe_project.source = "simulator"
    observe_project.save(update_fields=["source"])
    response = _estimate(auth_client, observe_project, refund)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "topic_unit_mismatch"
    assert "This topic counts calls; ask about calls." in response.content.decode()
    calls = _estimate(auth_client, observe_project, refund, unit="traces")
    assert calls.status_code == status.HTTP_200_OK, calls.content
    assert calls.json()["result"]["population"] == 13
    # Counted by Topics alone: no view was read.
    assert view_reads["count"] == []


@pytest.mark.parametrize(
    "extra, said",
    [
        ({"ids": [str(uuid.uuid4())]}, "not both"),
        ({"search": "refund"}, "Search text"),
        ({"unit": "users"}, "sessions or traces"),
    ],
)
def test_a_topic_is_not_asked_with_ids_search_or_by_users(
    auth_client, observe_project, refunds, yes_no, started, extra, said
):
    refund, _old, _ids = refunds
    estimate = _estimate(auth_client, observe_project, refund, **extra)
    assert estimate.status_code == status.HTTP_400_BAD_REQUEST, estimate.content
    assert said in estimate.content.decode()
    start = _start(auth_client, observe_project, refund, yes_no, **extra)
    assert start.status_code == status.HTTP_400_BAD_REQUEST
    assert not started


# ─── A topic narrowed by the view's own filters ──────────────────────────────
NO_UNIT = "00000000-0000-0000-0000-000000000000"


def _kept(filters):
    """The fake view's rows: the topic's units its id filter names, of which
    the status filter keeps the odd-numbered ones."""
    named = filters[-1]["filter_config"]["filter_value"]
    return sorted(
        (i for i in named if i != NO_UNIT and uuid.UUID(i).int % 2),
        key=lambda i: (_hash(i), i),
    )


@pytest.fixture
def view_reads(monkeypatch):
    """The view's count and pick, read from the filters they are given."""
    calls: dict[str, list] = {"count": [], "pick": []}

    def count_view(project_id, unit, filters, *, search=None, finish=False):
        calls["count"].append((unit, filters))
        return rows_service.Population(len(_kept(filters)), False, None, None, filters)

    def pick_view(project_id, unit, filters, *, n, after, search=None, budget_s=None):
        calls["pick"].append((unit, filters, n))
        return [(i, _hash(i)) for i in _kept(filters)][:n]

    monkeypatch.setattr(users_service, "count_view", count_view)
    monkeypatch.setattr(users_service, "pick_view", pick_view)
    return calls


def test_a_topic_with_filters_counts_the_views_rows_among_its_units(
    auth_client, observe_project, refunds, view_reads
):
    refund, _old, ids = refunds
    response = _estimate(
        auth_client, observe_project, refund, filters=[*WINDOW, STATUS_FILTER]
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    odd = [i for i in ids if uuid.UUID(i).int % 2]
    assert result["population"] == len(odd) == 6
    assert result["population_is_lower_bound"] is False
    assert result["window"]["from"].startswith("2026-10-01")
    unit, filters = view_reads["count"][-1]
    assert unit == "sessions"
    # The view's own filter, then the topic's sessions as an id filter.
    assert STATUS_FILTER in filters
    narrowed = filters[-1]
    assert narrowed["column_id"] == "session_id"
    assert narrowed["filter_config"]["filter_op"] == "in"
    assert sorted(narrowed["filter_config"]["filter_value"]) == sorted(ids)
    # An estimate counts; it picks no rows.
    assert view_reads["pick"] == []


def test_a_start_with_filters_hands_over_exactly_the_rows_counted(
    auth_client, observe_project, refunds, yes_no, started, view_reads
):
    refund, _old, ids = refunds
    response = _start(
        auth_client,
        observe_project,
        refund,
        yes_no,
        sample_size=3,
        filters=[*WINDOW, STATUS_FILTER],
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert (result["population"], result["rows_requested"]) == (6, 3)
    assert result["label"] == "Refund status"
    task = EvalTask.objects.get(id=result["task_id"])
    odd = [i for i in ids if uuid.UUID(i).int % 2]
    assert sorted(task.filters["instant_ids"]) == sorted(odd)
    assert task.filters["instant_topic"]["topic_id"] == str(refund.id)
    # The run keeps the view's filters, not the topic's ids, so asking again
    # reads the topic as it stands then.
    run = InstantEvalRun.objects.get(eval_task=task)
    kept = [item["column_id"] for item in run.filters]
    assert "session_id" not in kept and "status" in kept
    assert len(started) == 1


def test_the_traces_of_a_topic_of_sessions_are_read_through_their_sessions(
    auth_client, observe_project, refunds, view_reads
):
    """The Trace list narrowed to a topic of sessions shows those sessions'
    traces; a question asked from it reads the same traces."""
    refund, _old, ids = refunds
    response = _estimate(auth_client, observe_project, refund, unit="traces")
    assert response.status_code == status.HTTP_200_OK, response.content
    unit, filters = view_reads["count"][-1]
    assert unit == "traces"
    assert filters[-1]["column_id"] == "session_id"
    assert sorted(filters[-1]["filter_config"]["filter_value"]) == sorted(ids)
    assert response.json()["result"]["population"] == 6


@pytest.mark.parametrize(
    "unit, filters",
    [
        # The Sessions view's own filter on the topic's sessions.
        ("sessions", [*WINDOW, STATUS_FILTER]),
        # The Trace list narrowed to a topic of sessions: its traces, read
        # through their sessions.
        ("traces", WINDOW),
    ],
)
def test_a_large_filtered_topic_is_counted_on_the_list_builders_in_one_statement(
    auth_client, observe_project, refunds, monkeypatch, unit, filters
):
    """The design's topic of 12,480 sessions, narrowed by filters: the view's
    own count query reads it with the topic's 10,000 ids as an id filter.
    Those ids go beside the statement as external data, so it stays under
    what ClickHouse parses in one statement, on the Sessions builder and on
    the Trace builder (by session)."""
    refund, _old, _ids = refunds
    units = [str(uuid.UUID(int=10_000 + i)) for i in range(12_480)]
    resolve = instant_eval_scale.resolve_topic_scope

    def big_topic(*args: Any, **kwargs: Any) -> TopicScope:
        scope = resolve(*args, **kwargs)
        limit = int(kwargs["limit"])
        return dataclasses.replace(scope, unit_ids=units[:limit], count=len(units))

    monkeypatch.setattr(instant_eval_scale, "resolve_topic_scope", big_topic)
    monkeypatch.setattr(users_service, "count_view", REAL_COUNT_VIEW)
    monkeypatch.setattr(rows_service, "count_population", REAL_COUNT_POPULATION)
    client = Client("localhost")
    # The window's times are written in the server's zone; this client never
    # connects, so it is given one.
    client.connection.context.server_info = SimpleNamespace(get_timezone=lambda: "UTC")
    sent: list[tuple[int, list]] = []

    def native_count(sql: str, params: dict) -> list[dict]:
        # As the ClickHouse client sends it: large id lists moved out first.
        query, bound, external = externalize_id_sets(sql, params)
        rendered = client.substitute_params(query, bound, client.connection.context)
        sent.append((len(rendered.encode("utf-8")), external))
        return [{"total": 7}]

    monkeypatch.setattr(rows_service, "_ch", native_count)

    response = _estimate(
        auth_client, observe_project, refund, unit=unit, filters=filters
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["population"] == 7
    # 10,000 of the topic's 12,480 were read: a lower bound.
    assert result["population_is_lower_bound"] is True
    assert sent
    assert all(size < MAX_QUERY_SIZE for size, _ in sent)
    assert any(external for _, external in sent)


def test_a_topic_past_the_ids_a_view_reads_keeps_its_newest_units(
    auth_client, observe_project, refunds, view_reads, monkeypatch
):
    """Capped, a filtered topic reads its newest units, as the Sessions list
    narrows to a topic: a longer window keeps every unit a shorter one ending
    at the same time keeps, so its lower-bound count is never the smaller."""
    refund, _old, ids = refunds
    monkeypatch.setattr(instant_eval_scale, "TOPIC_VIEW_IDS", 4)
    response = _estimate(
        auth_client, observe_project, refund, filters=[*WINDOW, STATUS_FILTER]
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    _unit, filters = view_reads["count"][-1]
    # The refund sessions start an hour apart: the last four are the newest.
    assert set(filters[-1]["filter_config"]["filter_value"]) == set(ids[8:12])


def test_a_topic_past_the_ids_a_view_reads_counts_a_lower_bound(
    auth_client, observe_project, refunds, view_reads, monkeypatch
):
    refund, _old, _ids = refunds
    monkeypatch.setattr(instant_eval_scale, "TOPIC_VIEW_IDS", 4)
    response = _estimate(
        auth_client, observe_project, refund, filters=[*WINDOW, STATUS_FILTER]
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["population_is_lower_bound"] is True
    _unit, filters = view_reads["count"][-1]
    assert len(filters[-1]["filter_config"]["filter_value"]) == 4
