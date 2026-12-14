"""PII redaction for span session.id across OTLP single, bulk, batch, and list paths."""

from __future__ import annotations

import concurrent.futures
import json
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from django.utils import timezone
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from rest_framework import status
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import CuratedSession
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, expected_id_token
from tracer.utils import create_otel_span as otel_span_module
from tracer.utils import pii_scrubber, trace_ingestion

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
SESSION_LIST = "/tracer/trace-session/list_sessions/"

EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text: str, *, strict: bool = False) -> str:
    """Stand-in string scrubber: each email becomes its plain token."""
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text: str, **_kwargs) -> list[SimpleNamespace]:
    """Stand-in analyzer used by id scrubbing: each email is one hit."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


def _anonymize(*, text: str, **_kwargs) -> SimpleNamespace:
    return SimpleNamespace(text=_EMAIL_PATTERN.sub(TOKEN, text))


class _InlinePool(concurrent.futures.Executor):
    """Run ThreadPoolExecutor work on the test thread inside the DB transaction."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - handed to the caller
            future.set_exception(exc)
        return future


@pytest.fixture(autouse=True)
def _engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=_anonymize)
    with (
        override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET),
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(pii_scrubber, "_anonymizer", anonymizer),
        mock.patch.object(pii_scrubber, "_get_operator_config", return_value={}),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=_scrub),
    ):
        yield


