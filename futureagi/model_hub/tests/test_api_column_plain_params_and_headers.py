"""Regression tests for plain string params/headers in AddApiColumnView."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.views.dynamic_columns import AddApiColumnView


@pytest.mark.unit
def test_make_api_call_accepts_plain_string_params_and_headers():
    view = AddApiColumnView()
    cell = SimpleNamespace(row=None)
    config = {
        "method": "GET",
        "url": "https://api.example.com/v1/items",
        "params": {
            "q": "plain-query",
            "typed": {"type": "PlainText", "value": "typed-val"},
        },
        "headers": {
            "X-Custom": "plain-header",
            "Accept": {"type": "PlainText", "value": "application/json"},
        },
        "output_type": "string",
    }

    fake_response = MagicMock(status_code=200)
    with (
        patch(
            "model_hub.views.dynamic_columns.send_api_request",
            return_value=fake_response,
        ) as mock_send,
        patch(
            "model_hub.views.dynamic_columns.response_text",
            return_value="ok",
        ),
    ):
        value, meta = view._make_api_call(cell, config)

    assert value == "ok"
    assert meta == {"response_status": 200}
    mock_send.assert_called_once_with(
        method="GET",
        url="https://api.example.com/v1/items",
        params={"q": "plain-query", "typed": "typed-val"},
        headers={"X-Custom": "plain-header", "Accept": "application/json"},
        body={},
    )


@pytest.mark.unit
def test_make_api_call_substitutes_template_in_plain_string_param_and_header():
    view = AddApiColumnView()
    row = SimpleNamespace(id="row-1")
    cell = SimpleNamespace(row=row)
    config = {
        "method": "GET",
        "url": "https://api.example.com/v1/items",
        "params": {"q": "hello {{name}}"},
        "headers": {"X-User": "user-{{name}}"},
        "output_type": "string",
    }

    fake_response = MagicMock(status_code=200)
    with (
        patch.object(
            view,
            "_replace_variables",
            side_effect=lambda raw, _row: raw.replace("{{name}}", "alice"),
        ),
        patch(
            "model_hub.views.dynamic_columns.send_api_request",
            return_value=fake_response,
        ) as mock_send,
        patch(
            "model_hub.views.dynamic_columns.response_text",
            return_value="ok",
        ),
    ):
        value, meta = view._make_api_call(cell, config)

    assert value == "ok"
    assert meta == {"response_status": 200}
    mock_send.assert_called_once_with(
        method="GET",
        url="https://api.example.com/v1/items",
        params={"q": "hello alice"},
        headers={"X-User": "user-alice"},
        body={},
    )
