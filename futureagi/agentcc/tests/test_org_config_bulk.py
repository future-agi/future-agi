"""Bulk org-config sync endpoint: admin-token gating and envelope shape."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from unittest.mock import call, patch
from uuid import uuid4

import pytest
from django.conf import settings
from django.core.cache import caches
from django.db import InterfaceError, OperationalError, connections
from django.test import override_settings
from pydantic import ValidationError
from redis import exceptions as redis_errors
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import Organization
from agentcc.contracts.gateway_admin import ProviderConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.config_push import (
    clear_last_bulk_sync,
    org_left_out_of_last_bulk,
    remember_last_bulk_unbuilt,
)
from agentcc.views import org_config_bulk as bulk
from integrations.services.credentials import CredentialManager

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
BULK_URL = "/agentcc/org-configs/bulk/"
PUSH_LOGGER = "agentcc.services.config_push.logger"

# A built payload JSON cannot hold, and one over the 1 MiB one org may use.
NAN_ROUTING = {"routing": {"adaptive": {"smoothing_factor": float("nan")}}}
BIG_MODEL_MAP = {"model_map": {f"m{i:06d}": "p" * 100 for i in range(12000)}}


@pytest.fixture(autouse=True)
def _set_agentcc_admin_token():
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        yield


@pytest.fixture(autouse=True)
def _no_bulk_record():
    # Each bulk sync records its snapshot in the cache, which outlives
    # one test.
    clear_last_bulk_sync()
    yield
    clear_last_bulk_sync()


@pytest.fixture
def admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


def _make_active_config(organization, version=1, **overrides):
    defaults = {
        "organization": organization,
        "version": version,
        "is_active": True,
    }
    defaults.update(overrides)
    return AgentccOrgConfig.no_workspace_objects.create(**defaults)


class TestOrgConfigBulk:
    def test_unauthenticated_returns_403(self, db):
        response = APIClient().get("/agentcc/org-configs/bulk/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_wrong_token_returns_403(self, db):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
        response = client.get("/agentcc/org-configs/bulk/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_empty_response_when_no_active_configs(self, admin_client, db):
        response = admin_client.get("/agentcc/org-configs/bulk/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status"] is True
        assert response.json()["result"] == {}
        assert response.json()["unbuilt_org_ids"] == []

    def test_returns_configs_keyed_by_org_id(self, admin_client, organization):
        _make_active_config(organization)

        response = admin_client.get("/agentcc/org-configs/bulk/")
        assert response.status_code == status.HTTP_200_OK

        result = response.json()["result"]
        # Envelope shape: dict keyed by str(org_id) with a dict value.
        assert str(organization.id) in result
        assert isinstance(result[str(organization.id)], dict)

    def test_stored_check_named_twice_is_served_not_unbuilt(
        self, admin_client, organization
    ):
        # A fresh replica must still get the org config (guardrails, key
        # policies, budgets) when stored data names one check twice.
        _make_active_config(
            organization,
            guardrails={
                "checks": {
                    "secrets-detector": {"enabled": True, "action": "log"},
                    "secret-detection": {"enabled": False, "action": "block"},
                    "pii-detector": {"enabled": True, "action": "warn"},
                    "pii-detection": {"enabled": True, "action": "block"},
                }
            },
        )

        body = admin_client.get(BULK_URL).json()

        assert body["unbuilt_org_ids"] == []
        checks = body["result"][str(organization.id)]["guardrails"]["checks"]
        # Each colliding check is present once, with its strongest setting.
        assert sorted(checks) == ["pii-detection", "secret-detection"]
        assert checks["pii-detection"]["enabled"] is True
        assert checks["pii-detection"]["action"] == "block"
        # Only the enabled entry counts: the disabled block does not.
        assert checks["secret-detection"]["enabled"] is True
        assert checks["secret-detection"]["action"] == "log"

    def test_a_managed_tools_switch_is_served_under_tools_wherever_it_is_stored(
        self, admin_client, organization
    ):
        # The contract takes the switch under tools only. An org named unbuilt
        # for one stored under tool_policy would lose its providers.
        _make_active_config(
            organization, tool_policy={"managed": {"enabled": False}, "deny": ["x"]}
        )
        peer = Organization.objects.create(name="Bulk Sync Switch Org")
        _make_active_config(
            peer,
            tools={"managed": {"enabled": True}, "policy": {"zdr_required": True}},
        )

        body = admin_client.get(BULK_URL).json()

        assert body["unbuilt_org_ids"] == []
        legacy = body["result"][str(organization.id)]
        assert legacy["tools"] == {"managed": {"enabled": False}}
        assert legacy["tool_policy"] == {"deny": ["x"]}
        assert body["result"][str(peer.id)]["tools"] == {"managed": {"enabled": True}}

    def test_multi_org_configs_all_returned(self, admin_client, organization, db):
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Peer Org")
        _make_active_config(org_b)

        result = admin_client.get("/agentcc/org-configs/bulk/").json()["result"]

        assert str(organization.id) in result
        assert str(org_b.id) in result
        assert len(result) == 2

    def test_inactive_versions_excluded(self, admin_client, organization):
        # Only the active row should be shipped; older inactive versions are
        # history and must not leak into the gateway payload.
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=False,
            routing={"strategy": "old"},
        )
        _make_active_config(
            organization,
            version=2,
            routing={"strategy": "active"},
        )

        result = admin_client.get("/agentcc/org-configs/bulk/").json()["result"]

        assert result[str(organization.id)]["routing"] == {"strategy": "active"}

    def test_one_unbuildable_config_does_not_fail_the_response(
        self, admin_client, organization, db
    ):
        # The gateway drops its whole org store when this endpoint errors, so a
        # single org whose config the contract rejects must not take the rest
        # of the fleet offline. See issue #3131. The org is named in
        # unbuilt_org_ids so the gateway keeps its last good config (TH-8487).
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)

        def _fail_for_first_org(org_id, cfg):
            if org_id == str(organization.id):
                raise ValueError("1 validation error for OrgConfig")
            return {"routing": {}}

        with patch(
            "agentcc.views.org_config_bulk._build_payload",
            side_effect=_fail_for_first_org,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert str(organization.id) not in body["result"]
        assert str(org_b.id) in body["result"]
        assert body["unbuilt_org_ids"] == [str(organization.id)]

    def test_a_payload_json_cannot_hold_fails_only_its_own_org(
        self, admin_client, organization, db
    ):
        # A number that is not finite builds, but JSON has no inf or nan, so
        # the response would fail to render for every org. It is rendered per
        # org, and the one that fails is named in unbuilt_org_ids so the
        # gateway keeps its last good config.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)

        def _payload(org_id, cfg):
            if org_id == str(organization.id):
                return {"providers": {"custom": {"weight": float("nan")}}}
            return {"routing": {}}

        with patch(
            "agentcc.views.org_config_bulk._build_payload", side_effect=_payload
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == {str(org_b.id): {"routing": {}}}
        assert body["unbuilt_org_ids"] == [str(organization.id)]

    def test_a_skipped_org_logs_no_text_from_its_error(
        self, admin_client, organization, db
    ):
        # A contract error's text repeats the value it refused, a key
        # included; only its type and field locations belong in the warning.
        _make_active_config(organization)
        key = "sk-synthetic-refused-0016"
        with pytest.raises(ValidationError) as refused:
            ProviderConfig.model_validate({"api_key": {"value": key}})
        assert key in str(refused.value)

        with (
            patch.object(bulk, "_build_payload", side_effect=refused.value),
            patch.object(bulk, "logger") as logger,
            patch(PUSH_LOGGER) as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["unbuilt_org_ids"] == [str(organization.id)]
        assert key not in response.content.decode()
        assert key not in str(logger.mock_calls)
        assert key not in str(push_logger.mock_calls)
        logger.warning.assert_not_called()
        push_logger.warning.assert_called_once_with(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason="contract_error",
            error_type="ValidationError",
            error_locations=[["api_key"]],
        )

    def test_warning_redacts_map_keys_and_unknown_fields(
        self, admin_client, organization
    ):
        agent_id = f"private-agent-{uuid4()}"
        # enabled is a contract field elsewhere, but not on a skill.
        agent = {"skills": [{"id": "example", "enabled": True}]}
        _make_active_config(organization, a2a={"agents": {agent_id: agent}})

        with patch(PUSH_LOGGER) as push_logger:
            response = admin_client.get(BULK_URL)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["unbuilt_org_ids"] == [str(organization.id)]
        assert agent_id not in str(push_logger.mock_calls)
        push_logger.warning.assert_called_once_with(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason="contract_error",
            error_type="ValidationError",
            error_locations=[["a2a", "agents", "<key>", "skills", 0, "<key>"]],
        )

    def test_a_legacy_provider_with_a_weight_that_is_not_finite_still_syncs(
        self, admin_client, organization, db
    ):
        # A row saved before such values were refused holds "NaN" as its
        # weight. The push leaves the weight out, so the gateway's default
        # applies, and the org's other providers sync as before.
        _make_active_config(organization)
        for name, extra_config in (
            ("legacy", {"weight": "NaN", "api_path_prefix": "/v1"}),
            ("healthy", {"weight": 2}),
        ):
            AgentccProviderCredential.no_workspace_objects.create(
                organization=organization,
                provider_name=name,
                encrypted_credentials=CredentialManager.encrypt(
                    {"api_key": f"sk-synthetic-{name}-0017"}
                ),
                base_url="https://api.provider.example/v1",
                api_format="openai",
                models_list=["model-a"],
                extra_config=extra_config,
            )

        response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["unbuilt_org_ids"] == []
        providers = body["result"][str(organization.id)]["providers"]
        assert set(providers) == {"legacy", "healthy"}
        assert "weight" not in providers["legacy"]
        assert providers["legacy"]["api_path_prefix"] == "/v1"
        assert providers["healthy"]["weight"] == 2

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [(NAN_ROUTING, "non_finite"), (BIG_MODEL_MAP, "too_large")],
    )
    def test_an_unbuilt_org_is_logged_without_payload_values(
        self, admin_client, organization, db, payload, reason
    ):
        # The gateway keeps an unbuilt org's last config, so each one is
        # logged under one event name, with no value from the payload.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)

        def _payload(org_id, cfg):
            return payload if org_id == str(organization.id) else {"routing": {}}

        with (
            patch("agentcc.views.org_config_bulk._build_payload", side_effect=_payload),
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == {str(org_b.id): {"routing": {}}}
        assert body["unbuilt_org_ids"] == [str(organization.id)]
        push_logger.warning.assert_called_once_with(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason=reason,
            error_type="OrgPayloadUnbuildable",
        )
        logged = str(push_logger.mock_calls)
        assert "m000001" not in logged
        assert "smoothing_factor" not in logged

    def test_orgs_past_the_response_budget_are_named_unbuilt(
        self, admin_client, organization, db
    ):
        # The gateway decodes none of a response over its read limit, so the
        # orgs that would take the response past the budget are left out of
        # it and named unbuilt (their other settings stay), and the rest
        # still sync.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Peer Org")
        _make_active_config(org_b)
        first, second = sorted([str(organization.id), str(org_b.id)])
        # '{"routing":{}}' and its '"<org id>":' key, for one org only.
        one_org = len('{"routing":{}}') + len(first) + 4

        with (
            patch(
                "agentcc.views.org_config_bulk._build_payload",
                return_value={"routing": {}},
            ),
            patch("agentcc.views.org_config_bulk.BULK_RESULT_MAX_BYTES", one_org),
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == {first: {"routing": {}}}
        assert body["unbuilt_org_ids"] == [second]
        push_logger.warning.assert_any_call(
            "org_config_unbuilt",
            org_id=second,
            version=1,
            reason="too_large",
            error_type="OrgPayloadUnbuildable",
        )
        assert org_left_out_of_last_bulk(second) is True

    def test_the_budget_leaves_out_the_largest_org_not_the_last_by_id(
        self, admin_client, organization, db
    ):
        # The org whose id sorts first is the larger one. Filled in id order
        # it would take the budget and push the smaller one out; filled
        # smallest first, only the larger one is left out.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Peer Org")
        _make_active_config(org_b)
        first, second = sorted([str(organization.id), str(org_b.id)])
        small = {"routing": {}}
        large = {"model_map": {"m": "x" * 200}}
        budget = len(json.dumps(large, separators=(",", ":"))) + len(first) + 4

        def _payload(org_id, cfg):
            return large if org_id == first else small

        with (
            patch("agentcc.views.org_config_bulk._build_payload", side_effect=_payload),
            patch("agentcc.views.org_config_bulk.BULK_RESULT_MAX_BYTES", budget),
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == {second: small}
        assert body["unbuilt_org_ids"] == [first]
        push_logger.warning.assert_any_call(
            "org_config_unbuilt",
            org_id=first,
            version=1,
            reason="too_large",
            error_type="OrgPayloadUnbuildable",
        )

    @pytest.mark.parametrize(
        "error",
        [
            OperationalError("synthetic"),
            InterfaceError("synthetic"),
            TimeoutError(),
            ConnectionError(),
            redis_errors.ConnectionError("synthetic"),
            redis_errors.TimeoutError("synthetic"),
        ],
    )
    def test_a_transient_error_fails_the_sync_and_marks_no_org_unbuilt(
        self, admin_client, organization, error, db
    ):
        # A database, network or timeout error says nothing about the
        # config: no org is named unbuilt (its providers suspended) for it.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)

        def _payload(org_id, cfg):
            if org_id == str(organization.id):
                raise error
            return {"routing": {}}

        with (
            patch("agentcc.views.org_config_bulk._build_payload", side_effect=_payload),
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "unbuilt_org_ids" not in response.json()
        push_logger.warning.assert_not_called()
        assert org_left_out_of_last_bulk(organization.id) is False

    @pytest.mark.parametrize("error_class", [AttributeError, KeyError])
    def test_an_error_in_one_orgs_build_names_only_that_org_unbuilt(
        self, admin_client, organization, error_class, db
    ):
        # A bug in one org's data is not a reason to fail the sync for all.
        # The log names the org and the error class, never the error text.
        _make_active_config(organization)
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)
        text = "synthetic-text-0042"

        def _payload(org_id, cfg):
            if org_id == str(organization.id):
                raise error_class(text)
            return {"routing": {}}

        with (
            patch("agentcc.views.org_config_bulk._build_payload", side_effect=_payload),
            patch.object(bulk, "logger") as logger,
            patch(PUSH_LOGGER) as push_logger,
        ):
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == {str(org_b.id): {"routing": {}}}
        assert body["unbuilt_org_ids"] == [str(organization.id)]
        assert text not in response.content.decode()
        assert text not in str(logger.mock_calls)
        assert text not in str(push_logger.mock_calls)
        push_logger.warning.assert_called_once_with(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason="build_error",
            error_type=error_class.__name__,
        )

    def test_a_number_the_gateway_cannot_decode_leaves_the_org_out(
        self, admin_client, organization, db
    ):
        # A row saved before such numbers were refused: Python renders it,
        # the gateway's decoder could not read it, so the org is named
        # unbuilt (its last good config kept) rather than served.
        route = {"field": "x", "operator": "$eq", "value": 10**400}
        _make_active_config(organization, routing={"conditional_routes": [route]})
        org_b = Organization.objects.create(name="Bulk Sync Healthy Org")
        _make_active_config(org_b)

        with patch("agentcc.services.config_push.logger") as push_logger:
            response = admin_client.get("/agentcc/org-configs/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert str(org_b.id) in body["result"]
        assert str(organization.id) not in body["result"]
        assert body["unbuilt_org_ids"] == [str(organization.id)]
        push_logger.warning.assert_any_call(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason="out_of_range",
            error_type="OrgPayloadUnbuildable",
        )

    def test_the_orgs_named_unbuilt_are_recorded_for_later_writes(
        self, admin_client, organization, db
    ):
        _make_active_config(organization)

        with patch("agentcc.views.org_config_bulk.BULK_RESULT_MAX_BYTES", 1):
            admin_client.get("/agentcc/org-configs/bulk/")
        assert org_left_out_of_last_bulk(organization.id) is True

        admin_client.get("/agentcc/org-configs/bulk/")
        assert org_left_out_of_last_bulk(organization.id) is False

    def test_soft_deleted_configs_excluded(self, admin_client, organization, db):
        # Soft-deleted rows are still present in the DB but must be filtered
        # out of the bulk payload the gateway pulls.
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            deleted=True,
        )

        result = admin_client.get("/agentcc/org-configs/bulk/").json()["result"]
        assert str(organization.id) not in result

    def test_stored_check_named_twice_is_served_with_the_strongest_entry(
        self, admin_client, organization
    ):
        # A replica that starts empty must still get the org's config.
        _make_active_config(
            organization,
            guardrails={
                "checks": {
                    "secret-detection": {"enabled": False, "action": "log"},
                    "secrets-detector": {"enabled": True, "action": "block"},
                    "pii-detection": {"enabled": True, "action": "warn"},
                }
            },
        )

        body = admin_client.get("/agentcc/org-configs/bulk/").json()

        assert body["unbuilt_org_ids"] == []
        checks = body["result"][str(organization.id)]["guardrails"]["checks"]
        assert "secrets-detector" not in checks
        assert checks["secret-detection"]["enabled"] is True
        assert checks["secret-detection"]["action"] == "block"
        # The rest of the config builds as it was saved.
        assert checks["pii-detection"]["action"] == "warn"


def _get_from_the_view():
    """The view's own answer, without the middleware, which also uses the cache."""
    return bulk.OrgConfigBulkView().get(Request(APIRequestFactory().get(BULK_URL)))


