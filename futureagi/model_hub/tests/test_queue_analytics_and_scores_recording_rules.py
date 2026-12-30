"""Recording visibility rules on annotation queue analytics and score panels.

Verifies that:
- ``GET /model-hub/annotation-queues/{id}/analytics/`` (``label_distribution``)
  strips URLs and quoted recordings from score values (including URL-keyed
  dicts) for withheld span, trace, and simulation-call items while accumulating
  colliding bucket counts and keeping non-restricted items unchanged.
- ``GET /model-hub/scores/for-source/``, ``GET /model-hub/scores/``, and
  ``GET /model-hub/scores/{id}/`` apply the same recording visibility rules to
  score ``value``, ``notes``, ``value_history``, ``QueueItemNote`` rows, and
  legacy ``SpanNotes`` rows without reading full span rows from TrajectDB.
- Unavailable evidence or lookup failures fail closed, and an aged-out/missing
  trace in a batch withholds only itself while preserving kept traces.
"""

from __future__ import annotations

import json
import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.user import User
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemNote,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.test_ch25_annotation_collector_source_resolution import (
    _make_chspan,
    _make_project,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    evidence_execute_for,
)
from tfc.constants.roles import OrganizationRoles
from tracer.models.span_notes import SpanNotes
from tracer.services.simulation_recordings import RecordingLookupUnavailable
from tracer.services.simulation_visibility import SIMULATION_RUN_ID_KEY
from tracer.services.trajectdb import TrajectDbConnectionError, TrajectDbError
from tracer.services.trajectdb.span_reader import SpanScope
from tracer.tests.test_recording_responses_tracer import DOCS_URL, _with_docs
from tracer.tests.test_recording_trace_detail_parity import _marked, _run
from tracer.tests.test_simulation_call_recordings import linked_attributes, linked_call

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_cache_between_tests():
    from django.core.cache import cache

    from tfc.middleware.workspace_context import clear_workspace_context

    cache.clear()
    clear_workspace_context()
    yield
    cache.clear()
    clear_workspace_context()


QUEUE_URL = "/model-hub/annotation-queues/"
SCORE_URL = "/model-hub/scores/"

KEY_URL = "https://recordings.example.test/key-entry.wav"
SCORE_NOTE_URL = "https://notes.example.test/score-note"
HISTORY_URL = "https://notes.example.test/history-value"
ITEM_NOTE_URL = "https://notes.example.test/item-note"
TRACE_NOTE_URL = "https://notes.example.test/trace-note"
LEGACY_NOTE_URL = "https://notes.example.test/legacy-note"
DATASET_URL = "https://docs.example.test/dataset-row-ref"
KEPT_BATCH_URL = "https://notes.example.test/kept-batch-item"
MISSING_BATCH_URL = "https://notes.example.test/missing-batch-item"
RESOURCE_ENDPOINT_URL = "https://collector.example.test/v1/traces"
RESOURCES = {
    "service.name": "voice-agent",
    "collector.endpoint": RESOURCE_ENDPOINT_URL,
}


