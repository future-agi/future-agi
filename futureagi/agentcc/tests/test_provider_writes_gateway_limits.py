"""Provider and org-config writes keep the gateway able to load the org.

Every provider write is measured as the gateway would receive the org's
config, values the gateway's decoder cannot read are refused when saved, a
write the bulk sync would leave out reports that it is not synced, and the
move check, edit and re-key rules hold as the gateway builds each provider.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.serializers.provider_credential import (
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialUpdateSerializer,
    changes_destination,
    new_credentials_error,
)
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    ORG_PAYLOAD_GROWTH_ERROR,
    ROUTING_POLICY_NO_CONFIG_WARNING,
    OrgConfigRejected,
    OrgPayloadUnbuildable,
    _assemble_providers,
    clear_last_bulk_sync,
    measure_org_payload,
    org_left_out_of_last_bulk,
    push_org_config,
    remember_last_bulk_unbuilt,
    rendered_org_payload,
    validate_org_config,
)
from agentcc.services.provider_key_hint import strip_key_hint
from agentcc.views.gateway import SAVED_CREDENTIALS_UNREADABLE
from integrations.services.credentials import CredentialManager

CREDENTIALS_URL = "/agentcc/provider-credentials/"
UPDATE_URL = "/agentcc/gateways/default/update-provider/"
UPDATE_CONFIG_URL = "/agentcc/gateways/default/update-config/"
ORG_CONFIGS_URL = "/agentcc/org-configs/"
ROUTING_URL = "/agentcc/routing-policies/"
BULK_URL = "/agentcc/org-configs/bulk/"
ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"

SAVED_URL = "https://api.provider.example/v1"
SAVED_KEY = "sk-synthetic-saved-0001"
NEW_KEY = "sk-synthetic-next-0002"
# Longer than SAVED_KEY, so a rotate to it makes the payload larger.
LONGER_KEY = "sk-synthetic-next-key-0000000000000003"
BEDROCK_URL = "https://bedrock-runtime.eu-west-1.amazonaws.com"
BEDROCK_PROXY_URL = "https://bedrock-proxy.provider.example"
AWS_PAIR = {
    "aws_access_key_id": "synthetic-access-key-0002",
    "aws_secret_access_key": "synthetic-aws-secret-0002",
}

# Text with a lone UTF-16 surrogate, which no UTF-8 encoder can write.
LONE_SURROGATE_KEY = "sk-test-AAAA\ud800"
# A JSON number that parses in Python but that the gateway cannot decode.
HUGE = 10**400

# About 5 KB of model names: enough to take a measured org over a limit
# set a little above its size.
BIG_MODELS = [f"model-{i:04d}-" + "x" * 40 for i in range(100)]

PUSH = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)
GATEWAY_PUSH = "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config"
CLIENT = "agentcc.services.config_push.get_gateway_client"
LIMIT = "agentcc.services.config_push.ORG_PAYLOAD_MAX_BYTES"
ORG_CONFIG_PUSH = (
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
)


@pytest.fixture(autouse=True)
def dns(provider_dns):
    # No real lookups; a name that does not resolve is left to the gateway.
    return provider_dns({})


@pytest.fixture(autouse=True)
def no_bulk_record():
    # The record of the last bulk sync is kept in the cache, which outlives
    # one test.
    clear_last_bulk_sync()
    yield
    clear_last_bulk_sync()


def _credential(org, credentials=None, **fields):
    values = {
        "provider_name": "custom",
        "display_name": "Synthetic",
        "encrypted_credentials": CredentialManager.encrypt(
            {"api_key": SAVED_KEY} if credentials is None else credentials
        ),
        "base_url": SAVED_URL,
        "api_format": "openai",
        "models_list": ["model-a"],
    }
    values.update(fields)
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=org, **values
    )


def _bedrock(org, credentials, **fields):
    values = {
        "provider_name": "bedrock",
        "base_url": BEDROCK_URL,
        "api_format": "bedrock",
        **fields,
    }
    return _credential(org, credentials=credentials, **values)


def _stored(cred):
    cred.refresh_from_db()
    return CredentialManager.decrypt(bytes(cred.encrypted_credentials))


def _raw(client, method, url, body):
    # Written by json.dumps, so a lone surrogate travels as its \ud800
    # escape and a huge integer as its digits, as a client would send them.
    return getattr(client, method)(
        url, data=json.dumps(body), content_type="application/json"
    )


def _update(client, name="custom", **config):
    body = {
        "base_url": SAVED_URL,
        "api_format": "openai",
        "models": ["model-b"],
        **config,
    }
    return client.post(UPDATE_URL, {"name": name, "config": body}, format="json")


def _limit_from_now(org, room):
    """Patch the per-org limit to the org's size now plus ``room`` bytes."""
    size, reason = measure_org_payload(org.id)
    assert reason is None
    return patch(LIMIT, size + room)


def _active_config(org, version=1, **fields):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=version, is_active=True, **fields
    )


def _versions(org):
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(organization=org)
        .order_by("version")
        .values_list("version", "is_active")
    )


def _bulk():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        return client.get(BULK_URL)


# -- every provider write is measured as the gateway receives it -----------


