"""Bulk sync positive membership, cache unknown state, and shared budget fairness."""

import time
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.config_push import (
    _LAST_BULK_SYNC_KEY,
    BULK_BUDGET_GROWTH_ERROR,
    GATEWAY_SYNC_WARNING,
    bulk_entry_size,
    clear_last_bulk_sync,
    last_bulk_served_sizes,
    measure_org_payload,
    org_in_last_bulk,
    org_left_out_of_last_bulk,
    push_org_config,
    remember_last_bulk_sync,
    rendered_org_payload,
)
from integrations.services.credentials import CredentialManager

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
BULK_URL = "/agentcc/org-configs/bulk/"
ORG_CONFIGS_URL = "/agentcc/org-configs/"
CREDENTIALS_URL = "/agentcc/provider-credentials/"
CLIENT = "agentcc.services.config_push.get_gateway_client"
PUSH_BUDGET = "agentcc.services.config_push.BULK_RESULT_MAX_BYTES"
BULK_BUDGET = "agentcc.views.org_config_bulk.BULK_RESULT_MAX_BYTES"
SAVED_URL = "https://api.provider.example/v1"


@pytest.fixture(autouse=True)
def _clean_bulk_record():
    clear_last_bulk_sync()
    yield
    clear_last_bulk_sync()


def _bulk_get():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        return client.get(BULK_URL)


def _active_config(org, version=1, **overrides):
    defaults = {
        "organization": org,
        "version": version,
        "is_active": True,
    }
    defaults.update(overrides)
    return AgentccOrgConfig.no_workspace_objects.create(**defaults)


def _locmem_cache():
    return {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"bulk-fairness-{uuid.uuid4()}",
        }
    }


def _model_map(prefix: str, count: int) -> dict[str, str]:
    return {f"{prefix}{i:02d}": f"target-{i:02d}" for i in range(count)}


def _credential(org, provider_name="custom", models=None):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=org,
        provider_name=provider_name,
        display_name=provider_name.title(),
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "sk-synthetic-fairness-key"}
        ),
        base_url=SAVED_URL,
        api_format="openai",
        models_list=["model-a"] if models is None else models,
    )