@contextmanager
def _warning_pipeline():
    # Both the marker pipeline and the last-unbuilt write use this Redis client.
    redis_cache = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.REDIS_URL,
        "KEY_PREFIX": "bulk-test",
    }
    with (
        override_settings(CACHES={**settings.CACHES, "default": redis_cache}),
        patch.object(caches["default"].client, "connect") as connect,
    ):
        client = connect.return_value
        client.set.return_value = True
        yield client, client.pipeline.return_value.__enter__.return_value


@pytest.mark.parametrize("count", [1, 8])
def test_one_pipeline_for_build_and_budget_warnings(db, count):
    configs = [
        _make_active_config(Organization.objects.create(name=f"Bulk {i}"), version=i)
        for i in range(1, count + 1)
    ]

    def payload(org_id, cfg):
        return NAN_ROUTING if cfg.version % 2 else {}

    with (
        _warning_pipeline() as (client, pipe),
        patch.object(bulk, "_build_payload", side_effect=payload),
        patch.object(bulk, "BULK_RESULT_MAX_BYTES", 0),
    ):
        pipe.execute.return_value = [True] * count
        response = _get_from_the_view()

    # The ones over the budget are named unbuilt too.
    unbuilt = configs
    assert response.data["unbuilt_org_ids"] == sorted(
        str(cfg.organization_id) for cfg in unbuilt
    )
    client.pipeline.assert_called_once_with(transaction=False)
    pipe.execute.assert_called_once_with()
    client.set.assert_called_once()  # Only the last-unbuilt record is not pipelined.
    expected = []
    for cfg in unbuilt:
        key = (
            f"bulk-test:1:agentcc:org_config_bulk:warn:{cfg.organization_id}:"
            f"{cfg.pk}:{cfg.version}:"
            f"{'non_finite' if cfg.version % 2 else 'too_large'}"
        )
        expected.append(call(key, 1, nx=True, ex=3600))
    assert pipe.set.call_count == len(unbuilt)
    pipe.set.assert_has_calls(expected, any_order=True)