@pytest.mark.integration
@pytest.mark.api
class TestProviderWritesAreMeasured:
    def test_a_create_that_takes_the_org_over_its_limit_is_refused(
        self, auth_client, organization
    ):
        with (
            patch(PUSH, return_value=True) as push,
            _limit_from_now(organization, 1500),
        ):
            small = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "small",
                    "credentials": {"api_key": NEW_KEY},
                    "base_url": SAVED_URL,
                    "models_list": ["model-a"],
                },
                format="json",
            )
            big = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "big",
                    "credentials": {"api_key": NEW_KEY},
                    "base_url": SAVED_URL,
                    "models_list": BIG_MODELS,
                },
                format="json",
            )

        assert small.status_code == 201, small.json()
        assert big.status_code == 400, big.json()
        assert big.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR
        push.assert_called_once()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization, provider_name="big"
        ).exists()

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_a_patch_or_put_that_takes_the_org_over_its_limit_is_refused(
        self, auth_client, organization, method
    ):
        cred = _credential(organization)

        with (
            patch(PUSH, return_value=True) as push,
            _limit_from_now(organization, 1500),
        ):
            response = getattr(auth_client, method)(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": BIG_MODELS},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR
        push.assert_not_called()
        cred.refresh_from_db()
        assert cred.models_list == ["model-a"]

    def test_an_update_provider_that_takes_the_org_over_its_limit_is_refused(
        self, auth_client, organization
    ):
        cred = _credential(organization)

        with (
            patch(GATEWAY_PUSH, return_value=True) as push,
            _limit_from_now(organization, 1500),
        ):
            response = _update(auth_client, models=BIG_MODELS)

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR
        push.assert_not_called()
        cred.refresh_from_db()
        assert cred.models_list == ["model-a"]

    def test_an_org_already_over_its_limit_can_shrink_but_not_grow(
        self, auth_client, organization
    ):
        cred = _credential(organization, models_list=BIG_MODELS)

        with (
            patch(PUSH, return_value=True),
            _limit_from_now(organization, -1),
        ):
            grown = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": [*BIG_MODELS, "model-extra"]},
                format="json",
            )
            shrunk = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": BIG_MODELS[:10]},
                format="json",
            )

        assert grown.status_code == 400, grown.json()
        assert grown.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR
        assert shrunk.status_code == 200, shrunk.json()
        cred.refresh_from_db()
        assert cred.models_list == BIG_MODELS[:10]

    def test_a_rotate_in_an_org_over_its_limit_is_kept_and_reports_not_synced(
        self, auth_client, organization
    ):
        # A key can always be replaced, a longer one included. The push
        # reaches one replica, but the bulk sync leaves an org over the
        # limit out, so the save says it is not synced.
        cred = _credential(organization, models_list=BIG_MODELS)

        with (
            patch(CLIENT) as client,
            _limit_from_now(organization, -1),
        ):
            response = auth_client.post(
                f"{CREDENTIALS_URL}{cred.id}/rotate/",
                {"credentials": {"api_key": LONGER_KEY}},
                format="json",
            )

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == GATEWAY_SYNC_WARNING
        client.return_value.set_org_config.assert_called_once()
        assert _stored(cred) == {"api_key": LONGER_KEY}

    def test_a_delete_in_an_org_still_over_its_limit_reports_not_synced(
        self, auth_client, organization
    ):
        # Over the limit with the big row alone, so still over once the
        # other one is removed.
        _credential(organization, provider_name="big", models_list=BIG_MODELS)
        over_limit = _limit_from_now(organization, -1)
        other = _credential(organization, provider_name="other")

        with patch(CLIENT) as client, over_limit:
            response = auth_client.delete(f"{CREDENTIALS_URL}{other.id}/")

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["deleted"] is True
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == GATEWAY_SYNC_WARNING
        client.return_value.set_org_config.assert_called_once()
        other.refresh_from_db()
        assert other.deleted is True

    def test_a_delete_for_an_org_the_last_bulk_left_out_reports_not_synced(
        self, auth_client, organization
    ):
        _active_config(organization)
        first = _credential(organization, provider_name="first")
        second = _credential(organization, provider_name="second")

        # No room in the response budget: the bulk sync leaves the org out.
        with patch("agentcc.views.org_config_bulk.BULK_RESULT_MAX_BYTES", 1):
            bulk = _bulk()
        # Left out of this response and named unbuilt, so the gateway keeps
        # the org's last config instead of dropping it.
        assert str(organization.id) in bulk.json()["unbuilt_org_ids"]
        assert str(organization.id) not in bulk.json()["result"]

        with patch(CLIENT) as client:
            left_out = auth_client.delete(f"{CREDENTIALS_URL}{first.id}/")
        assert left_out.status_code == 200, left_out.json()
        assert left_out.json()["result"]["gateway_synced"] is False
        assert left_out.json()["result"]["gateway_warning"] == GATEWAY_SYNC_WARNING
        client.return_value.set_org_config.assert_called_once()

        # A later bulk sync that serves the org clears it.
        assert _bulk().json()["unbuilt_org_ids"] == []
        with patch(CLIENT):
            served = auth_client.delete(f"{CREDENTIALS_URL}{second.id}/")
        assert served.json()["result"]["gateway_synced"] is True
        assert "gateway_warning" not in served.json()["result"]


