import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import CellStatus
from model_hub.views.run_prompt import (
    EMPTY_RUN_PROMPT_RESPONSE_ERROR,
    RunPrompts,
    _is_empty_run_prompt_response,
)
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("response", "value_info", "expected"),
    [
        (None, {}, True),
        ("", {"data": {}}, True),
        ("   \n\t  ", {"data": {"response": ""}}, True),
        ("Hello", {"data": {"response": "Hello"}}, False),
        (None, {"data": {"tool_calls": [{"id": "call_1"}]}}, False),
        ("", {"tool_calls": [{"id": "call_1"}]}, False),
        ({"key": "val"}, {}, False),
    ],
)
def test_is_empty_run_prompt_response(response, value_info, expected):
    assert _is_empty_run_prompt_response(response, value_info) is expected


def test_process_row_marks_empty_output_as_error_and_does_not_bill_success():
    runner = RunPrompts.__new__(RunPrompts)
    runner.run_prompt_id = "rp-1"
    runner.run_token = None
    runner._fence = None
    runner._ownership_guard = None
    runner.is_editing = False
    runner.tools_config = None
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    dataset = SimpleNamespace(id="ds-1", workspace=workspace)
    runner.run_prompt_model = SimpleNamespace(
        organization=org,
        dataset=dataset,
        messages=[{"role": "user", "content": "hi"}],
        model="gpt-4o-mini",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        output_format=None,
        run_prompt_config={},
    )
    row = SimpleNamespace(id="row-1", dataset=dataset)
    column = SimpleNamespace(id="col-1")
    api_call_log_row = SimpleNamespace(
        id="log-1",
        status=APICallStatusChoices.PROCESSING.value,
    )
    created_cells = []

    def fake_create(**kwargs):
        cell = SimpleNamespace(id="cell-1", **kwargs)
        created_cells.append(cell)
        return cell

    fake_run_prompt = MagicMock()
    fake_run_prompt.litellm_response.return_value = (
        "",
        {"data": {"response": ""}, "metadata": {"usage": {"prompt_tokens": 10}}},
    )

    with (
        patch(
            "model_hub.views.run_prompt.log_and_deduct_cost_for_api_request",
            return_value=api_call_log_row,
        ),
        patch(
            "model_hub.views.run_prompt.populate_placeholders",
            return_value=[{"role": "user", "content": "hi"}],
        ),
        patch(
            "model_hub.views.run_prompt.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch("model_hub.views.run_prompt.RunPrompt", return_value=fake_run_prompt),
        patch("model_hub.views.run_prompt.Cell.objects.filter") as cell_filter,
        patch(
            "model_hub.views.run_prompt.Cell.objects.create", side_effect=fake_create
        ),
        patch.object(RunPrompts, "_should_stop", return_value=False),
        patch(
            "model_hub.views.run_prompt._persist_run_prompt_api_call_status"
        ) as persist_status,
        patch("model_hub.views.run_prompt.close_old_connections"),
    ):
        cell_filter.return_value.order_by.return_value.first.return_value = None
        runner.process_row(row, column, edit_mode=False)

    assert len(created_cells) == 1
    cell = created_cells[0]
    assert cell.status == CellStatus.ERROR.value
    assert cell.value == EMPTY_RUN_PROMPT_RESPONSE_ERROR
    assert json.loads(cell.value_infos)["reason"] == EMPTY_RUN_PROMPT_RESPONSE_ERROR
    persist_status.assert_called_once_with(
        api_call_log_row, APICallStatusChoices.ERROR.value
    )


def test_process_row_marks_non_empty_output_as_pass_and_bills_success():
    runner = RunPrompts.__new__(RunPrompts)
    runner.run_prompt_id = "rp-1"
    runner.run_token = None
    runner._fence = None
    runner._ownership_guard = None
    runner.is_editing = False
    runner.tools_config = None
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    dataset = SimpleNamespace(id="ds-1", workspace=workspace)
    runner.run_prompt_model = SimpleNamespace(
        organization=org,
        dataset=dataset,
        messages=[{"role": "user", "content": "hi"}],
        model="gpt-4o-mini",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        output_format=None,
        run_prompt_config={},
    )
    row = SimpleNamespace(id="row-1", dataset=dataset)
    column = SimpleNamespace(id="col-1")
    api_call_log_row = SimpleNamespace(
        id="log-1",
        status=APICallStatusChoices.PROCESSING.value,
    )
    created_cells = []

    def fake_create(**kwargs):
        cell = SimpleNamespace(id="cell-1", **kwargs)
        created_cells.append(cell)
        return cell

    fake_run_prompt = MagicMock()
    fake_run_prompt.litellm_response.return_value = (
        "Hello!",
        {"data": {"response": "Hello!"}, "metadata": {"usage": {"prompt_tokens": 10}}},
    )

    with (
        patch(
            "model_hub.views.run_prompt.log_and_deduct_cost_for_api_request",
            return_value=api_call_log_row,
        ),
        patch(
            "model_hub.views.run_prompt.populate_placeholders",
            return_value=[{"role": "user", "content": "hi"}],
        ),
        patch(
            "model_hub.views.run_prompt.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch("model_hub.views.run_prompt.RunPrompt", return_value=fake_run_prompt),
        patch("model_hub.views.run_prompt.Cell.objects.filter") as cell_filter,
        patch(
            "model_hub.views.run_prompt.Cell.objects.create", side_effect=fake_create
        ),
        patch.object(RunPrompts, "_should_stop", return_value=False),
        patch(
            "model_hub.views.run_prompt._persist_run_prompt_api_call_status"
        ) as persist_status,
        patch("model_hub.views.run_prompt.transaction.on_commit") as on_commit,
        patch("model_hub.views.run_prompt.close_old_connections"),
    ):
        cell_filter.return_value.order_by.return_value.first.return_value = None
        runner.process_row(row, column, edit_mode=False)

    assert len(created_cells) == 1
    cell = created_cells[0]
    assert cell.status == CellStatus.PASS.value
    assert cell.value == "Hello!"
    persist_status.assert_called_once_with(
        api_call_log_row, APICallStatusChoices.SUCCESS.value
    )
    on_commit.assert_called_once()
