"""Tests for Wave 4C: Container image `purpose: "world" | "agent"` inspection & build."""

from __future__ import annotations

import hashlib
import json
import sys
import types
import uuid

import pytest
from rest_framework.response import Response

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from simulate.models import HarnessImageWorldInspection, HostedHarnessJob
from simulate.services import harness_image_worlds
from simulate.services.harness_image_worlds import (
    REVIEW_SECTIONS,
    claim_image_world_build,
    extract_agent_contract_candidates,
    extract_input_modality,
    extract_inspection_purpose,
    extract_selected_agent_contract,
    inspect_image_world,
    review_image_world,
    staged_inspection_bytes,
)
from simulate.services.harness_provider import HostedHarnessProvider, serialize_job
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-image-worlds"
PINNED_IMAGE = "ghcr.io/acme/invoice-agent@sha256:" + "b" * 64
WORLD_IMAGE = "ghcr.io/acme/billing-world@sha256:" + "a" * 64

SAMPLE_CANDIDATES = [
    {
        "protocol": "cli_subprocess",
        "method": "POST",
        "path": None,
        "port": None,
        "field_name": None,
        "content_type": None,
        "detected_input_modality": "text",
        "command": ["python", "/app/cli.py", "{ALK_MEDIA_PATH}"],
        "confidence": 0.45,
        "evidence": ["Entrypoint defines python /app/cli.py"],
    },
    {
        "protocol": "http_multipart",
        "method": "POST",
        "path": "/extract",
        "port": 8080,
        "field_name": "document",
        "content_type": "multipart/form-data",
        "detected_input_modality": "ocr_document",
        "command": [],
        "confidence": 0.92,
        "evidence": ["OpenAPI POST /extract accepts multipart/form-data field 'document'"],
    },
]


def _make_alk_payload(
    *,
    image_ref: str = PINNED_IMAGE,
    runtime: str = "sqlite_rest",
    probe_source: str = "oci_registry",
    purpose: str = "world",
    candidates: list[dict] | None = None,
    with_tables: bool = True,
) -> dict:
    digest = image_ref.split("@", 1)[1]
    tables = (
        [
            {
                "name": "invoices",
                "primary_key": ("id",),
                "unique_keys": (),
                "foreign_keys": (),
                "check_constraints": (),
                "columns": [
                    {
                        "name": "id",
                        "logical_type": "integer",
                        "native_type": "INTEGER",
                        "nullable": False,
                        "has_default": False,
                        "default_expression": None,
                    }
                ],
            }
        ]
        if with_tables
        else []
    )
    tools = (
        [
            {
                "name": "get_invoice",
                "description": "Fetch an invoice",
                "parameters": {"type": "object", "properties": {}},
                "mutates_state": False,
            }
        ]
        if with_tables
        else []
    )
    actions = (
        [
            {
                "name": "get_invoice",
                "input_schema": {"type": "object", "properties": {}},
                "implementation_kind": "openapi",
                "implementation_ref": "get_invoice",
                "effect": "read_only",
            }
        ]
        if with_tables
        else []
    )
    payload = {
        "image_ref": image_ref,
        "runtime": runtime,
        "probe_source": probe_source,
        "resolved_image_digest": image_ref,
        "source_model": {
            "schema_version": "futureagi.source-model.v2",
            "source_digest": digest,
            "engine": "sqlite",
            "fingerprint": "sha256:" + "1" * 64,
            "tables": tables,
            "actions": actions,
        },
        "table_row_counts": {"invoices": 10} if with_tables else {},
        "tool_definitions": tools,
        "personal_data": [],
        "schema_sql": "CREATE TABLE invoices (id INTEGER PRIMARY KEY);"
        if with_tables
        else "",
        "purpose": purpose,
        "agent_contract_candidates": list(candidates or []),
    }
    return payload


@pytest.fixture
def org_ctx(settings):
    settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
    org = Organization.objects.create(name=f"ImgAgentOrg-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(name="default", organization=org)
    user = User.objects.create(
        email=f"agent-mode-{uuid.uuid4().hex[:8]}@example.com",
        organization=org,
    )
    client = WorkspaceAwareAPIClient(workspace=ws)
    client.force_authenticate(user=user)
    return org, ws, user, client


def _install_fake_validator_and_submit(monkeypatch, workspace):
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda _staged, *, image_ref, runtime: "sha256:" + "9" * 64,
    )
    submitted: list[HostedHarnessJob] = []

    def fake_submit_design(self_prov, request, org, payload, idempotency_key):
        job, _created = create_hosted_job(
            org, payload, idempotency_key=idempotency_key, workspace=workspace
        )
        submitted.append(job)
        return Response(serialize_job(job), status=202)

    monkeypatch.setattr(HostedHarnessProvider, "_submit_design", fake_submit_design)
    return submitted


