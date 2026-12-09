"""A mapped column can be named by its id or by its name: a name such as "input" is looked up
by name instead of failing the eval on the id lookup."""

import uuid
from unittest.mock import patch

from django.core.exceptions import ValidationError

from model_hub.views import eval_runner


def test_a_column_mapped_by_name_is_found_by_name():
    found = object()
    with patch.object(eval_runner.Column.objects, "get", return_value=found) as get:
        assert eval_runner._resolve_column_reference("input", "dataset-1") is found
    get.assert_called_once_with(name="input", dataset_id="dataset-1")


def test_a_column_mapped_by_id_is_still_found_by_id():
    column_id = str(uuid.uuid4())
    found = object()
    with patch.object(eval_runner.Column.objects, "get", return_value=found) as get:
        assert eval_runner._resolve_column_reference(column_id, "dataset-1") is found
    get.assert_called_once_with(id=column_id, dataset_id="dataset-1")


def test_an_id_lookup_that_fails_validation_falls_back_to_the_name():
    def lookup(**fields):
        if "id" in fields:
            raise ValidationError("not a valid UUID")
        return "by-name"

    with (
        patch.object(eval_runner, "is_uuid", return_value=True),
        patch.object(eval_runner.Column.objects, "get", side_effect=lookup),
    ):
        assert eval_runner._resolve_column_reference("input", "dataset-1") == "by-name"


def test_an_unknown_name_resolves_to_none_for_the_caller_to_report():
    with patch.object(
        eval_runner.Column.objects, "get", side_effect=eval_runner.Column.DoesNotExist
    ):
        assert eval_runner._resolve_column_reference("missing", "dataset-1") is None
