"""Stop Generating ends a Workbench run at the row it is working on.

The stop-streaming endpoint names only the session of a run. These tests set the
stop through the code that serves the endpoint and read it through the manager
and the runner that serve the socket.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync

from model_hub.models.run_prompt import PromptVersion
from model_hub.utils import async_prompt_runner
from model_hub.utils.async_prompt_runner import run_template_async
from model_hub.utils.websocket_direct_manager import WebSocketDirectManager
from model_hub.utils.websocket_manager import WebSocketManager

pytestmark = pytest.mark.django_db(transaction=True)

USAGE = {"total_tokens": 10}
OLD_OUTPUT = ["old-0", "old-1", "old-2"]
OLD_METADATA = [{"usage": {"total_tokens": n}} for n in (1, 2, 3)]


class FakeModel:
    """Stands in for RunPrompt and streams each row in two chunks.

    It checks for a stop ahead of each chunk, as the text handlers do. With
    ``checks_stop=False`` it answers in one piece, as image and audio models do.
    ``on_chunk`` runs after each chunk with the row number.
    """

    def __init__(self, on_chunk=None, checks_stop=True):
        self.on_chunk = on_chunk
        self.checks_stop = checks_stop
        self.rows = []
        self.ws_manager = None

    def __call__(self, **kwargs):
        self.ws_manager = kwargs["ws_manager"]
        return self

    async def litellm_response_async(self, *, template_id, version, index, **kwargs):
        self.rows.append(index)
        text = f"row {index}"
        for chunk in (" part", " done"):
            if self.checks_stop and await self.ws_manager.is_streaming_stopped(
                str(template_id), version
            ):
                await self.ws_manager.cleanup_streaming_data(str(template_id), version)
                return text, {"metadata": {}}
            text += chunk
            if self.on_chunk is not None:
                await self.on_chunk(index)
        return text, {"metadata": {"usage": USAGE}}


@pytest.fixture
def three_row_version(prompt_version):
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Summarize {{topic}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.variable_names = {"topic": ["alpha", "beta", "gamma"]}
    prompt_version.output = list(OLD_OUTPUT)
    prompt_version.metadata = list(OLD_METADATA)
    prompt_version.is_draft = True
    prompt_version.save()
    return prompt_version


@pytest.fixture
def run_rows(prompt_template, three_row_version, workspace):
    """Run the version over a socket session and report what the run did."""

    def run(model, session_uuid, run_index=None):
        frames = []

        async def send(data):
            frames.append(data)

        charge = MagicMock()
        with (
            patch.object(async_prompt_runner, "RunPrompt", model),
            patch.object(
                async_prompt_runner, "log_and_deduct_cost_for_api_request", charge
            ),
        ):
            async_to_sync(run_template_async)(
                template=prompt_template,
                execution=PromptVersion.no_workspace_objects.get(
                    pk=three_row_version.pk
                ),
                organization_id=workspace.organization_id,
                version_to_run=three_row_version.template_version,
                is_run="prompt",
                run_index=run_index,
                workspace=workspace,
                ws_manager=_manager(workspace, session_uuid, send),
            )
        three_row_version.refresh_from_db()
        return SimpleNamespace(
            version=three_row_version,
            charges=charge.call_count,
            statuses=[frame["streaming_status"] for frame in frames],
            frames=frames,
        )

    return run


def _manager(workspace, session_uuid, send=None):
    return WebSocketDirectManager(
        organization_id=workspace.organization_id,
        channel_name="channel",
        session_uuid=session_uuid,
        channel_layer=MagicMock(),
        consumer_send_json_func=send or AsyncMock(),
    )


def _stop_session(workspace, session_uuid):
    """What the stop-streaming endpoint does with a session and no version."""
    manager = WebSocketManager(str(workspace.organization_id))
    result = manager.handle_stop_streaming_request("template", [], [session_uuid])
    assert result["status"] == "success"


def _stop_session_during(row, workspace, session_uuid):
    async def on_chunk(index):
        if index == row:
            _stop_session(workspace, session_uuid)

    return on_chunk


def _assert_unchanged(version):
    assert version.output == OLD_OUTPUT
    assert version.metadata == OLD_METADATA
    assert version.is_draft is True


def test_run_without_a_stop_completes_every_row(run_rows):
    model = FakeModel()

    result = run_rows(model, str(uuid4()))

    assert model.rows == [0, 1, 2]
    assert result.charges == 3
    assert result.version.output == [f"row {n} part done" for n in range(3)]
    assert result.version.metadata == [{"usage": USAGE}] * 3
    assert result.version.is_draft is False
    assert result.statuses[-1] == "all_completed"
    assert "stopped" not in result.statuses


def test_stop_while_a_row_streams_ends_the_run_at_that_row(run_rows, workspace):
    session_uuid = str(uuid4())
    model = FakeModel(on_chunk=_stop_session_during(1, workspace, session_uuid))

    result = run_rows(model, session_uuid)

    # Row 2 never reaches the model and records no usage.
    assert model.rows == [0, 1]
    assert result.charges == 2
    # Row 0 finished. The partial text of row 1 is not saved as its result.
    assert result.version.output == ["row 0 part done", "old-1", "old-2"]
    assert result.version.metadata == [{"usage": USAGE}, *OLD_METADATA[1:]]
    assert result.version.is_draft is False
    assert "all_completed" not in result.statuses
    assert result.frames[-1]["streaming_status"] == "stopped"
    assert result.frames[-1]["result_index"] == 1
    assert result.frames[-1]["partial_response"] == "row 1 part"


def test_rows_never_reached_stay_empty_on_a_first_run(run_rows, three_row_version):
    three_row_version.output = []
    three_row_version.metadata = []
    three_row_version.save(update_fields=["output", "metadata"])
    session_uuid = str(uuid4())
    workspace = three_row_version.original_template.workspace
    model = FakeModel(on_chunk=_stop_session_during(1, workspace, session_uuid))

    result = run_rows(model, session_uuid)

    assert result.version.output == ["row 0 part done", None, None]
    assert result.version.metadata == [{"usage": USAGE}, None, None]


def test_stop_ahead_of_the_first_row_calls_no_model(run_rows, workspace):
    session_uuid = str(uuid4())
    _stop_session(workspace, session_uuid)
    model = FakeModel()

    result = run_rows(model, session_uuid)

    assert model.rows == []
    assert result.charges == 0
    _assert_unchanged(result.version)
    assert result.statuses == ["started", "stopped"]


@pytest.mark.parametrize("run_index", [None, 0], ids=["all_rows", "one_row"])
def test_stop_in_the_first_row_leaves_the_version_unchanged(
    run_rows, workspace, run_index
):
    session_uuid = str(uuid4())
    model = FakeModel(on_chunk=_stop_session_during(0, workspace, session_uuid))

    result = run_rows(model, session_uuid, run_index=run_index)

    assert model.rows == [0]
    _assert_unchanged(result.version)
    assert "all_completed" not in result.statuses


def test_row_that_finished_despite_the_stop_is_kept(run_rows, workspace):
    session_uuid = str(uuid4())
    model = FakeModel(
        on_chunk=_stop_session_during(0, workspace, session_uuid), checks_stop=False
    )

    result = run_rows(model, session_uuid)

    assert model.rows == [0]
    assert result.charges == 1
    assert result.version.output == ["row 0 part done", "old-1", "old-2"]
    assert result.frames[-1]["streaming_status"] == "stopped"
    assert result.frames[-1]["result_index"] == 1


@pytest.mark.parametrize(
    ("run_index", "rows", "output"),
    [
        (None, [0, 1, 2], [f"row {n} part done" for n in range(3)]),
        (1, [1], ["old-0", "row 1 part done", "old-2"]),
    ],
    ids=["final_row", "one_row"],
)
def test_stop_during_the_last_one_piece_answer_ends_as_stopped(
    run_rows, workspace, run_index, rows, output
):
    session_uuid = str(uuid4())
    model = FakeModel(
        on_chunk=_stop_session_during(rows[-1], workspace, session_uuid),
        checks_stop=False,
    )

    result = run_rows(model, session_uuid, run_index=run_index)

    assert model.rows == rows
    assert result.charges == len(rows)
    # The answer was complete, so it is kept, but the run still ends as stopped.
    assert result.version.output == output
    assert result.version.metadata[rows[-1]] == {"usage": USAGE}
    assert result.version.is_draft is False
    assert result.statuses == ["started", "stopped"]
    assert result.frames[-1]["result_index"] == rows[-1]


def test_stop_during_a_last_row_that_fails_ends_as_stopped(run_rows, workspace):
    session_uuid = str(uuid4())

    async def stop_and_fail(index):
        _stop_session(workspace, session_uuid)
        raise RuntimeError("provider failed")

    model = FakeModel(on_chunk=stop_and_fail, checks_stop=False)

    result = run_rows(model, session_uuid, run_index=2)

    assert result.version.output == ["old-0", "old-1", "provider failed"]
    assert result.statuses == ["started", "error", "stopped"]
    assert result.frames[-1]["result_index"] == 2


def test_stop_of_another_session_does_not_end_the_run(run_rows, workspace):
    _stop_session(workspace, str(uuid4()))
    model = FakeModel()

    result = run_rows(model, str(uuid4()))

    assert model.rows == [0, 1, 2]
    assert result.statuses[-1] == "all_completed"


def test_run_of_a_new_session_completes_after_a_stopped_one(run_rows, workspace):
    stopped_session = str(uuid4())
    _stop_session(workspace, stopped_session)
    run_rows(FakeModel(), stopped_session)
    model = FakeModel()

    result = run_rows(model, str(uuid4()))

    assert model.rows == [0, 1, 2]
    assert result.statuses[-1] == "all_completed"


def test_stop_frame_ends_the_later_rows_and_allows_another_run(
    run_rows, three_row_version, workspace
):
    session_uuid = str(uuid4())
    template_id = str(three_row_version.original_template_id)

    async def press_stop(index):
        # The consumer writes the stop of a socket frame with its own manager.
        await _manager(workspace, session_uuid).set_stop_streaming(
            template_id, three_row_version.template_version
        )

    model = FakeModel(on_chunk=press_stop)
    result = run_rows(model, session_uuid)

    assert model.rows == [0]
    assert "all_completed" not in result.statuses

    rerun = FakeModel()
    result = run_rows(rerun, session_uuid)

    assert rerun.rows == [0, 1, 2]
    assert result.statuses[-1] == "all_completed"


def test_endpoint_stop_is_seen_by_the_socket_manager(
    auth_client, prompt_template, workspace
):
    template_id = str(prompt_template.id)
    session_uuid = str(uuid4())
    manager = _manager(workspace, session_uuid)
    other = _manager(workspace, str(uuid4()))

    async def is_stopped(socket_manager):
        return await socket_manager.is_streaming_stopped(template_id, "v1")

    async def cleanup():
        await manager.cleanup_streaming_data(template_id, "v1")

    assert async_to_sync(is_stopped)(manager) is False
    assert manager.stop_seen is False

    response = auth_client.get(
        f"/model-hub/prompt-templates/{template_id}/stop-streaming/",
        {"session_uuid": [session_uuid]},
    )

    assert response.status_code == 200
    assert async_to_sync(is_stopped)(manager) is True
    assert manager.stop_seen is True
    # The cleanup of a stopped row must not let the later rows run.
    async_to_sync(cleanup)()
    assert async_to_sync(is_stopped)(manager) is True
    assert async_to_sync(is_stopped)(other) is False


def test_text_handler_stops_reading_the_stream(workspace):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
        ModelHandlerContext,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
        LLMHandler,
    )

    session_uuid = str(uuid4())
    manager = _manager(workspace, session_uuid)
    sent = []

    async def stream():
        for text in ("Hello", " world", " again"):
            sent.append(text)
            delta = SimpleNamespace(content=text, tool_calls=None)
            yield SimpleNamespace(
                model="gpt-4o", choices=[SimpleNamespace(delta=delta)], usage=None
            )
            if text == "Hello":
                _stop_session(workspace, session_uuid)

    handler = LLMHandler(
        ModelHandlerContext(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Say hello"}],
            organization_id=str(workspace.organization_id),
            api_key="test-key",
            provider="openai",
            ws_manager=manager,
            template_id="template",
            version="v1",
            result_index=0,
            num_results=1,
        )
    )

    with patch("litellm.acompletion", AsyncMock(return_value=stream())):
        response = async_to_sync(handler.execute_async)(streaming=True)

    assert sent == ["Hello", " world"]
    assert response.response == "Hello"
    assert response.metadata == {}
    assert manager.stop_seen is True
