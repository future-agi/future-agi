from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.authentication import (
    AgentFixEngineAuthentication,
    HarnessAttemptAuthentication,
    HarnessConversationAuthentication,
)
from simulate.models import AgentDefinition, AgentFixRun, AgentVersion
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    hash_secret,
    register_attempt,
)
from simulate.services.hosted_harness_conversation import (
    enqueue_message,
    issue_conversation_capability,
)

pytestmark = pytest.mark.django_db

ATTEMPTS_BASE = "/simulate/api/harness/attempts"
CONVERSATIONS_BASE = "/simulate/api/harness/conversations"
ENGINE_BASE = "/simulate/api/agent-fix-engine"
FIX_RUN_TOKEN = "engine-capability-token-1"
SAMPLE_DIGEST = "a" * 64
SAMPLE_RUN_UUID = "11111111-1111-1111-1111-111111111111"

MALFORMED_IDS = [
    "not-a-uuid",
    "12345",
    "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz",
]

ATTEMPT_ROUTES = [
    ("post", "usage/", "json"),
    ("post", "events/", "json"),
    ("post", "results/", "json"),
    ("post", "scenarios/", "json"),
    ("post", "ingress/", "json"),
    ("post", "artifacts/manifest/", "json"),
    ("put", f"artifacts/{SAMPLE_DIGEST}/", "binary"),
]

CONVERSATION_ROUTES = [
    ("get", "commands/?after=0", "none"),
    ("post", "events/", "json"),
    ("get", "run-status/", "none"),
    ("post", "adjust/", "json"),
    ("post", "rerun/", "json"),
    ("get", "session-store/", "none"),
    ("post", "session-store/append/", "json"),
    ("put", "workspace/", "binary"),
    ("post", "scenarios/", "json"),
    ("post", "publish/", "json"),
    ("post", "runs/", "json"),
    ("post", "runs/start/", "json"),
    ("post", "overview/", "json"),
]

ENGINE_ROUTES = [
    ("get", "brief/", "none"),
    ("get", "source/", "none"),
    ("get", "submitted/", "none"),
    ("post", "candidates/", "multipart"),
    ("post", "check-runs/", "json"),
    ("get", f"check-runs/{SAMPLE_RUN_UUID}/", "none"),
    ("post", "report/", "json"),
]


def _hosted_payload() -> dict:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }


def _attempt_headers(capability) -> dict[str, str]:
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_FENCE": capability.fence,
    }


def _conversation_headers(capability) -> dict[str, str]:
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_CONVERSATION_FENCE": capability.fence,
    }


def _send(client: APIClient, method: str, url: str, body_kind: str, headers: dict):
    if body_kind == "none":
        return getattr(client, method)(url, **headers)
    if body_kind == "binary":
        return getattr(client, method)(
            url,
            b"",
            content_type="application/octet-stream",
            **headers,
        )
    if body_kind == "multipart":
        return getattr(client, method)(url, {}, **headers)
    return getattr(client, method)(url, {}, format="json", **headers)


@pytest.fixture
def attempt_channel(organization):
    job, _ = create_hosted_job(
        organization,
        _hosted_payload(),
        idempotency_key=f"attempt-invalid-id-{uuid.uuid4()}",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    return job, capability


@pytest.fixture
def conversation_channel(organization):
    job, _ = create_hosted_job(
        organization,
        _hosted_payload(),
        idempotency_key=f"conversation-invalid-id-{uuid.uuid4()}",
    )
    conversation, command, _ = enqueue_message(
        job,
        content="Synthetic request",
        client_request_id=f"msg-{uuid.uuid4()}",
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="synthetic-sandbox",
        attempt=None,
        ttl_seconds=600,
    )
    return conversation, command, capability


@pytest.fixture
def armed_fix_run(user, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="Support agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="support",
        provider="vapi",
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=definition.organization,
        workspace=definition.workspace,
        description="prompt v1",
        commit_message="prompt v1",
        status="active",
    )
    environment, _ = create_hosted_job(
        user.organization,
        _hosted_payload(),
        idempotency_key=f"fix-run-invalid-id-{uuid.uuid4()}",
        workspace=workspace,
    )
    return AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        base_agent_version=version,
        state=AgentFixRun.State.RUNNING,
        started_at=timezone.now(),
        token_hash=hash_secret(FIX_RUN_TOKEN),
        token_expires_at=timezone.now() + timedelta(hours=1),
        request=FixRequest(
            target_scenario_keys=["refund-request"],
            failing_sub_goals=["refund_issued"],
            surfaces=[Surface.PROMPT],
            budget_usd=5,
            max_minutes=60,
        ).model_dump(mode="json"),
    )