# -- numbers the gateway cannot decode --------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestNumbersTheGatewayCannotDecode:
    ROUTE = {"field": "x", "operator": "$eq", "value": HUGE, "target": "model-a"}

    def test_an_org_config_create_refuses_one_in_a_value_of_any_type(
        self, auth_client, organization
    ):
        _active_config(organization)

        with patch(ORG_CONFIG_PUSH, return_value=True) as push:
            response = auth_client.post(
                ORG_CONFIGS_URL,
                {"routing": {"conditional_routes": [self.ROUTE]}},
                format="json",
            )

        assert response.status_code == 400, response.json()
        message = response.json()["message"]
        assert "routing.conditional_routes[0].value" in message
        assert "too large for the gateway to read" in message
        assert "0000000000" not in response.content.decode()
        assert _versions(organization) == [(1, True)]
        push.assert_not_called()

    def test_update_config_refuses_one(self, auth_client, organization):
        _active_config(organization, routing={"strategy": "round_robin"})

        with patch("agentcc.views.gateway.push_org_config") as push:
            response = auth_client.post(
                UPDATE_CONFIG_URL,
                {"routing": {"conditional_routes": [self.ROUTE]}},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "routing.conditional_routes[0].value" in response.json()["message"]
        assert _versions(organization) == [(1, True)]
        push.assert_not_called()

    @pytest.mark.parametrize("value", [2**63, -(2**63) - 1])
    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_an_integer_setting_outside_int64_is_refused(
        self, _providers, _policies, _routing, value
    ):
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(), rate_limiting={"global_rpm": value}
        )

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        assert "rate_limiting.global_rpm" in str(rejected.value)
        assert str(value) not in str(rejected.value)

    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_the_int64_bounds_themselves_are_accepted(
        self, _providers, _policies, _routing
    ):
        for value in (2**63 - 1, -(2**63)):
            config = AgentccOrgConfig(
                organization_id=uuid.uuid4(), rate_limiting={"global_rpm": value}
            )
            validate_org_config(config)

    def test_a_provider_create_refuses_one_in_extra_config(
        self, auth_client, organization
    ):
        with patch(PUSH, return_value=True) as push:
            response = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "custom",
                    "credentials": {"api_key": NEW_KEY},
                    "base_url": SAVED_URL,
                    "extra_config": {"weight": HUGE},
                },
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "too large for the gateway to read at weight" in str(response.json())
        push.assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization
        ).exists()

    @pytest.mark.parametrize(
        "config", [{"weight": HUGE}, {"max_concurrent": 2**63}, {"vendor": [HUGE]}]
    )
    def test_update_provider_refuses_one(self, auth_client, organization, config):
        cred = _credential(organization)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = _update(auth_client, **config)

        assert response.status_code == 400, response.json()
        assert "too large for the gateway to read" in response.json()["message"]
        push.assert_not_called()
        cred.refresh_from_db()
        assert cred.models_list == ["model-a"]