class _LeanScopeReader:
    """Span reader stub allowing only lean scope projections."""

    def __init__(self, spans):
        self._spans = list(spans)
        self.scope_calls: list[tuple[tuple[str, ...], tuple[str, ...] | None]] = []
        self.root_calls: list[tuple[tuple[str, ...], tuple[str, ...] | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *_args, **_kwargs):
        raise AssertionError("recording gate must not read full span rows via get")

    def list_by_ids(self, *_args, **_kwargs):
        raise AssertionError(
            "recording gate must not read full span rows via list_by_ids"
        )

    def scope_by_ids(self, span_ids, *, project_ids=None):
        wanted = {str(sid) for sid in span_ids}
        allowed = {str(pid) for pid in project_ids} if project_ids is not None else None
        pids_arg = (
            tuple(str(pid) for pid in project_ids) if project_ids is not None else None
        )
        self.scope_calls.append((tuple(str(sid) for sid in span_ids), pids_arg))
        scopes: dict[str, SpanScope] = {}
        for span in self._spans:
            if str(span.id) not in wanted:
                continue
            if allowed is not None and str(span.project_id) not in allowed:
                continue
            scopes[str(span.id)] = SpanScope(
                project_id=str(span.project_id),
                trace_id=str(span.trace_id),
            )
        return scopes

    def root_ids_by_trace_ids(self, trace_ids, project_ids=None):
        wanted = {str(tid) for tid in trace_ids}
        allowed = {str(pid) for pid in project_ids} if project_ids else None
        pids_arg = tuple(str(pid) for pid in project_ids) if project_ids else None
        self.root_calls.append((tuple(str(tid) for tid in trace_ids), pids_arg))
        roots: dict[str, tuple[str, str | None]] = {}
        for span in self._spans:
            tid = str(span.trace_id)
            if tid not in wanted:
                continue
            if allowed is not None and str(span.project_id) not in allowed:
                continue
            roots.setdefault(tid, (str(span.id), str(span.project_id)))
        return roots


def _jwt_client(user, organization, workspace) -> APIClient:
    """Authenticate through /accounts/token/ with org and workspace headers."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _make_queue(organization, workspace, user, name: str) -> AnnotationQueue:
    return AnnotationQueue.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        created_by=user,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )


def _make_text_label(organization, workspace, name: str) -> AnnotationsLabels:
    return AnnotationsLabels.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.TEXT.value,
        settings={"placeholder": "Notes", "max_length": 1000, "min_length": 0},
        allow_notes=True,
        organization=organization,
        workspace=workspace,
    )


def _install_store(monkeypatch, spans, spans_by_trace):
    reader = _LeanScopeReader(spans)
    sent: list = []
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        evidence_execute_for(spans_by_trace, sent=sent),
    )
    return reader, sent


def _source_kwargs(kind: str, span) -> dict:
    if kind == "span":
        return {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "observation_span_id": span.id,
        }
    return {
        "source_type": QueueItemSourceType.TRACE.value,
        "trace_id": span.trace_id,
    }


def _seed_trace_or_span_entry(
    *,
    kind: str,
    organization,
    workspace,
    user,
    project,
    queue,
    label,
    value,
    notes: str = "",
    value_history=None,
    omit_denormalized: bool = False,
):
    span = _make_chspan(project_id=project.id)
    source = _source_kwargs(kind, span)
    item = QueueItem.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        project=None if omit_denormalized else project,
        status=QueueItemStatus.PENDING.value,
        **source,
    )
    extra_score: dict = {}
    if not omit_denormalized:
        extra_score["tracer_project_id"] = project.id
        if kind == "span":
            extra_score["trace_id"] = span.trace_id
    score = Score.objects.create(
        queue_item=item,
        label=label,
        annotator=user,
        value=value,
        notes=notes,
        value_history=value_history or [],
        organization=organization,
        workspace=workspace,
        **source,
        **extra_score,
    )
    return span, item, score


@pytest.mark.parametrize(
    ("level", "kept"),
    [
        *((lv, False) for lv in NO_RECORDING_LEVELS),
        *((lv, True) for lv in RECORDING_LEVELS),
    ],
)
@pytest.mark.parametrize("kind", ("span", "trace"))
def test_queue_analytics_label_distribution_strips_urls_for_withheld_and_keeps_kept(
    user, organization, workspace, monkeypatch, kind, level, kept
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, f"Analytics-{kind}-{level}")
    text_label = _make_text_label(organization, workspace, "Summary")
    key_label = _make_text_label(organization, workspace, "Structured")
    AnnotationQueueLabel.objects.create(queue=queue, label=text_label, order=1)
    AnnotationQueueLabel.objects.create(queue=queue, label=key_label, order=2)

    call_one = linked_call(organization, workspace, level)
    call_two = linked_call(organization, workspace, level)

    span_one, item_one, _ = _seed_trace_or_span_entry(
        kind=kind,
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=text_label,
        value={"text": f"Reviewed {RECORDING_URL}"},
    )
    span_two, _, _ = _seed_trace_or_span_entry(
        kind=kind,
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=text_label,
        value={"text": f"Reviewed {DOCS_URL}"},
    )
    # Add a URL-keyed dict score on the first item to pin key stripping.
    Score.objects.create(
        queue_item=item_one,
        label=key_label,
        annotator=user,
        value={KEY_URL: "heard", "bucket": "ok"},
        organization=organization,
        workspace=workspace,
        tracer_project_id=project.id,
        **_source_kwargs(kind, span_one),
        **({"trace_id": span_one.trace_id} if kind == "span" else {}),
    )
    _install_store(
        monkeypatch,
        [span_one, span_two],
        {
            str(span_one.trace_id): [
                (_with_docs(linked_attributes(call_one.id)), {}, RESOURCES)
            ],
            str(span_two.trace_id): [
                (_with_docs(linked_attributes(call_two.id)), {}, RESOURCES)
            ],
        },
    )

    client = _jwt_client(user, organization, workspace)
    resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")

    assert resp.status_code == status.HTTP_200_OK, resp.data
    dist = resp.data["result"]["label_distribution"]
    text_values = dist[str(text_label.id)]["values"]
    key_values = dist[str(key_label.id)]["values"]
    dumped = json.dumps(dist, default=str)

    if kept:
        assert RECORDING_URL in dumped
        assert DOCS_URL in dumped
        assert KEY_URL in dumped
        assert sum(text_values.values()) == 2
        assert len(text_values) == 2
    else:
        assert "://" not in dumped
        assert RECORDING_URL not in dumped
        assert DOCS_URL not in dumped
        assert KEY_URL not in dumped
        assert "Reviewed" in dumped
        # Both stripped values collide into one bucket whose count accumulates to 2.
        assert text_values == {'{"text": "Reviewed "}': 2}
        assert key_values == {'{"bucket": "ok"}': 1}


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", ("span", "trace"))
def test_scores_for_source_strips_urls_on_withheld_and_preserves_kept(
    user, organization, workspace, monkeypatch, kind, level, kept
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, f"ForSource-{kind}-{level}")
    label = _make_text_label(organization, workspace, "Remark")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    call = linked_call(organization, workspace, level)

    span, item, _ = _seed_trace_or_span_entry(
        kind=kind,
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Checked {RECORDING_URL}", KEY_URL: "heard"},
        notes=f"Score note {SCORE_NOTE_URL}",
        value_history=[
            {
                "value": {"text": f"Prior {HISTORY_URL}"},
                "at": "2026-12-11T00:00:00Z",
            }
        ],
        omit_denormalized=True,
    )

    if kind == "span":
        QueueItemNote.objects.create(
            queue_item=item,
            annotator=user,
            notes=f"Item note {ITEM_NOTE_URL}",
            organization=organization,
            workspace=workspace,
        )
        trace_queue = _make_queue(organization, workspace, user, f"TraceNotes-{level}")
        trace_item = QueueItem.objects.create(
            queue=trace_queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=span.trace_id,
            organization=organization,
            workspace=workspace,
            project=None,
            status=QueueItemStatus.PENDING.value,
        )
        QueueItemNote.objects.create(
            queue_item=trace_item,
            annotator=user,
            notes=f"Trace note {TRACE_NOTE_URL}",
            organization=organization,
            workspace=workspace,
        )
        legacy_user = User.objects.create_user(
            email=f"legacy-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Legacy Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        SpanNotes.objects.create(
            span_id=span.id,
            notes=f"Legacy note {LEGACY_NOTE_URL}",
            created_by_user=legacy_user,
            created_by_annotator=legacy_user.email,
        )

    reader, _ = _install_store(
        monkeypatch,
        [span],
        {str(span.trace_id): [(_with_docs(linked_attributes(call.id)), {}, RESOURCES)]},
    )

    client = _jwt_client(user, organization, workspace)
    source_type = (
        QueueItemSourceType.OBSERVATION_SPAN.value
        if kind == "span"
        else QueueItemSourceType.TRACE.value
    )
    source_id = span.id if kind == "span" else str(span.trace_id)
    resp = client.get(
        f"{SCORE_URL}for-source/",
        {"source_type": source_type, "source_id": source_id},
    )

    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert len(resp.data["result"]) == 1
    score_payload = resp.data["result"][0]
    score_text = json.dumps(score_payload, default=str)

    if kind == "span":
        # Single lean scope_by_ids call reused across scores and span_notes.
        assert len(reader.scope_calls) == 1
        assert len(reader.root_calls) == 0
        span_notes = resp.data["span_notes"]
        assert len(span_notes) == 3
        notes_text = json.dumps(span_notes, default=str)
    else:
        notes_text = ""

    if kept:
        assert RECORDING_URL in score_text
        assert KEY_URL in score_text
        assert SCORE_NOTE_URL in score_text
        assert HISTORY_URL in score_text
        if kind == "span":
            assert ITEM_NOTE_URL in notes_text
            assert TRACE_NOTE_URL in notes_text
            assert LEGACY_NOTE_URL in notes_text
    else:
        assert "://" not in score_text
        assert "Checked" in score_text
        assert "Score note" in score_text
        assert "Prior" in score_text
        assert score_payload["value_history"][0]["at"] == "2026-12-11T00:00:00Z"
        if kind == "span":
            assert "://" not in notes_text
            assert "Item note" in notes_text
            assert "Trace note" in notes_text
            assert "Legacy note" in notes_text


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", ("span", "trace"))
def test_scores_list_and_retrieve_apply_recording_rules(
    user, organization, workspace, monkeypatch, kind, level, kept
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, f"ListRetrieve-{kind}-{level}")
    label = _make_text_label(organization, workspace, "PanelLabel")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    call = linked_call(organization, workspace, level)

    span, _, score = _seed_trace_or_span_entry(
        kind=kind,
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Observed {RECORDING_URL}", KEY_URL: "flag"},
        notes=f"Panel note {SCORE_NOTE_URL}",
        value_history=[
            {
                "value": {"text": f"History {HISTORY_URL}"},
                "at": "2026-12-11T01:00:00Z",
            }
        ],
        omit_denormalized=True,
    )
    # Non-gated dataset_row score in the same list must stay unchanged.
    dataset = Dataset.objects.create(
        name=f"DS-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    row = Row.objects.create(dataset=dataset, order=1, metadata={"input": "hi"})
    row_item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )
    row_score = Score.objects.create(
        queue_item=row_item,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        label=label,
        annotator=user,
        value={"text": f"Dataset {DATASET_URL}"},
        notes=f"Dataset note {DATASET_URL}",
        organization=organization,
        workspace=workspace,
    )
    _install_store(
        monkeypatch,
        [span],
        {str(span.trace_id): [(_with_docs(linked_attributes(call.id)), {}, RESOURCES)]},
    )

    client = _jwt_client(user, organization, workspace)
    list_resp = client.get(SCORE_URL)
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
    by_id = {entry["id"]: entry for entry in list_resp.data["results"]}
    assert str(score.id) in by_id
    assert str(row_score.id) in by_id

    # Dataset row score is never recording-gated.
    assert DATASET_URL in json.dumps(by_id[str(row_score.id)], default=str)

    retrieve_resp = client.get(f"{SCORE_URL}{score.id}/")
    assert retrieve_resp.status_code == status.HTTP_200_OK, retrieve_resp.data

    for payload in (by_id[str(score.id)], retrieve_resp.data):
        dumped = json.dumps(payload, default=str)
        if kept:
            assert RECORDING_URL in dumped
            assert KEY_URL in dumped
            assert SCORE_NOTE_URL in dumped
            assert HISTORY_URL in dumped
        else:
            assert "://" not in dumped
            assert "Observed" in dumped
            assert "Panel note" in dumped
            assert "History" in dumped


@pytest.mark.parametrize(
    ("level", "kept"),
    [
        *((lv, False) for lv in NO_RECORDING_LEVELS),
        *((lv, True) for lv in RECORDING_LEVELS),
    ],
)
def test_call_execution_scores_apply_recording_rules_on_analytics_and_scores(
    user, organization, workspace, level, kept
):
    queue = _make_queue(organization, workspace, user, f"CallQueue-{level}")
    label = _make_text_label(organization, workspace, "CallRemark")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    call = linked_call(organization, workspace, level)

    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution=call,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )
    score = Score.objects.create(
        queue_item=item,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution=call,
        label=label,
        annotator=user,
        value={"text": f"Call review {RECORDING_URL}", KEY_URL: "audio"},
        notes=f"Call note {SCORE_NOTE_URL}",
        value_history=[
            {
                "value": {"text": f"Call prior {HISTORY_URL}"},
                "at": "2026-12-11T02:00:00Z",
            }
        ],
        organization=organization,
        workspace=workspace,
    )

    client = _jwt_client(user, organization, workspace)
    analytics_resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")
    for_source_resp = client.get(
        f"{SCORE_URL}for-source/",
        {
            "source_type": QueueItemSourceType.CALL_EXECUTION.value,
            "source_id": str(call.id),
        },
    )
    list_resp = client.get(
        SCORE_URL,
        {
            "source_type": QueueItemSourceType.CALL_EXECUTION.value,
            "source_id": str(call.id),
        },
    )
    retrieve_resp = client.get(f"{SCORE_URL}{score.id}/")

    assert analytics_resp.status_code == status.HTTP_200_OK, analytics_resp.data
    assert for_source_resp.status_code == status.HTTP_200_OK, for_source_resp.data
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
    assert retrieve_resp.status_code == status.HTTP_200_OK, retrieve_resp.data

    analytics_text = json.dumps(
        analytics_resp.data["result"]["label_distribution"], default=str
    )
    score_texts = [
        json.dumps(for_source_resp.data["result"][0], default=str),
        json.dumps(list_resp.data["results"][0], default=str),
        json.dumps(retrieve_resp.data, default=str),
    ]
    if kept:
        assert RECORDING_URL in analytics_text
        assert KEY_URL in analytics_text
        for text in score_texts:
            assert RECORDING_URL in text
            assert KEY_URL in text
            assert SCORE_NOTE_URL in text
            assert HISTORY_URL in text
    else:
        assert "://" not in analytics_text
        assert "Call review" in analytics_text
        for text in score_texts:
            assert "://" not in text
            assert "Call review" in text
            assert "Call note" in text
            assert "Call prior" in text


@pytest.mark.parametrize("level", ["traces", "full"])
@pytest.mark.parametrize(
    "route", ["annotations", "review", "patch", "put", "export", "csv", "for-source"]
)
def test_queue_score_surfaces_follow_call_recording_level(
    user, organization, workspace, level, route
):
    queue = _make_queue(organization, workspace, user, "CallScore")
    label = _make_text_label(organization, workspace, "Comment")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    call = linked_call(organization, workspace, level)
    source = QueueItemSourceType.CALL_EXECUTION.value
    item = QueueItem.objects.create(
        queue=queue,
        source_type=source,
        call_execution=call,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
        review_notes=f"Review {TRACE_NOTE_URL}",
    )
    other = User.objects.create_user(
        email=f"review-{uuid.uuid4().hex}@example.test",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    QueueItemNote.objects.create(
        queue_item=item,
        annotator=other,
        notes=f"Other note {ITEM_NOTE_URL}",
        organization=organization,
        workspace=workspace,
    )
    score = Score.objects.create(
        queue_item=item,
        source_type=source,
        call_execution=call,
        label=label,
        annotator=user,
        value={"text": f"Comment {RECORDING_URL}"},
        notes=f"Score note {SCORE_NOTE_URL}",
        organization=organization,
        workspace=workspace,
    )
    client = _jwt_client(user, organization, workspace)
    item_url = f"{QUEUE_URL}{queue.id}/items/{item.id}/"
    expected = [SCORE_NOTE_URL]
    if route == "annotations":
        response = client.get(f"{item_url}annotations/")
    elif route == "review":
        response = client.get(f"{item_url}annotate-detail/", {"view_mode": "review"})
        expected.extend([ITEM_NOTE_URL, TRACE_NOTE_URL])
    elif route in ("patch", "put"):
        response = getattr(client, route)(
            f"{SCORE_URL}{score.id}/",
            {"value": score.value, "notes": score.notes},
            format="json",
        )
    elif route in ("export", "csv"):
        fmt = "csv" if route == "csv" else "json"
        response = client.get(f"{QUEUE_URL}{queue.id}/export/", {"export_format": fmt})
        expected.append(TRACE_NOTE_URL)
    else:
        response = client.get(
            f"{QUEUE_URL}for-source/",
            {"source_type": source, "source_id": str(call.id)},
        )
        expected.append(ITEM_NOTE_URL)

    assert response.status_code == status.HTTP_200_OK
    body = response.content.decode()
    assert "Score note" in body
    for url in expected:
        assert (url in body) == (level == "full")
    score.refresh_from_db()
    assert SCORE_NOTE_URL in score.notes


@pytest.mark.parametrize("failure", [TrajectDbError, TrajectDbConnectionError])
def test_missing_span_scope_withholds_scores_on_reader_error(
    user, organization, workspace, monkeypatch, failure
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, "UnavailableScope")
    label = _make_text_label(organization, workspace, "Score")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    _, _, score = _seed_trace_or_span_entry(
        kind="span",
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Unavailable {RECORDING_URL}"},
        omit_denormalized=True,
    )
    reader = _LeanScopeReader([])
    reads = []

    def unavailable(*args, **kwargs):
        reads.append(True)
        raise failure("scope unavailable")

    monkeypatch.setattr(reader, "scope_by_ids", unavailable)
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    client = _jwt_client(user, organization, workspace)
    paths = [SCORE_URL, f"{SCORE_URL}{score.id}/", f"{QUEUE_URL}{queue.id}/analytics/"]
    for path in paths:
        reads.clear()
        response = client.get(path)
        assert response.status_code == status.HTTP_200_OK
        assert reads
        assert "Unavailable" in response.content.decode()
        assert RECORDING_URL not in response.content.decode()


def test_call_execution_lookup_unavailable_fails_closed(
    user, organization, workspace, monkeypatch
):
    queue = _make_queue(organization, workspace, user, "CallLookupDown")
    label = _make_text_label(organization, workspace, "CallLookupLabel")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    call = linked_call(organization, workspace, "full")

    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution=call,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )
    Score.objects.create(
        queue_item=item,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution=call,
        label=label,
        annotator=user,
        value={"text": f"Full call {RECORDING_URL}"},
        notes=f"Full note {SCORE_NOTE_URL}",
        organization=organization,
        workspace=workspace,
    )

    def lookup_down(*_args, **_kwargs):
        raise RecordingLookupUnavailable("db timeout")

    monkeypatch.setattr(
        "simulate.utils.recording_visibility.withheld_linked_call_ids",
        lookup_down,
    )

    client = _jwt_client(user, organization, workspace)
    analytics_resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")
    for_source_resp = client.get(
        f"{SCORE_URL}for-source/",
        {
            "source_type": QueueItemSourceType.CALL_EXECUTION.value,
            "source_id": str(call.id),
        },
    )
    assert analytics_resp.status_code == status.HTTP_200_OK, analytics_resp.data
    assert for_source_resp.status_code == status.HTTP_200_OK, for_source_resp.data
    assert "://" not in json.dumps(
        analytics_resp.data["result"]["label_distribution"], default=str
    )
    assert "://" not in json.dumps(for_source_resp.data["result"], default=str)


@pytest.mark.parametrize("kind", ("span", "trace"))
def test_unavailable_recording_evidence_fails_closed_on_analytics_and_scores(
    user, organization, workspace, monkeypatch, kind
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, f"EvidenceDown-{kind}")
    label = _make_text_label(organization, workspace, "UnavailableLabel")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    # Run keeps recordings, so only fail-closed handling can strip these URLs.
    linked_call(organization, workspace, "full")

    span, item, score = _seed_trace_or_span_entry(
        kind=kind,
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Full run {RECORDING_URL}", KEY_URL: "ok"},
        notes=f"Full note {SCORE_NOTE_URL}",
        value_history=[
            {
                "value": {"text": f"Full history {HISTORY_URL}"},
                "at": "2026-12-11T03:00:00Z",
            }
        ],
    )
    if kind == "span":
        QueueItemNote.objects.create(
            queue_item=item,
            annotator=user,
            notes=f"Full item note {ITEM_NOTE_URL}",
            organization=organization,
            workspace=workspace,
        )

    reader = _LeanScopeReader([span])
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    def evidence_down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        evidence_down,
    )

    client = _jwt_client(user, organization, workspace)
    analytics_resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")
    source_type = (
        QueueItemSourceType.OBSERVATION_SPAN.value
        if kind == "span"
        else QueueItemSourceType.TRACE.value
    )
    source_id = span.id if kind == "span" else str(span.trace_id)
    for_source_resp = client.get(
        f"{SCORE_URL}for-source/",
        {"source_type": source_type, "source_id": source_id},
    )
    list_resp = client.get(SCORE_URL)
    retrieve_resp = client.get(f"{SCORE_URL}{score.id}/")

    assert analytics_resp.status_code == status.HTTP_200_OK, analytics_resp.data
    assert for_source_resp.status_code == status.HTTP_200_OK, for_source_resp.data
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
    assert retrieve_resp.status_code == status.HTTP_200_OK, retrieve_resp.data

    assert "://" not in json.dumps(
        analytics_resp.data["result"]["label_distribution"], default=str
    )
    assert "://" not in json.dumps(for_source_resp.data["result"], default=str)
    if kind == "span":
        assert "://" not in json.dumps(for_source_resp.data["span_notes"], default=str)
    assert "://" not in json.dumps(list_resp.data["results"], default=str)
    assert "://" not in json.dumps(retrieve_resp.data, default=str)


def test_missing_trace_in_batch_withholds_only_itself_and_preserves_kept_trace(
    user, organization, workspace, monkeypatch
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, "BatchIsolation")
    label = _make_text_label(organization, workspace, "BatchRemark")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    kept_call = linked_call(organization, workspace, "full")

    kept_span, _, kept_score = _seed_trace_or_span_entry(
        kind="trace",
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Kept trace {KEPT_BATCH_URL}"},
        notes=f"Kept note {KEPT_BATCH_URL}",
    )
    missing_span, _, missing_score = _seed_trace_or_span_entry(
        kind="trace",
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Missing trace {MISSING_BATCH_URL}"},
        notes=f"Missing note {MISSING_BATCH_URL}",
    )

    # Evidence store holds kept_span's trace only; missing_span has aged out.
    _install_store(
        monkeypatch,
        [kept_span, missing_span],
        {
            str(kept_span.trace_id): [
                (_with_docs(linked_attributes(kept_call.id)), {}, RESOURCES)
            ],
        },
    )

    client = _jwt_client(user, organization, workspace)
    analytics_resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")
    list_resp = client.get(SCORE_URL)

    assert analytics_resp.status_code == status.HTTP_200_OK, analytics_resp.data
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.data

    dist_text = json.dumps(
        analytics_resp.data["result"]["label_distribution"], default=str
    )
    assert KEPT_BATCH_URL in dist_text
    assert MISSING_BATCH_URL not in dist_text
    assert "Missing trace" in dist_text

    by_id = {entry["id"]: entry for entry in list_resp.data["results"]}
    assert KEPT_BATCH_URL in json.dumps(by_id[str(kept_score.id)], default=str)
    assert "://" not in json.dumps(by_id[str(missing_score.id)], default=str)
    assert "Missing trace" in json.dumps(by_id[str(missing_score.id)], default=str)


def test_trace_marked_only_in_resources_withholds_analytics_and_scores(
    user, organization, workspace, monkeypatch
):
    project = _make_project(organization=organization, workspace=workspace)
    queue = _make_queue(organization, workspace, user, "ResourceMark")
    label = _make_text_label(organization, workspace, "ResourceRemark")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)

    _, execution = _run(organization, workspace, "traces")
    marked_resources = _marked(RESOURCES, {SIMULATION_RUN_ID_KEY: execution.id})
    span, _, _ = _seed_trace_or_span_entry(
        kind="span",
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        queue=queue,
        label=label,
        value={"text": f"Resource marked {RECORDING_URL}"},
        notes=f"Resource note {SCORE_NOTE_URL}",
    )
    _install_store(
        monkeypatch,
        [span],
        {
            str(span.trace_id): [
                (_with_docs(linked_attributes(None)), {}, marked_resources)
            ]
        },
    )

    client = _jwt_client(user, organization, workspace)
    analytics_resp = client.get(f"{QUEUE_URL}{queue.id}/analytics/")
    for_source_resp = client.get(
        f"{SCORE_URL}for-source/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": span.id,
        },
    )

    assert analytics_resp.status_code == status.HTTP_200_OK, analytics_resp.data
    assert for_source_resp.status_code == status.HTTP_200_OK, for_source_resp.data
    assert "://" not in json.dumps(
        analytics_resp.data["result"]["label_distribution"], default=str
    )
    assert "://" not in json.dumps(for_source_resp.data["result"], default=str)