@pytest.fixture
def user_bearer_token(user) -> str:
    response = APIClient().post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert response.status_code == 200, response.content
    return response.json()["access"]


class TestHarnessAttemptCallbackInvalidIds:
    @pytest.mark.parametrize("bad_id", MALFORMED_IDS)
    def test_events_with_non_uuid_matches_unknown_uuid_404(
        self, attempt_channel, bad_id
    ):
        _, capability = attempt_channel
        client = APIClient()
        headers = _attempt_headers(capability)

        unknown = client.post(
            f"{ATTEMPTS_BASE}/{uuid.uuid4()}/events/",
            {},
            format="json",
            **headers,
        )
        malformed = client.post(
            f"{ATTEMPTS_BASE}/{bad_id}/events/",
            {},
            format="json",
            **headers,
        )

        assert (unknown.status_code, unknown.json()["error"]) == (
            404,
            "attempt_not_found",
        )
        assert (malformed.status_code, malformed.json()) == (
            unknown.status_code,
            unknown.json(),
        )

    @pytest.mark.parametrize(("method", "suffix", "body_kind"), ATTEMPT_ROUTES)
    def test_every_attempt_route_returns_404_for_non_uuid_id(
        self, attempt_channel, method, suffix, body_kind
    ):
        _, capability = attempt_channel
        response = _send(
            APIClient(),
            method,
            f"{ATTEMPTS_BASE}/not-a-uuid/{suffix}",
            body_kind,
            _attempt_headers(capability),
        )

        assert response.status_code == 404, response.content
        assert response.json()["error"] == "attempt_not_found"
        assert response.json()["retryable"] is False

    def test_valid_attempt_uuid_still_authenticates_events(self, attempt_channel):
        job, capability = attempt_channel
        payload = {"from": None, "to": "running"}
        event = {
            "event_id": "event-1",
            "job_id": str(job.id),
            "attempt_id": str(capability.attempt.id),
            "attempt_number": 1,
            "sequence": 1,
            "emitted_at": "2026-08-25T10:14:03.412Z",
            "stage": "running",
            "type": "stage_changed",
            "payload": payload,
            "digest": canonical_digest(payload),
        }

        response = APIClient().post(
            f"{ATTEMPTS_BASE}/{capability.attempt.id}/events/",
            {"schema_version": "futureagi.harness-event.v1", "events": [event]},
            format="json",
            **_attempt_headers(capability),
        )

        assert response.status_code == 200, response.content
        assert response.json() == {"acked_through_sequence": 1, "rejected": []}


class TestHarnessConversationCallbackInvalidIds:
    @pytest.mark.parametrize("bad_id", MALFORMED_IDS)
    def test_commands_with_non_uuid_matches_unknown_uuid_404(
        self, conversation_channel, bad_id
    ):
        _, _, capability = conversation_channel
        client = APIClient()
        headers = _conversation_headers(capability)

        unknown = client.get(
            f"{CONVERSATIONS_BASE}/{uuid.uuid4()}/commands/?after=0",
            **headers,
        )
        malformed = client.get(
            f"{CONVERSATIONS_BASE}/{bad_id}/commands/?after=0",
            **headers,
        )

        assert (unknown.status_code, unknown.json()["error"]) == (
            404,
            "conversation_lease_not_found",
        )
        assert (malformed.status_code, malformed.json()) == (
            unknown.status_code,
            unknown.json(),
        )

    @pytest.mark.parametrize(("method", "suffix", "body_kind"), CONVERSATION_ROUTES)
    def test_every_conversation_route_returns_404_for_non_uuid_id(
        self, conversation_channel, method, suffix, body_kind
    ):
        _, _, capability = conversation_channel
        response = _send(
            APIClient(),
            method,
            f"{CONVERSATIONS_BASE}/not-a-uuid/{suffix}",
            body_kind,
            _conversation_headers(capability),
        )

        assert response.status_code == 404, response.content
        assert response.json()["error"] == "conversation_lease_not_found"
        assert response.json()["retryable"] is False

    def test_valid_conversation_uuid_still_authenticates_commands(
        self, conversation_channel
    ):
        conversation, command, capability = conversation_channel

        response = APIClient().get(
            f"{CONVERSATIONS_BASE}/{conversation.id}/commands/?after=0",
            **_conversation_headers(capability),
        )

        assert response.status_code == 200, response.content
        assert response.json()["commands"][0]["message_id"] == str(command.id)


