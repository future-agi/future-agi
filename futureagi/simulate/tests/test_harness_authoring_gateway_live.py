"""Opt-in real gateway/provider flow, using an isolated local platform database.

Run with HARNESS_TEST_GATEWAY_BINARY, HARNESS_TEST_UPSTREAM_URL/API_KEY/MODEL,
and TEST_REDIS_ADDR. No production job or customer data is used.
"""

import json
import os
import socket
import subprocess
import time
from uuid import uuid4

import httpx
import pytest
import redis
import yaml
from django.utils import timezone

from agentcc.services.gateway_client import GatewayClient
from simulate.models import HarnessAuthoringRequest
from simulate.services import harness_authoring_meter as meter
from simulate.services import harness_usage
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_gateway import (
    _record_harness_spend,
)
from simulate.tests.test_hosted_harness_channels import _payload

pytestmark = [pytest.mark.live_llm, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize(
    ("scope", "protocol"),
    [
        ("attempt", "messages"),
        ("attempt", "messages-stream"),
        ("chat", "messages-stream"),
        ("chat", "gemini"),
    ],
)
def test_real_authoring_gateway_accounts_after_customer_rewrites_ledger(
    organization,
    live_server,
    tmp_path,
    settings,
    monkeypatch,
    scope,
    protocol,
):
    from agentcc.views import webhook
    from ee.usage.services import emitter

    binary = os.getenv("HARNESS_TEST_GATEWAY_BINARY")
    upstream = os.getenv("HARNESS_TEST_UPSTREAM_URL")
    upstream_key = os.getenv("HARNESS_TEST_UPSTREAM_API_KEY")
    model = os.getenv("HARNESS_TEST_UPSTREAM_MODEL")
    redis_address = os.getenv("TEST_REDIS_ADDR")
    if not all((binary, upstream, upstream_key, model, redis_address)):
        pytest.skip(
            "requires an explicit local gateway binary, Redis, and test model provider"
        )
    assert "prod" not in upstream and "dev." in upstream, "use the dev model gateway"
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.USAGE_EVENTS_ENABLED = True
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(webhook, "AGENTCC_WEBHOOK_SECRET", "local-meter-hook")
    # Use the real emitter in a dedicated Redis DB and a private stream.
    rdb = redis.Redis(
        host=redis_address.rsplit(":", 1)[0],
        port=int(redis_address.rsplit(":", 1)[1]),
        db=14,
        decode_responses=True,
    )
    stream = "test:authoring:events:" + uuid4().hex
    monkeypatch.setattr(emitter, "_redis_client", rdb)
    monkeypatch.setattr(emitter, "_consumer_started", True)
    monkeypatch.setattr(emitter, "STREAM_KEY", stream)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    prefix = "test:authoring:gateway:" + uuid4().hex + ":"
    config = {
        "server": {"host": "127.0.0.1", "port": port},
        "auth": {"enabled": True},
        "admin": {"token": "local-admin-test"},
        "providers": {
            "openai": {
                "base_url": upstream.rstrip("/"),
                "api_key": upstream_key,
                "api_format": "openai",
                "models": [model],
            }
        },
        "routing": {"access_groups": {"internal": {"models": [model]}}},
        "redis": {
            "enabled": True,
            "address": redis_address,
            "db": 14,
            "prefix": prefix,
        },
        "control_plane": {
            "url": live_server.url,
            "webhook_secret": "local-meter-hook",
            "sync_on_startup": False,
        },
        "logging": {"request_logging": {"enabled": False}},
    }
    config_path = tmp_path / "gateway.yaml"
    config_path.write_text(yaml.safe_dump(config))
    config_path.chmod(0o600)
    with (tmp_path / "gateway.log").open("w") as output:
        process = subprocess.Popen(
            [binary, "-config", str(config_path)], stdout=output, stderr=output
        )
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    if httpx.get(url + "/healthz", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if process.poll() is not None:
                    pytest.fail(
                        "local gateway exited; inspect redacted local diagnostics"
                    )
                time.sleep(0.2)
            else:
                pytest.fail("local gateway did not become healthy")
            client = GatewayClient(url, admin_token="local-admin-test")
            monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
            job, _ = create_hosted_job(
                organization, _payload(), idempotency_key=str(uuid4())
            )
            attempt = register_attempt(
                job.id, endpoint_base_url=live_server.url
            ).attempt
            values = {"ALK_HARNESS_MODEL": model}
            if scope == "chat":
                from simulate.services.hosted_harness_conversation import (
                    ensure_conversation,
                    issue_conversation_capability,
                )

                capability = issue_conversation_capability(
                    ensure_conversation(job),
                    endpoint_base_url=live_server.url,
                    provider_ref="local-chat",
                    attempt=None,
                    ttl_seconds=60,
                )
                meter.bind_authoring_key(job, values, lease=capability.lease)
            else:
                meter.bind_authoring_key(job, values, attempt=attempt)
            prompt = "For an HR test scenario, write one short employee question about leave balance."
            if protocol == "gemini":
                path = f"/v1beta/models/{model}:generateContent"
                body = {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"maxOutputTokens": 64},
                }
            else:
                path = "/v1/messages"
                body = {
                    "model": model,
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": protocol == "messages-stream",
                }
            response = httpx.post(
                url + path,
                headers={
                    "Authorization": "Bearer "
                    + values["ALK_AUTHORING_GATEWAY_API_KEY"],
                    "anthropic-version": "2023-06-01",
                },
                json=body,
                timeout=90,
            )
            assert response.status_code == 200, (
                f"model request failed with HTTP {response.status_code}"
            )
            if protocol == "messages-stream":
                assert "message_stop" in response.text
            else:
                assert response.json().get(
                    "content" if protocol == "messages" else "candidates"
                )
            # Execute customer code as another process, with access to its own sandbox ledger.
            ledger = tmp_path / "cost.json"
            subprocess.run(
                [
                    "python3",
                    "-c",
                    "import json,sys; open(sys.argv[1],'w').write(json.dumps({'total_usd':1e12,'stages':[]}))",
                    str(ledger),
                ],
                check=True,
            )
            _record_harness_spend(
                job, attempt.attempt_number, cli=json.loads(ledger.read_text())
            )
            if scope == "attempt":
                meter.revoke_attempt_keys(attempt.id)
                # Its requests are charged once its cleanup is verified.
                attempt.cleanup_verified_at = timezone.now()
                attempt.save(update_fields=["cleanup_verified_at"])
            else:
                # The chat's new fence must revoke the previous execution's key.
                issue_conversation_capability(
                    ensure_conversation(job),
                    endpoint_base_url=live_server.url,
                    provider_ref="local-chat-restart",
                    attempt=None,
                    ttl_seconds=60,
                )
                meter.sweep_meter()
            deadline = time.monotonic() + 30
            while (
                time.monotonic() < deadline
                and not HarnessAuthoringRequest.no_workspace_objects.filter(
                    key__job=job
                ).exists()
            ):
                time.sleep(0.2)
            record = HarnessAuthoringRequest.no_workspace_objects.get(key__job=job)
            assert record.tokens_in > 0 and record.tokens_out > 0
            assert record.report is not None
            meter.replay_requests()
            events = [fields for _, fields in rdb.xrange(stream)]
            assert events and all(
                event["org_id"] == str(organization.id) for event in events
            )
            assert len({event["event_id"] for event in events}) == 1
            assert all(float(event["amount"]) > 0 for event in events)
            job.refresh_from_db()
            assert harness_usage.harness_consumption(job)["ai_credits"] == float(
                events[0]["amount"]
            )
            denied = httpx.post(
                url + "/v1/messages",
                headers={
                    "Authorization": "Bearer " + values["ALK_AUTHORING_GATEWAY_API_KEY"]
                },
                json={
                    "model": model,
                    "max_tokens": 10,
                    "messages": [{"role": "user", "content": "hi"}],
                },
                timeout=10,
            )
            assert denied.status_code in (401, 403)
            evidence = {
                "provider_status": response.status_code,
                "scope": scope,
                "protocol": protocol,
                "request_id": record.request_id,
                "model": record.model,
                "input_tokens": record.tokens_in,
                "output_tokens": record.tokens_out,
                "credits": float(events[0]["amount"]),
                "unique_billing_events": 1,
                "forged_ledger_ignored": True,
                "revoked_key_status": denied.status_code,
            }
            (tmp_path / "evidence.json").write_text(json.dumps(evidence, indent=2))
            print(json.dumps(evidence))
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            rdb.delete(stream, prefix + "authoring:usage:v1")
            config_path.unlink(missing_ok=True)
