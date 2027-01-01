"""Tests for base64 audio stripping and provider-pull simulation recording gating."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection

from simulate.utils.recording_visibility import withhold_every_url, without_urls
from tracer.services.simulation_recordings import (
    PageRecordingGate,
    RecordingLookupUnavailable,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)
from tracer.utils.observability_provider import process_and_store_logs

pytestmark = pytest.mark.unit

REC_URL = "https://recordings.example.com/calls/pulled-call.wav"
AUDIO_DATA_URI = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEA"
OPUS_DATA_URI = "data:audio/ogg;codecs=opus;base64,T2dnUwACAAAAAAAAAA=="


def test_without_urls_strips_plain_and_encoded_base64_audio_data_uris():
    assert without_urls(AUDIO_DATA_URI) == ""
    assert without_urls(OPUS_DATA_URI) == ""
    assert without_urls(f"clip: {AUDIO_DATA_URI} ok") == "clip:  ok"
    assert without_urls("data%3Aaudio%2Fwav%3Bbase64%2CUklGRg%3D%3D") == ""

    payload = {
        "audio": AUDIO_DATA_URI,
        "nested": {"note": f"inline {OPUS_DATA_URI}", "keep": "plain text"},
        "image_uri": "data:image/png;base64,iVBORw0KGgo=",
    }
    withhold_every_url(payload)
    assert payload["audio"] == ""
    assert payload["nested"]["note"] == "inline "
    assert payload["nested"]["keep"] == "plain text"
    assert payload["image_uri"] == "data:image/png;base64,iVBORw0KGgo="


def _run_provider_pull(
    *,
    is_simulated: bool,
    matched_call_exec_id: str | None,
    keeps_recordings: bool | Exception,
    captured: list[dict] | None = None,
):
    project = SimpleNamespace(id="proj-1", organization_id="org-1")
    provider = SimpleNamespace(
        provider="vapi", organization_id="org-1", project=project
    )
    captured = [] if captured is None else captured

    def _fake_normalize(_log, **_kwargs):
        return {
            "id": "call-log-1",
            "span_attributes": {
                "recording_url": REC_URL,
                "raw_log": {
                    "id": "call-log-1",
                    "recordingUrl": REC_URL,
                    "inline_audio": AUDIO_DATA_URI,
                },
            },
            "rehost_uploads": {"mono": 1024},
        }

    def _fake_create_span(_project, _provider, normalized_data, _metadata, _log_id):
        captured.append(normalized_data)
        return SimpleNamespace(id="span-1")

    kept_patch = (
        patch(
            "simulate.utils.recording_visibility.linked_call_recordings_kept",
            autospec=True,
            side_effect=keeps_recordings,
        )
        if isinstance(keeps_recordings, Exception)
        else patch(
            "simulate.utils.recording_visibility.linked_call_recordings_kept",
            autospec=True,
            return_value=keeps_recordings,
        )
    )
    usage_mock = MagicMock()

    with (
        patch(
            "tracer.utils.observability_provider.normalize_vapi_data",
            side_effect=_fake_normalize,
        ),
        patch(
            "tracer.utils.observability_provider._pii_redaction_enabled",
            return_value=False,
        ),
        patch(
            "tracer.utils.observability_provider._lookup_simulated_call_executions",
            return_value={},
        ),
        patch(
            "tracer.utils.observability_provider.classify_provider_call_simulation",
            return_value=(is_simulated, matched_call_exec_id),
        ),
        kept_patch,
        patch(
            "tracer.utils.observability_provider._create_observation_span",
            side_effect=_fake_create_span,
        ),
        patch(
            "tracer.utils.observability_provider._export_provider_call_to_collector",
            return_value=1,
        ),
        patch(
            "tracer.utils.observability_provider.emit_span_ingestion_usage",
            usage_mock,
        ),
    ):
        outcome = process_and_store_logs([{"id": "call-log-1"}], provider, api_key="k")

    assert outcome.stored == 1
    assert len(captured) == 1
    return captured[0], usage_mock


def test_provider_pull_withholds_recordings_for_no_recording_simulation_run():
    normalized, usage_mock = _run_provider_pull(
        is_simulated=True,
        matched_call_exec_id="exec-1",
        keeps_recordings=False,
    )
    assert REC_URL not in str(normalized)
    assert AUDIO_DATA_URI not in str(normalized)
    assert normalized["id"] == "call-log-1"
    usage_mock.assert_not_called()


def test_provider_pull_keeps_recordings_of_simulated_call_matched_to_no_run():
    """An inbound phone test is recognised by its caller number only. Its
    recording is stored whole, so evaluations can read it, with the origin mark
    the reads decide by."""
    normalized, usage_mock = _run_provider_pull(
        is_simulated=True,
        matched_call_exec_id=None,
        keeps_recordings=False,
    )
    attributes = normalized["span_attributes"]
    assert attributes["recording_url"] == REC_URL
    assert attributes["raw_log"] == {
        "id": "call-log-1",
        "recordingUrl": REC_URL,
        "inline_audio": AUDIO_DATA_URI,
    }
    assert attributes[RESOURCE_MARK_KEY] == SIMULATION_ORIGIN_VALUE
    assert SIMULATION_MARK_KEY not in attributes
    usage_mock.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [RecordingLookupUnavailable("db timeout"), OperationalError("db timeout")],
    ids=["lookup-unavailable", "database-error"],
)
def test_provider_pull_stores_nothing_when_recording_lookup_fails(error):
    """The failure reaches the poll as one error, whatever the database raised.
    The poll keeps its position and fetches the call again, so its recording is
    neither lost nor stored unchecked."""
    captured: list[dict] = []
    with pytest.raises(RecordingLookupUnavailable):
        _run_provider_pull(
            is_simulated=True,
            matched_call_exec_id="exec-1",
            keeps_recordings=error,
            captured=captured,
        )
    assert captured == []


def _pull_with_real_matching(organization, log: dict, stored: list[dict]):
    """Import one Vapi call, its run looked up in the database as a poll does."""
    project = SimpleNamespace(id=uuid.uuid4(), organization_id=organization.id)
    provider = SimpleNamespace(
        provider="vapi", organization_id=organization.id, project=project
    )

    def _fake_create_span(_project, _provider, normalized_data, _metadata, _log_id):
        return normalized_data

    def _fake_export(span, _provider, _log_id):
        stored.append(span)
        return 1

    module = "tracer.utils.observability_provider"
    with (
        patch(
            f"{module}.normalize_vapi_data",
            side_effect=lambda one, **_kwargs: {
                "id": one["id"],
                "span_attributes": {"recording_url": REC_URL, "raw_log": dict(one)},
            },
        ),
        patch(f"{module}._pii_redaction_enabled", return_value=False),
        patch(f"{module}._create_observation_span", side_effect=_fake_create_span),
        patch(f"{module}._export_provider_call_to_collector", side_effect=_fake_export),
    ):
        return process_and_store_logs([log], provider, api_key="k")


def _matching_query_fails(execute, sql, params, many, context):
    if '"customer_call_id" IN' in sql:
        raise OperationalError("db timeout")
    return execute(sql, params, many, context)


@pytest.mark.django_db
def test_a_simulated_call_waits_until_its_run_can_be_looked_up(organization, workspace):
    """Its run may keep no recordings, so the call is imported once that is known."""
    from simulate.models.test_execution import CallExecution
    from tracer.tests.test_simulation_call_recordings import linked_call

    call = linked_call(organization, workspace, "traces")
    CallExecution._base_manager.filter(id=call.id).update(customer_call_id="call-log-1")
    log = {"id": "call-log-1", "metadata": {"futureagi_call_id": str(call.id)}}

    stored: list[dict] = []
    with connection.execute_wrapper(_matching_query_fails):
        with pytest.raises(RecordingLookupUnavailable):
            _pull_with_real_matching(organization, log, stored)
    assert stored == []

    assert _pull_with_real_matching(organization, log, stored).stored == 1
    (normalized,) = stored
    assert normalized["span_attributes"][SIMULATION_MARK_KEY] == str(call.id)
    assert REC_URL not in str(normalized)


@pytest.mark.django_db
def test_an_ordinary_call_is_stored_whole_when_runs_cannot_be_looked_up(organization):
    stored: list[dict] = []
    with connection.execute_wrapper(_matching_query_fails):
        outcome = _pull_with_real_matching(organization, {"id": "call-log-2"}, stored)

    assert outcome.stored == 1
    (normalized,) = stored
    assert normalized["span_attributes"]["recording_url"] == REC_URL
    assert RESOURCE_MARK_KEY not in normalized["span_attributes"]


@pytest.mark.django_db
@pytest.mark.parametrize("level, shown", [("full", True), ("traces", False)])
def test_a_call_matched_after_its_import_is_served_as_its_run_asks(
    organization, workspace, level, shown
):
    """A call can be imported before its run has saved the provider's call id.
    Its reads show no recording until then, and what the run keeps after."""
    from simulate.models.test_execution import CallExecution
    from tracer.tests.test_simulation_call_recordings import linked_call

    normalized, _ = _run_provider_pull(
        is_simulated=True, matched_call_exec_id=None, keeps_recordings=False
    )
    stored = normalized["span_attributes"]
    call = linked_call(organization, workspace, level)

    before = PageRecordingGate(organization, [stored]).attributes(stored)
    CallExecution._base_manager.filter(id=call.id).update(customer_call_id="call-log-1")
    after = PageRecordingGate(organization, [stored]).attributes(stored)

    assert REC_URL not in str(before)
    assert (REC_URL in str(after)) is shown


def test_provider_pull_preserves_recordings_for_kept_simulation_and_production_calls():
    kept_sim, kept_usage = _run_provider_pull(
        is_simulated=True,
        matched_call_exec_id="exec-2",
        keeps_recordings=True,
    )
    assert REC_URL in str(kept_sim)
    kept_usage.assert_called_once()

    prod_call, prod_usage = _run_provider_pull(
        is_simulated=False,
        matched_call_exec_id=None,
        keeps_recordings=False,
    )
    assert REC_URL in str(prod_call)
    prod_usage.assert_called_once()
