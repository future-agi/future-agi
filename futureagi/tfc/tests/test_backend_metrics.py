"""GET /metrics: the backend's Prometheus endpoint and its sample dashboard.

It is closed unless METRICS_AUTH_TOKEN is set and presented, and it reports the
eval backlog of the whole deployment from stored state.
"""

import json
import re
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from django.db import OperationalError, connection
from django.test import Client
from django.urls import resolve
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from tfc.views import metrics as metrics_view
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
)
from tracer.models.project import Project
from tracer.services.eval_tasks import queue_metrics

pytestmark = pytest.mark.django_db

URL = "/metrics"
TOKEN = "metrics-test-token"
REPO_ROOT = Path(__file__).resolve().parents[3]
DASHBOARD = json.loads(
    (REPO_ROOT / "deploy/grafana/dashboards/backend-eval-workers.json").read_text(
        encoding="utf-8"
    )
)
COLLECTOR_METRICS = REPO_ROOT / "fi-collector/cmd/fi-collector/metrics.go"
SAMPLE = re.compile(r'^([a-z_0-9]+)(?:\{[a-z]+="([a-z_]+)"\})? (\S+)$')


@pytest.fixture(autouse=True)
def _configured(settings):
    """A set token, and no reading shared with another test."""
    settings.METRICS_AUTH_TOKEN = TOKEN
    metrics_view._shared.clear()
    yield
    metrics_view._shared.clear()


@pytest.fixture
def no_reads(monkeypatch):
    """Fail the test if a refused request reaches the database reads."""

    def unexpected():
        raise AssertionError("a refused scrape must not read any metric")

    monkeypatch.setattr(metrics_view, "_read", unexpected)


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        name="Synthetic metrics project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _scrape(authorization=f"Bearer {TOKEN}", path=URL):
    headers = {} if authorization is None else {"HTTP_AUTHORIZATION": authorization}
    return Client().get(path, **headers)


def _samples(response):
    """``{(family, label value or None): value}`` of an exposition body."""
    samples = {}
    for line in response.content.decode().splitlines():
        if line.startswith("#"):
            continue
        match = SAMPLE.match(line)
        assert match, f"not an exposition sample: {line!r}"
        samples[match[1], match[2]] = float(match[3])
    return samples


def _task(project, status):
    return EvalTask.no_workspace_objects.create(
        project=project,
        name="Synthetic task",
        filters={},
        run_type=RunType.CONTINUOUS,
        status=status,
    )


def _entries(task, status, count=1, **fields):
    """``count`` entries of ``task``. ``fields`` are written afterwards, so they
    can set the timestamps the model fills in itself."""
    rows = EvalLogger.no_workspace_objects.bulk_create(
        EvalLogger(
            target_type=EvalTargetType.SPAN,
            observation_span_id=f"span-{uuid4().hex}",
            trace_id=uuid4(),
            eval_task_id=str(task.id),
            status=status,
        )
        for _ in range(count)
    )
    if fields:
        EvalLogger.no_workspace_objects.filter(pk__in=[r.pk for r in rows]).update(
            **fields
        )


@pytest.mark.parametrize("configured", ["", "   ", None])
@pytest.mark.parametrize("authorization", [None, "Bearer ", "Bearer None"])
def test_an_unset_token_keeps_the_endpoint_closed(
    settings, no_reads, configured, authorization
):
    settings.METRICS_AUTH_TOKEN = configured

    response = _scrape(authorization)

    assert response.status_code == 401
    assert b"futureagi_" not in response.content


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer wrong-token",
        f"Bearer {TOKEN}x",
        f"Bearer {TOKEN[:-1]}",
        f"Basic {TOKEN}",
        TOKEN,
        "Bearer t\u00f6ken",
    ],
)
def test_a_missing_or_wrong_token_is_refused(no_reads, authorization):
    response = _scrape(authorization)

    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Bearer"
    assert response["Cache-Control"] == "no-store"
    assert b"futureagi_" not in response.content


def test_the_token_is_not_accepted_in_the_query(no_reads):
    assert _scrape(None, f"{URL}?token={TOKEN}").status_code == 401


