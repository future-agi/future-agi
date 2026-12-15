"""Regression tests for personal API key dataset and experiment lifecycle cleanup.

Ensures a personal API key belonging to an org Owner/Admin/Member can delete
datasets and experiments it created, while a Viewer's personal API key is
refused (403) without widening access.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication, _is_workspace_write
from model_hub.views.develop_dataset import DeleteDatasetView
from model_hub.views.experiments import ExperimentDeleteV2View
from tfc.constants.levels import Level


class TestPersonalApiKeyDatasetAndExperimentCleanup:
    def setup_method(self):
        self.factory = APIRequestFactory()

    @pytest.mark.django_db
    def test_owner_personal_api_key_can_delete_own_dataset_and_experiment(self):
        org = SimpleNamespace(id=uuid.uuid4())
        user = SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            is_authenticated=True,
            organization=org,
        )
        personal_key = SimpleNamespace(type="personal", id=uuid.uuid4())
        ds_id = uuid.uuid4()
        exp_id = uuid.uuid4()

        # 1. Experiment delete with personal API key
        exp_req = self.factory.delete(
            "/model-hub/experiments/v2/delete/",
            {"experiment_ids": [str(exp_id)]},
            format="json",
        )
        force_authenticate(exp_req, user=user)
        exp_req.organization = org
        exp_req.org_api_key = personal_key

        fake_exp = SimpleNamespace(id=exp_id)
        fake_exp_qs = MagicMock()
        fake_exp_qs.filter.return_value = fake_exp_qs
        fake_exp_qs.exists.return_value = True
        fake_exp_qs.__iter__.return_value = iter([fake_exp])
        fake_exp_qs.update.return_value = 1

        fake_edt_qs = MagicMock()
        fake_edt_qs.order_by.return_value = []

        with (
            patch(
                "model_hub.views.experiments._scoped_experiment_queryset",
                return_value=fake_exp_qs,
            ),
            patch(
                "tfc.temporal.experiments.cancel_experiment_workflow",
                return_value=None,
            ),
            patch(
                "model_hub.views.experiments._delete_base_eval_columns",
                return_value=None,
            ),
            patch(
                "model_hub.views.experiments.ExperimentDatasetTable.objects.filter",
                return_value=fake_edt_qs,
            ),
        ):
            exp_resp = ExperimentDeleteV2View.as_view()(exp_req)
        assert exp_resp.status_code == 200, exp_resp.data

        # 2. Dataset delete with the same personal API key
        ds_req = self.factory.delete(
            "/model-hub/develops/delete_dataset/",
            {"dataset_ids": [str(ds_id)]},
            format="json",
        )
        force_authenticate(ds_req, user=user)
        ds_req.organization = org
        ds_req.org_api_key = personal_key

        fake_ds = SimpleNamespace(id=ds_id)
        fake_ds_qs = MagicMock()
        fake_ds_qs.filter.return_value = fake_ds_qs
        fake_ds_qs.order_by.return_value = [fake_ds]
        fake_exp_count_qs = MagicMock()
        fake_exp_count_qs.count.return_value = 0
        fake_ds_update_qs = MagicMock()
        fake_ds_update_qs.update.return_value = 1

        with (
            patch(
                "model_hub.views.develop_dataset.Dataset.objects.select_for_update",
                return_value=fake_ds_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.without_quick_tests",
                return_value=fake_exp_count_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Dataset.all_objects.filter",
                return_value=fake_ds_update_qs,
            ),
        ):
            ds_resp = DeleteDatasetView.as_view()(ds_req)
        assert ds_resp.status_code == 200, ds_resp.data

    @pytest.mark.parametrize(
        "path",
        [
            "/model-hub/develops/delete_dataset/",
            "/model-hub/experiments/v2/delete/",
        ],
    )
    def test_viewer_personal_api_key_cannot_delete_dataset_or_experiment(self, path):
        """Workspace/org Viewer personal API keys remain read-only on DELETE."""
        auth = APIKeyAuthentication()
        user = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4(), is_authenticated=True)
        org = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())
        ws = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4(), organization_id=org.id)
        req = self.factory.delete(path, {}, format="json")
        req.org_api_key = SimpleNamespace(type="personal", id=uuid.uuid4())

        # Both delete routes are treated as workspace writes (not exempt).
        assert _is_workspace_write(req) is True

        user.get_membership = lambda _org: SimpleNamespace(level_or_legacy=Level.VIEWER)
        with (
            patch.object(auth, "_resolve_organization", return_value=org),
            patch.object(auth, "_get_requested_workspace", return_value=ws),
            patch.object(
                auth, "_key_workspace_permissions", return_value=(Level.VIEWER, False)
            ),
            pytest.raises(PermissionDenied) as exc_info,
        ):
            auth._set_workspace_context(req, user)
        assert exc_info.value.status_code == 403