# -- text that is not valid UTF-8 -------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestTextThatIsNotValidUtf8:
    def test_new_credentials_error_names_the_field_only(self):
        reason = new_credentials_error(
            {"api_key": LONE_SURROGATE_KEY}, "openai", "openai"
        )

        assert reason == (
            "credentials holds text that is not valid UTF-8, found at api_key."
        )

    def test_rotate_refuses_it_and_keeps_the_saved_key(self, auth_client, organization):
        cred = _credential(organization)

        with patch(PUSH, return_value=True) as push:
            response = _raw(
                auth_client,
                "post",
                f"{CREDENTIALS_URL}{cred.id}/rotate/",
                {"credentials": {"api_key": LONE_SURROGATE_KEY}},
            )

        assert response.status_code == 400, response.content
        assert "not valid UTF-8, found at api_key" in response.json()["message"]
        assert "sk-test-AAAA" not in response.content.decode()
        push.assert_not_called()
        assert _stored(cred) == {"api_key": SAVED_KEY}

    @pytest.mark.parametrize(
        ("name", "config", "field"),
        [
            ("custom", {"api_key": LONE_SURROGATE_KEY}, "api_key"),
            (
                "bedrock",
                {
                    "base_url": BEDROCK_URL,
                    "api_format": "bedrock",
                    **AWS_PAIR,
                    "aws_session_token": LONE_SURROGATE_KEY,
                },
                "aws_session_token",
            ),
            ("custom", {"team": "a\ud800b"}, "team"),
        ],
    )
    def test_update_provider_refuses_it(
        self, auth_client, organization, name, config, field
    ):
        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = _raw(
                auth_client,
                "post",
                UPDATE_URL,
                {
                    "name": name,
                    "config": {
                        "base_url": SAVED_URL,
                        "api_format": "openai",
                        "models": ["model-a"],
                        **config,
                    },
                },
            )

        assert response.status_code == 400, response.content
        assert response.json()["message"] == (
            f"config holds text that is not valid UTF-8, found at {field}."
        )
        push.assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization
        ).exists()

    def test_patch_refuses_it_in_extra_config(self, auth_client, organization):
        cred = _credential(organization)

        with patch(PUSH, return_value=True) as push:
            response = _raw(
                auth_client,
                "patch",
                f"{CREDENTIALS_URL}{cred.id}/",
                {"extra_config": {"team": "a\ud800b"}},
            )

        assert response.status_code == 400, response.content
        assert (
            "extra_config holds text that is not valid UTF-8, found at team."
            in response.content.decode()
        )
        push.assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}

    @pytest.mark.parametrize(
        "serializer_class",
        [
            AgentccProviderCredentialCreateSerializer,
            AgentccProviderCredentialUpdateSerializer,
        ],
    )
    def test_extra_config_checks_utf8_before_the_secret_check(self, serializer_class):
        bad = {"api_key\ud800": "x"}

        with pytest.raises(ValidationError) as caught:
            serializer_class().validate_extra_config(bad)

        message = str(caught.value.detail[0])
        assert "not valid UTF-8" in message
        assert "cannot hold a key" not in message
        assert "\ud800" not in message

    def test_update_config_refuses_it_with_a_fixed_message(
        self, auth_client, organization
    ):
        _active_config(organization)

        # In a value of any type, which the contract passes through as is.
        route = {"field": "x", "operator": "$eq", "value": "a\ud800b"}

        with patch("agentcc.views.gateway.push_org_config") as push:
            response = _raw(
                auth_client,
                "post",
                UPDATE_CONFIG_URL,
                {"routing": {"conditional_routes": [route]}},
            )

        assert response.status_code == 400, response.content
        assert response.json()["message"] == (
            "The gateway cannot accept this config: "
            "routing.conditional_routes[0].value holds text that is not valid "
            "UTF-8."
        )
        assert _versions(organization) == [(1, True)]
        push.assert_not_called()

    def test_the_render_refuses_it_typed(self):
        with pytest.raises(OrgPayloadUnbuildable) as unbuilt:
            rendered_org_payload({"model_map": {"m": "a\ud800b"}})

        assert unbuilt.value.reason == "unencodable"
        assert unbuilt.value.sections == ("model_map.m",)

    def test_a_row_saved_before_the_check_is_left_out_of_the_push_alone(
        self, organization
    ):
        _credential(
            organization,
            credentials={"api_key": LONE_SURROGATE_KEY},
            provider_name="poisoned",
        )
        _credential(organization, provider_name="healthy")

        providers = _assemble_providers(str(organization.id))

        assert set(providers) == {"healthy"}

    def test_a_row_saved_before_the_check_can_be_turned_off_or_rekeyed_only(
        self, auth_client, organization
    ):
        # The push would leave the row out, so a change that keeps it on as
        # it is, is refused, naming the field; turning it off, or a new key,
        # is not.
        cred = _credential(
            organization,
            credentials={"api_key": LONE_SURROGATE_KEY},
            provider_name="poisoned",
        )

        with patch(PUSH, return_value=True):
            edited = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": ["model-b"]},
                format="json",
            )
            turned_off = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"is_active": False},
                format="json",
            )
            rotated = auth_client.post(
                f"{CREDENTIALS_URL}{cred.id}/rotate/",
                {"credentials": {"api_key": NEW_KEY}},
                format="json",
            )

        assert edited.status_code == 400, edited.json()
        assert "would be left out" in edited.json()["message"]
        assert "api_key holds" in edited.json()["message"]
        assert turned_off.status_code == 200, turned_off.json()
        assert rotated.status_code == 200, rotated.json()
        cred.refresh_from_db()
        assert cred.models_list == ["model-a"]
        assert cred.is_active is False
        assert _stored(cred) == {"api_key": NEW_KEY}

    def test_an_active_row_the_push_leaves_out_can_still_be_rekeyed(
        self, auth_client, organization
    ):
        # A setting saved before the checks makes the push leave this row
        # out; replacing its key must still work while it stays on.
        cred = _credential(
            organization,
            provider_name="legacy",
            extra_config={"api_path_prefix": 5},
        )

        with patch(PUSH, return_value=True):
            rotated = auth_client.post(
                f"{CREDENTIALS_URL}{cred.id}/rotate/",
                {"credentials": {"api_key": NEW_KEY}},
                format="json",
            )

        assert rotated.status_code == 200, rotated.json()
        cred.refresh_from_db()
        assert cred.is_active is True
        assert _stored(cred) == {"api_key": NEW_KEY}


