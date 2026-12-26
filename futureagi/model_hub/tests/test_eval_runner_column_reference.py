"""A mapped column can be named by its id or by its name: a name such as "input" is looked up
by name instead of failing the eval on the id lookup."""

import uuid
from unittest.mock import patch

import pytest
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


def test_duplicate_column_name_selects_earliest_deterministically():
    from unittest.mock import MagicMock

    earliest = object()
    qs = MagicMock()
    qs.order_by.return_value.first.return_value = earliest

    with (
        patch.object(
            eval_runner.Column.objects,
            "get",
            side_effect=eval_runner.Column.MultipleObjectsReturned,
        ),
        patch.object(eval_runner.Column.objects, "filter", return_value=qs) as filt,
    ):
        assert eval_runner._resolve_column_reference("input", "dataset-1") is earliest

    filt.assert_called_once_with(name="input", dataset_id="dataset-1")
    qs.order_by.assert_called_once_with("created_at", "id")


@pytest.mark.django_db
def test_duplicate_column_names_in_dataset_resolve_without_error():
    from accounts.models import Organization, User
    from accounts.models.workspace import Workspace
    from model_hub.models.choices import DataTypeChoices, SourceChoices
    from model_hub.models.develop_dataset import Column, Dataset

    org = Organization.objects.create(name="Dup Col Org")
    user = User.objects.create_user(
        email="dup-col@example.com",
        password="test-password-123!",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="Dup Col WS", organization=org, is_default=True, created_by=user
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Dup Col Dataset", organization=org, workspace=ws, user=user
    )
    first = Column.no_workspace_objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Column.no_workspace_objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )

    resolved = eval_runner._resolve_column_reference("input", dataset.id)
    assert resolved is not None
    assert resolved.id == first.id