def test_mixed_claims_warn_only_for_new_markers(db):
    org_ids = []
    new_org_ids = []
    replies_by_key = {}
    for i in range(4):
        org = Organization.objects.create(name=f"Bulk {i}")
        cfg = _make_active_config(org)
        org_id = str(org.id)
        org_ids.append(org_id)
        key = (
            f"bulk-test:1:agentcc:org_config_bulk:warn:{org_id}:"
            f"{cfg.pk}:{cfg.version}:build_error"
        )
        replies_by_key[key] = True if i % 2 else None
        if replies_by_key[key]:
            new_org_ids.append(org_id)

    with (
        _warning_pipeline() as (_, pipe),
        patch.object(bulk, "_build_payload", side_effect=ValueError),
        patch(PUSH_LOGGER) as push_logger,
    ):

        def execute():
            return [replies_by_key[cmd.args[0]] for cmd in pipe.set.call_args_list]

        pipe.execute.side_effect = execute
        response = _get_from_the_view()

    pipe.execute.assert_called_once_with()
    assert response.status_code == status.HTTP_200_OK
    assert response.data["unbuilt_org_ids"] == sorted(org_ids)
    assert push_logger.warning.call_count == len(new_org_ids)
    for org_id in new_org_ids:
        push_logger.warning.assert_any_call(
            "org_config_unbuilt",
            org_id=org_id,
            version=1,
            reason="build_error",
            error_type="ValueError",
        )