def test_world_purpose_default_is_backwards_compatible(org_ctx, monkeypatch):
    org, ws, user, client = org_ctx
    captured: list[dict] = []

    def fake_alk_inspect(image_ref, runtime, **kwargs):
        captured.append({"image_ref": image_ref, "runtime": runtime, **kwargs})
        return _make_alk_payload(image_ref=WORLD_IMAGE, runtime="sqlite_rest")

    monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fake_alk_inspect)
    submitted = _install_fake_validator_and_submit(monkeypatch, ws)

    resp = client.post(
        f"{BASE}/inspect/",
        {"image_ref": WORLD_IMAGE, "runtime": "auto", "name": "billing_world"},
        format="json",
    )
    assert resp.status_code == 201, resp.data
    assert resp.data["purpose"] == "world"
    assert resp.data["agent_contract_candidates"] == []
    assert resp.data["agent_contract"] is None
    assert resp.data["input_modality"] is None
    # Default world mode must NOT pass purpose kwarg so legacy mocks remain compatible.
    assert "purpose" not in captured[0]

    row = HarnessImageWorldInspection.no_workspace_objects.get(id=resp.data["id"])
    # World build still requires all 4 human review ticks.
    unreviewed = client.post(f"{BASE}/{row.id}/build/", {}, format="json")
    assert unreviewed.status_code == 409
    assert unreviewed.json()["error"] == "review_incomplete"

    for sec in REVIEW_SECTIONS:
        review_image_world(row, section=sec, approved=True)

    build_resp = client.post(
        f"{BASE}/{row.id}/build/", {"name": "billing_world"}, format="json"
    )
    assert build_resp.status_code == 202, build_resp.data
    assert len(submitted) == 1
    meta = submitted[0].payload["metadata"]
    assert "container_image_purpose" not in meta
    assert "agent_contract" not in meta
    assert "input_modality" not in meta
    assert meta["design"]["modality"] == "chat"
    assert meta["design"]["container_image"]["image_ref"] == WORLD_IMAGE


@pytest.mark.parametrize("bad_purpose", ["invalid", "hybrid", "", 123])
def test_invalid_purpose_rejected_with_400_on_inspect_and_build(
    org_ctx, monkeypatch, bad_purpose
):
    org, ws, user, client = org_ctx
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE, purpose="agent", candidates=SAMPLE_CANDIDATES
        ),
    )

    resp = client.post(
        f"{BASE}/inspect/",
        {"image_ref": PINNED_IMAGE, "runtime": "auto", "purpose": bad_purpose},
        format="json",
    )
    assert resp.status_code == 400, resp.data

    row = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    build_resp = client.post(
        f"{BASE}/{row.id}/build/", {"purpose": bad_purpose}, format="json"
    )
    assert build_resp.status_code == 400, build_resp.data


def test_invalid_input_modality_rejected_with_400(org_ctx, monkeypatch):
    org, ws, user, client = org_ctx
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE, purpose="agent", candidates=SAMPLE_CANDIDATES
        ),
    )

    resp = client.post(
        f"{BASE}/inspect/",
        {
            "image_ref": PINNED_IMAGE,
            "purpose": "agent",
            "input_modality": "video_3d",
        },
        format="json",
    )
    assert resp.status_code == 400, resp.data

    row = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    build_resp = client.post(
        f"{BASE}/{row.id}/build/",
        {"purpose": "agent", "input_modality": "video_3d"},
        format="json",
    )
    assert build_resp.status_code == 400, build_resp.data


