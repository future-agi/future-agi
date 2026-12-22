"""Tests for request-organization resolution in dataset and dynamic-column views."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.views import develop_dataset, dynamic_columns
from model_hub.views.datasets.add_rows import (
    existing_dataset as add_existing,
)
from model_hub.views.datasets.add_rows import (
    huggingface as add_hf,
)
from model_hub.views.datasets.add_rows import (
    synthetic as add_syn,
)
from model_hub.views.datasets.create import (
    dataset_from_experiment as create_exp,
)
from model_hub.views.datasets.create import (
    empty_dataset as create_empty,
)
from model_hub.views.datasets.create import (
    file_upload as create_upload,
)
from model_hub.views.datasets.create import (
    huggingface as create_hf,
)
from model_hub.views.datasets.create import (
    synthetic as create_syn,
)


def _unbound_request(**extra):
    base = {
        "workspace": None,
        "user": SimpleNamespace(
            is_authenticated=True,
            organization=SimpleNamespace(id="legacy-user-org"),
        ),
    }
    base.update(extra)
    return SimpleNamespace(**base)


def _bound_request(org, **extra):
    return _unbound_request(organization=org, **extra)


@pytest.mark.parametrize(
    "module",
    [
        add_existing,
        add_hf,
        add_syn,
        create_exp,
        create_upload,
        create_syn,
        dynamic_columns,
        develop_dataset,
    ],
)
def test_request_organization_helper_refuses_unbound_and_accepts_bound(module):
    bound_org = SimpleNamespace(id="bound-org")
    scoped_org = SimpleNamespace(id="scoped-org")

    assert module._request_organization(_unbound_request()) is None
    assert module._request_organization(_unbound_request(organization=None)) is None
    assert module._request_organization(_bound_request(bound_org)) is bound_org
    assert (
        module._request_organization(
            _unbound_request(_authenticated_request_scope=(scoped_org, None))
        )
        is scoped_org
    )


@pytest.mark.parametrize(
    "module",
    [add_existing, add_hf, add_syn, create_upload, create_syn],
)
def test_dataset_queryset_helpers_return_empty_when_request_org_missing(module):
    with patch.object(module.Dataset.objects, "none", return_value="EMPTY_DS"):
        assert module._request_dataset_queryset(_unbound_request()) == "EMPTY_DS"


def test_experiment_dataset_queryset_returns_empty_when_request_org_missing():
    with patch.object(
        create_exp.ExperimentDatasetTable.objects, "none", return_value="EMPTY_EXP"
    ):
        assert (
            create_exp._request_experiment_dataset_queryset(_unbound_request())
            == "EMPTY_EXP"
        )


def test_empty_dataset_view_refuses_unbound_and_validates_bound_org():
    view = create_empty.CreateEmptyDatasetView()
    fn = getattr(view.post, "__wrapped__", view.post)
    unbound = _unbound_request(
        validated_data={
            "new_dataset_name": "ds-1",
            "model_type": "generative_llm",
        }
    )
    resp_refused = fn(view, unbound)
    assert resp_refused.status_code == 403

    bound_org = SimpleNamespace(id="bound-org")
    bound = _bound_request(
        bound_org,
        validated_data={
            "new_dataset_name": "ds-1",
            "model_type": "generative_llm",
        },
    )
    with patch.object(
        create_empty,
        "validate_dataset_name_unique",
        side_effect=ValueError("stop-after-org-check"),
    ) as mock_validate:
        fn(view, bound)
    mock_validate.assert_called_once_with("ds-1", bound_org)


def test_dataset_from_experiment_view_refuses_unbound_request():
    view = create_exp.CreateDatasetFromExpView()
    fn = getattr(view.post, "__wrapped__", view.post)
    unbound = _unbound_request(
        validated_data={
            "experiment_dataset_id": "exp-1",
            "name": "ds-from-exp",
        }
    )
    resp = fn(view, unbound, "exp-1")
    assert resp.status_code == 403


def test_huggingface_create_views_refuse_unbound_and_accept_bound_org():
    config_view = create_hf.GetHuggingFaceDatasetConfigView()
    config_view.request = _unbound_request(validated_data={"dataset_path": "org/ds"})
    fn_cfg = getattr(config_view.post, "__wrapped__", config_view.post)
    assert fn_cfg(config_view, config_view.request).status_code == 403

    create_view = create_hf.CreateDatasetFromHuggingFaceView()
    fn_create = getattr(create_view.post, "__wrapped__", create_view.post)
    unbound = _unbound_request(
        validated_data={
            "name": "hf-ds",
            "huggingface_dataset_name": "org/ds",
        }
    )
    assert fn_create(create_view, unbound).status_code == 403

    bound_org = SimpleNamespace(id="bound-org")
    bound = _bound_request(
        bound_org,
        validated_data={
            "name": "hf-ds",
            "huggingface_dataset_name": "org/ds",
        },
    )
    with patch(
        "model_hub.validators.dataset_validators.validate_dataset_name_unique",
        side_effect=ValueError("stop-after-org-check"),
    ) as mock_validate:
        fn_create(create_view, bound)
    mock_validate.assert_called_once_with("hf-ds", bound_org)


def test_synthetic_create_view_refuses_unbound_request():
    view = create_syn.CreateSyntheticDataset()
    fn = getattr(view.post, "__wrapped__", view.post)
    unbound = _unbound_request(validated_data={"dataset": {"name": "syn-ds"}})
    resp = fn(view, unbound)
    assert resp.status_code == 403
