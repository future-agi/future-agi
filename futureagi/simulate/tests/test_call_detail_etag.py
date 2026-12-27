"""Tests for weak ETag and 304 Not Modified support on CallExecutionV3DetailView."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from simulate.views.run_results_v3 import CallExecutionV3DetailView, _call_detail_etag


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
    simulator_agent_updated: datetime | None = None,
    simulator_agent_name: str = "Sim Agent",
    agent_def_updated: datetime | None = None,
    agent_def_name: str = "Support Agent",
    scenario_updated: datetime | None = None,
    scenario_name: str = "Billing Scenario",
    persona: dict | None = None,
    **extra_fields,
):
    run_test_id = "22222222-2222-2222-2222-222222222222"
    test_exec_id = "33333333-3333-3333-3333-333333333333"
    scenario_id = "44444444-4444-4444-4444-444444444444"
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        updated_at=updated_at,
        status=status_val,
        eval_outputs=eval_outputs or {"eval-1": {"score": 1.0}},
        tool_outputs={} if tool_outputs is None else tool_outputs,
        call_metadata=call_metadata or {"outcome": "passed"},
        test_execution_id=test_exec_id,
        scenario_id=scenario_id,
        scenario=SimpleNamespace(
            id=scenario_id,
            name=scenario_name,
            description="Scenario description",
            updated_at=scenario_updated or updated_at,
        ),
        hosted_harness_execution=SimpleNamespace(
            source_scenario=SimpleNamespace(
                id="55555555-5555-5555-5555-555555555555",
                name=scenario_name,
                persona=persona if persona is not None else {"role": "customer"},
                updated_at=scenario_updated or updated_at,
            )
        ),
        hosted_registration=None,
        test_execution=SimpleNamespace(
            id=test_exec_id,
            run_test_id=run_test_id,
            updated_at=updated_at,
            run_test=SimpleNamespace(id=run_test_id, updated_at=updated_at),
            simulator_agent=SimpleNamespace(
                id="66666666-6666-6666-6666-666666666666",
                name=simulator_agent_name,
                updated_at=simulator_agent_updated or updated_at,
            ),
            agent_definition=SimpleNamespace(
                id="77777777-7777-7777-7777-777777777777",
                agent_name=agent_def_name,
                updated_at=agent_def_updated or updated_at,
            ),
        ),
        transcripts=_make_relation(transcript_count, transcript_updated or updated_at),
        chat_messages=_make_relation(chat_count, chat_updated),
        snapshots=_make_relation(snapshot_count, snapshot_updated),
        **extra_fields,
    )


def _make_qs_mock(agg_result: dict, *, values_list_result: list | None = None):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.aggregate.return_value = agg_result
    qs.values_list.return_value = list(values_list_result or [])
    return qs


def _make_el_qs_mock(rows: list[tuple] | None = None):
    qs = MagicMock()
    qs.order_by.return_value = qs
    qs.values_list.return_value = list(rows or [])
    return qs


def _call_get(
    call_obj,
    *,
    if_none_match: str | None = None,
    detail_payload: dict | None = None,
    eval_configs_agg: dict | None = None,
    scenario_graph_agg: dict | None = None,
    earlier_attempts_agg: dict | None = None,
    recordings_kept: bool = True,
    error_localizer_rows: list[tuple] | None = None,
    active_eval_ids: list[str] | None = None,
    scenario_row_obj: object | None = None,
    scenario_col_rows: list[tuple] | None = None,
    scenario_cell_agg: dict | None = None,
):
    factory = APIRequestFactory()
    headers = {"HTTP_IF_NONE_MATCH": if_none_match} if if_none_match is not None else {}
    request = factory.get(f"/simulate/api/v3/calls/{call_obj.id}/", **headers)
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    view = CallExecutionV3DetailView.as_view()
    mock_build = MagicMock(
        return_value=detail_payload or {"id": call_obj.id, "status": call_obj.status}
    )
    eval_cfg_qs = _make_qs_mock(
        eval_configs_agg
        if eval_configs_agg is not None
        else {
            "total": 2,
            "active": 2,
            "max_u": call_obj.updated_at,
            "max_d": None,
        },
        values_list_result=active_eval_ids,
    )
    graph_qs = _make_qs_mock(
        scenario_graph_agg
        if scenario_graph_agg is not None
        else {"n": 1, "max_u": call_obj.updated_at}
    )
    earlier_qs = _make_qs_mock(
        earlier_attempts_agg
        if earlier_attempts_agg is not None
        else {"n": 0, "max_u": None}
    )
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "simulate.views.run_results_v3._call_for_request", return_value=call_obj
            )
        )
        stack.enter_context(
            patch(
                "simulate.views.run_results_v3.build_call_execution_detail", mock_build
            )
        )
        stack.enter_context(
            patch(
                "simulate.views.run_results_v3.SimulateEvalConfig.all_objects",
                eval_cfg_qs,
            )
        )
        stack.enter_context(
            patch(
                "simulate.models.scenario_graph.ScenarioGraph.objects",
                graph_qs,
            )
        )
        stack.enter_context(
            patch(
                "simulate.views.run_results_v3.CallExecution.objects",
                earlier_qs,
            )
        )
        stack.enter_context(
            patch(
                "simulate.views.run_results_v3._call_detail_recordings_kept",
                return_value=recordings_kept,
            )
        )
        stack.enter_context(
            patch(
                "model_hub.selectors.error_localizer.list_error_localizer_tasks_for_call_execution",
                return_value=_make_el_qs_mock(error_localizer_rows),
            )
        )
        if (
            scenario_row_obj is not None
            or scenario_col_rows is not None
            or scenario_cell_agg is not None
        ):
            row_qs = MagicMock()
            row_qs.select_related.return_value = row_qs
            row_qs.only.return_value = row_qs
            row_qs.filter.return_value = row_qs
            row_qs.first.return_value = scenario_row_obj
            col_qs = MagicMock()
            col_qs.filter.return_value = col_qs
            col_qs.order_by.return_value = col_qs
            col_qs.values_list.return_value = list(scenario_col_rows or [])
            cell_qs = _make_qs_mock(
                scenario_cell_agg
                if scenario_cell_agg is not None
                else {"n": 0, "max_u": None}
            )
            stack.enter_context(
                patch("model_hub.models.develop_dataset.Row.all_objects", row_qs)
            )
            stack.enter_context(
                patch("model_hub.models.develop_dataset.Column.all_objects", col_qs)
            )
            stack.enter_context(
                patch("model_hub.models.develop_dataset.Cell.all_objects", cell_qs)
            )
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

    def test_saved_links_name_the_current_store_and_change_the_etag(self) -> None:
        call = _make_call(updated_at=datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC))
        key = "call-recordings/project-1/call.mp3"
        saved = f"https://uploads.s3.us-east-2.amazonaws.com/{key}"
        payload = {"recordings": [{"url": saved}]}

        with (
            override_settings(UPLOAD_BUCKET_NAME="uploads"),
            patch("tfc.utils.storage_client.STORAGE_BACKEND", "gcs"),
        ):
            with patch.dict("os.environ", {"STORAGE_REWRITE_OLD_LINKS": "false"}):
                before, _ = _call_get(call, detail_payload=payload)
            with patch.dict("os.environ", {"STORAGE_REWRITE_OLD_LINKS": "true"}):
                after, _ = _call_get(
                    call, detail_payload=payload, if_none_match=before["ETag"]
                )

        self.assertEqual(before.data, payload)
        self.assertEqual(after.status_code, 200)
        self.assertNotEqual(after["ETag"], before["ETag"])
        self.assertEqual(
            after.data["recordings"][0]["url"],
            f"https://storage.googleapis.com/uploads/{key}",
        )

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
        eval_cfg_qs = _make_qs_mock(
            {"total": 1, "active": 1, "max_u": ts, "max_d": None}
        )
        graph_qs = _make_qs_mock({"n": 0, "max_u": None})
        earlier_qs = _make_qs_mock({"n": 0, "max_u": None})
        with (
            patch("simulate.views.run_results_v3._call_for_request", return_value=call),
            patch(
                "simulate.views.run_results_v3.build_call_execution_detail", mock_build
            ),
            patch(
                "simulate.views.run_results_v3.SimulateEvalConfig.all_objects",
                eval_cfg_qs,
            ),
            patch("simulate.models.scenario_graph.ScenarioGraph.objects", graph_qs),
            patch("simulate.views.run_results_v3.CallExecution.objects", earlier_qs),
            patch(
                "simulate.views.run_results_v3._call_detail_recordings_kept",
                return_value=True,
            ),
            patch(
                "model_hub.selectors.error_localizer.list_error_localizer_tasks_for_call_execution",
                return_value=_make_el_qs_mock(),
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

    def test_soft_deleting_eval_config_without_updated_at_bump_returns_200_with_new_etag(
        self,
    ) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        deleted_ts = datetime(2026, 12, 18, 6, 5, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        first_resp, _ = _call_get(
            call,
            eval_configs_agg={
                "total": 2,
                "active": 2,
                "max_u": ts,
                "max_d": None,
            },
        )
        etag_v1 = first_resp["ETag"]

        # Simulate save(update_fields=["deleted", "deleted_at"]): updated_at unchanged everywhere.
        second_resp, mock_build = _call_get(
            call,
            if_none_match=etag_v1,
            eval_configs_agg={
                "total": 2,
                "active": 1,
                "max_u": ts,
                "max_d": deleted_ts,
            },
        )

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_related_object_updates_invalidate_etag(self) -> None:
        ts1 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        ts2 = datetime(2026, 12, 18, 6, 1, 0, tzinfo=UTC)
        base_call = _make_call(updated_at=ts1)
        first_resp, _ = _call_get(base_call)
        etag_v1 = first_resp["ETag"]

        variants = [
            _make_call(updated_at=ts1, simulator_agent_updated=ts2),
            _make_call(updated_at=ts1, agent_def_updated=ts2),
            _make_call(updated_at=ts1, scenario_updated=ts2),
            _make_call(updated_at=ts1, persona={"role": "vip-customer"}),
        ]
        for variant in variants:
            resp, mock_build = _call_get(variant, if_none_match=etag_v1)
            self.assertEqual(resp.status_code, 200)
            self.assertNotEqual(resp["ETag"], etag_v1)
            mock_build.assert_called_once()

        # Active scenario_graph update also invalidates ETag.
        graph_resp, graph_build = _call_get(
            base_call,
            if_none_match=etag_v1,
            scenario_graph_agg={"n": 1, "max_u": ts2},
        )
        self.assertEqual(graph_resp.status_code, 200)
        self.assertNotEqual(graph_resp["ETag"], etag_v1)
        graph_build.assert_called_once()

    def test_earlier_attempts_update_invalidates_etag(self) -> None:
        ts1 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        ts2 = datetime(2026, 12, 18, 6, 2, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts1)

        first_resp, _ = _call_get(
            call,
            earlier_attempts_agg={"n": 1, "max_u": ts1},
        )
        etag_v1 = first_resp["ETag"]

        second_resp, mock_build = _call_get(
            call,
            if_none_match=etag_v1,
            earlier_attempts_agg={"n": 1, "max_u": ts2},
        )

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_recordings_kept_change_invalidates_etag(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        first_resp, _ = _call_get(call, recordings_kept=True)
        etag_v1 = first_resp["ETag"]

        second_resp, mock_build = _call_get(
            call, if_none_match=etag_v1, recordings_kept=False
        )

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_etag_uses_constant_aggregate_queries_without_hydrating_relations(
        self,
    ) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)
        eval_cfg_qs = _make_qs_mock(
            {"total": 2, "active": 2, "max_u": ts, "max_d": None}
        )
        graph_qs = _make_qs_mock({"n": 1, "max_u": ts})
        earlier_qs = _make_qs_mock({"n": 1, "max_u": ts})
        el_qs = _make_el_qs_mock()
        with (
            patch(
                "simulate.views.run_results_v3.SimulateEvalConfig.all_objects",
                eval_cfg_qs,
            ),
            patch("simulate.models.scenario_graph.ScenarioGraph.objects", graph_qs),
            patch("simulate.views.run_results_v3.CallExecution.objects", earlier_qs),
            patch(
                "simulate.views.run_results_v3._call_detail_recordings_kept",
                return_value=True,
            ),
            patch(
                "model_hub.selectors.error_localizer.list_error_localizer_tasks_for_call_execution",
                return_value=el_qs,
            ),
        ):
            etag = _call_detail_etag(call)

        self.assertTrue(etag.startswith('W/"'))
        call.transcripts.aggregate.assert_called_once()
        call.chat_messages.aggregate.assert_called_once()
        call.snapshots.aggregate.assert_called_once()
        eval_cfg_qs.aggregate.assert_called_once()
        graph_qs.aggregate.assert_called_once()
        earlier_qs.aggregate.assert_called_once()
        el_qs.values_list.assert_called_once()
        call.transcripts.all.assert_not_called()
        call.chat_messages.all.assert_not_called()
        call.snapshots.all.assert_not_called()

    def test_error_localizer_task_completion_invalidates_etag(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        call = _make_call(updated_at=ts)

        first_resp, _ = _call_get(
            call,
            error_localizer_rows=[("task-1", "running", None, None, ts)],
        )
        etag_v1 = first_resp["ETag"]

        # mark_as_completed updates status/selected_input_key without bumping updated_at.
        second_resp, mock_build = _call_get(
            call,
            if_none_match=etag_v1,
            error_localizer_rows=[("task-1", "completed", "transcript", None, ts)],
        )

        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_visual_evidence_presign_bucket_expiry_invalidates_etag(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        visual_call = _make_call(
            updated_at=ts,
            call_metadata={
                "alk_visual_artifacts": {
                    "recording_video": {"object_key": "private/video.mp4"}
                }
            },
        )
        non_visual_call = _make_call(updated_at=ts, call_metadata={"outcome": "passed"})

        with patch(
            "simulate.views.run_results_v3.time.time", return_value=1_710_000_000.0
        ):
            first_vis, _ = _call_get(visual_call)
            first_non_vis, _ = _call_get(non_visual_call)

        # Within the same presign bucket (+60s < 450s), visual call still hits 304.
        with patch(
            "simulate.views.run_results_v3.time.time", return_value=1_710_000_060.0
        ):
            same_bucket_resp, same_bucket_build = _call_get(
                visual_call, if_none_match=first_vis["ETag"]
            )
        self.assertEqual(same_bucket_resp.status_code, 304)
        same_bucket_build.assert_not_called()

        # Advancing past the presign bucket (+450s) invalidates visual ETag, not non-visual.
        with patch(
            "simulate.views.run_results_v3.time.time", return_value=1_710_000_450.0
        ):
            expired_vis, expired_build = _call_get(
                visual_call, if_none_match=first_vis["ETag"]
            )
            still_cached_non_vis, non_vis_build = _call_get(
                non_visual_call, if_none_match=first_non_vis["ETag"]
            )
        self.assertEqual(expired_vis.status_code, 200)
        self.assertNotEqual(expired_vis["ETag"], first_vis["ETag"])
        expired_build.assert_called_once()
        self.assertEqual(still_cached_non_vis.status_code, 304)
        non_vis_build.assert_not_called()

    def test_additional_call_execution_serializer_fields_invalidate_etag(self) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        base_call = _make_call(
            updated_at=ts,
            response_time_ms=120,
            user_wpm=110.0,
            bot_wpm=130.0,
            talk_ratio=0.45,
            user_interruption_rate=0.1,
            ai_interruption_rate=0.05,
            customer_call_id="cust-1",
            customer_number="+15550001111",
            phone_number="+15550002222",
            simulation_call_type="voice",
        )
        first_resp, _ = _call_get(base_call)
        etag_v1 = first_resp["ETag"]

        updated_call = _make_call(
            updated_at=ts,
            response_time_ms=240,
            user_wpm=110.0,
            bot_wpm=130.0,
            talk_ratio=0.45,
            user_interruption_rate=0.1,
            ai_interruption_rate=0.05,
            customer_call_id="cust-1",
            customer_number="+15550001111",
            phone_number="+15550002222",
            simulation_call_type="voice",
        )
        second_resp, mock_build = _call_get(updated_call, if_none_match=etag_v1)
        self.assertEqual(second_resp.status_code, 200)
        self.assertNotEqual(second_resp["ETag"], etag_v1)
        mock_build.assert_called_once()

    def test_non_terminal_scoring_clock_bucket_and_timeout_invalidate_etag(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        pending_call = _make_call(
            updated_at=t0,
            completed_at=t0,
            created_at=t0,
            status_val="completed",
            eval_outputs={"eval-1": {"status": "pending"}},
            call_metadata={"eval_queued_at": t0.isoformat()},
        )
        with patch("simulate.views.run_results_v3.timezone.now", return_value=t0):
            r0, _ = _call_get(pending_call, active_eval_ids=["eval-1"])
        etag_t0 = r0["ETag"]

        with patch(
            "simulate.views.run_results_v3.timezone.now",
            return_value=t0 + timedelta(minutes=2),
        ):
            r2, build_2 = _call_get(
                pending_call, if_none_match=etag_t0, active_eval_ids=["eval-1"]
            )
        self.assertEqual(r2.status_code, 200)
        self.assertNotEqual(r2["ETag"], etag_t0)
        build_2.assert_called_once()

        with patch(
            "simulate.views.run_results_v3.timezone.now",
            return_value=t0 + timedelta(minutes=35),
        ):
            r35, build_35 = _call_get(
                pending_call, if_none_match=r2["ETag"], active_eval_ids=["eval-1"]
            )
        self.assertEqual(r35.status_code, 200)
        self.assertNotEqual(r35["ETag"], r2["ETag"])
        build_35.assert_called_once()

        with patch(
            "simulate.views.run_results_v3.timezone.now",
            return_value=t0 + timedelta(minutes=45),
        ):
            r45, build_45 = _call_get(
                pending_call, if_none_match=r35["ETag"], active_eval_ids=["eval-1"]
            )
        self.assertEqual(r45.status_code, 304)
        build_45.assert_not_called()

    def test_terminal_call_etag_remains_stable_across_clock_advance(self) -> None:
        t0 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        terminal_call = _make_call(
            updated_at=t0,
            completed_at=t0,
            created_at=t0,
            status_val="completed",
            eval_outputs={"eval-1": {"score": 1.0, "status": "succeeded"}},
            call_metadata={"outcome": "passed"},
        )
        with patch("simulate.views.run_results_v3.timezone.now", return_value=t0):
            first, _ = _call_get(terminal_call, active_eval_ids=["eval-1"])
        with patch(
            "simulate.views.run_results_v3.timezone.now",
            return_value=t0 + timedelta(hours=2),
        ):
            second, mock_build = _call_get(
                terminal_call,
                if_none_match=first["ETag"],
                active_eval_ids=["eval-1"],
            )
        self.assertEqual(second.status_code, 304)
        mock_build.assert_not_called()

    def test_scenario_dataset_row_cell_and_column_changes_invalidate_etag(
        self,
    ) -> None:
        ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
        ts2 = datetime(2026, 12, 18, 6, 5, 0, tzinfo=UTC)
        row_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        ds_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        col1_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        col2_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"

        call = _make_call(updated_at=ts, row_id=row_id)
        row_v1 = SimpleNamespace(
            id=row_id,
            updated_at=ts,
            dataset=SimpleNamespace(
                id=ds_id,
                updated_at=ts,
                column_order=[col1_id],
            ),
        )
        cols_v1 = [(col1_id, "customer_intent", "text", ts)]
        cells_v1 = {"n": 1, "max_u": ts}

        r1, _ = _call_get(
            call,
            scenario_row_obj=row_v1,
            scenario_col_rows=cols_v1,
            scenario_cell_agg=cells_v1,
        )
        etag_v1 = r1["ETag"]

        r1_repeat, repeat_build = _call_get(
            call,
            if_none_match=etag_v1,
            scenario_row_obj=row_v1,
            scenario_col_rows=cols_v1,
            scenario_cell_agg=cells_v1,
        )
        self.assertEqual(r1_repeat.status_code, 304)
        repeat_build.assert_not_called()

        r2, build_2 = _call_get(
            call,
            if_none_match=etag_v1,
            scenario_row_obj=row_v1,
            scenario_col_rows=cols_v1,
            scenario_cell_agg={"n": 1, "max_u": ts2},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertNotEqual(r2["ETag"], etag_v1)
        build_2.assert_called_once()

        row_v3 = SimpleNamespace(
            id=row_id,
            updated_at=ts,
            dataset=SimpleNamespace(
                id=ds_id,
                updated_at=ts2,
                column_order=[col1_id, col2_id],
            ),
        )
        cols_v3 = [
            (col1_id, "customer_intent_renamed", "text", ts2),
            (col2_id, "tier", "text", ts2),
        ]
        r3, build_3 = _call_get(
            call,
            if_none_match=r2["ETag"],
            scenario_row_obj=row_v3,
            scenario_col_rows=cols_v3,
            scenario_cell_agg={"n": 1, "max_u": ts2},
        )
        self.assertEqual(r3.status_code, 200)
        self.assertNotEqual(r3["ETag"], r2["ETag"])
        build_3.assert_called_once()
