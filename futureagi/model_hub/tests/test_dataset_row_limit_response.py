"""A dataset row-limit refusal is a 403 plan limit, not a 429 rate limit (OME-1623)."""

import ast
from pathlib import Path

from rest_framework import status

from model_hub.views.utils.dataset_limit import (
    DEFAULT_ROW_LIMIT_MESSAGE,
    PLAN_LIMIT_CODE,
    dataset_row_limit_reached_response,
)

ROW_LIMIT_MESSAGE = (
    "Row limit reached. Please upgrade to a higher tier to avail more rows."
)


def test_row_limit_answers_403_plan_limit():
    response = dataset_row_limit_reached_response(ROW_LIMIT_MESSAGE)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == PLAN_LIMIT_CODE == "plan_limit"
    assert response.data["message"] == ROW_LIMIT_MESSAGE
    assert "few minutes" not in response.data["message"]


def test_row_limit_without_ee_message_still_explains_the_limit():
    # OSS builds have no ee ROW_LIMIT_REACHED_MESSAGE (it imports as None).
    response = dataset_row_limit_reached_response(None)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["message"] == DEFAULT_ROW_LIMIT_MESSAGE


def test_no_view_answers_the_row_limit_with_a_rate_limit():
    views = Path(__file__).resolve().parents[1] / "views"
    offenders = []
    for path in views.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "too_many_requests"
                and any(
                    isinstance(arg, ast.Name) and arg.id == "ROW_LIMIT_REACHED_MESSAGE"
                    for arg in node.args
                )
            ):
                offenders.append(f"{path.relative_to(views)}:{node.lineno}")
    assert offenders == []
