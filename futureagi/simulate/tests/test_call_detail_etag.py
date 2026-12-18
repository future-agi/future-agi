"""Tests for weak ETag and 304 Not Modified support on CallExecutionV3DetailView."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from simulate.views.run_results_v3 import CallExecutionV3DetailView


def _make_relation(count: int, max_updated: datetime | None):
    rel = MagicMock()
    rel.aggregate.return_value = {"n": count, "max_u": max_updated}
    return rel


def _make_call(
    *,
    updated_at: datetime,
    status_val: str = "completed",
    eval_outputs: dict | None = None,
    tool_outputs: dict | None = None,
    call_metadata: dict | None = None,
    transcript_count: int = 3,
    transcript_updated: datetime | None = None,
    chat_count: int = 0,
    chat_updated: datetime | None = None,
    snapshot_count: int = 0,
    snapshot_updated: datetime | None = None,
):
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        updated_at=updated_at,
        status=status_val,
        eval_outputs=eval_outputs or {"eval-1": {"score": 1.0}},
        tool_outputs={} if tool_outputs is None else tool_outputs,
        call_metadata=call_metadata or {"outcome": "passed"},
        test_execution=SimpleNamespace(
            updated_at=updated_at,
            run_test=SimpleNamespace(updated_at=updated_at),
        ),
        transcripts=_make_relation(transcript_count, transcript_updated or updated_at),
        chat_messages=_make_relation(chat_count, chat_updated),
        snapshots=_make_relation(snapshot_count, snapshot_updated),
    )


def _call_get(
    call_obj, *, if_none_match: str | None = None, detail_payload: dict | None = None
):
    factory = APIRequestFactory()
    headers = {"HTTP_IF_NONE_MATCH": if_none_match} if if_none_match is not None else {}
    request = factory.get(f"/simulate/api/v3/calls/{call_obj.id}/", **headers)
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    view = CallExecutionV3DetailView.as_view()
    mock_build = MagicMock(
        return_value=detail_payload or {"id": call_obj.id, "status": call_obj.status}
    )
    with (
        patch("simulate.views.run_results_v3._call_for_request", return_value=call_obj),
        patch("simulate.views.run_results_v3.build_call_execution_detail", mock_build),
    ):
        response = view(request, call_execution_id=call_obj.id)
    return response, mock_build


class CallDetailETagTests(SimpleTestCase):
    def test_first_get_returns_200_with_etag_and_cache_control(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        response, mock_build = _call_get(call)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["ETag"].startswith('W/"'))
        self.assertEqual(response["Cache-Control"], "private, no-cache")
        mock_build.assert_called_once()

    def test_repeat_get_with_matching_if_none_match_returns_304_and_skips_heavy_build(
        self,
    ) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        first_resp, _ = _call_get(call)
        etag = first_resp["ETag"]

        second_resp, mock_build = _call_get(call, if_none_match=etag)

        self.assertEqual(second_resp.status_code, 304)
        self.assertEqual(second_resp["ETag"], etag)
        self.assertEqual(second_resp["Cache-Control"], "private, no-cache")
        self.assertIsNone(second_resp.data)
        mock_build.assert_not_called()

    def test_get_after_call_or_eval_update_returns_200_with_new_etag(self) -> None:
        ts1 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        ts2 = datetime(2026, 12, 18, 6, 0, 5, tzinfo=UTC)
        call_v1 = _make_call(updated_at=ts1, eval_outputs={"eval-1": {"score": 0.5}})
        call_v2 = _make_call(updated_at=ts2, eval_outputs={"eval-1": {"score": 1.0}})

        first_resp, _ = _call_get(call_v1)
        etag_v1 = first_resp["ETag"]

        second_resp, mock_build = _call_get(call_v2, if_none_match=etag_v1)

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_get_with_mismatched_if_none_match_returns_200(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        response, mock_build = _call_get(call, if_none_match='W/"stale-etag"')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["ETag"].startswith('W/"'))
        mock_build.assert_called_once()

    def test_get_with_request_missing_meta_attribute_returns_200(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)
        stub_request = SimpleNamespace(
            user=SimpleNamespace(is_authenticated=True),
        )
        mock_build = MagicMock(return_value={"id": call.id, "status": call.status})
        with (
            patch("simulate.views.run_results_v3._call_for_request", return_value=call),
            patch(
                "simulate.views.run_results_v3.build_call_execution_detail", mock_build
            ),
        ):
            response = CallExecutionV3DetailView().get(
                stub_request, call_execution_id=call.id
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["ETag"].startswith('W/"'))
        self.assertEqual(response["Cache-Control"], "private, no-cache")
        mock_build.assert_called_once()

    def test_get_after_tool_outputs_update_without_updated_at_bump_returns_200_with_new_etag(
        self,
    ) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call_v1 = _make_call(updated_at=ts, tool_outputs={})
        updated_tools = {"tool-eval-1": {"status": "passed", "value": "ok"}}
        # Same updated_at timestamp simulates update_fields=["tool_outputs"] without auto_now bump.
        call_v2 = _make_call(updated_at=ts, tool_outputs=updated_tools)

        first_resp, _ = _call_get(call_v1)
        etag_v1 = first_resp["ETag"]

        second_resp, mock_build = _call_get(
            call_v2,
            if_none_match=etag_v1,
            detail_payload={
                "id": call_v2.id,
                "status": call_v2.status,
                "tool_outputs": updated_tools,
            },
        )

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        self.assertEqual(second_resp.data["tool_outputs"], updated_tools)
        mock_build.assert_called_once()
