"""Validation of Unicode text in model_details and livekit_config_json."""

import json
import logging
import uuid
from collections.abc import Mapping

import pytest
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.serializers.agent_definition import (
    AgentDefinitionSerializer,
    AgentDefinitionUpdateSerializer,
)
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
)
from simulate.serializers.requests.agent_version import (
    AgentVersionCreateRequestSerializer,
)

OPERATIONS_URL = "/simulate/api/agent-definition-operations/"
CREATE_URL = "/simulate/agent-definitions/create/"
SENTINEL = "caller-sentinel-948"

JSON_FIELDS = ("model_details", "livekit_config_json")

BAD_JSON_VALUES = [
    pytest.param({"note": f"{SENTINEL}\x00value"}, id="nul-value"),
    pytest.param({f"{SENTINEL}\x00key": "ok"}, id="nul-key"),
    pytest.param({"outer": [{"inner": f"{SENTINEL}\x00nested"}]}, id="nested-nul"),
    pytest.param({"note": f"{SENTINEL}\ud800value"}, id="high-surrogate-value"),
    pytest.param({"note": f"{SENTINEL}\udc00value"}, id="low-surrogate-value"),
    pytest.param({"outer": {f"{SENTINEL}\ud800key": "ok"}}, id="surrogate-key"),
    pytest.param(f"{SENTINEL}\x00scalar", id="scalar-nul"),
    pytest.param(f"{SENTINEL}\ud800scalar", id="scalar-surrogate"),
]

VALID_JSON_VALUE = {
    "note": "café 日本語 \U0001f680",
    "literal_escape": r"\u0000",
    "nested": [1, True, None, {"ok": "value"}],
}


def _livekit_operations_payload(name: str, **overrides: object) -> dict[str, object]:
    return {
        "agent_name": name,
        "agent_type": "voice",
        "provider": "livekit_bridge",
        "inbound": True,
        "languages": ["en"],
        "description": "Greet callers.",
        "livekit_url": "wss://lk.example.com",
        "livekit_api_key": "lk-key-123456",
        "livekit_api_secret": "lk-secret-123456",
        "livekit_agent_name": "front-desk",
        **overrides,
    }


def _send_json(auth_client, method: str, url: str, payload: Mapping[str, object]):
    # json.dumps uses ensure_ascii=True so lone surrogates serialize as valid
    # JSON \ud800 escapes and reach Django's JSON parser cleanly.
    sender = getattr(auth_client, method.lower())
    return sender(url, data=json.dumps(payload), content_type="application/json")


def _assert_rejected_400(response, field: str) -> None:
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    details = body.get("details", body)
    assert field in details, body
    assert SENTINEL not in response.content.decode("utf-8")


@pytest.mark.unit
class TestAgentDefinitionJsonUnicodeSerializers:
    """Serializer-level validation for model_details and livekit_config_json."""

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_agent_definition_serializer_rejects_unstorable_text(
        self, field: str, bad_value: object
    ) -> None:
        payload = _livekit_operations_payload("Unit Bot", **{field: bad_value})
        serializer = AgentDefinitionSerializer(data=payload)

        assert not serializer.is_valid()
        assert field in serializer.errors
        assert SENTINEL not in str(serializer.errors)

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_agent_definition_update_serializer_rejects_unstorable_text(
        self, field: str, bad_value: object
    ) -> None:
        serializer = AgentDefinitionUpdateSerializer(
            data={field: bad_value}, partial=True
        )

        assert not serializer.is_valid()
        assert field in serializer.errors
        assert SENTINEL not in str(serializer.errors)

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_create_request_serializer_rejects_unstorable_text(
        self, field: str, bad_value: object
    ) -> None:
        payload = _livekit_operations_payload(
            "Unit Bot", commit_message="Initial version", **{field: bad_value}
        )
        serializer = AgentDefinitionCreateRequestSerializer(data=payload)

        assert not serializer.is_valid()
        assert field in serializer.errors
        assert SENTINEL not in str(serializer.errors)

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_edit_and_version_serializers_reject_unstorable_text(
        self, field: str, bad_value: object
    ) -> None:
        for serializer_cls in (
            AgentDefinitionEditRequestSerializer,
            AgentVersionCreateRequestSerializer,
        ):
            serializer = serializer_cls(data={field: bad_value})
            assert not serializer.is_valid()
            assert field in serializer.errors
            assert SENTINEL not in str(serializer.errors)

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize(
        "good_value",
        [None, {}, VALID_JSON_VALUE],
        ids=["null", "empty-dict", "valid-unicode"],
    )
    def test_serializers_accept_valid_json_values(
        self, field: str, good_value: object
    ) -> None:
        ops = AgentDefinitionSerializer(
            data=_livekit_operations_payload("Valid Bot", **{field: good_value})
        )
        assert ops.is_valid(), ops.errors

        update = AgentDefinitionUpdateSerializer(data={field: good_value}, partial=True)
        assert update.is_valid(), update.errors

        create = AgentDefinitionCreateRequestSerializer(
            data=_livekit_operations_payload(
                "Valid Bot", commit_message="Initial version", **{field: good_value}
            )
        )
        assert create.is_valid(), create.errors

        edit = AgentDefinitionEditRequestSerializer(data={field: good_value})
        assert edit.is_valid(), edit.errors

        version = AgentVersionCreateRequestSerializer(data={field: good_value})
        assert version.is_valid(), version.errors