def _project(organization, workspace, *, redaction: bool) -> Project:
    return Project.objects.create(
        name=f"pii-session-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _recent_ns(offset_seconds: int = 0) -> tuple[int, int]:
    start = timezone.now() - timedelta(seconds=60 - offset_seconds)
    start_ns = int(start.timestamp() * 1_000_000_000)
    return start_ns, start_ns + 1_000_000_000


def _otel_span(
    project: Project,
    *,
    span_id: str,
    attributes: dict,
    trace_id: str | None = None,
    scope: dict | None = None,
    offset_seconds: int = 0,
) -> dict:
    start_ns, end_ns = _recent_ns(offset_seconds)
    payload: dict = {
        "trace_id": trace_id or uuid.uuid4().hex,
        "span_id": span_id,
        "parent_id": None,
        "name": "root",
        "start_time": start_ns,
        "end_time": end_ns,
        "attributes": {"fi.span.kind": "LLM", "input.value": "hello", **attributes},
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }
    if scope is not None:
        payload["scope"] = scope
    return payload


def _protobuf_payload(project: Project, entries: list[dict]) -> bytes:
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    attrs = resource.resource.attributes
    attrs.add(key="project_name").value.string_value = project.name
    attrs.add(key="project_type").value.string_value = "observe"
    scope_spans = resource.scope_spans.add()
    for index, entry in enumerate(entries):
        start_ns, end_ns = _recent_ns(index)
        trace_id: uuid.UUID = entry["trace_id"]
        span_hex: str = entry["span_id"]
        span = scope_spans.spans.add(
            trace_id=trace_id.bytes,
            span_id=bytes.fromhex(span_hex),
            name=entry.get("name", "batch-span"),
            start_time_unix_nano=start_ns,
            end_time_unix_nano=end_ns,
        )
        if "langfuse.observation.type" not in entry["attributes"]:
            span.attributes.add(key="fi.span.kind").value.string_value = "LLM"
        span.attributes.add(key="input.value").value.string_value = "hello"
        for key, value in entry["attributes"].items():
            span.attributes.add(key=key).value.string_value = value
    return request.SerializeToString()


def _session_drops(logs: list[dict], project: Project) -> list[dict]:
    return [
        entry
        for entry in logs
        if entry["event"] == "span_session_dropped"
        and entry.get("project_id") == str(project.pk)
    ]


# ---------------------------------------------------------------------------
# Path 1: OTLP single-span HTTP endpoint (/tracer/observation-span/create_otel_span/)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("redaction", [True, False])
def test_single_otel_endpoint_tokenizes_session_id_and_groups_sessions(
    auth_client, organization, workspace, redaction
):
    """Same raw session.id across two traces gets one stable keyed token matching
    end-user id tokenization and groups under one trace_session_id; a distinct
    session.id stays separate."""
    project = _project(organization, workspace, redaction=redaction)
    span_1 = _otel_span(
        project,
        span_id="a1b2000000000001",
        attributes={"session.id": f"session:{EMAIL}", "user.id": f"user:{EMAIL}"},
        offset_seconds=0,
    )
    span_2 = _otel_span(
        project,
        span_id="a1b2000000000002",
        attributes={"session.id": f"session:{EMAIL}"},
        offset_seconds=1,
    )
    span_3 = _otel_span(
        project,
        span_id="a1b2000000000003",
        attributes={"session.id": f"session:{EMAIL_2}"},
        offset_seconds=2,
    )

    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        mock.patch.object(
            otel_span_module, "CuratedSession", wraps=CuratedSession
        ) as curated,
    ):
        response = auth_client.post(
            SINGLE_SPAN_INGEST, [span_1, span_2, span_3], format="json"
        )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    val_1 = expected_id_token(project, EMAIL) if redaction else EMAIL
    val_2 = expected_id_token(project, EMAIL_2) if redaction else EMAIL_2
    sess_1 = f"session:{val_1}"
    sess_2 = f"session:{val_2}"
    expected_tid_1 = deterministic_trace_session_id(project.id, sess_1)
    expected_tid_2 = deterministic_trace_session_id(project.id, sess_2)

    s1 = ObservationSpan.no_workspace_objects.get(pk=span_1["span_id"])
    s2 = ObservationSpan.no_workspace_objects.get(pk=span_2["span_id"])
    s3 = ObservationSpan.no_workspace_objects.get(pk=span_3["span_id"])
    for stored, expected in ((s1, sess_1), (s2, sess_1), (s3, sess_2)):
        assert stored.span_attributes["session.id"] == expected
        assert stored.eval_attributes["session.id"] == expected
    assert s1.span_attributes["user.id"] == f"user:{val_1}"

    t1 = Trace.no_workspace_objects.get(pk=s1.trace_id)
    t2 = Trace.no_workspace_objects.get(pk=s2.trace_id)
    t3 = Trace.no_workspace_objects.get(pk=s3.trace_id)
    assert t1.session_id == t2.session_id == expected_tid_1
    assert t3.session_id == expected_tid_2
    assert t1.session_id != t3.session_id

    curated_rows = [call.kwargs for call in curated.call_args_list]
    assert len(curated_rows) == 3
    assert {row["external_session_id"] for row in curated_rows} == {sess_1, sess_2}
    assert {row["trace_session_id"] for row in curated_rows} == {
        expected_tid_1,
        expected_tid_2,
    }
    if redaction:
        dump = json.dumps(
            [
                s1.span_attributes,
                s1.eval_attributes,
                s2.span_attributes,
                s3.span_attributes,
                curated_rows,
            ],
            default=str,
        )
        assert EMAIL not in dump
        assert EMAIL_2 not in dump


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_single_otel_endpoint_plain_mode_drops_redacted_session_only(
    auth_client, organization, workspace, secret
):
    """Without ID_TOKEN_SECRET, redacted session.ids become plain tokens in span
    attributes and drop derived sessions so distinct sessions never merge, while
    an unchanged session.id keeps its session."""
    project = _project(organization, workspace, redaction=True)
    payload = [
        _otel_span(
            project, span_id="a1b2000000000011", attributes={"session.id": EMAIL}
        ),
        _otel_span(
            project, span_id="a1b2000000000012", attributes={"session.id": EMAIL_2}
        ),
        _otel_span(
            project, span_id="a1b2000000000013", attributes={"session.id": "conv-42"}
        ),
    ]

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        mock.patch.object(
            otel_span_module, "CuratedSession", wraps=CuratedSession
        ) as curated,
        capture_logs() as logs,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    spans = [
        ObservationSpan.no_workspace_objects.get(pk=item["span_id"]) for item in payload
    ]
    traces = [Trace.no_workspace_objects.get(pk=span.trace_id) for span in spans]
    drops = _session_drops(logs, project)
    kept_tid = deterministic_trace_session_id(project.id, "conv-42")
    assert spans[2].span_attributes["session.id"] == "conv-42"
    assert traces[2].session_id == kept_tid

    if not secret:
        assert spans[0].span_attributes["session.id"] == TOKEN
        assert spans[1].span_attributes["session.id"] == TOKEN
        assert spans[0].eval_attributes["session.id"] == TOKEN
        assert spans[1].eval_attributes["session.id"] == TOKEN
        assert traces[0].session_id is None
        assert traces[1].session_id is None
        curated_ids = [
            call.kwargs["external_session_id"] for call in curated.call_args_list
        ]
        assert curated_ids == ["conv-42"]
        expected_drop = {
            "event": "span_session_dropped",
            "log_level": "warning",
            "project_id": str(project.pk),
            "reason": "session_id_redacted",
        }
        assert drops == [expected_drop, expected_drop]
        log_dump = json.dumps(logs, default=str)
        assert EMAIL not in log_dump
        assert EMAIL_2 not in log_dump
        return

    expected = [
        deterministic_trace_session_id(project.id, expected_id_token(project, email))
        for email in (EMAIL, EMAIL_2)
    ]
    assert [traces[0].session_id, traces[1].session_id] == expected
    assert len(set(expected)) == 2
    assert drops == []