@pytest.mark.parametrize(
    ("reply", "record_reply"),
    [
        (redis_errors.ConnectionError(), True),
        (Exception(), True),
        ([None], True),
        ([None, "unknown"], True),
        ([None, None], redis_errors.TimeoutError()),
        ([None, None], False),
        (redis_errors.TimeoutError(), redis_errors.ConnectionError()),
    ],
    ids=[
        "claim-error",
        "unexpected-claim-error",
        "short-reply",
        "uncertain-reply",
        "record-error-with-existing-markers",
        "record-write-refused",
        "shared-outage",
    ],
)
def test_cache_failure_warns_for_every_unbuilt_org(db, reply, record_reply):
    org_ids = []
    for name in ("First", "Second"):
        org = Organization.objects.create(name=name)
        _make_active_config(org)
        org_ids.append(str(org.id))
    org_ids.sort()

    with (
        _warning_pipeline() as (client, pipe),
        patch.object(bulk, "_build_payload", side_effect=ValueError),
        patch.object(bulk, "logger") as logger,
        patch(PUSH_LOGGER) as push_logger,
    ):
        pipe.execute.side_effect = [reply]
        client.set.side_effect = [record_reply]
        response = _get_from_the_view()

    pipe.execute.assert_called_once_with()
    client.set.assert_called_once()
    assert response.status_code == status.HTTP_200_OK
    assert response.data["unbuilt_org_ids"] == org_ids
    assert push_logger.warning.call_args_list == [
        call(
            "org_config_unbuilt",
            org_id=org_id,
            version=1,
            reason="build_error",
            error_type="ValueError",
        )
        for org_id in org_ids
    ]
    logger.warning.assert_called_once_with(
        "org_config_bulk_warning_cache_failed", skipped_count=2
    )
    logger.error.assert_called_once_with(
        "org_config_bulk_partial", served_count=0, skipped_count=2
    )


