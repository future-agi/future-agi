"""PII redaction for the ``backfill_call_logs`` management command."""

import copy
import io
import json
import re
import uuid
from unittest import mock

import pytest
from django.core.management import call_command

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils import create_otel_span, pii_scrubber
from tracer.utils.create_otel_span import scrub_pii_in_span_rows
from tracer.utils.vapi_recording import VapiRecordingService

EMAIL = "jane.doe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
FAIL_MARKER = "zq7-call-log-scrub-fails"
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


@pytest.fixture(autouse=True)
def _reset_pii_engines():
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _install_standin_engines(monkeypatch, *, fail_on: str | None = None):
    def _scrub(text: str, *, strict: bool = False) -> str:
        if fail_on and fail_on in text:
            raise RuntimeError(f"analyzer failed on {text}")
        return _EMAIL_RE.sub(TOKEN, text)

    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: True)
    monkeypatch.setattr(pii_scrubber, "scrub_pii_in_string", _scrub)
    monkeypatch.setattr(pii_scrubber, "_analyzer", mock.Mock())
    monkeypatch.setattr(pii_scrubber, "_anonymizer", mock.Mock())


def _make_project(organization, workspace, *, name: str, redaction: bool) -> Project:
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _make_conversation_span(project: Project, *, call_id: str) -> ObservationSpan:
    trace = Trace.no_workspace_objects.create(project=project, name=f"trace-{call_id}")
    return ObservationSpan.no_workspace_objects.create(
        id=f"span-{uuid.uuid4().hex[:16]}",
        trace=trace,
        project=project,
        org_id=project.organization_id,
        observation_type="conversation",
        name=f"call-{call_id}",
        span_attributes={
            "raw_log": {
                "id": call_id,
                "artifact": {"logUrl": f"https://vapi.example/{call_id}.jsonl.gz"},
            }
        },
    )


def _sample_call_log_entries(*, extra: str = "") -> list[dict]:
    """Four normalized Vapi call-log entries exercising email, split-body cut,
    DTMF keypad event, and keypad-entry text redaction."""
    split_payload_body = "x" * 1009 + " " + EMAIL + " tail"
    return [
        VapiRecordingService._normalise_call_log_entry(
            {
                "body": f"caller email is {EMAIL}{extra}",
                "time": 1767261600000,
                "level": 30,
                "attributes": {"note": f"reach {EMAIL}{extra}"},
            }
        ),
        VapiRecordingService._normalise_call_log_entry(
            {
                "body": split_payload_body,
                "time": 1767261601000,
                "level": 30,
                "attributes": {"k": "v"},
            }
        ),
        VapiRecordingService._normalise_call_log_entry(
            {
                "body": "call.dtmfReceived 9",
                "time": 1767261602000,
                "level": 30,
                "attributes": {"category": "call", "event": "dtmf", "digit": "9"},
            }
        ),
        VapiRecordingService._normalise_call_log_entry(
            {
                "body": "User's Keypad Entry: 975319",
                "time": 1767261603000,
                "level": 30,
                "attributes": {"message": "User's Keypad Entry: 864208 113355"},
            }
        ),
    ]


@pytest.mark.integration
@pytest.mark.django_db
def test_backfill_call_logs_scrubs_redacting_project_and_preserves_non_redacting(
    organization, workspace, monkeypatch
):
    """Backfilling call logs redacts entries for redacting projects (including
    split bodies, DTMF events, and keypad entries) and leaves non-redacting
    projects unchanged."""
    _install_standin_engines(monkeypatch)
    redacting_project = _make_project(
        organization, workspace, name="Backfill Redact On", redaction=True
    )
    plain_project = _make_project(
        organization, workspace, name="Backfill Redact Off", redaction=False
    )
    redacting_span = _make_conversation_span(redacting_project, call_id="call-redacted")
    plain_span = _make_conversation_span(plain_project, call_id="call-plain")

    entries = _sample_call_log_entries()
    fragment = EMAIL[:14]
    assert entries[1]["body"].endswith(fragment)
    assert EMAIL not in entries[1]["body"]

    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: copy.deepcopy(entries)),
    )

    out = io.StringIO()
    call_command("backfill_call_logs", stdout=out)

    redacting_span.refresh_from_db()
    plain_span.refresh_from_db()

    scrubbed_logs = redacting_span.span_attributes["call_logs"]
    assert len(scrubbed_logs) == 4
    assert scrubbed_logs[0]["body"] == f"caller email is {TOKEN}"
    assert scrubbed_logs[0]["attributes"]["note"] == f"reach {TOKEN}"
    expected_split_body = ("x" * 1009 + " " + TOKEN + " tail")[:1024]
    assert scrubbed_logs[1]["body"] == expected_split_body
    assert scrubbed_logs[2]["body"] == "<DTMF>"
    assert scrubbed_logs[2]["attributes"] == {}
    assert scrubbed_logs[2]["payload"]["body"] == "<DTMF>"
    assert scrubbed_logs[3]["body"] == "User's Keypad Entry: <DTMF>"
    assert scrubbed_logs[3]["attributes"]["message"] == "User's Keypad Entry: <DTMF>"

    scrubbed_json = json.dumps(scrubbed_logs, default=str)
    assert EMAIL not in scrubbed_json
    assert fragment not in scrubbed_json
    assert "975319" not in scrubbed_json
    assert "864208" not in scrubbed_json
    assert "113355" not in scrubbed_json

    plain_logs = plain_span.span_attributes["call_logs"]
    assert plain_logs == entries
    assert "Success: 2, Failed: 0" in out.getvalue()


