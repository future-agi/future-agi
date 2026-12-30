"""Verify scale-mode mock-daytona build callbacks settle HostedHarnessJob to COMPLETED."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.sandbox_reads import answer_read
from simulate.tests.test_hosted_harness_channels import _headers as attempt_headers
from simulate.tests.test_hosted_harness_conversation import _Storage
from simulate.tests.test_hosted_harness_gateway import _Daytona

pytestmark = pytest.mark.django_db


class _BuildStorage(_Storage):
    def remove_object(self, bucket: str, key: str) -> None:
        self.objects.pop(key, None)


def _build_tar_gz(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _scale_build_payload(archive_artifact_id: str) -> dict[str, object]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "archive",
            "archive_artifact_id": archive_artifact_id,
            "visibility": "public",
        },
        "agent": {"connector": "auto", "config": {}},
        "scenario_count": 1,
        "artifacts": {"level": "metadata-only"},
        "metadata": {"scale_journey": "smoke"},
    }


def _seed_source_archive(storage: _BuildStorage, organization) -> str:
    payload = _build_tar_gz({"agent.py": b"def respond(msg):\n    return 'ok'\n"})
    source_id = uuid.uuid4()
    key = f"harness-sources/{organization.id}/{source_id}.tar.gz"
    storage.objects[key] = payload
    return str(source_id)


def _wire_sandbox_files(client: _Daytona, files: dict[str, bytes]) -> None:
    sandbox = client.sandbox
    sandbox.process.command_exit_code = 0
    sandbox.process.command_status = "completed"

    def _exec(command: str, **_kwargs):
        answered = answer_read(files, command)
        if answered is not None:
            return answered
        sandbox.process.exec_calls.append(command)
        return SimpleNamespace(exit_code=0, result="")

    sandbox.process.exec = _exec
    sandbox.fs.download_file_stream = lambda path, timeout=None: iter([files[path]])


def _install_storage(monkeypatch) -> _BuildStorage:
    from tfc.utils import storage_client

    fake_storage = _BuildStorage()
    monkeypatch.setattr(storage_client, "_client", fake_storage)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        lambda: fake_storage,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.get_storage_client",
        lambda: fake_storage,
    )
    monkeypatch.setattr(
        "simulate.services.harness_versioning.archives.get_storage_client",
        lambda: fake_storage,
    )
    return fake_storage


def _emit_build_artifacts_and_terminal(
    api: APIClient,
    job: HostedHarnessJob,
    attempt,
    headers: dict[str, str],
    scenario_keys: list[str],
) -> None:
    base = f"/simulate/api/harness/attempts/{attempt.id}"
    seq = 0

    def _event(stage: str, event_type: str, payload: dict[str, object]):
        nonlocal seq
        seq += 1
        return {
            "event_id": f"evt_{attempt.id.hex[:12]}_{seq}",
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "sequence": seq,
            "emitted_at": timezone.now().isoformat(),
            "stage": stage,
            "type": event_type,
            "payload": payload,
            "digest": canonical_digest(payload),
        }

    start_events = [
        _event("running", "stage_changed", {"from": "queued", "to": "running"}),
        *[
            _event("running", "scenario_started", {"scenario_key": key})
            for key in scenario_keys
        ],
    ]
    ev_resp = api.post(
        f"{base}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": start_events},
        format="json",
        **headers,
    )
    assert ev_resp.status_code == 200, ev_resp.content

    manifest_entries = []
    for kind, body_bytes, content_type in (
        ("build", b'{"status":"ok","synthetic":true}', "application/json"),
        ("result", b'{"status":"completed","synthetic":true}', "application/json"),
        ("log", b"mock-daytona scale run completed\n", "text/plain"),
    ):
        hex_digest = hashlib.sha256(body_bytes).hexdigest()
        art_resp = api.put(
            f"{base}/artifacts/{hex_digest}/",
            data=body_bytes,
            content_type=content_type,
            HTTP_X_ARTIFACT_KIND=kind,
            HTTP_X_ARTIFACT_SIZE=str(len(body_bytes)),
            **headers,
        )
        assert art_resp.status_code in (200, 201), art_resp.content
        manifest_entries.append(
            {
                "artifact_id": f"sha256:{hex_digest}",
                "kind": kind,
                "size": len(body_bytes),
            }
        )

    term_resp = api.post(
        f"{base}/events/",
        {
            "schema_version": "futureagi.harness-event.v1",
            "events": [
                _event("completed", "terminal", {"stage": "completed", "reason": None})
            ],
        },
        format="json",
        **headers,
    )
    assert term_resp.status_code == 200, term_resp.content

    manifest_unsigned = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "entries": manifest_entries,
        "complete": True,
    }
    man_resp = api.post(
        f"{base}/artifacts/manifest/",
        {**manifest_unsigned, "digest": canonical_digest(manifest_unsigned)},
        format="json",
        **headers,
    )
    assert man_resp.status_code == 200, man_resp.content


@pytest.mark.parametrize("versioning_enabled", [False, True])
def test_scale_mock_build_lifecycle_settles_job_completed(
    organization, workspace, settings, monkeypatch, versioning_enabled
):
    settings.HARNESS_VERSIONING_ENABLED = versioning_enabled
    fake_storage = _install_storage(monkeypatch)

    archive_id = _seed_source_archive(fake_storage, organization)
    serializer = HarnessJobCreateSerializer(data=_scale_build_payload(archive_id))
    assert serializer.is_valid(), serializer.errors
    job, _ = create_hosted_job(
        organization,
        serializer.validated_data,
        idempotency_key=f"scale-mock-build-{versioning_enabled}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="http://backend:8000")
    attempt = capability.attempt
    attempt.provider_ref = "sandbox-1"
    attempt.save(update_fields=["provider_ref", "updated_at"])

    api = APIClient()
    headers = attempt_headers(capability)
    base = f"/simulate/api/harness/attempts/{attempt.id}"

    personas = [
        {
            "scenario_key": "scale-scenario-1",
            "name": "Scale Scenario 1",
            "role": "customer",
            "situation": "Customer asks synthetic scale question 1.",
            "outcome": "Agent answers clearly and accurately.",
        }
    ]
    prov = api.post(
        f"{base}/scenarios/",
        {
            "operation": "provision",
            "name": f"scale-build-{str(job.id)[:8]}",
            "modality": "text",
            "description": "Synthetic scale harness build",
            "agent_name": "scale-agent",
            "personas": personas,
        },
        format="json",
        **headers,
    )
    assert prov.status_code == 200, prov.content
    provisioned = prov.json()["result"]["scenarios"]
    assert len(provisioned) == 1
    scenario_key = provisioned[0]["scenario_key"]

    contract_doc = {
        "schema_version": "1.0",
        "agent_name": "scale-agent",
        "modality": "text",
        "type": "chat",
        "summary": "Synthetic scale harness agent",
    }
    scenario_docs = [
        {
            "scenario_key": p["scenario_key"],
            "name": p["name"],
            "role": p["role"],
            "situation": p["situation"],
            "outcome": p["outcome"],
            "instruction": p["situation"],
            "tests": p["outcome"],
        }
        for p in personas
    ]
    bundle_manifest = {
        "schema_version": "futureagi.bundle.v2",
        "status": "ready",
        "digest": canonical_digest(
            {"contract": contract_doc, "scenarios": scenario_docs}
        ),
    }
    contract_bytes = json.dumps(contract_doc).encode("utf-8")
    scenarios_bytes = json.dumps(scenario_docs).encode("utf-8")
    bundle_bytes = json.dumps(bundle_manifest).encode("utf-8")
    archive_bytes = _build_tar_gz(
        {
            "contract.json": contract_bytes,
            "scenarios.json": scenarios_bytes,
            f"scenarios/{scenario_key}/scenario.json": json.dumps(
                scenario_docs[0]
            ).encode("utf-8"),
        }
    )

    _emit_build_artifacts_and_terminal(api, job, attempt, headers, [scenario_key])

    daytona = _Daytona()
    _wire_sandbox_files(
        daytona,
        {
            "/run/futureagi/entrypoint-command-id": b"command-1",
            "/work/authoring/contract.json": contract_bytes,
            "/work/bundle/manifest.json": bundle_bytes,
            "/work/authoring/scenarios.json": scenarios_bytes,
            "/work/suite-scenarios.json": scenarios_bytes,
            "/tmp/authoring-rerun.tar.gz": archive_bytes,
        },
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = daytona
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *args: None,
    )

    settled = gateway.reconcile_completed(attempt)
    assert settled is not None
    settled.refresh_from_db()
    assert settled.state == HostedHarnessJob.State.COMPLETED, settled.failure
    assert settled.failure is None
    assert settled.run_test_id is not None
    assert settled.test_execution_id is None
    assert (settled.payload.get("metadata") or {}).get("authoring_object_key")
    assert (
        settled.environment_version_id is not None
        and settled.suite_version_id is not None
    ) == versioning_enabled
    assert (
        HostedHarnessScenario.no_workspace_objects.filter(job=settled).count()
        == settled.scenario_count
    )


def test_scale_mock_build_without_provision_or_archive_fails_authoring_snapshot_missing(
    organization, workspace, monkeypatch
):
    fake_storage = _install_storage(monkeypatch)
    archive_id = _seed_source_archive(fake_storage, organization)
    serializer = HarnessJobCreateSerializer(data=_scale_build_payload(archive_id))
    assert serializer.is_valid(), serializer.errors
    job, _ = create_hosted_job(
        organization,
        serializer.validated_data,
        idempotency_key="scale-mock-build-missing-snapshot",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="http://backend:8000")
    attempt = capability.attempt
    attempt.provider_ref = "sandbox-1"
    attempt.save(update_fields=["provider_ref", "updated_at"])

    _emit_build_artifacts_and_terminal(
        APIClient(), job, attempt, attempt_headers(capability), []
    )

    daytona = _Daytona()
    _wire_sandbox_files(daytona, {"/run/futureagi/entrypoint-command-id": b"command-1"})
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = daytona
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *args: None,
    )

    settled = gateway.reconcile_completed(attempt)
    assert settled is not None
    settled.refresh_from_db()
    assert settled.state == HostedHarnessJob.State.FAILED
    assert (settled.failure or {}).get("code") == "authoring_snapshot_missing"