# -- sync warnings say what happened ----------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestSyncWarnings:
    def test_the_shared_warning_promises_no_recovery(self):
        assert "until a later sync succeeds" not in GATEWAY_SYNC_WARNING
        assert not GATEWAY_SYNC_WARNING.startswith("Config saved")

    def test_a_policy_on_a_refused_saved_routing_says_it_was_not_sent(
        self, auth_client, organization
    ):
        # Saved before the checks; the policy is laid over it, so the
        # config the push would send is one the contract refuses.
        _active_config(organization, routing={"default_strategy": "round-robin"})

        with patch(CLIENT) as client:
            response = auth_client.post(
                ROUTING_URL,
                {"name": "fastest", "config": {"strategy": "fastest"}},
                format="json",
            )

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        warning = result["gateway_warning"]
        assert warning != GATEWAY_SYNC_WARNING
        assert warning.startswith("Policy saved, but not sent to the gateway")
        assert "routing.default_strategy" in warning
        assert _versions(organization) == [(1, True)]
        client.return_value.set_org_config.assert_not_called()

    def test_a_routing_policy_with_no_org_config_says_so(
        self, auth_client, organization
    ):
        response = auth_client.post(
            ROUTING_URL,
            {"name": "fastest", "config": {"strategy": "fastest"}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == ROUTING_POLICY_NO_CONFIG_WARNING

    def test_a_routing_policy_push_that_fails_keeps_the_shared_warning(
        self, auth_client, user, organization
    ):
        _active_config(organization)
        policy = AgentccRoutingPolicy.objects.create(
            organization=organization,
            created_by=user,
            name="fastest",
            version=1,
            is_active=True,
            config={"strategy": "fastest"},
        )

        with (
            patch("agentcc.services.config_push.validate_org_config"),
            patch("agentcc.services.config_push.push_org_config", return_value=False),
        ):
            response = auth_client.delete(f"{ROUTING_URL}{policy.id}/")

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["gateway_warning"] == GATEWAY_SYNC_WARNING


# -- update-provider keeps what the request leaves out ----------------------


@pytest.mark.integration
@pytest.mark.api
class TestUpdateProviderKeepsSavedState:
    def test_an_edit_keeps_a_provider_turned_off(self, auth_client, organization):
        cred = _credential(organization, is_active=False)

        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(auth_client)

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.is_active is False
        assert cred.models_list == ["model-b"]
        assert "custom" not in _assemble_providers(str(organization.id))

    @pytest.mark.parametrize("name", ["is_active", "enabled"])
    def test_turning_one_on_takes_an_explicit_value(
        self, auth_client, organization, name
    ):
        cred = _credential(organization, is_active=False)

        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(auth_client, **{name: True})

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.is_active is True
        assert name not in cred.extra_config
        assert "custom" in _assemble_providers(str(organization.id))

    def test_an_edit_can_turn_one_off(self, auth_client, organization):
        cred = _credential(organization)

        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(auth_client, is_active=False)

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.is_active is False

    def test_is_active_must_be_true_or_false(self, auth_client, organization):
        cred = _credential(organization, is_active=False)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = _update(auth_client, is_active="yes")

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == "is_active must be true or false."
        push.assert_not_called()
        cred.refresh_from_db()
        assert cred.is_active is False

    def test_a_new_provider_is_turned_on(self, auth_client, organization):
        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(auth_client, api_key=NEW_KEY)

        assert response.status_code == 200, response.json()
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="custom"
        )
        assert cred.is_active is True

    def test_a_rekey_on_a_proxy_url_keeps_the_saved_region(
        self, auth_client, organization
    ):
        # The dialog cannot read a region from a proxy URL, and sends none
        # unless the user changes it; the new pair keeps the saved region.
        cred = _bedrock(
            organization,
            {
                "aws_access_key_id": "synthetic-id-0001",
                "aws_secret_access_key": "synthetic-aws-secret-0001",
                "aws_region": "eu-west-1",
            },
            base_url=BEDROCK_PROXY_URL,
        )

        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(
                auth_client,
                name="bedrock",
                base_url=BEDROCK_PROXY_URL,
                api_format="bedrock",
                **AWS_PAIR,
            )

        assert response.status_code == 200, response.json()
        assert _stored(cred) == {**AWS_PAIR, "aws_region": "eu-west-1"}


# -- update-provider and saved credentials it cannot decrypt ---------------


@pytest.mark.integration
@pytest.mark.api
class TestUpdateProviderWithUnreadableSavedCredentials:
    UNREADABLE = b"synthetic-not-a-token"

    def test_a_new_api_key_replaces_them(self, auth_client, organization):
        cred = _credential(organization, encrypted_credentials=self.UNREADABLE)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = _update(auth_client, api_key=NEW_KEY)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        assert _stored(cred) == {"api_key": NEW_KEY}

    def test_a_new_aws_pair_replaces_them(self, auth_client, organization):
        cred = _bedrock(organization, None, encrypted_credentials=self.UNREADABLE)

        with patch(GATEWAY_PUSH, return_value=True):
            response = _update(
                auth_client,
                name="bedrock",
                base_url=BEDROCK_URL,
                api_format="bedrock",
                **AWS_PAIR,
            )

        assert response.status_code == 200, response.json()
        assert _stored(cred) == AWS_PAIR

    @pytest.mark.parametrize(
        ("name", "config"),
        [
            ("custom", {}),
            (
                "bedrock",
                {
                    "base_url": BEDROCK_URL,
                    "api_format": "bedrock",
                    "aws_secret_access_key": "synthetic-aws-secret-0003",
                },
            ),
        ],
    )
    def test_a_merge_over_them_is_refused(
        self, auth_client, organization, name, config
    ):
        if name == "bedrock":
            cred = _bedrock(organization, None, encrypted_credentials=self.UNREADABLE)
        else:
            cred = _credential(organization, encrypted_credentials=self.UNREADABLE)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = _update(auth_client, name=name, **config)

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == SAVED_CREDENTIALS_UNREADABLE
        push.assert_not_called()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == self.UNREADABLE
        assert cred.models_list == ["model-a"]


# -- Bedrock rows saved with part of the AWS keys --------------------------


@pytest.mark.integration
@pytest.mark.api
class TestPartialSavedAwsKeys:
    def _update_bedrock(self, client, **config):
        return _update(
            client,
            name="bedrock",
            base_url=BEDROCK_URL,
            api_format="bedrock",
            **config,
        )

    def test_a_full_pair_completes_a_partial_row(self, auth_client, organization):
        cred = _bedrock(
            organization,
            {"aws_access_key_id": "synthetic-id-0001", "aws_region": "eu-west-1"},
        )

        with patch(GATEWAY_PUSH, return_value=True):
            response = self._update_bedrock(auth_client, **AWS_PAIR)

        assert response.status_code == 200, response.json()
        assert _stored(cred) == {**AWS_PAIR, "aws_region": "eu-west-1"}

    def test_a_secret_merged_over_a_saved_key_id_completes_the_pair(
        self, auth_client, organization
    ):
        saved = {"aws_access_key_id": "synthetic-id-0001", "aws_region": "eu-west-1"}
        cred = _bedrock(organization, saved)

        with patch(GATEWAY_PUSH, return_value=True):
            response = self._update_bedrock(
                auth_client, aws_secret_access_key="synthetic-aws-secret-0003"
            )

        assert response.status_code == 200, response.json()
        assert _stored(cred) == {
            **saved,
            "aws_secret_access_key": "synthetic-aws-secret-0003",
        }

    @pytest.mark.parametrize(
        "sent",
        [
            {},
            {"aws_secret_access_key": "synthetic-aws-secret-0003"},
            {"aws_session_token": "synthetic-session-0003"},
        ],
    )
    def test_a_save_that_leaves_no_pair_is_refused(
        self, auth_client, organization, sent
    ):
        # A region alone, or with one AWS key, signs nothing.
        cred = _bedrock(organization, {"aws_region": "eu-west-1"})
        saved = bytes(cred.encrypted_credentials)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = self._update_bedrock(auth_client, **sent)

        assert response.status_code == 400, response.json()
        assert "credentials are required" in response.json()["message"]
        push.assert_not_called()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved

    @pytest.mark.parametrize(
        ("sent", "missing"),
        [
            (
                {"aws_secret_access_key": "synthetic-aws-secret-0004"},
                "aws_access_key_id",
            ),
            (
                {
                    "api_key": "synthetic-api-key-0004",
                    "aws_session_token": "synthetic-session-0004",
                },
                "aws_access_key_id, aws_secret_access_key",
            ),
        ],
    )
    def test_an_aws_key_beside_an_api_key_needs_the_pair(
        self, auth_client, organization, sent, missing
    ):
        # The api_key alone lets the row sign, so only the pair check stops
        # a secret or a session token being stored without its key id.
        cred = _bedrock(organization, {"api_key": "synthetic-api-key-0003"})
        saved = bytes(cred.encrypted_credentials)

        with patch(GATEWAY_PUSH, return_value=True) as push:
            response = self._update_bedrock(auth_client, **sent)

        assert response.status_code == 400, response.json()
        assert f"Missing: {missing}." in response.json()["message"]
        push.assert_not_called()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved


# -- create and PUT need the AWS pair ---------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestCreateAndPutNeedTheAwsPair:
    @pytest.mark.parametrize(
        ("sent", "missing"),
        [
            ({"aws_secret_access_key": "synthetic-x"}, "aws_access_key_id"),
            ({"aws_access_key_id": "synthetic-x"}, "aws_secret_access_key"),
            (
                {"aws_session_token": "synthetic-x"},
                "aws_access_key_id, aws_secret_access_key",
            ),
        ],
    )
    def test_create_refuses_part_of_the_pair(
        self, auth_client, organization, sent, missing
    ):
        with patch(PUSH, return_value=True) as push:
            response = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "bedrock",
                    "credentials": {**sent, "aws_region": "eu-west-1"},
                    "base_url": BEDROCK_URL,
                    "api_format": "bedrock",
                },
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert f"Missing: {missing}." in str(response.json())
        assert "synthetic-x" not in response.content.decode()
        push.assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization
        ).exists()

    def test_create_saves_the_full_pair(self, auth_client, organization):
        with patch(PUSH, return_value=True):
            response = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "bedrock",
                    "credentials": {**AWS_PAIR, "aws_region": "eu-west-1"},
                    "base_url": BEDROCK_URL,
                    "api_format": "bedrock",
                },
                format="json",
            )

        assert response.status_code == 201, response.json()
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="bedrock"
        )
        assert _stored(cred) == {**AWS_PAIR, "aws_region": "eu-west-1"}

    @pytest.mark.parametrize(
        ("sent", "missing"),
        [
            ({"aws_secret_access_key": "synthetic-x"}, "aws_access_key_id"),
            ({"aws_access_key_id": "synthetic-x"}, "aws_secret_access_key"),
        ],
    )
    def test_put_refuses_part_of_the_pair(
        self, auth_client, organization, sent, missing
    ):
        saved = {**AWS_PAIR, "aws_region": "eu-west-1"}
        cred = _bedrock(organization, saved)

        with patch(PUSH, return_value=True) as push:
            response = auth_client.put(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"credentials": {**sent, "aws_region": "eu-west-1"}},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert f"Missing: {missing}." in str(response.json())
        push.assert_not_called()
        assert _stored(cred) == saved