@pytest.mark.unit
@pytest.mark.django_db
@patch("agentcc.services.config_push._load_routing_policies", return_value=[])
@patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
@patch("agentcc.services.config_push._assemble_providers", return_value={})
class TestLastBulkSyncTruthfulness:
    def test_cache_miss_is_unknown_and_push_reports_synced(
        self, _providers, _policies, _routing
    ):
        org_id = str(uuid.uuid4())
        config = AgentccOrgConfig(organization_id=org_id, version=1)

        with override_settings(CACHES=_locmem_cache()), patch(CLIENT) as client:
            assert org_in_last_bulk(org_id) is None
            assert org_left_out_of_last_bulk(org_id) is False
            assert push_org_config(org_id, config) is True
            assert push_org_config(org_id, config, replica_only=True) is True

        assert client.return_value.set_org_config.call_count == 2

    def test_a_replica_that_keeps_a_newer_config_serves_the_playground_only(
        self, _providers, _policies, _routing
    ):
        org_id = str(uuid.uuid4())
        config = AgentccOrgConfig(organization_id=org_id, version=1)

        with override_settings(CACHES=_locmem_cache()), patch(CLIENT) as client:
            client.return_value.set_org_config.return_value = {"applied": False}
            assert push_org_config(org_id, config) is False
            assert push_org_config(org_id, config, replica_only=True) is True

    def test_one_hour_expiry_drops_a_left_out_record(
        self, _providers, _policies, _routing
    ):
        org_id = str(uuid.uuid4())
        config = AgentccOrgConfig(organization_id=org_id, version=1)
        start = time.time()

        with override_settings(CACHES=_locmem_cache()), patch(CLIENT):
            with patch("time.time", return_value=start):
                assert remember_last_bulk_sync([], [org_id])
                assert org_in_last_bulk(org_id) is False
                assert push_org_config(org_id, config) is False

            with patch("time.time", return_value=start + 3599):
                assert org_left_out_of_last_bulk(org_id) is True
                assert push_org_config(org_id, config) is False

            with patch("time.time", return_value=start + 3601):
                assert org_in_last_bulk(org_id) is None
                assert push_org_config(org_id, config) is True

    def test_cache_failure_is_unknown_and_push_reports_synced(
        self, _providers, _policies, _routing
    ):
        org_id = str(uuid.uuid4())
        config = AgentccOrgConfig(organization_id=org_id, version=1)

        with (
            patch(CLIENT),
            patch(
                "agentcc.services.config_push.cache.get",
                side_effect=RuntimeError("cache down"),
            ),
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            assert org_in_last_bulk(org_id) is None
            push_logger.warning.assert_called_once_with(
                "org_config_bulk_record_failed", error_type="RuntimeError"
            )
            push_logger.warning.reset_mock()

            assert push_org_config(org_id, config) is True
            push_logger.warning.assert_called_once_with(
                "org_config_bulk_record_failed", error_type="RuntimeError"
            )

    @pytest.mark.parametrize(
        "corrupt_value",
        [
            "not-a-dict",
            {"served": [123], "unbuilt": []},
            {"served": ["org-a"], "unbuilt": [], "org_sizes": {"org-a": True}},
            {"served": ["org-a"], "unbuilt": [], "org_sizes": {"org-a": -1}},
        ],
    )
    def test_malformed_cache_record_is_unknown_and_synced(
        self, _providers, _policies, _routing, corrupt_value
    ):
        org_id = "org-a"
        config = AgentccOrgConfig(organization_id=org_id, version=1)

        with override_settings(CACHES=_locmem_cache()), patch(CLIENT):
            cache.set(_LAST_BULK_SYNC_KEY, corrupt_value, 60)
            assert org_in_last_bulk(org_id) is None
            assert push_org_config(org_id, config) is True

    def test_push_reports_not_synced_for_orgs_left_out_or_over_budget(
        self, _providers, _policies, _routing
    ):
        served_id = str(uuid.uuid4())
        omitted_id = str(uuid.uuid4())
        newcomer_id = str(uuid.uuid4())
        peer_id = str(uuid.uuid4())

        served_cfg = AgentccOrgConfig(organization_id=served_id, version=1)
        omitted_cfg = AgentccOrgConfig(organization_id=omitted_id, version=1)
        newcomer_cfg = AgentccOrgConfig(organization_id=newcomer_id, version=1)

        with override_settings(CACHES=_locmem_cache()), patch(CLIENT):
            remember_last_bulk_sync(
                [served_id, peer_id],
                [omitted_id],
                org_sizes={served_id: 200, peer_id: 400, omitted_id: 200},
            )

            assert org_in_last_bulk(served_id) is True
            assert org_in_last_bulk(omitted_id) is False
            assert org_in_last_bulk(newcomer_id) is False

            assert push_org_config(served_id, served_cfg) is True
            assert push_org_config(omitted_id, omitted_cfg) is False
            # Not seen by the last sync yet: the next sync serves it, since
            # it fits next to the orgs that sync served.
            assert push_org_config(newcomer_id, newcomer_cfg) is True

            # A served org, or one not seen yet, reports not synced once its
            # rendered payload no longer fits next to the other served orgs
            # in the shared budget.
            with patch(PUSH_BUDGET, 410):
                assert push_org_config(served_id, served_cfg) is False
                assert push_org_config(newcomer_id, newcomer_cfg) is False


@pytest.mark.integration
@pytest.mark.api
class TestBulkSyncIncumbentFairness:
    def test_smaller_newcomers_cannot_evict_a_larger_served_org(self, db):
        incumbent = Organization.objects.create(name="Bulk Incumbent Org")
        incumbent_cfg = _active_config(incumbent, model_map=_model_map("inc", 30))

        first = _bulk_get()
        assert first.status_code == status.HTTP_200_OK
        first_body = first.json()
        incumbent_id = str(incumbent.id)
        assert incumbent_id in first_body["result"]
        incumbent_size = bulk_entry_size(
            incumbent_id, len(rendered_org_payload(first_body["result"][incumbent_id]))
        )

        small_a = Organization.objects.create(name="Bulk Small Newcomer A")
        small_b = Organization.objects.create(name="Bulk Small Newcomer B")
        small_a_cfg = _active_config(small_a)
        _active_config(small_b)

        # Measure one newcomer's entry size without altering the cached bulk snapshot.
        _, sizes_before = last_bulk_served_sizes()
        assert sizes_before[incumbent_id] == incumbent_size
        small_rendered, err = measure_org_payload(small_a.id)
        assert err is None and small_rendered is not None
        small_a_size = bulk_entry_size(small_a.id, small_rendered)
        assert small_a_size < incumbent_size

        # Tight budget: fits the incumbent alone, whereas smallest-first would
        # pack the smaller newcomer(s) first and crowd the incumbent out.
        budget = incumbent_size + 10
        assert incumbent_size + small_a_size > budget
        with patch(BULK_BUDGET, budget):
            second = _bulk_get()

        assert second.status_code == status.HTTP_200_OK
        second_body = second.json()
        assert list(second_body["result"]) == [incumbent_id]
        assert second_body["unbuilt_org_ids"] == sorted(
            [str(small_a.id), str(small_b.id)]
        )
        assert org_in_last_bulk(incumbent.id) is True
        assert org_in_last_bulk(small_a.id) is False
        assert org_in_last_bulk(small_b.id) is False

        with patch(CLIENT), patch(PUSH_BUDGET, budget):
            assert push_org_config(incumbent_id, incumbent_cfg) is True
            assert push_org_config(str(small_a.id), small_a_cfg) is False

    def test_growing_incumbent_cannot_evict_unchanged_larger_incumbent(self, db):
        large = Organization.objects.create(name="Bulk Large Incumbent")
        small = Organization.objects.create(name="Bulk Small Incumbent")
        _active_config(large, model_map=_model_map("lg", 40))
        small_cfg = _active_config(small, model_map=_model_map("sm", 2))

        first = _bulk_get()
        assert first.status_code == status.HTTP_200_OK
        served, sizes = last_bulk_served_sizes()
        large_id = str(large.id)
        small_id = str(small.id)
        assert served == {large_id, small_id}
        large_size = sizes[large_id]

        # Grow the smaller org directly so it is still smaller than large, yet
        # large + grown_small exceeds the tight budget below.
        small_cfg.model_map = _model_map("sm", 20)
        small_cfg.save(update_fields=["model_map"])
        grown_rendered, err = measure_org_payload(small.id)
        assert err is None and grown_rendered is not None
        grown_small_size = bulk_entry_size(small_id, grown_rendered)
        assert grown_small_size < large_size

        budget = large_size + 50
        assert large_size + grown_small_size > budget
        with patch(BULK_BUDGET, budget):
            second = _bulk_get()

        assert second.status_code == status.HTTP_200_OK
        body = second.json()
        assert list(body["result"]) == [large_id]
        assert body["unbuilt_org_ids"] == [small_id]
        assert org_in_last_bulk(large.id) is True
        assert org_in_last_bulk(small.id) is False

    def test_growing_incumbent_retains_priority_over_smaller_newcomer(self, db):
        peer = Organization.objects.create(name="Bulk Peer Org")
        incumbent = Organization.objects.create(name="Bulk Growing Incumbent")
        _active_config(peer, model_map=_model_map("pr", 20))
        inc_cfg = _active_config(incumbent, model_map=_model_map("in", 10))

        first = _bulk_get()
        assert first.status_code == status.HTTP_200_OK
        _, sizes = last_bulk_served_sizes()
        peer_id = str(peer.id)
        inc_id = str(incumbent.id)

        # Incumbent grows modestly while a smaller newcomer appears.
        inc_cfg.model_map = _model_map("in", 14)
        inc_cfg.save(update_fields=["model_map"])
        newcomer = Organization.objects.create(name="Bulk Smaller Newcomer")
        _active_config(newcomer)

        inc_rendered, err = measure_org_payload(incumbent.id)
        assert err is None and inc_rendered is not None
        new_inc_size = bulk_entry_size(inc_id, inc_rendered)
        newcomer_rendered, err = measure_org_payload(newcomer.id)
        assert err is None and newcomer_rendered is not None
        newcomer_size = bulk_entry_size(newcomer.id, newcomer_rendered)
        assert newcomer_size < new_inc_size

        # Budget fits peer + grown incumbent (or peer + newcomer), not all three.
        budget = sizes[peer_id] + new_inc_size + 10
        assert sizes[peer_id] + new_inc_size + newcomer_size > budget
        with patch(BULK_BUDGET, budget):
            second = _bulk_get()

        assert second.status_code == status.HTTP_200_OK
        body = second.json()
        assert set(body["result"]) == {peer_id, inc_id}
        assert body["unbuilt_org_ids"] == [str(newcomer.id)]


@pytest.mark.integration
@pytest.mark.api
class TestWriteTimeSharedBudgetFairness:
    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    def test_org_config_create_refuses_growth_over_budget_and_allows_shrink(
        self, auth_client, organization
    ):
        peer = Organization.objects.create(name="Budget Peer Org")
        _active_config(peer, model_map=_model_map("peer", 15))
        with patch(CLIENT):
            initial = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": _model_map("org", 20)},
                format="json",
            )
        assert initial.status_code == status.HTTP_200_OK, initial.json()

        assert _bulk_get().status_code == status.HTTP_200_OK
        _, sizes = last_bulk_served_sizes()
        peer_size = sizes[str(peer.id)]
        org_size = sizes[str(organization.id)]

        with patch(CLIENT) as client, patch(PUSH_BUDGET, peer_size + org_size + 20):
            grown = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": _model_map("org", 40)},
                format="json",
            )

        assert grown.status_code == status.HTTP_400_BAD_REQUEST, grown.json()
        assert grown.json()["message"] == BULK_BUDGET_GROWTH_ERROR
        client.return_value.set_org_config.assert_not_called()
        count = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).count()
        assert count == 1

        # Already over budget: shrinking is always permitted, reporting synced
        # only once the config fits back inside the shared budget.
        over_budget = peer_size + org_size - 200
        with patch(CLIENT), patch(PUSH_BUDGET, over_budget):
            partial_shrink = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": _model_map("org", 15)},
                format="json",
            )
            full_shrink = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": {}},
                format="json",
            )

        assert partial_shrink.status_code == status.HTTP_200_OK, partial_shrink.json()
        partial_result = partial_shrink.json()["result"]
        assert partial_result["gateway_synced"] is False
        assert partial_result["gateway_warning"] == GATEWAY_SYNC_WARNING

        assert full_shrink.status_code == status.HTTP_200_OK, full_shrink.json()
        full_result = full_shrink.json()["result"]
        assert full_result["gateway_synced"] is True
        assert "gateway_warning" not in full_result

    def test_newcomer_org_config_write_refused_when_shared_budget_is_full(
        self, auth_client, organization
    ):
        peer = Organization.objects.create(name="Budget Full Peer Org")
        _active_config(peer, model_map=_model_map("peer", 15))

        assert _bulk_get().status_code == status.HTTP_200_OK
        _, sizes = last_bulk_served_sizes()
        peer_size = sizes[str(peer.id)]

        with patch(CLIENT) as client, patch(PUSH_BUDGET, peer_size + 20):
            response = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": _model_map("new", 5)},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["message"] == BULK_BUDGET_GROWTH_ERROR
        client.return_value.set_org_config.assert_not_called()
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()

    def test_first_org_config_save_before_the_next_sync_reports_synced(
        self, auth_client, organization
    ):
        # The last bulk sync ran before this org had a config, so it served
        # only the peer. The org's first save fits the shared budget, and the
        # next sync serves it.
        peer = Organization.objects.create(name="First Save Peer Org")
        _active_config(peer, model_map=_model_map("peer", 2))
        assert _bulk_get().status_code == status.HTTP_200_OK
        assert org_in_last_bulk(organization.id) is False
        assert org_left_out_of_last_bulk(organization.id) is False

        with patch(CLIENT) as client:
            response = auth_client.post(
                ORG_CONFIGS_URL,
                {"model_map": _model_map("first", 2)},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is True
        assert "gateway_warning" not in result
        client.return_value.set_org_config.assert_called_once()

    def test_provider_write_refuses_growth_over_budget_but_allows_rotate_and_shrink(
        self, auth_client, organization
    ):
        peer = Organization.objects.create(name="Provider Budget Peer Org")
        _active_config(peer, model_map=_model_map("peer", 15))
        _active_config(organization)
        initial_models = [f"model-{i:03d}" for i in range(20)]
        cred = _credential(organization, provider_name="custom", models=initial_models)

        assert _bulk_get().status_code == status.HTTP_200_OK
        _, sizes = last_bulk_served_sizes()
        peer_size = sizes[str(peer.id)]
        org_size = sizes[str(organization.id)]

        tight_budget = peer_size + org_size + 10
        with patch(CLIENT) as client, patch(PUSH_BUDGET, tight_budget):
            created = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "extra",
                    "credentials": {"api_key": "sk-synthetic-extra-key"},
                    "base_url": SAVED_URL,
                    "models_list": ["model-extra"],
                },
                format="json",
            )
            expanded = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": [f"model-{i:03d}" for i in range(40)]},
                format="json",
            )

        assert created.status_code == status.HTTP_400_BAD_REQUEST, created.json()
        assert created.json()["message"] == BULK_BUDGET_GROWTH_ERROR
        assert expanded.status_code == status.HTTP_400_BAD_REQUEST, expanded.json()
        assert expanded.json()["message"] == BULK_BUDGET_GROWTH_ERROR
        client.return_value.set_org_config.assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization, provider_name="extra"
        ).exists()
        cred.refresh_from_db()
        assert cred.models_list == initial_models

        over_budget = peer_size + org_size - 10
        longer_key = f"sk-synthetic-rotated-{'x' * 64}"
        with patch(CLIENT) as client, patch(PUSH_BUDGET, over_budget):
            rotated = auth_client.post(
                f"{CREDENTIALS_URL}{cred.id}/rotate/",
                {"credentials": {"api_key": longer_key}},
                format="json",
            )
            shrunk = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": []},
                format="json",
            )

        assert rotated.status_code == status.HTTP_200_OK, rotated.json()
        rotated_result = rotated.json()["result"]
        assert rotated_result["gateway_synced"] is False
        assert rotated_result["gateway_warning"] == GATEWAY_SYNC_WARNING

        assert shrunk.status_code == status.HTTP_200_OK, shrunk.json()
        shrunk_result = shrunk.json()["result"]
        assert shrunk_result["gateway_synced"] is True
        assert "gateway_warning" not in shrunk_result
        cred.refresh_from_db()
        assert cred.models_list == []
        assert client.return_value.set_org_config.call_count == 2