def test_agent_purpose_inspect_forwards_purpose_and_surfaces_candidates(
    org_ctx, monkeypatch
):
    org, ws, user, client = org_ctx
    captured: list[dict] = []

    def fake_alk_inspect(image_ref, runtime, **kwargs):
        captured.append({"image_ref": image_ref, "runtime": runtime, **kwargs})
        return _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="agent",
            candidates=SAMPLE_CANDIDATES,
            with_tables=False,
        )

    monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fake_alk_inspect)

    # In agent mode, runtime may be omitted (defaults to 'auto').
    resp = client.post(
        f"{BASE}/inspect/",
        {
            "image_ref": PINNED_IMAGE,
            "purpose": "agent",
            "input_modality": "ocr_document",
            "name": "invoice_agent",
        },
        format="json",
    )
    assert resp.status_code == 201, resp.data
    assert captured[0]["purpose"] == "agent"
    assert captured[0]["runtime"] == "auto"

    body = resp.data
    assert body["purpose"] == "agent"
    assert body["input_modality"] == "ocr_document"
    assert len(body["agent_contract_candidates"]) == 2
    assert body["agent_contract_candidates"][1]["protocol"] == "http_multipart"
    assert body["agent_contract_candidates"][1]["path"] == "/extract"
    assert body["agent_contract_candidates"][1]["port"] == 8080
    assert body["agent_contract_candidates"][1]["field_name"] == "document"
    assert (
        body["agent_contract_candidates"][1]["detected_input_modality"]
        == "ocr_document"
    )
    assert body["agent_contract_candidates"][1]["confidence"] == pytest.approx(0.92)

    # GET /{id}/ returns the same persisted purpose, candidates, and input_modality.
    get_resp = client.get(f"{BASE}/{body['id']}/")
    assert get_resp.status_code == 200
    assert get_resp.data["purpose"] == "agent"
    assert get_resp.data["input_modality"] == "ocr_document"
    assert len(get_resp.data["agent_contract_candidates"]) == 2

    # Staged bytes exclude platform-only keys so strict ALK models validate cleanly.
    row = HarnessImageWorldInspection.no_workspace_objects.get(id=body["id"])
    staged = json.loads(staged_inspection_bytes(row).decode("utf-8"))
    assert "_platform_agent_mode" not in staged
    assert staged["purpose"] == "agent"
    assert len(staged["agent_contract_candidates"]) == 2


def test_agent_purpose_build_persists_contract_and_modality_metadata(
    org_ctx, monkeypatch
):
    org, ws, user, client = org_ctx
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="agent",
            candidates=SAMPLE_CANDIDATES,
            with_tables=False,
        ),
    )
    submitted = _install_fake_validator_and_submit(monkeypatch, ws)

    inspect_resp = client.post(
        f"{BASE}/inspect/",
        {"image_ref": PINNED_IMAGE, "runtime": "auto", "purpose": "agent"},
        format="json",
    )
    assert inspect_resp.status_code == 201, inspect_resp.data
    inspection_id = inspect_resp.data["id"]

    selected_contract = {
        "protocol": "http_multipart",
        "method": "POST",
        "path": "/extract",
        "port": 8080,
        "field_name": "document",
        "content_type": "multipart/form-data",
        "detected_input_modality": "ocr_document",
        "command": [],
        "confidence": 0.92,
    }

    # P2-31: Agent mode MUST still require review approval before building.
    unreviewed_resp = client.post(
        f"{BASE}/{inspection_id}/build/",
        {
            "name": "invoice_agent_eval",
            "purpose": "agent",
            "agent_contract": selected_contract,
            "input_modality": "ocr_document",
        },
        format="json",
    )
    assert unreviewed_resp.status_code == 409, unreviewed_resp.data
    assert unreviewed_resp.json()["error"] == "review_incomplete"

    row = HarnessImageWorldInspection.no_workspace_objects.get(id=inspection_id)
    for sec in REVIEW_SECTIONS:
        review_image_world(row, section=sec, approved=True)

    build_resp = client.post(
        f"{BASE}/{inspection_id}/build/",
        {
            "name": "invoice_agent_eval",
            "purpose": "agent",
            "agent_contract": selected_contract,
            "input_modality": "ocr_document",
        },
        format="json",
    )
    assert build_resp.status_code == 202, build_resp.data
    assert len(submitted) == 1

    job = submitted[0]
    meta = job.payload["metadata"]
    assert meta["container_image_purpose"] == "agent"
    assert meta["agent_contract"]["protocol"] == "http_multipart"
    assert meta["agent_contract"]["path"] == "/extract"
    assert meta["agent_contract"]["port"] == 8080
    assert meta["agent_contract"]["field_name"] == "document"
    assert meta["input_modality"] == "ocr_document"
    assert meta["design"]["modality"] == "ocr_document"
    assert meta["design"]["container_image"]["inspection_id"] == inspection_id

    # Row persists selected contract & input_modality while preserving staged sha256.
    row = HarnessImageWorldInspection.no_workspace_objects.get(id=inspection_id)
    assert extract_inspection_purpose(row) == "agent"
    assert extract_input_modality(row) == "ocr_document"
    assert extract_selected_agent_contract(row)["path"] == "/extract"
    assert len(extract_agent_contract_candidates(row)) == 2
    expected_sha = meta["design"]["container_image"]["sha256"]
    assert hashlib.sha256(staged_inspection_bytes(row)).hexdigest() == expected_sha

    # GET /{id}/ exposes the persisted selected contract and input_modality.
    get_resp = client.get(f"{BASE}/{inspection_id}/")
    assert get_resp.status_code == 200
    assert get_resp.data["purpose"] == "agent"
    assert get_resp.data["input_modality"] == "ocr_document"
    assert get_resp.data["agent_contract"]["protocol"] == "http_multipart"


