"""Tests for base64 audio stripping and provider-pull simulation recording gating."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError

from simulate.utils.recording_visibility import withhold_every_url, without_urls
from tracer.services.simulation_recordings import RecordingLookupUnavailable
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
