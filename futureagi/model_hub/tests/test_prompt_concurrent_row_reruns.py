"""Reruns of single rows over REST are independent of each other.

Two reruns of different rows of one prompt version may run at the same time. A
run is replaced only by a run of the same row or of the whole table, and a run
that was replaced or stopped never writes over a row that has an answer.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connections

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.websocket_manager import SUPERSEDED, WebSocketManager
from model_hub.views import prompt_template as module
from model_hub.views.prompt_template import PromptTemplateViewSet

WAIT = 15
USAGE = {"usage": {"total_tokens": 3}}


class StreamingModel:
    """Stands in for RunPrompt. It streams an answer in two chunks and looks for
    a stop before each of them, as the text handlers do. ``before_first_chunk``
    runs once the model call of a row is under way."""

    def __init__(self, before_first_chunk=None):
        self.before_first_chunk = before_first_chunk
        self.calls = []

    def __call__(self, **kwargs):
        model, ws_manager = self, kwargs["ws_manager"]

        class Call:
            def litellm_response(self, streaming, template_id, version, index, *_):
                model.calls.append(index)
                if model.before_first_chunk:
                    model.before_first_chunk(index, ws_manager)
                text = ""
                for chunk in ("new-", str(index)):
                    if ws_manager.is_streaming_stopped(str(template_id), version):
                        ws_manager.cleanup_streaming_data(str(template_id), version)
                        return text, {"metadata": {}}
                    text += chunk
                return text, {"metadata": USAGE}

        return Call()


@pytest.fixture(autouse=True)
def quiet_boundaries():
    cache.clear()
    with (
        patch.object(module, "log_and_deduct_cost_for_api_request", None),
        patch("model_hub.utils.websocket_manager.call_websocket"),
    ):
        yield
    cache.clear()


@pytest.fixture
def make_version(organization, workspace, user):
    def make(output, rows=2):
        template = PromptTemplate.no_workspace_objects.create(
            name="row-reruns",
            organization=organization,
            workspace=workspace,
            created_by=user,
            variable_names={"topic": [f"t{i}" for i in range(rows)]},
        )
        version = PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version="v1",
            is_default=True,
            is_draft=False,
            prompt_config_snapshot={
                "messages": [{"role": "user", "content": "About {{topic}}"}],
                "configuration": {"model": "gpt-4o-mini"},
            },
            variable_names={"topic": [f"t{i}" for i in range(rows)]},
            output=output,
            metadata=[USAGE] * len(output),
        )
        return template, version

    return make


def _run(template, version, organization, workspace, run_index):
    try:
        PromptTemplateViewSet().run(
            template,
            PromptVersion.no_workspace_objects.get(pk=version.pk),
            organization.id,
            "v1",
            "prompt",
            run_index=run_index,
            workspace=workspace,
        )
    finally:
        connections.close_all()


@pytest.mark.django_db(transaction=True)
def test_concurrent_reruns_of_different_rows_both_save(auth_client, make_version):
    template, version = make_version(["old-0", "old-1"])
    both_streaming = threading.Barrier(2, timeout=WAIT)
    model = StreamingModel(lambda index, ws_manager: both_streaming.wait())
    submit, futures = module.submit_with_retry, []

    def record(*args, **kwargs):
        futures.append(submit(*args, **kwargs))
        return futures[-1]

    with (
        patch.object(module, "RunPrompt", model),
        patch.object(module, "submit_with_retry", side_effect=record),
    ):
        for run_index in (0, 1):
            response = auth_client.post(
                f"/model-hub/prompt-templates/{template.id}/run_template/",
                {"version": "v1", "is_run": "prompt", "run_index": run_index},
                format="json",
            )
            assert response.status_code == 200, response.content
        for future in futures:
            future.result(timeout=WAIT)

    version.refresh_from_db()
    assert version.output == ["new-0", "new-1"]
    assert version.metadata == [USAGE, USAGE]
    status = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/",
        {"template_version": "v1"},
    ).json()["result"]
    assert status["status"] == "completed"
    assert WebSocketManager("org").get_active_session_uuids(template.id, "v1") == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "second_index,expected",
    [(0, ["new-0", "old-1"]), (None, ["new-0", "new-1"])],
    ids=["same-row", "whole-table"],
)
def test_replaced_rerun_never_writes_over_the_newer_answer(
    organization, workspace, make_version, second_index, expected
):
    template, version = make_version(["old-0", "old-1"])
    first_streaming, second_done = threading.Event(), threading.Event()

    def hold_the_first_run(index, ws_manager):
        if not first_streaming.is_set():
            first_streaming.set()
            assert second_done.wait(WAIT)

    args = (template, version, organization, workspace)
    with (
        patch.object(module, "RunPrompt", StreamingModel(hold_the_first_run)),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = pool.submit(_run, *args, 0)
        assert first_streaming.wait(WAIT)
        pool_b = ThreadPoolExecutor(max_workers=1)
        pool_b.submit(_run, *args, second_index).result(timeout=WAIT)
        pool_b.shutdown()
        second_done.set()
        first.result(timeout=WAIT)

    version.refresh_from_db()
    assert version.output == expected


@pytest.mark.django_db(transaction=True)
def test_row_rerun_replaces_a_running_table_and_keeps_its_answer(
    organization, workspace, make_version
):
    """The table run is stopped in its second row. It neither writes over the
    rerun row nor calls the model for the rows after the stop."""
    template, version = make_version([], rows=3)
    table_in_row_1, rerun_done = threading.Event(), threading.Event()

    def hold_the_table(index, ws_manager):
        if index == 1 and not table_in_row_1.is_set():
            table_in_row_1.set()
            assert rerun_done.wait(WAIT)

    model = StreamingModel(hold_the_table)
    args = (template, version, organization, workspace)
    with (
        patch.object(module, "RunPrompt", model),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        table = pool.submit(_run, *args, None)
        assert table_in_row_1.wait(WAIT)
        pool.submit(_run, *args, 1).result(timeout=WAIT)
        rerun_done.set()
        table.result(timeout=WAIT)

    version.refresh_from_db()
    assert version.output == ["new-0", "new-1", None]
    assert model.calls == [0, 1, 1]


@pytest.mark.django_db(transaction=True)
def test_one_stop_ends_every_running_row_and_keeps_the_saved_answers(
    organization, workspace, make_version
):
    template, version = make_version(["old-0", "old-1"])
    both_streaming = threading.Barrier(3, timeout=WAIT)
    stopped = threading.Event()

    def hold(index, ws_manager):
        both_streaming.wait()
        assert stopped.wait(WAIT)

    args = (template, version, organization, workspace)
    with (
        patch.object(module, "RunPrompt", StreamingModel(hold)),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        runs = [pool.submit(_run, *args, index) for index in (0, 1)]
        both_streaming.wait()
        WebSocketManager(str(organization.id)).handle_stop_streaming_request(
            str(template.id), ["v1"], []
        )
        stopped.set()
        for run in runs:
            run.result(timeout=WAIT)

    version.refresh_from_db()
    assert version.output == ["old-0", "old-1"]
    assert version.metadata == [USAGE, USAGE]


@pytest.mark.django_db(transaction=True)
def test_stopped_first_run_keeps_its_partial_text_and_ends(
    auth_client, organization, workspace, make_version
):
    template, version = make_version([], rows=3)
    model = StreamingModel()
    streamed = []
    real = WebSocketManager.is_streaming_stopped

    def stop_in_the_middle_of_row_1(self, template_id, name):
        # Row 0 looks twice while streaming and once before it starts.
        streamed.append(1)
        if len(streamed) == 6:
            WebSocketManager(str(organization.id)).set_stop_streaming(template_id, name)
        return real(self, template_id, name)

    with (
        patch.object(module, "RunPrompt", model),
        patch.object(
            WebSocketManager, "is_streaming_stopped", stop_in_the_middle_of_row_1
        ),
    ):
        _run(template, version, organization, workspace, None)

    version.refresh_from_db()
    assert version.output == ["new-0", "new-", None]
    assert model.calls == [0, 1]
    status = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/",
        {"template_version": "v1"},
    ).json()["result"]
    assert status["status"] == "completed"


class TestSessionScope:
    """Which sessions a starting run replaces."""

    def start(self, run_index=None):
        manager = WebSocketManager("org")
        result = manager.notify_process_started("tpl", "v1", run_index=run_index)
        assert result["status"] == "success"
        return manager, result

    def test_other_rows_keep_running(self):
        first, _ = self.start(0)
        second, result = self.start(1)
        assert result["stopped_session_count"] == 0
        assert not first.is_streaming_stopped("tpl", "v1")
        assert set(first.get_active_session_uuids("tpl", "v1")) == {
            first.session_uuid,
            second.session_uuid,
        }

    @pytest.mark.parametrize(
        "running,starting", [(0, 0), (0, None), (None, 0), (None, None)]
    )
    def test_overlapping_runs_are_replaced(self, running, starting):
        first, _ = self.start(running)
        second, result = self.start(starting)
        assert result["stopped_session_uuids"] == [first.session_uuid]
        assert first.is_streaming_stopped("tpl", "v1") is True
        assert first.was_superseded()
        assert not second.is_streaming_stopped("tpl", "v1")

    def test_replaced_session_stays_replaced_after_its_cleanup(self):
        first, _ = self.start(0)
        self.start(0)
        first.cleanup_streaming_data("tpl", "v1")
        assert first.was_superseded()

    def test_a_new_row_does_not_undo_a_stop_of_the_others(self):
        first, _ = self.start(0)
        WebSocketManager("org").set_stop_streaming("tpl", "v1")
        second, _ = self.start(1)
        assert first.is_streaming_stopped("tpl", "v1") is True
        assert not first.was_superseded()
        assert not second.is_streaming_stopped("tpl", "v1")

    def test_sessions_that_start_together_are_all_registered(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            managers = [m for m, _ in pool.map(self.start, range(8))]
        assert set(managers[0].get_active_session_uuids("tpl", "v1")) == {
            manager.session_uuid for manager in managers
        }

    def test_the_run_message_carries_no_new_field(self):
        with patch("model_hub.utils.websocket_manager.call_websocket") as send:
            self.start(3)
        assert "run_index" not in send.call_args.args[1]

    def test_cleaning_one_row_leaves_the_others_streaming(self):
        manager = WebSocketManager("org")
        for index in (0, 1):
            manager.set_cached_response("tpl", "v1", index, {"response": "x"})
        manager.cleanup_streaming_data_for_indices(
            "tpl", "v1", min_index=1, max_index=2
        )
        assert manager.get_cached_response("tpl", "v1", 0) == {"response": "x"}
        assert manager.get_cached_response("tpl", "v1", 1) is None

    def test_marker_is_not_a_user_stop(self):
        assert SUPERSEDED is not True
