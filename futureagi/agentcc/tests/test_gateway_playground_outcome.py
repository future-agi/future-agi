"""test-playground reports whether the gateway blocked or let a guardrail hit through."""

import os
import subprocess
from unittest.mock import MagicMock, patch

import httpx
import pytest
from rest_framework import status

from agentcc.models import AgentccOrgConfig, AgentccProviderCredential
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from integrations.services.credentials import CredentialManager

TRIGGERED = {"x-agentcc-guardrail-triggered": "true"}


def _run_playground(auth_client, status_code, headers):
    client = MagicMock()
    client.run_playground.return_value = (status_code, {}, headers)
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        response = auth_client.post(
            "/agentcc/gateways/default/test-playground/",
            {"prompt": "hello", "model": "gpt-4o-mini"},
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["status_code"] == status_code
    assert result["guardrail_headers"] == headers
    return result["blocked"], result["warned"]


@pytest.mark.integration
@pytest.mark.api
class TestPlaygroundOutcome:
    @pytest.mark.parametrize(
        ("status_code", "headers", "expected"),
        [
            # A warn or log hit: the gateway answers 200 and marks it.
            (200, TRIGGERED, (False, True)),
            (200, {"X-Agentcc-Guardrail-Triggered": "true"}, (False, True)),
            # Nothing triggered.
            (200, {}, (False, False)),
            (200, {"x-agentcc-guardrail-triggered": "false"}, (False, False)),
            # A block is a block, whatever the header says.
            (403, TRIGGERED, (True, False)),
            (446, TRIGGERED, (True, False)),
            # Legacy warn status.
            (246, {}, (False, True)),
            # A provider error is not a guardrail warning.
            (502, TRIGGERED, (False, False)),
        ],
    )
    def test_reports_blocked_and_warned(
        self, auth_client, status_code, headers, expected
    ):
        assert _run_playground(auth_client, status_code, headers) == expected


@pytest.mark.parametrize(
    "code, dispatched", [(403, True), (446, True), (403, False), (404, False)]
)
def test_only_dispatched_chat_is_a_verdict(code, dispatched):
    headers = {"X-Playground-Chat": "1", **TRIGGERED} if dispatched else {}
    body = {"error": "test diagnostic"}
    response = httpx.Response(code, json=body, headers=headers)
    gateway = GatewayClient("http://gateway.invalid")
    with patch("agentcc.services.gateway_client.httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = response
        args = {"org_id": "org", "prompt": "hello", "model": "test", "config": None}
        if dispatched:
            status_code, result, returned_headers = gateway.run_playground(**args)
            assert (status_code, result) == (code, body)
            assert returned_headers["x-agentcc-guardrail-triggered"] == "true"
        else:
            with pytest.raises(GatewayClientError) as error:
                gateway.run_playground(**args)
            assert error.value.status_code == code
            assert "test diagnostic" not in str(error.value)
        post.assert_called_once()
        assert "config" not in post.call_args.kwargs["json"]


# Needs the gateway server test binary: the shards deselect it and the
# multi-process integration job runs it with -m multiworker.
@pytest.mark.multiworker
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("destination", ["A", "B"])
@pytest.mark.parametrize("case", ["key", "config"])
def test_playground_across_replicas(
    auth_client, organization, monkeypatch, destination, case
):
    """Set AGENTCC_SERVER_TEST_BINARY to the absolute path of the compiled
    `go test -c ./internal/server` binary to exercise both runtimes together.
    Only the upstream model is a stub; no sleeps, real keys or shared Redis.
    """
    binary = os.environ.get("AGENTCC_SERVER_TEST_BINARY")
    if not binary:
        pytest.skip("requires the gateway server test binary")
    guardrails = {}
    if case == "config":
        guardrails = {
            "checks": {
                "keyword-blocklist": {
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.5,
                    "config": {"words": ["restricted"]},
                },
            },
        }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, guardrails=guardrails
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "fixture"}),
        models_list=["gpt-5.5"],
    )
    with subprocess.Popen(
        [binary, "-test.run=^TestPlaygroundDjangoReplicaPair$", "-test.timeout=90s"],
        env={
            **os.environ,
            "PLAYGROUND_TEST_DESTINATION": destination,
            "PLAYGROUND_TEST_CASE": case,
            "PLAYGROUND_TEST_ORG": str(organization.id),
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as pair:
        try:
            assert pair.stdout is not None
            url = next(
                line.removeprefix("PLAYGROUND_SERVICE ").strip()
                for line in pair.stdout
                if line.startswith("PLAYGROUND_SERVICE ")
            )
            monkeypatch.setattr(
                "agentcc.services.gateway_client.AGENTCC_GATEWAY_INTERNAL_URL", url
            )
            monkeypatch.setattr(
                "agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN",
                "synthetic-keyword-admin",
            )

            prompt = "restricted" if case == "config" else "hello"
            response = auth_client.post(
                "/agentcc/gateways/default/test-playground/",
                {"prompt": prompt, "system_prompt": "Be brief."},
                format="json",
            )
            assert response.status_code == 200
            result = response.json()["result"]
            assert result["model"] == "gpt-5.5"
            assert result["warned"] is False
            if case == "config":
                assert result["status_code"] == 403 and result["blocked"]
                assert result["body"]["error"]["code"] == "content_blocked"
            else:
                assert result["status_code"] == 200 and not result["blocked"]
        finally:
            # EOF releases both servers and runs the Go assertions about the
            # destination, exact prompt, provider call count and no split calls.
            output, _ = pair.communicate(timeout=15)
        assert pair.returncode == 0, output