class TestAgentFixEngineInvalidIds:
    @pytest.mark.parametrize("bad_id", MALFORMED_IDS)
    def test_brief_with_user_bearer_and_non_uuid_matches_unknown_uuid_401(
        self, user_bearer_token, bad_id
    ):
        client = APIClient()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {user_bearer_token}"}

        unknown = client.get(f"{ENGINE_BASE}/{uuid.uuid4()}/brief/", **headers)
        malformed = client.get(f"{ENGINE_BASE}/{bad_id}/brief/", **headers)

        assert (unknown.status_code, unknown.json()["error"]) == (
            401,
            "authentication_invalid",
        )
        assert (malformed.status_code, malformed.json()) == (
            unknown.status_code,
            unknown.json(),
        )

    @pytest.mark.parametrize(("method", "suffix", "body_kind"), ENGINE_ROUTES)
    def test_every_engine_route_returns_401_for_non_uuid_with_user_bearer(
        self, user_bearer_token, method, suffix, body_kind
    ):
        response = _send(
            APIClient(),
            method,
            f"{ENGINE_BASE}/not-a-uuid/{suffix}",
            body_kind,
            {"HTTP_AUTHORIZATION": f"Bearer {user_bearer_token}"},
        )

        assert response.status_code == 401, response.content
        assert response.json()["error"] == "authentication_invalid"
        assert response.json()["retryable"] is False

    @pytest.mark.parametrize("bad_id", MALFORMED_IDS)
    def test_brief_with_fix_run_capability_and_non_uuid_returns_401(
        self, armed_fix_run, bad_id
    ):
        response = APIClient().get(
            f"{ENGINE_BASE}/{bad_id}/brief/",
            HTTP_AUTHORIZATION=f"Bearer {FIX_RUN_TOKEN}",
        )

        assert response.status_code == 401, response.content
        assert response.json()["error"] == "authentication_invalid"
        assert response.json()["retryable"] is False

    def test_valid_fix_run_uuid_still_authenticates_engine_route(self, armed_fix_run):
        response = APIClient().get(
            f"{ENGINE_BASE}/{armed_fix_run.id}/submitted/",
            HTTP_AUTHORIZATION=f"Bearer {FIX_RUN_TOKEN}",
        )

        assert response.status_code == 404, response.content
        assert response.json()["error"] == "not_found"


class TestCallbackAuthenticatorsDirect:
    @pytest.mark.parametrize("kwarg_name", ["pk", "attempt_id"])
    def test_attempt_authenticator_maps_non_uuid_to_404(self, kwarg_name):
        request = RequestFactory().post(
            "/",
            HTTP_AUTHORIZATION="Bearer token-value",
            HTTP_X_HARNESS_FENCE="fence-value",
        )
        request.resolver_match = SimpleNamespace(kwargs={kwarg_name: "not-a-uuid"})

        with pytest.raises(HostedHarnessError) as exc_info:
            HarnessAttemptAuthentication().authenticate(request)

        assert (exc_info.value.status_code, exc_info.value.code) == (
            404,
            "attempt_not_found",
        )

    @pytest.mark.parametrize("kwarg_name", ["pk", "conversation_id"])
    def test_conversation_authenticator_maps_non_uuid_to_404(self, kwarg_name):
        request = RequestFactory().get(
            "/",
            HTTP_AUTHORIZATION="Bearer token-value",
            HTTP_X_HARNESS_CONVERSATION_FENCE="fence-value",
        )
        request.resolver_match = SimpleNamespace(kwargs={kwarg_name: "not-a-uuid"})

        with pytest.raises(HostedHarnessError) as exc_info:
            HarnessConversationAuthentication().authenticate(request)

        assert (exc_info.value.status_code, exc_info.value.code) == (
            404,
            "conversation_lease_not_found",
        )

    def test_agent_fix_engine_authenticator_maps_non_uuid_to_401(self):
        request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer token-value")
        request.resolver_match = SimpleNamespace(kwargs={"pk": "not-a-uuid"})

        with pytest.raises(HostedHarnessError) as exc_info:
            AgentFixEngineAuthentication().authenticate(request)

        assert (exc_info.value.status_code, exc_info.value.code) == (
            401,
            "authentication_invalid",
        )