@pytest.mark.django_db
@pytest.mark.api
class TestAgentDefinitionJsonUnicodeAPI:
    """API-level validation rejects unstorable JSON before saving or logging."""

    @pytest.fixture
    def livekit_agent(self, auth_client):
        name = f"LiveKit JSON Agent {uuid.uuid4().hex[:8]}"
        payload = _livekit_operations_payload(
            name,
            model_details={"provider": "openai"},
            livekit_config_json={"room": "lobby"},
        )
        response = _send_json(auth_client, "POST", OPERATIONS_URL, payload)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return AgentDefinition.no_workspace_objects.get(id=response.json()["id"])

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_operations_post_rejects_unstorable_text_without_saving(
        self, auth_client, caplog, field: str, bad_value: object
    ) -> None:
        name = f"Rejected Post {uuid.uuid4().hex[:8]}"
        payload = _livekit_operations_payload(name, **{field: bad_value})

        with caplog.at_level(logging.ERROR):
            response = _send_json(auth_client, "POST", OPERATIONS_URL, payload)

        _assert_rejected_400(response, field)
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert not any(SENTINEL in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("method", ["PATCH", "PUT"])
    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize("bad_value", BAD_JSON_VALUES)
    def test_operations_update_rejects_unstorable_text_without_mutating(
        self,
        auth_client,
        livekit_agent,
        caplog,
        method: str,
        field: str,
        bad_value: object,
    ) -> None:
        url = f"{OPERATIONS_URL}{livekit_agent.id}/"
        if method == "PATCH":
            payload: dict[str, object] = {field: bad_value}
        else:
            payload = _livekit_operations_payload(
                livekit_agent.agent_name, **{field: bad_value}
            )

        with caplog.at_level(logging.ERROR):
            response = _send_json(auth_client, method, url, payload)

        _assert_rejected_400(response, field)
        livekit_agent.refresh_from_db()
        assert livekit_agent.model_details == {"provider": "openai"}
        version = (
            AgentVersion.no_workspace_objects.filter(agent_definition=livekit_agent)
            .order_by("-version_number")
            .first()
        )
        assert version is not None
        creds = ProviderCredentials.objects.get(agent_version=version)
        assert creds.config_json == {"room": "lobby"}
        assert not any(SENTINEL in record.getMessage() for record in caplog.records)

    def test_operations_post_and_patch_store_valid_unicode_json(
        self, auth_client
    ) -> None:
        name = f"Unicode Roundtrip {uuid.uuid4().hex[:8]}"
        payload = _livekit_operations_payload(
            name,
            model_details=VALID_JSON_VALUE,
            livekit_config_json=VALID_JSON_VALUE,
        )
        created = _send_json(auth_client, "POST", OPERATIONS_URL, payload)
        assert created.status_code == status.HTTP_201_CREATED, created.content

        agent = AgentDefinition.no_workspace_objects.get(id=created.json()["id"])
        assert agent.model_details == VALID_JSON_VALUE
        version = (
            AgentVersion.no_workspace_objects.filter(agent_definition=agent)
            .order_by("-version_number")
            .first()
        )
        assert version is not None
        creds = ProviderCredentials.objects.get(agent_version=version)
        assert creds.config_json == VALID_JSON_VALUE

        updated_json: dict[str, object] = {
            "note": "updated café \U0001f680",
            "literal": r"\u0000",
        }
        patched = _send_json(
            auth_client,
            "PATCH",
            f"{OPERATIONS_URL}{agent.id}/",
            {"model_details": updated_json, "livekit_config_json": updated_json},
        )
        assert patched.status_code == status.HTTP_200_OK, patched.content
        agent.refresh_from_db()
        creds.refresh_from_db()
        assert agent.model_details == updated_json
        assert creds.config_json == updated_json

    @pytest.mark.parametrize("field", JSON_FIELDS)
    @pytest.mark.parametrize(
        "bad_value",
        [
            pytest.param({"note": f"{SENTINEL}\x00value"}, id="nul-value"),
            pytest.param({f"{SENTINEL}\ud800key": "ok"}, id="surrogate-key"),
        ],
    )
    def test_create_edit_and_version_routes_reject_unstorable_text(
        self, auth_client, livekit_agent, field: str, bad_value: object
    ) -> None:
        create_name = f"Rejected Create {uuid.uuid4().hex[:8]}"
        create_payload = _livekit_operations_payload(
            create_name,
            commit_message="Initial version",
            **{field: bad_value},
        )
        create_resp = _send_json(auth_client, "POST", CREATE_URL, create_payload)
        _assert_rejected_400(create_resp, field)
        assert not AgentDefinition.no_workspace_objects.filter(
            agent_name=create_name
        ).exists()

        edit_resp = _send_json(
            auth_client,
            "PUT",
            f"/simulate/agent-definitions/{livekit_agent.id}/edit/",
            {field: bad_value},
        )
        _assert_rejected_400(edit_resp, field)
        livekit_agent.refresh_from_db()
        assert livekit_agent.model_details == {"provider": "openai"}

        versions_before = AgentVersion.no_workspace_objects.filter(
            agent_definition=livekit_agent
        ).count()
        version_resp = _send_json(
            auth_client,
            "POST",
            f"/simulate/agent-definitions/{livekit_agent.id}/versions/create/",
            {"commit_message": "Next version", field: bad_value},
        )
        _assert_rejected_400(version_resp, field)
        assert (
            AgentVersion.no_workspace_objects.filter(
                agent_definition=livekit_agent
            ).count()
            == versions_before
        )