# -- the move check follows the URL the gateway builds ----------------------


def _row(**fields):
    values = {
        "provider_name": "custom",
        "base_url": SAVED_URL,
        "api_format": "openai",
        "extra_config": {},
    }
    values.update(fields)
    return SimpleNamespace(**values)


class TestMoveCheckFollowsTheGatewayUrl:
    @pytest.mark.parametrize(
        ("row", "sent"),
        [
            # OpenRouter's System One default prefix is /api/alpha, so a
            # stated /v1 sends the key to another path.
            (
                _row(base_url="https://openrouter.ai", api_format="systemone"),
                {"api_path_prefix": "/v1"},
            ),
            (
                _row(
                    base_url="https://openrouter.ai",
                    api_format="systemone",
                    extra_config={"api_path_prefix": "/v1"},
                ),
                {},
            ),
            # Picked from the provider ID when the host names no vendor.
            (
                _row(
                    provider_name="openrouter-decider",
                    base_url="https://decider.provider.example",
                    api_format="systemone",
                ),
                {"api_path_prefix": "/v1"},
            ),
            # No base_url: the gateway may build it from the operator's entry,
            # in another format, and still applies the stated prefix.
            (_row(base_url="", api_format="cohere"), {"api_path_prefix": "/x"}),
            # Blank api_format with a base_url: the gateway infers openai (or
            # systemone for typesafe) and applies the prefix.
            (_row(api_format=""), {"api_path_prefix": "/other"}),
            (_row(api_format=""), {"api_path_prefix": ""}),
            (
                _row(api_format="", extra_config={"api_path_prefix": "/v2"}),
                {},
            ),
            (
                _row(
                    provider_name="typesafe",
                    base_url="https://openrouter.ai",
                    api_format="",
                ),
                {"api_path_prefix": "/v1"},
            ),
            # Case-sensitive gateway inference defaults capitalized IDs to openai.
            (
                _row(provider_name="Anthropic", api_format=""),
                {"api_path_prefix": "/other"},
            ),
            # Model listing falls back to openai when api_format is blank.
            (
                _row(provider_name="deepgram", api_format=""),
                {"api_path_prefix": "/other"},
            ),
        ],
    )
    def test_a_prefix_change_the_gateway_applies_is_a_move(self, row, sent):
        assert changes_destination(row, {"extra_config": sent}) is True

    @pytest.mark.parametrize(
        ("row", "sent"),
        [
            # The vendor's own default, stated or not, is the same URL.
            (
                _row(base_url="https://openrouter.ai", api_format="systemone"),
                {"api_path_prefix": "/api/alpha"},
            ),
            (
                _row(base_url="https://api.typesafe.ai", api_format="systemone"),
                {"api_path_prefix": "/v1"},
            ),
            # What the config read shows for an unstated prefix, sent back by
            # the dialog.
            (_row(base_url=""), {"api_path_prefix": "/v1"}),
            (_row(base_url="", api_format="cohere"), {}),
            (_row(api_format=""), {"api_path_prefix": "/v1"}),
            # A format that ignores the prefix, on its own base_url.
            (_row(api_format="anthropic"), {"api_path_prefix": "/x"}),
            (
                _row(provider_name="anthropic", api_format=""),
                {"api_path_prefix": "/x"},
            ),
            (
                _row(provider_name="cohere", api_format=""),
                {"api_path_prefix": "/x"},
            ),
        ],
    )
    def test_the_same_gateway_url_is_not_a_move(self, row, sent):
        assert changes_destination(row, {"extra_config": sent}) is False

    @pytest.mark.parametrize(
        "sent", ["https://api.openai.com?", "https://api.openai.com#"]
    )
    def test_an_empty_query_or_fragment_is_a_move(self, sent):
        row = _row(base_url="https://api.openai.com")
        same = {"base_url": "https://api.openai.com/"}

        assert changes_destination(row, {"base_url": sent}) is True
        assert changes_destination(row, same) is False

    def test_patch_asks_for_the_key_to_state_an_openrouter_prefix(
        self, auth_client, organization
    ):
        cred = _credential(
            organization,
            provider_name="openrouter",
            base_url="https://openrouter.ai",
            api_format="systemone",
        )

        with patch(PUSH, return_value=True) as push:
            response = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"extra_config": {"api_path_prefix": "/v1"}},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}

    def test_patch_asks_for_the_key_to_change_a_blank_format_prefix(
        self, auth_client, organization
    ):
        cred = _credential(
            organization,
            provider_name="custom",
            base_url=SAVED_URL,
            api_format="",
        )

        with patch(PUSH, return_value=True) as push:
            response = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"extra_config": {"api_path_prefix": "/other"}},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}

    def test_update_provider_asks_for_the_key_to_change_a_blank_format_prefix(
        self, auth_client, organization
    ):
        cred = _credential(
            organization,
            provider_name="custom",
            base_url=SAVED_URL,
            api_format="",
        )

        with patch(GATEWAY_PUSH, return_value=True) as push:
            rejected = _update(auth_client, api_format="", api_path_prefix="/other")
            same_prefix = _update(auth_client, api_format="", api_path_prefix="/v1")

        assert rejected.status_code == 400, rejected.json()
        assert "Re-enter the API key" in rejected.json()["message"]
        assert same_prefix.status_code == 200, same_prefix.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {"api_path_prefix": "/v1"}
        assert cred.models_list == ["model-b"]

    @pytest.mark.parametrize("provider_name", ["custom", "deepgram"])
    def test_fetch_models_asks_for_the_key_to_change_a_blank_format_prefix(
        self, auth_client, organization, provider_name
    ):
        _credential(
            organization,
            provider_name=provider_name,
            base_url="https://api.provider.example",
            api_format="",
        )

        with patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session"
        ) as build_session:
            response = auth_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": provider_name, "api_path_prefix": "/other"},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        build_session.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