@override_settings(ID_TOKEN_SECRET="")
def test_single_otel_endpoint_plain_mode_keeps_session_when_only_an_alias_is_redacted(
    auth_client, organization, workspace
):
    """Without a key, only session.id names the session: a redacted alias
    (gen_ai.conversation.id) keeps its token but does not drop an unchanged
    session.id's session."""
    project = _project(organization, workspace, redaction=True)
    span = _otel_span(
        project,
        span_id="a1b2000000000031",
        attributes={"session.id": "sess-42", "gen_ai.conversation.id": f"conv:{EMAIL}"},
    )

    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        mock.patch.object(
            otel_span_module, "CuratedSession", wraps=CuratedSession
        ) as curated,
        capture_logs() as logs,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, [span], format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    stored = ObservationSpan.no_workspace_objects.get(pk=span["span_id"])
    assert stored.span_attributes["session.id"] == "sess-42"
    assert stored.span_attributes["gen_ai.conversation.id"] == f"conv:{TOKEN}"
    trace = Trace.no_workspace_objects.get(pk=stored.trace_id)
    assert trace.session_id == deterministic_trace_session_id(project.id, "sess-42")
    curated_ids = [
        call.kwargs["external_session_id"] for call in curated.call_args_list
    ]
    assert curated_ids == ["sess-42"]
    assert _session_drops(logs, project) == []


def test_single_otel_endpoint_tokenizes_session_aliases_and_preserves_no_session(
    auth_client, organization, workspace
):
    """gen_ai.conversation.id fallback and langfuse.session.id get keyed tokens,
    and empty/0/False session.id values still produce no session."""
    project = _project(organization, workspace, redaction=True)
    copilot_span = _otel_span(
        project,
        span_id="a1b2000000000021",
        attributes={"gen_ai.conversation.id": f"conv:{EMAIL}"},
        scope={"name": "github.copilot", "version": "1.0.98"},
    )
    langfuse_span = _otel_span(
        project,
        span_id="a1b2000000000022",
        attributes={"langfuse.session.id": f"lf:{EMAIL}"},
    )
    no_session_spans = [
        _otel_span(
            project,
            span_id=f"a1b200000000002{i + 3}",
            attributes={"session.id": empty_val},
        )
        for i, empty_val in enumerate(("", 0, False))
    ]
    payload = [copilot_span, langfuse_span, *no_session_spans]

    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        mock.patch.object(
            otel_span_module, "CuratedSession", wraps=CuratedSession
        ) as curated,
        capture_logs() as logs,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    token = expected_id_token(project, EMAIL)
    expected_conv = f"conv:{token}"
    expected_lf = f"lf:{token}"

    stored_copilot = ObservationSpan.no_workspace_objects.get(
        pk=copilot_span["span_id"]
    )
    assert stored_copilot.span_attributes["gen_ai.conversation.id"] == expected_conv
    assert stored_copilot.span_attributes["session.id"] == expected_conv
    assert stored_copilot.eval_attributes["gen_ai.conversation.id"] == expected_conv
    assert stored_copilot.eval_attributes["session.id"] == expected_conv
    copilot_trace = Trace.no_workspace_objects.get(pk=stored_copilot.trace_id)
    assert copilot_trace.session_id == deterministic_trace_session_id(
        project.id, expected_conv
    )

    stored_lf = ObservationSpan.no_workspace_objects.get(pk=langfuse_span["span_id"])
    assert stored_lf.span_attributes["langfuse.session.id"] == expected_lf
    assert stored_lf.eval_attributes["langfuse.session.id"] == expected_lf

    for item in no_session_spans:
        stored = ObservationSpan.no_workspace_objects.get(pk=item["span_id"])
        trace = Trace.no_workspace_objects.get(pk=stored.trace_id)
        assert trace.session_id is None

    curated_ids = [
        call.kwargs["external_session_id"] for call in curated.call_args_list
    ]
    assert curated_ids == [expected_conv]
    assert _session_drops(logs, project) == []