@pytest.mark.integration
@pytest.mark.django_db
def test_backfill_call_logs_fails_closed_when_engines_unavailable(
    organization, workspace, monkeypatch
):
    """When redaction is on and PII engines are unavailable, backfill skips the
    span without saving raw call logs."""
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)
    project = _make_project(
        organization, workspace, name="Backfill No Engines", redaction=True
    )
    span = _make_conversation_span(project, call_id="call-no-engines")
    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: _sample_call_log_entries()),
    )

    out = io.StringIO()
    call_command("backfill_call_logs", "--project-id", str(project.id), stdout=out)

    span.refresh_from_db()
    assert "call_logs" not in span.span_attributes
    output = out.getvalue()
    assert "PIIScrubError" in output
    assert "Success: 0, Failed: 1" in output
    assert EMAIL not in output


@pytest.mark.integration
@pytest.mark.django_db
def test_backfill_call_logs_fails_closed_on_scrub_error_and_continues(
    organization, workspace, monkeypatch
):
    """A scrub error skips only the failing span without saving raw values or
    quoting them in output, while other spans still backfill scrubbed."""
    _install_standin_engines(monkeypatch, fail_on=FAIL_MARKER)
    project = _make_project(
        organization, workspace, name="Backfill Scrub Error", redaction=True
    )
    bad_span = _make_conversation_span(project, call_id="call-bad")
    good_span = _make_conversation_span(project, call_id="call-good")

    def _fetch(cls, *, call_id=None, **_kwargs):
        if call_id == "call-bad":
            return _sample_call_log_entries(extra=f" {FAIL_MARKER}")
        return _sample_call_log_entries()

    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(_fetch),
    )

    out = io.StringIO()
    call_command("backfill_call_logs", "--project-id", str(project.id), stdout=out)

    bad_span.refresh_from_db()
    good_span.refresh_from_db()
    assert "call_logs" not in bad_span.span_attributes
    assert len(good_span.span_attributes["call_logs"]) == 4
    assert EMAIL not in json.dumps(good_span.span_attributes["call_logs"], default=str)
    output = out.getvalue()
    assert "Success: 1, Failed: 1" in output
    assert EMAIL not in output
    assert FAIL_MARKER not in output


@pytest.mark.integration
@pytest.mark.django_db
def test_backfill_call_logs_fails_closed_when_pii_settings_lookup_fails(
    organization, workspace, monkeypatch
):
    """If the project's PII settings lookup fails, backfill treats redaction as
    enabled and scrubs call logs rather than storing them raw."""
    _install_standin_engines(monkeypatch)
    project = _make_project(
        organization, workspace, name="Backfill Lookup Fail", redaction=False
    )
    span = _make_conversation_span(project, call_id="call-lookup-fail")

    def _fail_lookup(*_args, **_kwargs):
        raise RuntimeError("settings cache unavailable")

    monkeypatch.setattr(create_otel_span, "get_pii_settings_for_projects", _fail_lookup)
    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: _sample_call_log_entries()),
    )

    out = io.StringIO()
    call_command("backfill_call_logs", "--project-id", str(project.id), stdout=out)

    span.refresh_from_db()
    scrubbed_logs = span.span_attributes["call_logs"]
    assert scrubbed_logs[0]["body"] == f"caller email is {TOKEN}"
    assert EMAIL not in json.dumps(scrubbed_logs, default=str)


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_scrub_pii_in_span_rows_scrubs_call_logs_in_both_attribute_columns(
    organization, workspace, monkeypatch, redaction
):
    """scrub_pii_in_span_rows applies the Vapi call_logs rules to both
    span_attributes and eval_attributes when redaction is enabled."""
    _install_standin_engines(monkeypatch)
    project = _make_project(
        organization,
        workspace,
        name=f"Row Scrub Call Logs {redaction}",
        redaction=redaction,
    )
    entries = _sample_call_log_entries()
    row = {
        "project": project,
        "span_attributes": {"call_logs": copy.deepcopy(entries)},
        "eval_attributes": {"call_logs": copy.deepcopy(entries)},
    }

    scrub_pii_in_span_rows([row])

    for col in ("span_attributes", "eval_attributes"):
        stored = row[col]["call_logs"]
        if redaction:
            assert stored[0]["body"] == f"caller email is {TOKEN}"
            assert stored[2]["body"] == "<DTMF>"
            assert stored[3]["body"] == "User's Keypad Entry: <DTMF>"
            assert EMAIL not in json.dumps(stored, default=str)
        else:
            assert stored == entries