def test_patch_asks_for_the_key_for_a_query_mark_on_the_saved_url(
    auth_client, organization
):
    cred = _credential(organization, base_url="https://api.provider.example")

    with patch(PUSH, return_value=True) as push:
        response = auth_client.patch(
            f"{CREDENTIALS_URL}{cred.id}/",
            {"base_url": "https://api.provider.example?"},
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert "Re-enter the API key" in response.json()["message"]
    push.assert_not_called()
    cred.refresh_from_db()
    assert cred.base_url == "https://api.provider.example"


@pytest.mark.usefixtures("empty_metadata_properties")
@patch("agentcc.services.config_push._load_routing_policies", return_value=[])
@patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
@patch("agentcc.services.config_push._assemble_providers", return_value={})
def test_a_push_over_the_limit_counts_as_synced_for_its_replica_only(
    _providers, _policies, _routing
):
    org_id = str(uuid.uuid4())
    config = AgentccOrgConfig(organization_id=org_id, version=2)

    with patch(CLIENT) as client, patch(LIMIT, 1):
        fleet = push_org_config(org_id, config)
        replica = push_org_config(org_id, config, replica_only=True)

    assert fleet is False
    assert replica is True
    assert client.return_value.set_org_config.call_count == 2


def test_the_last_bulk_record_names_only_the_orgs_left_out():
    left_out = str(uuid.uuid4())
    remember_last_bulk_unbuilt([left_out])

    assert org_left_out_of_last_bulk(left_out) is True
    assert org_left_out_of_last_bulk(str(uuid.uuid4())) is False

    remember_last_bulk_unbuilt([])
    assert org_left_out_of_last_bulk(left_out) is False


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.cohere.com/compatibility/v1",
        "https://api.cohere.ai/compatibility/v1/",
    ],
)
def test_create_serializer_refuses_cohere_format_on_compatibility_url(base_url):
    serializer = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "credentials": {"api_key": "cohere-test-key"},
            "base_url": base_url,
            "api_format": "cohere",
        }
    )

    assert not serializer.is_valid()
    assert "api_format" in serializer.errors