# ---------------------------------------------------------------------------
# Path 2: Bulk span create HTTP endpoint (POST /tracer/observation-span/bulk_create/)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("redaction", [True, False])
def test_bulk_create_endpoint_tokenizes_session_id_and_aliases(
    auth_client, organization, workspace, redaction
):
    """Bulk create applies the same keyed token rule to session.id and its
    aliases across span_attributes and eval_attributes."""
    project = _project(organization, workspace, redaction=redaction)
    trace = Trace.objects.create(project=project, name="bulk-session-trace")
    attrs_a = {
        "session.id": f"session:{EMAIL}",
        "user.id": f"user:{EMAIL}",
        "llm.model_name": "gpt-4o",
    }
    attrs_b = {
        "session.id": f"session:{EMAIL_2}",
        "gen_ai.conversation.id": f"conv:{EMAIL}",
        "langfuse.session.id": f"lf:{EMAIL_2}",
    }
    rows = [
        {
            "id": "bulk-sess-1",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-1",
            "observation_type": "llm",
            "span_attributes": dict(attrs_a),
            "eval_attributes": dict(attrs_a),
        },
        {
            "id": "bulk-sess-2",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-2",
            "observation_type": "llm",
            "span_attributes": dict(attrs_a),
            "eval_attributes": dict(attrs_a),
        },
        {
            "id": "bulk-sess-3",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-3",
            "observation_type": "llm",
            "span_attributes": dict(attrs_b),
            "eval_attributes": dict(attrs_b),
        },
    ]

    response = auth_client.post(BULK_INGEST, {"observation_spans": rows}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    val_1 = expected_id_token(project, EMAIL) if redaction else EMAIL
    val_2 = expected_id_token(project, EMAIL_2) if redaction else EMAIL_2

    s1 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-1")
    s2 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-2")
    s3 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-3")
    for span in (s1, s2):
        for attrs in (span.span_attributes, span.eval_attributes):
            assert attrs["session.id"] == f"session:{val_1}"
            assert attrs["user.id"] == f"user:{val_1}"
    assert s1.span_attributes["session.id"] == s2.span_attributes["session.id"]
    for attrs in (s3.span_attributes, s3.eval_attributes):
        assert attrs["session.id"] == f"session:{val_2}"
        assert attrs["gen_ai.conversation.id"] == f"conv:{val_1}"
        assert attrs["langfuse.session.id"] == f"lf:{val_2}"
    if redaction:
        dump = json.dumps(
            [
                s1.span_attributes,
                s1.eval_attributes,
                s2.span_attributes,
                s2.eval_attributes,
                s3.span_attributes,
                s3.eval_attributes,
            ],
            default=str,
        )
        assert EMAIL not in dump
        assert EMAIL_2 not in dump


@override_settings(ID_TOKEN_SECRET="")
def test_bulk_create_endpoint_plain_mode_replaces_session_id_with_plain_token(
    auth_client, organization, workspace
):
    project = _project(organization, workspace, redaction=True)
    trace = Trace.objects.create(project=project, name="bulk-plain-session")
    rows = [
        {
            "id": "bulk-plain-1",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-1",
            "observation_type": "llm",
            "span_attributes": {"session.id": EMAIL},
            "eval_attributes": {"session.id": EMAIL},
        },
        {
            "id": "bulk-plain-2",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-2",
            "observation_type": "llm",
            "span_attributes": {"session.id": "conv-42"},
            "eval_attributes": {"session.id": "conv-42"},
        },
    ]

    response = auth_client.post(BULK_INGEST, {"observation_spans": rows}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    s1 = ObservationSpan.no_workspace_objects.get(pk="bulk-plain-1")
    s2 = ObservationSpan.no_workspace_objects.get(pk="bulk-plain-2")
    assert s1.span_attributes["session.id"] == TOKEN
    assert s1.eval_attributes["session.id"] == TOKEN
    assert s2.span_attributes["session.id"] == "conv-42"
    assert s2.eval_attributes["session.id"] == "conv-42"


# ---------------------------------------------------------------------------
# Path 3: OTLP batch ingestion task (trace_ingestion.bulk_create_observation_span_task)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("redaction", [True, False])
def test_batch_otlp_task_tokenizes_session_id_and_groups_sessions(
    organization, workspace, user, monkeypatch, redaction
):
    """Real protobuf OTLP batch ingestion tokenizes session.id (and Langfuse
    adapter session.id) with the keyed token, groups matching traces into one
    deterministic session id, and deduplicates CuratedSession rows."""
    project = _project(organization, workspace, redaction=redaction)
    t1_id, t2_id, t3_id, t4_id = (uuid.uuid4() for _ in range(4))
    entries = [
        {
            "trace_id": t1_id,
            "span_id": "a1b2000000000101",
            "attributes": {
                "session.id": f"session:{EMAIL}",
                "user.id": f"user:{EMAIL}",
            },
        },
        {
            "trace_id": t2_id,
            "span_id": "a1b2000000000102",
            "attributes": {"session.id": f"session:{EMAIL}"},
        },
        {
            "trace_id": t3_id,
            "span_id": "a1b2000000000103",
            "attributes": {"session.id": f"session:{EMAIL_2}"},
        },
        {
            "trace_id": t4_id,
            "span_id": "a1b2000000000104",
            "attributes": {
                "langfuse.observation.type": "generation",
                "langfuse.session.id": f"session:{EMAIL}",
            },
        },
    ]
    payload = _protobuf_payload(project, entries)
    monkeypatch.setattr(trace_ingestion.payload_storage, "retrieve", lambda _: payload)
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())

    with mock.patch.object(
        trace_ingestion, "CuratedSession", wraps=CuratedSession
    ) as curated:
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "session-batch-pii",
            str(organization.pk),
            str(user.pk),
            str(workspace.pk),
            "protobuf",
        )

    val_1 = expected_id_token(project, EMAIL) if redaction else EMAIL
    val_2 = expected_id_token(project, EMAIL_2) if redaction else EMAIL_2
    sess_1 = f"session:{val_1}"
    sess_2 = f"session:{val_2}"
    expected_tid_1 = deterministic_trace_session_id(project.id, sess_1)
    expected_tid_2 = deterministic_trace_session_id(project.id, sess_2)

    s1 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000101")
    s2 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000102")
    s3 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000103")
    s4 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000104")
    for span, expected in ((s1, sess_1), (s2, sess_1), (s3, sess_2), (s4, sess_1)):
        assert span.span_attributes["session.id"] == expected
        assert span.eval_attributes["session.id"] == expected
    assert s1.span_attributes["user.id"] == f"user:{val_1}"

    t1 = Trace.no_workspace_objects.get(pk=t1_id)
    t2 = Trace.no_workspace_objects.get(pk=t2_id)
    t3 = Trace.no_workspace_objects.get(pk=t3_id)
    t4 = Trace.no_workspace_objects.get(pk=t4_id)
    assert t1.session_id == t2.session_id == t4.session_id == expected_tid_1
    assert t3.session_id == expected_tid_2
    assert t1.session_id != t3.session_id

    curated_rows = [call.kwargs for call in curated.call_args_list]
    assert len(curated_rows) == 2
    assert {row["external_session_id"] for row in curated_rows} == {sess_1, sess_2}
    assert {row["trace_session_id"] for row in curated_rows} == {
        expected_tid_1,
        expected_tid_2,
    }
    if redaction:
        dump = json.dumps(
            [
                s1.span_attributes,
                s2.span_attributes,
                s3.span_attributes,
                s4.span_attributes,
                curated_rows,
            ],
            default=str,
        )
        assert EMAIL not in dump
        assert EMAIL_2 not in dump


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_batch_otlp_task_plain_mode_drops_redacted_sessions_and_keeps_unchanged(
    organization, workspace, user, monkeypatch, secret
):
    project = _project(organization, workspace, redaction=True)
    t1_id, t2_id, t3_id = (uuid.uuid4() for _ in range(3))
    payload = _protobuf_payload(
        project,
        [
            {
                "trace_id": t1_id,
                "span_id": "a1b2000000000201",
                "attributes": {"session.id": EMAIL},
            },
            {
                "trace_id": t2_id,
                "span_id": "a1b2000000000202",
                "attributes": {"session.id": EMAIL_2},
            },
            {
                "trace_id": t3_id,
                "span_id": "a1b2000000000203",
                "attributes": {"session.id": "conv-42"},
            },
        ],
    )
    monkeypatch.setattr(trace_ingestion.payload_storage, "retrieve", lambda _: payload)
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            trace_ingestion, "CuratedSession", wraps=CuratedSession
        ) as curated,
        capture_logs() as logs,
    ):
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "session-batch-plain",
            str(organization.pk),
            str(user.pk),
            str(workspace.pk),
            "protobuf",
        )

    s1 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000201")
    s2 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000202")
    s3 = ObservationSpan.no_workspace_objects.get(pk="a1b2000000000203")
    t1 = Trace.no_workspace_objects.get(pk=t1_id)
    t2 = Trace.no_workspace_objects.get(pk=t2_id)
    t3 = Trace.no_workspace_objects.get(pk=t3_id)
    drops = _session_drops(logs, project)
    assert s3.span_attributes["session.id"] == "conv-42"
    assert t3.session_id == deterministic_trace_session_id(project.id, "conv-42")

    if not secret:
        assert s1.span_attributes["session.id"] == TOKEN
        assert s2.span_attributes["session.id"] == TOKEN
        assert t1.session_id is None
        assert t2.session_id is None
        curated_ids = [
            call.kwargs["external_session_id"] for call in curated.call_args_list
        ]
        assert curated_ids == ["conv-42"]
        expected_drop = {
            "event": "span_session_dropped",
            "log_level": "warning",
            "project_id": str(project.pk),
            "reason": "session_id_redacted",
        }
        assert drops == [expected_drop, expected_drop]
        log_dump = json.dumps(logs, default=str)
        assert EMAIL not in log_dump
        assert EMAIL_2 not in log_dump
        return

    expected_1 = deterministic_trace_session_id(
        project.id, expected_id_token(project, EMAIL)
    )
    expected_2 = deterministic_trace_session_id(
        project.id, expected_id_token(project, EMAIL_2)
    )
    assert t1.session_id == expected_1
    assert t2.session_id == expected_2
    assert expected_1 != expected_2
    assert drops == []


