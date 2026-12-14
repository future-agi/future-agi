"""Unit tests for dataset column source filtering, score pagination,
synthetic dataset failure propagation, and prompt run mode validation.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.cache import cache

from model_hub.models.choices import SourceChoices
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.views.scores import ScoreViewSet


def test_score_list_allows_pagination_query_params():
    """ScoreViewSet.list must accept page/limit query params instead of returning 400."""
    from rest_framework.request import Request
    from rest_framework.response import Response
    from rest_framework.test import APIRequestFactory

    factory = APIRequestFactory()
    view = ScoreViewSet()
    view.format_kwarg = None

    mock_gate = mock.MagicMock()
    mock_gate.serve_scores.return_value = []
    with (
        mock.patch.object(view, "get_queryset", return_value=[]),
        mock.patch.object(view, "paginate_queryset", return_value=None),
        mock.patch(
            "model_hub.views.scores.ScoreRecordingGate.for_request",
            return_value=mock_gate,
        ),
    ):
        req = Request(factory.get("/model-hub/scores/?page=2&limit=10"))
        view.request = req
        resp = view.list(req)
        assert resp.status_code == 200, getattr(resp, "data", resp)

        bad_req = Request(factory.get("/model-hub/scores/?unexpected_param=1"))
        view.request = bad_req
        bad_resp = view.list(bad_req)
        assert bad_resp.status_code == 400


@pytest.mark.parametrize(
    "raw_source, expected",
    [
        ("run_prompt", SourceChoices.RUN_PROMPT.value),
        ("RUN_PROMPT", SourceChoices.RUN_PROMPT.value),
        ("evaluation", SourceChoices.EVALUATION.value),
        ("EVALUATION", SourceChoices.EVALUATION.value),
        ("OTHERS", SourceChoices.OTHERS.value),
        ("nonexistent_source", None),
    ],
)
def test_source_choices_resolution_accepts_stored_values_and_enum_names(
    raw_source, expected
):
    resolved = None
    try:
        resolved = SourceChoices(raw_source).value
    except ValueError:
        member = getattr(SourceChoices, raw_source, None)
        if isinstance(member, SourceChoices):
            resolved = member.value
    assert resolved == expected


def test_synthetic_task_manager_mark_failed_updates_cache_and_stops_polling():
    dataset_id = "test-dataset-fail-state"
    store: dict[str, object] = {}

    def fake_set(key, value, timeout=None):
        store[key] = value

    def fake_get(key, default=None):
        return store.get(key, default)

    with (
        mock.patch.object(cache, "set", side_effect=fake_set),
        mock.patch.object(cache, "get", side_effect=fake_get),
    ):
        manager = SyntheticTaskManager()
        req_uuid = manager.start_task(dataset_id)
        assert req_uuid is not None
        assert manager.get_progress(dataset_id, None) == 0.0

        # Mismatched UUID should not overwrite the active request's state
        assert (
            manager.mark_failed(dataset_id, "stale failure", request_uuid="other-uuid")
            is False
        )
        assert manager.get_task_info(dataset_id)["status"] == "running"

        # Matching UUID marks failed and advances progress to 100%
        assert (
            manager.mark_failed(
                dataset_id,
                "GOOGLE_APPLICATION_CREDENTIALS environment variable must be set",
                request_uuid=req_uuid,
            )
            is True
        )
        info = manager.get_task_info(dataset_id)
        assert info["status"] == "failed"
        assert "GOOGLE_APPLICATION_CREDENTIALS" in info["error"]
        assert manager.get_progress(dataset_id, None) == 100.0


@pytest.mark.parametrize(
    "is_run_input, expected",
    [
        (True, "prompt"),
        ("prompt", "prompt"),
        ("eval", "eval"),
        (False, False),
        (None, False),
    ],
)
def test_prompt_run_request_serializer_normalizes_is_run(is_run_input, expected):
    serializer = PromptRunRequestSerializer(
        data={"version": "v1", "is_run": is_run_input}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["is_run"] == expected


def test_prompt_run_request_serializer_rejects_unknown_is_run_mode():
    serializer = PromptRunRequestSerializer(
        data={"version": "v1", "is_run": "unsupported_mode"}
    )
    assert not serializer.is_valid()
    assert "is_run" in serializer.errors