def test_create_serializer_allows_openai_on_compatibility_and_cohere_on_native():
    compat = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "credentials": {"api_key": "cohere-test-key"},
            "base_url": "https://api.cohere.com/compatibility/v1",
            "api_format": "openai",
        }
    )
    native = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "credentials": {"api_key": "cohere-test-key"},
            "base_url": "https://api.cohere.com",
            "api_format": "cohere",
        }
    )

    assert compat.is_valid(), compat.errors
    assert native.is_valid(), native.errors


def test_update_serializer_refuses_cohere_format_mismatch_but_allows_unrelated_patch():
    compat_row = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="openai",
    )
    bad_format = AgentccProviderCredentialUpdateSerializer(
        instance=compat_row,
        data={"api_format": "cohere"},
        partial=True,
    )
    assert not bad_format.is_valid()
    assert "api_format" in bad_format.errors

    native_row = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com",
        api_format="cohere",
    )
    bad_url = AgentccProviderCredentialUpdateSerializer(
        instance=native_row,
        data={"base_url": "https://api.cohere.com/compatibility/v1"},
        partial=True,
    )
    assert not bad_url.is_valid()
    assert "api_format" in bad_url.errors

    legacy_row = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="cohere",
    )
    unrelated = AgentccProviderCredentialUpdateSerializer(
        instance=legacy_row,
        data={"is_active": False},
        partial=True,
    )
    assert unrelated.is_valid(), unrelated.errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.cohere.com/compatibility/v1",
        "https://api.cohere.ai/compatibility/v1/",
    ],
)
def test_update_provider_refuses_cohere_format_on_compatibility_url(
    auth_client, organization, base_url
):
    with patch(GATEWAY_PUSH, return_value=True) as push:
        response = auth_client.post(
            UPDATE_URL,
            {
                "name": "cohere",
                "config": {
                    "base_url": base_url,
                    "api_format": "cohere",
                    "api_key": "cohere-test-key",
                },
            },
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert "/compatibility/v1" in response.json()["message"]
    push.assert_not_called()