def test_last_unbuilt_record_is_written_after_warning_markers(db):
    orgs = []
    for name in ("First", "Second", "Third"):
        org = Organization.objects.create(name=name)
        _make_active_config(org)
        orgs.append(org)

    cache_settings = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"bulk-eviction-{uuid4()}",
            "OPTIONS": {"MAX_ENTRIES": 1, "CULL_FREQUENCY": 0},
        }
    }
    with (
        override_settings(CACHES=cache_settings),
        patch.object(bulk, "_build_payload", side_effect=ValueError),
    ):
        response = _get_from_the_view()
        assert response.status_code == status.HTTP_200_OK
        assert response.data["unbuilt_org_ids"] == sorted(str(org.id) for org in orgs)
        assert all(org_left_out_of_last_bulk(org.id) for org in orgs)


def test_warning_expires_but_partial_and_last_unbuilt_repeat(
    admin_client, organization
):
    _make_active_config(organization, version=4)
    org_id = str(organization.id)
    start = time.time()
    partial = call("org_config_bulk_partial", served_count=0, skipped_count=1)
    with (
        patch.object(bulk, "_build_payload", return_value=NAN_ROUTING),
        patch.object(bulk, "logger") as logger,
        patch(PUSH_LOGGER) as push_logger,
    ):
        for sync, (elapsed, warnings) in enumerate([(0, 1), (3599, 1), (3601, 2)], 1):
            remember_last_bulk_unbuilt([])
            with patch("time.time", return_value=start + elapsed):
                response = admin_client.get(BULK_URL)
            assert response.json()["unbuilt_org_ids"] == [org_id]
            assert org_left_out_of_last_bulk(org_id)
            assert push_logger.warning.call_count == warnings
            assert logger.error.call_args_list == [partial] * sync
        logger.warning.assert_not_called()