def test_agent_build_auto_selects_top_confidence_candidate_when_omitted(
    org_ctx, monkeypatch
):
    org, ws, user, _client = org_ctx
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="agent",
            candidates=SAMPLE_CANDIDATES,
            with_tables=False,
        ),
    )
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda _staged, *, image_ref, runtime: "sha256:" + "8" * 64,
    )

    row = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    for sec in REVIEW_SECTIONS:
        review_image_world(row, section=sec, approved=True)
    build = claim_image_world_build(row)
    assert build.payload is not None
    meta = build.payload["metadata"]
    assert meta["container_image_purpose"] == "agent"
    # Second candidate has confidence 0.92 > 0.45, so it is auto-selected.
    assert meta["agent_contract"]["protocol"] == "http_multipart"
    assert meta["agent_contract"]["path"] == "/extract"
    assert meta["input_modality"] == "auto"


def test_alk_inspect_in_process_forwards_purpose_to_alk(monkeypatch, settings):
    settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = "in_process"
    monkeypatch.setattr(
        harness_image_worlds, "_assert_registry_host_public", lambda _ref: None
    )

    calls: list[dict] = []

    class FakeContainerImageError(Exception):
        pass

    class FakeRegistryAuth:
        def __init__(self, username="", token=""):
            self.username = username
            self.token = token

    def fake_inspect_container_image(**kwargs):
        calls.append(kwargs)
        return _make_alk_payload(
            image_ref=PINNED_IMAGE,
            purpose=kwargs.get("purpose", "world"),
            candidates=SAMPLE_CANDIDATES if kwargs.get("purpose") == "agent" else [],
        )

    fake_mod = types.ModuleType("fi.alk.harness.container_image")
    fake_mod.ContainerImageError = FakeContainerImageError
    fake_mod.RegistryAuth = FakeRegistryAuth
    fake_mod.inspect_container_image = fake_inspect_container_image

    monkeypatch.setitem(sys.modules, "fi.alk.harness.container_image", fake_mod)

    # Default world mode omits purpose kwarg; agent mode forwards purpose="agent".
    harness_image_worlds._alk_inspect(PINNED_IMAGE, "auto")
    assert "purpose" not in calls[0]

    result = harness_image_worlds._alk_inspect(PINNED_IMAGE, "auto", purpose="agent")
    assert calls[1]["purpose"] == "agent"
    assert len(result["agent_contract_candidates"]) == 2


def test_service_validate_purpose_and_modality_errors():
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_image_worlds.validate_purpose("not_a_purpose")
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "purpose_invalid"

    with pytest.raises(HostedHarnessError) as mod_exc:
        harness_image_worlds.validate_input_modality("hologram")
    assert mod_exc.value.status_code == 400
    assert mod_exc.value.code == "input_modality_invalid"


