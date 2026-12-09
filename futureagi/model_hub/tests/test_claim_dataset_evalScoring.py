"""Exact cross-organization refusals for the saved-evaluation Scoring editor.

The successful save and config-preservation cases already live in
``test_saved_eval_scoring_save``. Reuse its production-shaped binding and
editor payload, and the neighboring default-selection tests' second tenant.
No evaluation is run and no product behavior is replaced.
"""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from copy import deepcopy

import pytest

from model_hub.models.evals_metric import UserEvalMetric
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from model_hub.tests.test_dsx_l5_experiment_defaults import Tenant
from model_hub.tests.test_saved_eval_scoring_save import (
    _editor_request,
    _list_row,
    _save,
    _state,
    make_saved_eval,  # noqa: F401
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_external_lookups")]


@pytest.fixture
def scoring_tenants(auth_client, make_saved_eval):
    metric, versions = make_saved_eval(pinned=True)
    row = _list_row(auth_client, metric)
    # Positive control: the exact editor request is valid and really persists.
    response = _save(auth_client, metric, _editor_request(row, 0.8))
    assert response.status_code == 200, response.content
    row = _list_row(auth_client, metric)
    assert row["pass_threshold"] == 0.8
    assert row["pinned_version_id"] == str(versions[0].id)
    before = _state(metric)

    foreign = Tenant("claim-scoring-b")
    try:
        own_list = foreign.eval_list(foreign.dataset)
        assert own_list.status_code == 200, own_list.content
        assert {item["id"] for item in own_list.json()["result"]["evals"]} == {
            str(item.id) for item in foreign.evals
        }
        yield metric, row, before, foreign
    finally:
        foreign.client.stop_workspace_injection()


def _assert_no_disclosure(response, metric):
    assert response.status_code == 404, response.content
    body = response.content.decode()
    for private_value in (metric.name, str(metric.id), str(metric.template_id)):
        assert private_value not in body


def test_another_organization_cannot_list_saved_scoring(auth_client, scoring_tenants):
    metric, row, before, foreign = scoring_tenants

    response = foreign.eval_list(metric.dataset)

    _assert_no_disclosure(response, metric)
    # Restore the owner's request context before the nearest fixture's snapshot.
    assert _list_row(auth_client, metric) == row
    assert _state(metric) == before


@pytest.mark.parametrize("dataset_address", ["foreign", "own"])
def test_another_organization_cannot_change_saved_scoring(
    auth_client, scoring_tenants, dataset_address
):
    metric, row, before, foreign = scoring_tenants
    foreign_ids = [item.id for item in foreign.evals]

    def own_bindings():
        return list(
            UserEvalMetric.no_workspace_objects.filter(id__in=foreign_ids)
            .order_by("id")
            .values("id", "config", "pinned_version_id", "status", "updated_at")
        )

    own_before = deepcopy(own_bindings())
    # Also address B's legitimate dataset with A's binding id, so a dataset-only
    # guard cannot accidentally authorize a write to a foreign evaluation.
    dataset_id = (
        metric.dataset_id if dataset_address == "foreign" else foreign.dataset.id
    )
    response = foreign.client.post(
        f"/model-hub/develops/{dataset_id}/edit_and_run_user_eval/{metric.id}/",
        _editor_request(row, 0.1),
        format="json",
    )

    _assert_no_disclosure(response, metric)
    assert own_bindings() == own_before
    assert _list_row(auth_client, metric) == row
    assert _state(metric) == before