def test_changed_reason_warns_without_waiting_for_expiry(admin_client, organization):
    _make_active_config(organization)
    with (
        patch.object(bulk, "_build_payload", side_effect=[ValueError(), NAN_ROUTING]),
        patch(PUSH_LOGGER) as push_logger,
    ):
        for _ in range(2):
            response = admin_client.get(BULK_URL)
            assert response.json()["unbuilt_org_ids"] == [str(organization.id)]

    assert push_logger.warning.call_args_list == [
        call(
            "org_config_unbuilt",
            org_id=str(organization.id),
            version=1,
            reason=reason,
            error_type=error_type,
        )
        for reason, error_type in (
            ("build_error", "ValueError"),
            ("non_finite", "OrgPayloadUnbuildable"),
        )
    ]


@pytest.mark.django_db(transaction=True)
def test_concurrent_syncs_claim_one_warning(organization):
    _make_active_config(organization, version=7)
    org_id = str(organization.id)
    barrier = Barrier(2)

    def payload(org_id, cfg):
        barrier.wait(timeout=10)
        return NAN_ROUTING

    def sync():
        try:
            return _get_from_the_view()
        finally:
            connections.close_all()

    redis_cache = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.REDIS_URL,
        "KEY_PREFIX": f"bulk-test:{uuid4()}",
        "OPTIONS": {"SOCKET_CONNECT_TIMEOUT": 2, "SOCKET_TIMEOUT": 2},
    }
    with (
        override_settings(CACHES={**settings.CACHES, "default": redis_cache}),
        patch.object(bulk, "_build_payload", side_effect=payload),
        patch(PUSH_LOGGER) as push_logger,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        try:
            caches["default"].client.get_client(write=True).ping()
        except redis_errors.RedisError:
            if "CI" in os.environ:
                raise
            pytest.skip("Test Redis is unavailable")

        syncs = [pool.submit(sync) for _ in range(2)]
        for future in syncs:
            response = future.result(timeout=30)
            assert response.status_code == status.HTTP_200_OK
            assert response.data["unbuilt_org_ids"] == [org_id]

        push_logger.warning.assert_called_once_with(
            "org_config_unbuilt",
            org_id=org_id,
            version=7,
            reason="non_finite",
            error_type="OrgPayloadUnbuildable",
        )