# ---------------------------------------------------------------------------
# Path 4: Session list HTTP endpoint (GET /tracer/trace-session/list_sessions/)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ingest_path", ["single", "batch"])
def test_session_list_endpoint_groups_and_displays_tokenized_sessions(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
    django_capture_on_commit_callbacks,
    ingest_path,
):
    """End-to-end: spans ingested via OTLP single or batch dual-write tokenized
    trace_sessions to ClickHouse, and GET /tracer/trace-session/list_sessions/
    groups matching raw session.ids into one session row displaying only the
    keyed stable token with zero raw PII exposed."""
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "true")
    project = _project(organization, workspace, redaction=True)

    try:
        with django_capture_on_commit_callbacks(execute=True):
            if ingest_path == "single":
                payload = [
                    _otel_span(
                        project,
                        span_id="a1b2000000000301",
                        attributes={"session.id": f"session:{EMAIL}"},
                        offset_seconds=0,
                    ),
                    _otel_span(
                        project,
                        span_id="a1b2000000000302",
                        attributes={"session.id": f"session:{EMAIL}"},
                        offset_seconds=1,
                    ),
                    _otel_span(
                        project,
                        span_id="a1b2000000000303",
                        attributes={"session.id": f"session:{EMAIL_2}"},
                        offset_seconds=2,
                    ),
                ]
                with mock.patch.object(
                    concurrent.futures, "ThreadPoolExecutor", _InlinePool
                ):
                    ingest_resp = auth_client.post(
                        SINGLE_SPAN_INGEST, payload, format="json"
                    )
                assert ingest_resp.status_code == 201, ingest_resp.content
            else:
                pb_payload = _protobuf_payload(
                    project,
                    [
                        {
                            "trace_id": uuid.uuid4(),
                            "span_id": "a1b2000000000301",
                            "attributes": {"session.id": f"session:{EMAIL}"},
                        },
                        {
                            "trace_id": uuid.uuid4(),
                            "span_id": "a1b2000000000302",
                            "attributes": {"session.id": f"session:{EMAIL}"},
                        },
                        {
                            "trace_id": uuid.uuid4(),
                            "span_id": "a1b2000000000303",
                            "attributes": {"session.id": f"session:{EMAIL_2}"},
                        },
                    ],
                )
                monkeypatch.setattr(
                    trace_ingestion.payload_storage, "retrieve", lambda _: pb_payload
                )
                monkeypatch.setattr(
                    trace_ingestion, "emit_span_ingestion_usage", mock.Mock()
                )
                trace_ingestion.bulk_create_observation_span_task._original_func(
                    "session-list-pii",
                    str(organization.pk),
                    str(user.pk),
                    str(workspace.pk),
                    "protobuf",
                )

        qs = ObservationSpan.no_workspace_objects.select_related("project", "trace")
        stored_spans = list(qs.filter(project=project))
        assert len(stored_spans) == 3
        seed_ch_spans(stored_spans)
        with _get_ch_client() as ch:
            ch.command("SYSTEM RELOAD DICTIONARY trace_sessions_dict")

        response = auth_client.get(
            SESSION_LIST,
            {"project_id": str(project.id), "page_number": 0, "page_size": 20},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["metadata"]["total_rows"] == 2

        sess_1 = f"session:{expected_id_token(project, EMAIL)}"
        sess_2 = f"session:{expected_id_token(project, EMAIL_2)}"
        ts_1 = str(deterministic_trace_session_id(project.id, sess_1))
        ts_2 = str(deterministic_trace_session_id(project.id, sess_2))

        rows_by_id = {row["session_id"]: row for row in result["table"]}
        assert set(rows_by_id) == {ts_1, ts_2}
        assert rows_by_id[ts_1]["session_name"] == sess_1
        assert rows_by_id[ts_1]["total_traces_count"] == 2
        assert rows_by_id[ts_2]["session_name"] == sess_2
        assert rows_by_id[ts_2]["total_traces_count"] == 1

        body = response.content.decode()
        assert EMAIL not in body
        assert EMAIL_2 not in body
    finally:
        with _get_ch_client() as ch:
            for table in ("spans", "traces", "trace_sessions"):
                ch.command(
                    f"ALTER TABLE {table} DELETE WHERE project_id = %(pid)s "
                    "SETTINGS mutations_sync=2",
                    parameters={"pid": str(project.id)},
                )
            ch.command("SYSTEM RELOAD DICTIONARY trace_sessions_dict")
