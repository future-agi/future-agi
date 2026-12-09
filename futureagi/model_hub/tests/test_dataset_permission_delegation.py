"""Internal evaluation handoffs keep the dataset permission boundary intact."""

from uuid import uuid4

import pytest
from django.urls import path
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from model_hub.models.experiments import ExperimentsTable
from model_hub.services.dataset_permissions import secure_dataset_routes
from model_hub.tests.test_dataset_share import dataset as dataset
from model_hub.tests.test_dataset_share import member as member
from model_hub.tests.test_dataset_share import put_access
from tfc.middleware.workspace_context import workspace_context

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("invocation", ["direct", "stale", "dispatch"])
@pytest.mark.parametrize("level, status", [("edit_run", 200), ("edit", 403)])
def test_delegated_handler_checks_the_invoked_experiment(
    auth_client,
    dataset,
    member,
    workspace,
    invocation,
    level,
    status,
):
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Stored evaluation",
        dataset=dataset,
        user=dataset.user,
    )
    handled = []

    class StoredEvaluationView(APIView):
        dataset_permissions = {"post": "run"}

        def post(self, request, experiment_id):
            handled.append(experiment_id)
            return Response({"experiment_id": str(experiment_id)})

    route = path("internal-run/", StoredEvaluationView.as_view())
    secure_dataset_routes([route])
    raw = APIRequestFactory().post("/internal-run/", {}, format="json")
    raw.organization = dataset.organization
    raw.workspace = workspace
    force_authenticate(raw, user=member)
    with workspace_context(workspace):
        if invocation == "dispatch":
            response = route.callback(raw, experiment_id=experiment.pk)
        else:
            view = StoredEvaluationView()
            if invocation == "stale":
                # An earlier call's ids must not replace this invocation's ids.
                view.kwargs = {"experiment_id": uuid4()}
            else:
                assert hasattr(view, "kwargs") is False
            request = view.initialize_request(raw)
            response = view.post(request, experiment_id=experiment.pk)

    assert response.status_code == status
    if status == 200:
        assert response.data == {"experiment_id": str(experiment.pk)}
        assert handled == [experiment.pk]
    else:
        assert response.data["missing_permission"] == "run"
        assert response.data["dataset_id"] == str(dataset.pk)
        assert handled == []