def test_p1_16_agent_mode_filters_cli_subprocess_and_refuses_cli_only_with_422(
    org_ctx, monkeypatch
):
    org, ws, user, client = org_ctx
    cli_high_conf = [
        {
            "protocol": "cli_subprocess",
            "method": "POST",
            "path": None,
            "port": None,
            "field_name": None,
            "content_type": None,
            "detected_input_modality": "text",
            "command": ["python", "/app/cli.py"],
            "confidence": 0.98,
            "evidence": ["Entrypoint CLI"],
        },
        {
            "protocol": "http_json",
            "method": "POST",
            "path": "/predict",
            "port": 8080,
            "field_name": "text",
            "content_type": "application/json",
            "detected_input_modality": "text",
            "command": [],
            "confidence": 0.72,
            "evidence": ["POST /predict"],
        },
    ]
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda _staged, *, image_ref, runtime: "sha256:" + "8" * 64,
    )
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="agent",
            candidates=cli_high_conf,
            with_tables=False,
        ),
    )

    row = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    for sec in REVIEW_SECTIONS:
        review_image_world(row, section=sec, approved=True)

    # Auto-selection skips higher-confidence cli_subprocess and selects http_json!
    build = claim_image_world_build(row)
    assert build.payload is not None
    assert build.payload["metadata"]["agent_contract"]["protocol"] == "http_json"

    # Explicit cli_subprocess override -> 422 agent_contract_unsupported.
    row2 = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    for sec in REVIEW_SECTIONS:
        review_image_world(row2, section=sec, approved=True)
    with pytest.raises(HostedHarnessError) as exc_explicit:
        claim_image_world_build(row2, agent_contract=cli_high_conf[0])
    assert exc_explicit.value.status_code == 422
    assert exc_explicit.value.code == "agent_contract_unsupported"

    # CLI-only image -> 422 agent_contract_unsupported at claim time.
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="agent",
            candidates=[cli_high_conf[0]],
            with_tables=False,
        ),
    )
    row3 = inspect_image_world(
        org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
    )
    for sec in REVIEW_SECTIONS:
        review_image_world(row3, section=sec, approved=True)
    with pytest.raises(HostedHarnessError) as exc_cli_only:
        claim_image_world_build(row3)
    assert exc_cli_only.value.status_code == 422
    assert exc_cli_only.value.code == "agent_contract_unsupported"


def test_p1_17_private_registry_agent_rejected_fail_closed(org_ctx, monkeypatch):
    org, ws, user, client = org_ctx

    # 1. Supplying registry_auth in agent mode -> 422 private_registry_agent_unsupported.
    with pytest.raises(HostedHarnessError) as exc_auth:
        inspect_image_world(
            org,
            ws,
            user,
            image_ref=PINNED_IMAGE,
            runtime="auto",
            purpose="agent",
            registry_auth={"username": "robot", "token": "ghp_secret"},
        )
    assert exc_auth.value.status_code == 422
    assert exc_auth.value.code == "private_registry_agent_unsupported"

    # 2. Registry returning private_registry_auth_required in agent mode -> 422 private_registry_agent_unsupported.
    def _raise_private(*_a, **_kw):
        raise HostedHarnessError(
            "private_registry_auth_required", "auth required", status_code=422
        )

    monkeypatch.setattr(harness_image_worlds, "_alk_inspect", _raise_private)
    with pytest.raises(HostedHarnessError) as exc_priv:
        inspect_image_world(
            org, ws, user, image_ref=PINNED_IMAGE, runtime="auto", purpose="agent"
        )
    assert exc_priv.value.status_code == 422
    assert exc_priv.value.code == "private_registry_agent_unsupported"

    # 3. Inspecting in world mode with registry_auth then flipping to purpose="agent" on build -> 422!
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_rest",
            purpose="world",
            candidates=SAMPLE_CANDIDATES,
        ),
    )
    world_row = inspect_image_world(
        org,
        ws,
        user,
        image_ref=PINNED_IMAGE,
        runtime="auto",
        purpose="world",
        registry_auth={"username": "robot", "token": "ghp_secret"},
    )
    for sec in REVIEW_SECTIONS:
        review_image_world(world_row, section=sec, approved=True)
    with pytest.raises(HostedHarnessError) as exc_flip:
        claim_image_world_build(world_row, purpose="agent")
    assert exc_flip.value.status_code == 422
    assert exc_flip.value.code == "private_registry_agent_unsupported"


def test_p2_31_world_inspection_cannot_bypass_reviews_via_agent_purpose_override(
    org_ctx, monkeypatch
):
    org, ws, user, _client = org_ctx
    monkeypatch.setattr(
        harness_image_worlds,
        "_alk_inspect",
        lambda image_ref, runtime, **kwargs: _make_alk_payload(
            image_ref=WORLD_IMAGE,
            runtime="sqlite_rest",
            purpose="world",
            candidates=SAMPLE_CANDIDATES,
        ),
    )
    world_row = inspect_image_world(
        org, ws, user, image_ref=WORLD_IMAGE, runtime="auto", purpose="world"
    )
    with pytest.raises(HostedHarnessError) as exc_rev:
        claim_image_world_build(world_row, purpose="agent")
    assert exc_rev.value.status_code == 409
    assert exc_rev.value.code == "review_incomplete"