@pytest.mark.parametrize("path", [URL, f"{URL}/"])
@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
def test_the_configured_token_reads_the_metrics(path, scheme):
    response = _scrape(f"{scheme} {TOKEN}", path)

    assert response.status_code == 200
    assert response["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert response["Cache-Control"] == "no-store"
    samples = _samples(response)
    # An empty deployment reports zeros, not missing series.
    for status in EvalTaskStatus.values:
        assert samples["futureagi_eval_tasks", status] == 0
    assert samples["futureagi_eval_entries_queued", None] == 0
    assert samples["futureagi_eval_oldest_queued_entry_age_seconds", None] == 0
    for read, _ in queue_metrics.READS:
        assert samples["futureagi_metrics_read_success", read] == 1


def test_every_family_has_one_help_and_one_type_line():
    lines = _scrape().content.decode().splitlines()

    families = {name for name, _ in _samples(_scrape())}
    for keyword in ("HELP", "TYPE"):
        named = [x.split(" ")[2] for x in lines if x.startswith(f"# {keyword} ")]
        assert sorted(named) == sorted(families)
    assert _scrape().content.endswith(b"\n")


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_only_get_is_allowed(no_reads, method):
    # With the CSRF check on, as in a deployment: the test client skips it.
    client = Client(enforce_csrf_checks=True)

    response = getattr(client, method)(URL, HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    assert response.status_code == 405
    assert response["Allow"] == "GET"


def test_the_route_is_not_an_api_view():
    # The API schema lists only views that carry an API view class.
    assert not hasattr(resolve(URL).func, "cls")


def test_the_backlog_covers_active_tasks_only(project):
    now = timezone.now()
    running = _task(project, EvalTaskStatus.RUNNING)
    pending = _task(project, EvalTaskStatus.PENDING)
    paused = _task(project, EvalTaskStatus.PAUSED)
    _entries(running, EvalEntryStatus.PENDING, 2, created_at=now - timedelta(hours=1))
    _entries(pending, EvalEntryStatus.PENDING, 1)
    _entries(running, EvalEntryStatus.RUNNING, 3)
    # Left out: a paused task's entries and a deleted entry.
    _entries(paused, EvalEntryStatus.PENDING, 5, created_at=now - timedelta(days=2))
    _entries(
        running,
        EvalEntryStatus.PENDING,
        4,
        deleted=True,
        created_at=now - timedelta(days=2),
    )
    # Queued, but it waits for another eval, so it is not the oldest.
    _entries(
        running,
        EvalEntryStatus.PENDING,
        1,
        next_attempt_at=now + timedelta(minutes=1),
        created_at=now - timedelta(days=1),
    )

    samples = _samples(_scrape())

    assert samples["futureagi_eval_tasks", "running"] == 1
    assert samples["futureagi_eval_tasks", "pending"] == 1
    assert samples["futureagi_eval_tasks", "paused"] == 1
    assert samples["futureagi_eval_entries_queued", None] == 4
    assert samples["futureagi_eval_entries_running", None] == 3
    age = samples["futureagi_eval_oldest_queued_entry_age_seconds", None]
    assert 3600 <= age < 3900


@pytest.mark.parametrize("fresh_entries", [0, 1])
def test_an_entry_whose_wait_is_over_can_be_the_oldest(project, fresh_entries):
    now = timezone.now()
    task = _task(project, EvalTaskStatus.RUNNING)
    _entries(
        task,
        EvalEntryStatus.PENDING,
        1,
        next_attempt_at=now - timedelta(minutes=1),
        created_at=now - timedelta(hours=2),
    )
    # Due for longer, but created later.
    _entries(
        task,
        EvalEntryStatus.PENDING,
        1,
        next_attempt_at=now - timedelta(minutes=30),
        created_at=now - timedelta(hours=1),
    )
    # An entry that never waited does not hide the older one.
    if fresh_entries:
        _entries(
            task,
            EvalEntryStatus.PENDING,
            fresh_entries,
            created_at=now - timedelta(minutes=5),
        )

    samples = _samples(_scrape())

    assert samples["futureagi_eval_entries_queued", None] == 2 + fresh_entries
    age = samples["futureagi_eval_oldest_queued_entry_age_seconds", None]
    assert 7200 <= age < 7500


def test_a_large_backlog_is_counted_up_to_the_limit(project, monkeypatch):
    monkeypatch.setattr(queue_metrics, "ENTRY_COUNT_LIMIT", 3)
    _entries(_task(project, EvalTaskStatus.RUNNING), EvalEntryStatus.PENDING, 5)

    assert _samples(_scrape())["futureagi_eval_entries_queued", None] == 3


def test_finished_entries_are_counted_by_result_inside_the_window(project):
    now = timezone.now()
    active = _task(project, EvalTaskStatus.RUNNING)
    just_done = _task(project, EvalTaskStatus.COMPLETED)
    long_done = _task(project, EvalTaskStatus.COMPLETED)
    EvalTask.no_workspace_objects.filter(pk=just_done.pk).update(
        end_time=now, updated_at=now - timedelta(hours=1)
    )
    EvalTask.no_workspace_objects.filter(pk=long_done.pk).update(
        end_time=now - timedelta(hours=1), updated_at=now - timedelta(hours=1)
    )
    _entries(active, EvalEntryStatus.COMPLETED, 2)
    _entries(just_done, EvalEntryStatus.COMPLETED, 1)
    _entries(active, EvalEntryStatus.ERRORED, 3)
    _entries(active, EvalEntryStatus.SKIPPED, 1)
    # Outside the window.
    _entries(active, EvalEntryStatus.ERRORED, 7, updated_at=now - timedelta(minutes=30))
    _entries(
        long_done, EvalEntryStatus.COMPLETED, 9, updated_at=now - timedelta(hours=1)
    )

    samples = _samples(_scrape())

    finished = "futureagi_eval_entries_finished_last_5m"
    assert samples[finished, "completed"] == 3
    assert samples[finished, "errored"] == 3
    assert samples[finished, "skipped"] == 1


def test_no_label_names_a_customer_record(project):
    task = _task(project, EvalTaskStatus.RUNNING)
    _entries(task, EvalEntryStatus.PENDING)

    body = _scrape().content.decode()

    for value in (project.id, project.name, project.organization_id, task.id):
        assert str(value) not in body


def test_a_failed_read_is_reported_and_leaves_the_others(monkeypatch):
    def broken():
        raise OperationalError("synthetic outage at db.internal")

    reads = (("eval_tasks", queue_metrics.read_tasks), ("eval_backlog", broken))
    monkeypatch.setattr(queue_metrics, "READS", reads)

    response = _scrape()

    assert response.status_code == 200
    samples = _samples(response)
    assert samples["futureagi_metrics_read_success", "eval_tasks"] == 1
    assert samples["futureagi_metrics_read_success", "eval_backlog"] == 0
    assert ("futureagi_eval_tasks", "running") in samples
    # Missing, not 0: a scrape that failed must not look like an empty queue.
    assert ("futureagi_eval_entries_queued", None) not in samples
    assert b"db.internal" not in response.content


def test_a_slow_statement_is_stopped_and_the_next_read_still_works(monkeypatch):
    def slow():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(30)")
        return []

    monkeypatch.setattr(queue_metrics, "STATEMENT_TIMEOUT_MS", 200)
    reads = (("eval_backlog", slow), ("eval_tasks", queue_metrics.read_tasks))
    monkeypatch.setattr(queue_metrics, "READS", reads)

    samples = _samples(_scrape())

    assert samples["futureagi_metrics_read_success", "eval_backlog"] == 0
    assert samples["futureagi_metrics_read_success", "eval_tasks"] == 1


def test_scrapes_close_together_share_one_read(monkeypatch):
    calls = []

    def counted():
        calls.append(1)
        return queue_metrics.read_tasks()

    monkeypatch.setattr(queue_metrics, "READS", (("eval_tasks", counted),))

    assert _scrape().content == _scrape().content
    assert len(calls) == 1

    monkeypatch.setattr(metrics_view, "_SHARED_SECONDS", 0)
    _scrape()
    assert len(calls) == 2


def _dashboard_metrics(prefix):
    """The metric names with ``prefix`` in the dashboard's queries."""
    return {
        name
        for panel in DASHBOARD["panels"]
        for target in panel.get("targets", [])
        for name in re.findall(rf"\b{prefix}[a-z0-9_]+", target["expr"])
    }


def test_the_dashboard_only_reads_backend_metrics_that_are_served():
    served = {name for name, _ in _samples(_scrape())}

    assert _dashboard_metrics("futureagi_") == served


def test_the_dashboard_only_reads_collector_metrics_that_are_served():
    source = COLLECTOR_METRICS.read_text(encoding="utf-8")
    served = dict(
        re.findall(r'writeMetric\(w, "(fi_collector_\w+)", "(counter|gauge)"', source)
    )
    used = _dashboard_metrics("fi_collector_")

    assert used <= served.keys()
    # The writer's queue, lag and batch results each have a panel.
    assert {
        "fi_collector_writer_ingest_lag_seconds",
        "fi_collector_writer_queue_depth",
        "fi_collector_writer_last_batch_flush_duration_seconds",
        "fi_collector_writer_batches_inserted_total",
        "fi_collector_writer_batches_retried_total",
        "fi_collector_writer_batches_failed_total",
    } <= used
    # Only a counter has a rate: a gauge inside rate() or increase() is wrong.
    ranged = {
        name
        for panel in DASHBOARD["panels"]
        for target in panel.get("targets", [])
        for name in re.findall(r"(fi_collector_\w+)\[", target["expr"])
    }
    assert ranged
    assert {served[name] for name in ranged} == {"counter"}


def test_the_dashboard_panels_do_not_overlap():
    taken = {}
    for panel in DASHBOARD["panels"]:
        grid = panel["gridPos"]
        assert grid["w"] > 0 and grid["h"] > 0
        # Grafana's grid is 24 columns wide.
        assert 0 <= grid["x"] and grid["x"] + grid["w"] <= 24
        for x in range(grid["x"], grid["x"] + grid["w"]):
            for y in range(grid["y"], grid["y"] + grid["h"]):
                other = taken.setdefault((x, y), panel["id"])
                assert other == panel["id"], f"panels {other} and {panel['id']} overlap"


def test_the_dashboard_panels_are_distinct_and_use_the_chosen_datasource():
    panels = DASHBOARD["panels"]
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    assert [v["name"] for v in DASHBOARD["templating"]["list"]] == ["datasource"]
    for panel in panels:
        if panel["type"] != "row":
            assert panel["datasource"]["uid"] == "${datasource}"
            assert panel["targets"]
