"""Shadow result webhook files entries only under the organization that owns
the experiment and the result entry itself.

An entry attributed only by a bare ``experiment_id``, an entry whose org claim
or API key belongs to another organization, or an entry whose ownership is
ambiguous (a key id live in more than one org, a counter-style key id without
an org stamp, or conflicting org/key claims) is quarantined: nothing is stored
and the experiment's ``total_comparisons`` counter is left unchanged.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models import AgentccAPIKey
from agentcc.models.shadow_experiment import AgentccShadowExperiment
from agentcc.models.shadow_result import AgentccShadowResult

pytestmark = pytest.mark.django_db

WEBHOOK_URL = "/agentcc/webhook/shadow-results/"
WEBHOOK_SECRET = "test-shadow-secret"
SYNTHETIC_RESPONSE = "synthetic-shadow-response-body-987"


@pytest.fixture
def other_org():
    return Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")


@pytest.fixture
def experiment(user, organization, workspace):
    return AgentccShadowExperiment.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        name=f"shadow-exp-{uuid.uuid4().hex[:8]}",
        source_model="gpt-4o",
        shadow_model="claude-3-5-sonnet",
        shadow_provider="anthropic",
        sample_rate=1.0,
    )


def _result_entry(experiment_id, request_id="req-1", **extra):
    entry = {
        "experiment_id": str(experiment_id),
        "request_id": request_id,
        "source_model": "gpt-4o",
        "shadow_model": "claude-3-5-sonnet",
        "source_response": SYNTHETIC_RESPONSE,
        "shadow_response": "shadow-reply",
        "source_latency_ms": 120,
        "shadow_latency_ms": 140,
        "source_tokens": 50,
        "shadow_tokens": 60,
        "source_status_code": 200,
        "shadow_status_code": 200,
    }
    entry.update(extra)
    return entry


def _post_results(api_client, results):
    with patch("agentcc.views.shadow_webhook.AGENTCC_WEBHOOK_SECRET", WEBHOOK_SECRET):
        return api_client.post(
            WEBHOOK_URL,
            {"results": results},
            format="json",
            HTTP_X_WEBHOOK_SECRET=WEBHOOK_SECRET,
        )


def _conflicts(records):
    return [r for r in records if r.get("event") == "shadow_result_owner_conflict"]


@pytest.mark.integration
@pytest.mark.api
class TestShadowWebhookOrgOwnership:
    def test_bare_or_unknown_key_without_owner_is_quarantined(
        self, api_client, experiment
    ):
        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(experiment.id, request_id="bare-1"),
                    _result_entry(
                        experiment.id,
                        request_id="unknown-key-1",
                        auth_key_id="gw_unknown_key",
                    ),
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 0
        conflicts = _conflicts(records)
        assert [(c["request_id"], c["reason"]) for c in conflicts] == [
            ("bare-1", "missing_owner"),
            ("unknown-key-1", "missing_owner"),
        ]
        assert SYNTHETIC_RESPONSE not in repr(records)

    @pytest.mark.parametrize(
        "extra_fn",
        [
            lambda org: {"org_id": str(org.id)},
            lambda org: {"organization_id": str(org.id)},
            lambda org: {"key_org_id": str(org.id)},
            lambda org: {"metadata": {"org_id": str(org.id)}},
            lambda org: {"metadata": {"key_org_id": str(org.id)}},
        ],
    )
    def test_other_org_claim_is_quarantined(
        self, api_client, experiment, other_org, extra_fn
    ):
        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="other-org-1",
                        **extra_fn(other_org),
                    )
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "experiment_org_mismatch"
        assert SYNTHETIC_RESPONSE not in repr(records)

    def test_conflicting_org_claims_are_quarantined(
        self, api_client, experiment, organization, other_org
    ):
        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="conflict-top",
                        org_id=str(organization.id),
                        key_org_id=str(other_org.id),
                    ),
                    _result_entry(
                        experiment.id,
                        request_id="conflict-meta",
                        org_id=str(organization.id),
                        metadata={"org_id": str(other_org.id)},
                    ),
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 0
        assert [r["reason"] for r in _conflicts(records)] == [
            "conflicting_org_claims",
            "conflicting_org_claims",
        ]

    def test_other_org_key_is_quarantined(
        self, api_client, experiment, organization, other_org
    ):
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-key-other-org",
            name="other-org-key",
            organization=other_org,
        )

        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="other-key-bare",
                        auth_key_id="gw-key-other-org",
                    ),
                    _result_entry(
                        experiment.id,
                        request_id="other-key-other-stamp",
                        auth_key_id="gw-key-other-org",
                        org_id=str(other_org.id),
                    ),
                    _result_entry(
                        experiment.id,
                        request_id="other-key-spoofed-stamp",
                        auth_key_id="gw-key-other-org",
                        org_id=str(organization.id),
                    ),
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 0
        assert [r["reason"] for r in _conflicts(records)] == [
            "experiment_org_mismatch",
            "experiment_org_mismatch",
            "key_org_mismatch",
        ]
        assert SYNTHETIC_RESPONSE not in repr(records)

    def test_key_id_live_in_two_orgs_is_quarantined(
        self, api_client, experiment, organization, other_org
    ):
        keys = [
            AgentccAPIKey(gateway_key_id="key-shared", name="a", organization=org)
            for org in (organization, other_org)
        ]
        with patch("agentcc.views.shadow_webhook.AgentccAPIKey") as api_key_model:
            lookup = api_key_model.no_workspace_objects.filter.return_value
            lookup.select_related.return_value = keys
            with capture_logs() as records:
                response = _post_results(
                    api_client,
                    [
                        _result_entry(
                            experiment.id,
                            request_id="shared-bare",
                            auth_key_id="key-shared",
                        ),
                        _result_entry(
                            experiment.id,
                            request_id="shared-matching-stamp",
                            auth_key_id="key-shared",
                            org_id=str(organization.id),
                        ),
                    ],
                )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        assert [r["reason"] for r in _conflicts(records)] == [
            "ambiguous_key",
            "ambiguous_key",
        ]
        assert SYNTHETIC_RESPONSE not in repr(records)

    @pytest.mark.parametrize("counter_id", ["key_1", "cfg_42"])
    def test_counter_style_key_id_requires_matching_org_stamp(
        self, api_client, experiment, organization, counter_id
    ):
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id=counter_id,
            name="counter-key",
            organization=organization,
        )

        with capture_logs() as records:
            denied = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="counter-no-stamp",
                        auth_key_id=counter_id,
                    )
                ],
            )
            allowed = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="counter-with-stamp",
                        auth_key_id=counter_id,
                        org_id=str(organization.id),
                    )
                ],
            )

        assert denied.status_code == status.HTTP_200_OK, denied.json()
        assert denied.json()["result"]["ingested"] == 0
        assert allowed.status_code == status.HTTP_200_OK, allowed.json()
        assert allowed.json()["result"]["ingested"] == 1
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "key_only_counter_id"
        row = AgentccShadowResult.no_workspace_objects.get(
            request_id="counter-with-stamp"
        )
        assert row.organization_id == organization.id
        assert row.experiment_id == experiment.id

    def test_conflicting_key_ids_on_entry_are_quarantined(
        self, api_client, experiment, organization
    ):
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-rand-1",
            name="k1",
            organization=organization,
        )
        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="two-keys",
                        auth_key_id="gw-rand-1",
                        api_key_id="gw-rand-2",
                        org_id=str(organization.id),
                    )
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 0
        assert AgentccShadowResult.no_workspace_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "ambiguous_key"

    def test_matching_org_stamp_and_key_ingests_under_experiment_org(
        self, api_client, experiment, organization, workspace
    ):
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-rand-own",
            name="own-key",
            organization=organization,
        )

        response = _post_results(
            api_client,
            [
                _result_entry(
                    str(experiment.id).upper(),
                    request_id="own-1",
                    auth_key_id="gw-rand-own",
                    org_id=str(organization.id).upper(),
                    key_org_id=str(organization.id),
                )
            ],
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 1
        row = AgentccShadowResult.no_workspace_objects.get(request_id="own-1")
        assert row.organization_id == organization.id
        assert row.workspace_id == workspace.id
        assert row.experiment_id == experiment.id
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 1

    def test_unique_random_key_without_stamp_ingests_and_logs_key_only(
        self, api_client, experiment, organization
    ):
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw_rand_7f9a2b1c",
            name="random-key",
            organization=organization,
        )

        with capture_logs() as records:
            response = _post_results(
                api_client,
                [
                    _result_entry(
                        experiment.id,
                        request_id="key-only-1",
                        auth_key_id="gw_rand_7f9a2b1c",
                    )
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 1
        assert AgentccShadowResult.no_workspace_objects.filter(
            request_id="key-only-1", organization=organization, experiment=experiment
        ).exists()
        key_only_logs = [
            r for r in records if r.get("event") == "shadow_result_attributed_key_only"
        ]
        assert len(key_only_logs) == 1
        assert key_only_logs[0]["gateway_key_id"] == "gw_rand_7f9a2b1c"

    def test_mixed_batch_ingests_only_proven_owner_rows(
        self, api_client, experiment, organization, other_org
    ):
        response = _post_results(
            api_client,
            [
                _result_entry(
                    experiment.id,
                    request_id="valid-own",
                    org_id=str(organization.id),
                ),
                _result_entry(
                    experiment.id,
                    request_id="invalid-other",
                    org_id=str(other_org.id),
                ),
                _result_entry(experiment.id, request_id="invalid-bare"),
                _result_entry("not-a-uuid", request_id="invalid-exp"),
            ],
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["ingested"] == 1
        stored = list(
            AgentccShadowResult.no_workspace_objects.values_list(
                "request_id", flat=True
            )
        )
        assert stored == ["valid-own"]
        experiment.refresh_from_db()
        assert experiment.total_comparisons == 1
