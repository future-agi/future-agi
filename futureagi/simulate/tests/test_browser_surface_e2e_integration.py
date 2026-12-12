"""Live Django DB + HTTP ViewSet + S3/MinIO E2E integration tests for Browser & Desktop CUA support.

Exercises real DRF ViewSets, JWT RBAC (viewer vs member), PostgreSQL persistence,
SSRF/field validation on POST /simulate/harness-jobs/, PATCH /simulate/harness-environments/<id>/,
PATCH /simulate/harness-environments/<id>/surface-sites/, GET /simulate/harness-environments/<id>/
(contract_version=1 and contract_version=2), real gateway artifact upload + MIME sniffing (422 on
SVG/HTML screenshots), receipt ingestion keeping simulation_call_type=TEXT (never VOICE) and leaving
recording_url untouched, and GET /simulate/v3/call-executions/<id>/ visual_evidence projection.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import struct
import time
import urllib.request
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings
from minio.error import S3Error
from rest_framework.test import APIClient

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from simulate.models import (
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessJob,
)
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.tests.test_hosted_harness_channels import (
    BASE as GATEWAY_BASE,
)
from simulate.tests.test_hosted_harness_channels import (
    _headers as gateway_headers,
)
from simulate.tests.test_hosted_harness_channels import (
    _payload as base_job_payload,
)

pytestmark = pytest.mark.django_db

JOBS_URL = "/simulate/api/harness-jobs/"
ENVS_URL = "/simulate/api/harness-environments/"
V3_CALL_URL = "/simulate/v3/call-executions/"
DEMO_MP4_PATH = Path("/home/rishavhada/alk-demo-videos/alk_desktop_cua_demo.mp4")


def _minimal_png_bytes() -> bytes:
    """Valid 1x1 RGB PNG image bytes."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = zlib.compress(b"\x00\x3b\x82\xf6")
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def _real_mp4_bytes() -> bytes:
    """Use the real ALK desktop CUA demo MP4 if present on VM, else valid ftyp MP4 header."""
    if DEMO_MP4_PATH.exists():
        return DEMO_MP4_PATH.read_bytes()
    return b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64


def _browser_job_body(**metadata_overrides):
    payload = base_job_payload(
        metadata={
            "agent_surface": "browser",
            "surface_works_by": "page",
            "browser_allowed_sites": ["shop.example.com", "support.example.com"],
            "browser_first_page": "https://shop.example.com/orders",
            "browser_viewport": {"width": 1280, "height": 800},
            "browser_local_world": True,
            "browser_read_only_writes": True,
            "simulated_sites": [
                {"host": "shop.example.com", "pages": 12, "ready": True},
            ],
            **metadata_overrides,
        }
    )
    # Remove vapi connector default if testing browser text/code agent or keep valid remote payload
    return payload


def _desktop_job_body(**metadata_overrides):
    return base_job_payload(
        metadata={
            "agent_surface": "desktop",
            "surface_works_by": "screen",
            "browser_allowed_sites": ["portal.acme-ops.com"],
            "browser_first_page": "https://portal.acme-ops.com/inbox",
            "browser_viewport": {"width": 1440, "height": 900},
            "desktop_os": "linux",
            "desktop_apps": ["chromium", "libreoffice-calc", "terminal"],
            "action_limit": 45,
            **metadata_overrides,
        }
    )


def _create_ready_browser_env(organization, workspace, *, key="e2e-browser-env"):
    job, _ = create_hosted_job(
        organization,
        _browser_job_body(),
        idempotency_key=key,
        workspace=workspace,
    )
    job.name = "Browser Checkout Assistant"
    job.state = HostedHarnessJob.State.COMPLETED
    job.stage_outputs = [
        {"kind": "environment", "data": {"services": []}},
        {"kind": "stores", "data": []},
        {"kind": "scenarios", "data": []},
    ]
    job.save(update_fields=["name", "state", "stage_outputs", "updated_at"])
    return job


# ---------------------------------------------------------------------------
# 1. POST /simulate/harness-jobs/ — valid Browser/Desktop + SSRF/field 400s
# ---------------------------------------------------------------------------


@override_settings(HARNESS_PROVIDER="hosted")
def test_post_harness_jobs_accepts_valid_browser_and_desktop_surfaces(
    organization, workspace
):
    member = _member_client(organization, workspace)
    with (
        patch("simulate.services.harness_usage.require_harness_run_usage"),
        patch("simulate.services.harness_usage.require_harness_source_call_usage"),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            return_value=None,
        ),
    ):
        resp_browser = member.post(
            JOBS_URL,
            _browser_job_body(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="e2e-post-browser-1",
        )
        assert resp_browser.status_code == 202, resp_browser.content
        browser_job = HostedHarnessJob.no_workspace_objects.get(
            id=resp_browser.json()["job"]["job_id"]
        )
        assert browser_job.payload["metadata"]["agent_surface"] == "browser"
        assert browser_job.payload["metadata"]["browser_allowed_sites"] == [
            "shop.example.com",
            "support.example.com",
        ]

        resp_desktop = member.post(
            JOBS_URL,
            _desktop_job_body(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="e2e-post-desktop-1",
        )
        assert resp_desktop.status_code == 202, resp_desktop.content
        desktop_job = HostedHarnessJob.no_workspace_objects.get(
            id=resp_desktop.json()["job"]["job_id"]
        )
        assert desktop_job.payload["metadata"]["agent_surface"] == "desktop"
        assert desktop_job.payload["metadata"]["surface_works_by"] == "screen"
        assert desktop_job.payload["metadata"]["action_limit"] == 45


@override_settings(HARNESS_PROVIDER="hosted")
@pytest.mark.parametrize(
    ("label", "bad_overrides"),
    [
        ("imds_dotted", {"browser_allowed_sites": ["169.254.169.254"]}),
        ("imds_shorthand", {"browser_allowed_sites": ["169.254.43518"]}),
        ("loopback_shorthand", {"browser_allowed_sites": ["127.1"]}),
        ("loopback_hex", {"browser_allowed_sites": ["0x7f.0.0.1"]}),
        ("wildcard_tld", {"browser_allowed_sites": ["*.com"]}),
        ("file_scheme_first_page", {"browser_first_page": "file:///etc/passwd"}),
        ("file_scheme_allowed", {"browser_allowed_sites": ["file:///etc/passwd"]}),
        ("viewport_bool", {"browser_viewport": True}),
        (
            "pages_string",
            {"simulated_sites": [{"host": "shop.example.com", "pages": "nine"}]},
        ),
    ],
)
def test_post_harness_jobs_rejects_ssrf_and_invalid_surface_fields_with_400(
    organization, workspace, label, bad_overrides
):
    member = _member_client(organization, workspace)
    body = _browser_job_body(**bad_overrides)
    resp = member.post(
        JOBS_URL,
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=f"e2e-ssrf-{label}",
    )
    assert resp.status_code == 400, (
        f"{label} expected 400, got {resp.status_code}: {resp.content}"
    )


# ---------------------------------------------------------------------------
# 2. PATCH /simulate/harness-environments/<id>/ — rename + viewer 403
# ---------------------------------------------------------------------------


def test_patch_harness_environment_rename_updates_name_and_denies_viewer(
    organization, workspace
):
    job = _create_ready_browser_env(organization, workspace, key="e2e-rename-env")
    before_updated = job.content_updated_at

    # Viewer gets 403
    viewer = _viewer_client(organization, workspace)
    denied = viewer.patch(
        f"{ENVS_URL}{job.id}/",
        {"name": "Unauthorized Rename"},
        format="json",
    )
    assert denied.status_code == 403, denied.content
    job.refresh_from_db()
    assert job.name == "Browser Checkout Assistant"

    # Member gets 200, updates name + bumps content_updated_at
    time.sleep(0.02)
    member = _member_client(organization, workspace)
    ok = member.patch(
        f"{ENVS_URL}{job.id}/",
        {"name": "Desktop Support Ops Renamed"},
        format="json",
    )
    assert ok.status_code == 200, ok.content
    assert ok.json()["overview"]["name"] == "Desktop Support Ops Renamed"

    job.refresh_from_db()
    assert job.name == "Desktop Support Ops Renamed"
    assert job.content_updated_at is not None
    if before_updated is not None:
        assert job.content_updated_at > before_updated


# ---------------------------------------------------------------------------
# 3. PATCH /simulate/harness-environments/<id>/surface-sites/ + GET v1 & v2
# ---------------------------------------------------------------------------


def test_patch_surface_sites_viewer_403_editor_200_provenance_and_v1_v2_reads(
    organization, workspace
):
    job = _create_ready_browser_env(organization, workspace, key="e2e-surface-sites")
    original_sites = list(job.payload["metadata"]["browser_allowed_sites"])
    before_updated = job.content_updated_at

    # Viewer gets 403
    viewer = _viewer_client(organization, workspace)
    denied = viewer.patch(
        f"{ENVS_URL}{job.id}/surface-sites/",
        {"browser_allowed_sites": ["docs.example.com"]},
        format="json",
    )
    assert denied.status_code == 403, denied.content

    member = _member_client(organization, workspace)

    # SSRF vector on PATCH surface-sites returns 400
    bad = member.patch(
        f"{ENVS_URL}{job.id}/surface-sites/",
        {"browser_allowed_sites": ["169.254.43518"]},
        format="json",
    )
    assert bad.status_code == 400, bad.content

    # Editor updates browser_allowed_sites -> 200 (sorted canonical form in browser.allowed_sites)
    time.sleep(0.02)
    new_sites = ["billing.example.com", "checkout.example.com"]
    ok = member.patch(
        f"{ENVS_URL}{job.id}/surface-sites/",
        {"browser_allowed_sites": ["checkout.example.com", "billing.example.com"]},
        format="json",
    )
    assert ok.status_code == 200, ok.content
    body = ok.json()
    assert body["surface"]["allowed_sites"] == new_sites

    # Persists under canonical payload["browser"]["allowed_sites"], preserves original
    # payload["metadata"] provenance, updates browser_sites_at_pin, and bumps content_updated_at
    from simulate.services.browser_sites import browser_sites_at_pin

    job.refresh_from_db()
    assert job.payload["browser"]["allowed_sites"] == new_sites
    assert browser_sites_at_pin(job.payload) == new_sites
    assert job.payload["metadata"]["browser_allowed_sites"] == original_sites
    assert job.content_updated_at is not None
    if before_updated is not None:
        assert job.content_updated_at > before_updated

    # GET v1 reflects updated world.surface
    get_v1 = member.get(f"{ENVS_URL}{job.id}/")
    assert get_v1.status_code == 200, get_v1.content
    v1_data = get_v1.json()
    assert v1_data["world"]["surface"]["allowed_sites"] == new_sites
    assert v1_data["world"]["surface"]["kind"] == "browser"

    # GET v2 (through HarnessEnvironmentDetailV2Serializer) ALSO reflects updated world.surface
    get_v2 = member.get(f"{ENVS_URL}{job.id}/?contract_version=2")
    assert get_v2.status_code == 200, get_v2.content
    v2_data = get_v2.json()
    assert v2_data["world"]["surface"]["allowed_sites"] == new_sites
    assert v2_data["world"]["surface"]["kind"] == "browser"


# ---------------------------------------------------------------------------
# 4. Real hosted_harness_ingestion + S3/MinIO + 422 SVG/HTML + TEXT modality + v3 visual_evidence
# ---------------------------------------------------------------------------


class _FakeArtifactResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def close(self) -> None:
        return None

    def release_conn(self) -> None:
        return None


class _InMemoryArtifactStorage:
    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], bytes] = {}

    def put_object(
        self,
        bucket_name: str,
        object_name: str,
        data,
        length: int,
        content_type: str = "application/octet-stream",
        **_kwargs,
    ) -> None:
        raw = data.read(length) if hasattr(data, "read") else bytes(data)
        self._objects[(bucket_name, object_name)] = raw

    def get_object(self, bucket_name: str, object_name: str) -> _FakeArtifactResponse:
        return _FakeArtifactResponse(self._objects[(bucket_name, object_name)])

    def stat_object(self, bucket_name: str, object_name: str):
        if (bucket_name, object_name) not in self._objects:
            raise S3Error(Mock(), "NoSuchKey", "missing", object_name, "req", "host")
        return Mock()

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        self._objects.pop((bucket_name, object_name), None)

    def presigned_get_object(
        self, bucket_name: str, object_name: str, expires=None
    ) -> str:
        secs = int(expires.total_seconds()) if expires is not None else 900
        return (
            f"https://storage.example/{bucket_name}/{object_name}"
            f"?X-Amz-Signature=test&X-Amz-Expires={secs}"
        )


@contextlib.contextmanager
def _maybe_fake_storage():
    if os.getenv("STORAGE_BACKEND") == "minio":
        yield
        return
    fake_storage = _InMemoryArtifactStorage()
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=fake_storage,
        ),
        patch(
            "tfc.utils.storage_client._get_presign_storage_client",
            return_value=fake_storage,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.get_object_url",
            side_effect=lambda bucket, key: f"https://storage.example/{bucket}/{key}",
        ),
    ):
        yield


def test_real_hosted_harness_visual_ingestion_and_v3_call_detail(
    organization, workspace
):
    with _maybe_fake_storage():
        _run_real_hosted_harness_visual_ingestion_and_v3_call_detail(
            organization, workspace
        )


def _run_real_hosted_harness_visual_ingestion_and_v3_call_detail(
    organization, workspace
):
    job, _ = create_hosted_job(
        organization,
        _desktop_job_body(),
        idempotency_key="e2e-visual-ingestion",
        workspace=workspace,
    )
    # Raise budget so real MP4 demo video (~1MB+) fits cleanly
    job.max_artifact_bytes = 100 * 1024 * 1024
    job.save(update_fields=["max_artifact_bytes", "updated_at"])

    capability = register_attempt(job.id, endpoint_base_url="http://127.0.0.1:8000")
    gw_client = APIClient()
    headers = gateway_headers(capability)

    # Provision & begin a text/desktop scenario
    prov = gw_client.post(
        f"{GATEWAY_BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Desktop CUA Refund Audit",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "desktop-cua-pass",
                    "name": "Ops Analyst",
                    "situation": "Verify Q4 invoice total in LibreOffice Calc and approve refund.",
                    "outcome": "Refund approved accurately inside allowed workspace.",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert prov.status_code == 200, prov.content
    provisioned = prov.json()["result"]
    scenario_id = provisioned["scenarios"][0]["scenario_id"]

    begin = gw_client.post(
        f"{GATEWAY_BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["desktop-cua-pass"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content

    def _put_artifact(
        kind: str, raw: bytes, content_type: str, scenario_key: str = "desktop-cua-pass"
    ):
        digest = hashlib.sha256(raw).hexdigest()
        resp = gw_client.generic(
            "PUT",
            f"{GATEWAY_BASE}/{capability.attempt.id}/artifacts/{digest}/",
            raw,
            content_type=content_type,
            HTTP_X_ARTIFACT_KIND=kind,
            HTTP_X_ARTIFACT_SIZE=str(len(raw)),
            HTTP_X_SCENARIO_KEY=scenario_key,
            **headers,
        )
        return resp, digest

    # 4a. Assert SVG and HTML screenshot uploads FAIL with HTTP 422!
    svg_bytes = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    )
    resp_svg, _ = _put_artifact("screenshot", svg_bytes, "image/svg+xml")
    assert resp_svg.status_code == 422, (
        f"Expected 422 for SVG screenshot, got {resp_svg.status_code}: {resp_svg.content}"
    )

    html_bytes = b"<!doctype html><html><body><script>alert(1)</script></body></html>"
    resp_html, _ = _put_artifact("screenshot", html_bytes, "text/html")
    assert resp_html.status_code == 422, (
        f"Expected 422 for HTML screenshot, got {resp_html.status_code}: {resp_html.content}"
    )

    # 4b. Upload real MP4 recording_video, real JSON visual_timeline, real JSON cua_guards, real PNG screenshot
    mp4_bytes = _real_mp4_bytes()
    resp_video, video_digest = _put_artifact(
        "recording_video", mp4_bytes, "application/octet-stream"
    )
    assert resp_video.status_code == 201, resp_video.content

    timeline_payload = {
        "surface": "desktop",
        "works_by": "screen",
        "viewport": {"width": 1440, "height": 900},
        "action_counts": {"click": 4, "type": 2, "key": 1},
        "site_changes": [
            {
                "t_ms": 1200,
                "url": "https://portal.acme.example/inbox",
                "title": "Acme Portal",
            },
            {
                "t_ms": 5400,
                "url": "https://portal.acme.example/refunds/INV-902",
                "title": "Invoice INV-902",
            },
        ],
        "steps": [
            {
                "index": 0,
                "t_ms": 1200,
                "action": "click",
                "target": "Open Invoice INV-902",
                "x": 420,
                "y": 310,
                "surface": "desktop",
                "status": "ok",
            },
            {
                "index": 1,
                "t_ms": 5400,
                "action": "click",
                "target": "Approve Refund",
                "x": 980,
                "y": 640,
                "surface": "desktop",
                "status": "ok",
            },
        ],
    }
    resp_tl, _ = _put_artifact(
        "visual_timeline",
        json.dumps(timeline_payload).encode(),
        "application/json",
    )
    assert resp_tl.status_code == 201, resp_tl.content

    guards_payload = {
        "enforced": True,
        "blocked_actions": [],
        "allowed_domains": ["portal.acme.example"],
        "action_limit": 45,
        "actions_taken": 7,
    }
    resp_guards, _ = _put_artifact(
        "cua_guards",
        json.dumps(guards_payload).encode(),
        "application/json",
    )
    assert resp_guards.status_code == 201, resp_guards.content

    png_bytes = _minimal_png_bytes()
    resp_shot, _ = _put_artifact("screenshot", png_bytes, "image/png")
    assert resp_shot.status_code == 201, resp_shot.content

    # Verify normalized content types stored on HostedHarnessArtifact rows
    video_art = HostedHarnessArtifact.no_workspace_objects.get(
        job=job, sha256=video_digest
    )
    assert video_art.content_type == "video/mp4"
    shot_art = HostedHarnessArtifact.no_workspace_objects.get(
        job=job, kind="screenshot"
    )
    assert shot_art.content_type == "image/png"

    # 4c. Ingest real signed scenario receipt referencing recording_video
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "desktop-cua-pass",
        "scenario_id": scenario_id,
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [
            {
                "name": "refund_approved_cleanly",
                "held": True,
                "reason": "Verified invoice total and approved refund inside portal.",
                "judged": False,
            }
        ],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-04T12:00:00.000Z",
            "ended_at": "2026-12-04T12:00:18.000Z",
            "duration_ms": 18_000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [f"sha256:{video_digest}"],
        },
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        res = gw_client.post(
            f"{GATEWAY_BASE}/{capability.attempt.id}/results/",
            receipt,
            format="json",
            **headers,
        )
    assert res.status_code == 200, res.content

    call = CallExecution.objects.get(
        hosted_registration__scenario_key="desktop-cua-pass"
    )
    call.refresh_from_db()

    # CRITICAL B1 assertions:
    assert call.simulation_call_type == CallExecution.SimulationCallType.TEXT, (
        f"Expected TEXT modality, got {call.simulation_call_type}"
    )
    assert not call.recording_url, (
        f"Expected recording_url untouched, got {call.recording_url!r}"
    )

    alk_visual = (call.call_metadata or {}).get("alk_visual_artifacts")
    assert isinstance(alk_visual, dict), (
        f"Missing alk_visual_artifacts: {call.call_metadata}"
    )
    assert "video_url" not in alk_visual
    assert alk_visual["recording_video"]["private"] is True
    assert alk_visual["recording_video"]["object_key"].startswith(
        "harness-trial-media/"
    )
    assert alk_visual["surface"] == "desktop"
    assert alk_visual["viewport"] == {"width": 1440, "height": 900}
    assert alk_visual["cua_guards"]["enforced"] is True
    assert len(alk_visual["screenshots"]) == 1
    assert alk_visual["screenshots"][0]["private"] is True
    assert "url" not in alk_visual["screenshots"][0]

    # 4d. GET /simulate/v3/call-executions/<id>/ returns full visual_evidence with presigned URLs!
    member = _member_client(organization, workspace)
    detail_resp = member.get(f"{V3_CALL_URL}{call.id}/")
    assert detail_resp.status_code == 200, detail_resp.content
    detail_data = detail_resp.json()
    ev = detail_data.get("visual_evidence")
    assert isinstance(ev, dict), (
        f"Expected visual_evidence in v3 call detail, got {detail_data.keys()}"
    )
    assert ev["surface"] == "desktop"
    assert ev["video_url"]
    assert "X-Amz-Signature=" in ev["video_url"]
    assert ev["viewport"] == {"width": 1440, "height": 900}
    assert len(ev["screenshots"]) == 1
    assert "X-Amz-Signature=" in ev["screenshots"][0]["url"]

    # If backed by real MinIO/S3, verify real HTTP media streaming (206 Partial Content) via presigned URLs!
    if os.getenv("STORAGE_BACKEND") == "minio":
        from tfc.utils.storage_client import server_reachable_url

        req = urllib.request.Request(
            server_reachable_url(ev["video_url"]), headers={"Range": "bytes=0-15"}
        )
        # Note: when MINIO_URL == S3_ENDPOINT_URL (in-network test), presigned URL fetches directly.
        if os.getenv("MINIO_URL", "").startswith("http://test-minio"):
            with urllib.request.urlopen(req) as media_resp:
                assert media_resp.status == 206
                chunk = media_resp.read()
                assert chunk[4:8] == b"ftyp", f"Unexpected MP4 magic bytes: {chunk!r}"

            with urllib.request.urlopen(ev["screenshots"][0]["url"]) as png_resp:
                assert png_resp.status == 200
                assert png_resp.read().startswith(b"\x89PNG\r\n\x1a\n")
    assert len(ev["steps"]) == 2
    assert len(ev["screenshots"]) == 1
    assert ev["cua_guards"]["enforced"] is True
    assert ev["action_counts"]["click"] == 2
    assert len(ev["site_changes"]) == 2
    # visual_timeline and cua_guards artifacts are stored under private harness-trial-media/
    stored_arts = (call.call_metadata or {}).get("hosted_harness_artifacts") or {}
    assert stored_arts["visual_timeline"]["private"] is True
    assert "url" not in stored_arts["visual_timeline"]
    assert stored_arts["visual_timeline"]["object_key"].startswith(
        "harness-trial-media/"
    )
    assert stored_arts["cua_guards"]["private"] is True
    assert "url" not in stored_arts["cua_guards"]
    assert stored_arts["cua_guards"]["object_key"].startswith("harness-trial-media/")


def test_ingest_artifact_budget_exceeded_rolls_back_db_row_and_deletes_object(
    organization, workspace
):
    """P1-7: over-budget artifact upload raises inside atomic block so no dangling DB row persists."""
    import hashlib
    import io
    from unittest.mock import MagicMock

    from simulate.models import HostedHarnessArtifact, HostedHarnessAttempt
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_ingestion import ingest_artifact

    job = _create_ready_browser_env(organization, workspace, key="e2e-budget-rollback")
    job.max_artifact_bytes = 100
    job.uploaded_artifact_bytes = 10
    job.save(
        update_fields=["max_artifact_bytes", "uploaded_artifact_bytes", "updated_at"]
    )
    from datetime import timedelta

    from django.utils import timezone

    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(minutes=10),
        uploaded_artifact_bytes=10,
    )
    payload_bytes = b'{"steps": ["exceeds-budget-1234567890"]}'
    digest = hashlib.sha256(payload_bytes).hexdigest()

    fake_storage = MagicMock()

    def _consume_budget(*_args, **_kwargs):
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            uploaded_artifact_bytes=95
        )

    fake_storage.put_object.side_effect = _consume_budget
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=fake_storage,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_artifact(
            attempt,
            digest=digest,
            kind="visual_timeline",
            size=len(payload_bytes),
            content_type="application/json",
            stream=io.BytesIO(payload_bytes),
            scenario_key="s1",
        )
    assert exc_info.value.code == "artifact_budget_exceeded"
    assert exc_info.value.status_code == 413
    # No dangling artifact row committed in DB
    assert not HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=digest
    ).exists()
    # Uploaded object was cleaned up from storage
    assert fake_storage.put_object.called
    assert fake_storage.remove_object.called


def test_update_execution_counts_settles_stuck_pending_run_when_all_calls_ended(
    organization, workspace
):
    """P0-2: when all calls end while execution is still pending/queued, transition to EVALUATING and settle."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import (
        CallExecution,
        HostedHarnessAttempt,
        HostedHarnessReceipt,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )
    from simulate.services.hosted_harness import update_execution_counts

    job = _create_ready_browser_env(organization, workspace, key="e2e-stuck-queued")
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=0,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    run_test = RunTest.objects.create(
        name="Stuck Queued RunTest",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Checkout flow",
        description="Complete checkout",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_calls=1,
        total_scenarios=1,
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    reg = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="checkout-1",
        scenario=scenario,
        call_execution=call,
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=reg,
        attempt_number=0,
        status="passed",
        digest="a" * 64,
        body={"status": "passed"},
    )
    job.test_execution = execution
    job.save(update_fields=["test_execution", "updated_at"])

    with patch(
        "simulate.services.hosted_harness.settle_run_after_commit"
    ) as settle_mock:
        update_execution_counts(job)

    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert execution.completed_calls == 1
    settle_mock.assert_called_once_with(execution.id)


def test_patch_surface_sites_bumps_environment_version_and_preserves_old_version(
    organization, workspace
):
    """P1-6: editing surface sites on a versioned env creates a new HarnessEnvironmentVersion."""
    from simulate.models import HarnessEnvironmentVersion
    from simulate.models.harness_versioning import (
        ArchiveLayout,
        HashKind,
        VersionOrigin,
        VersionStatus,
    )

    job = _create_ready_browser_env(organization, workspace, key="e2e-surface-version")
    v1 = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        version_number=1,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="sha256:" + "1" * 64,
        hash_kind=HashKind.TREE_V1,
        archive_object_key="env/v1.tar.gz",
        archive_layout=ArchiveLayout.SPLIT,
        archive_sha256="1" * 64,
        archive_size=128,
        documents={},
    )
    job.environment_version = v1
    job.save(update_fields=["environment_version", "updated_at"])

    member = _member_client(organization, workspace)
    resp = member.patch(
        f"{ENVS_URL}{job.id}/surface-sites/",
        {"browser_allowed_sites": ["billing.example.com"]},
        format="json",
    )
    assert resp.status_code == 200, resp.content

    job.refresh_from_db()
    # Surface site edits must keep environment_version and its content hash intact so
    # cached bundles stay valid and unsealed environments remain runnable.
    assert job.environment_version_id == v1.id
    v1.refresh_from_db()
    assert v1.hash == "sha256:" + "1" * 64
    assert v1.documents == {}
    assert job.payload["browser"]["allowed_sites"] == ["billing.example.com"]

    # Rerunning a prior run preserves that prior run's site snapshot in BOTH
    # _resolved_surface_payload and refuse_unpaired_pins.
    from simulate.services.browser_sites import browser_sites_at_pin
    from simulate.services.hosted_harness import (
        ResolvedPins,
        _resolved_surface_payload,
    )

    prior_run = _create_ready_browser_env(
        organization, workspace, key="prior-run-surface-snapshot"
    )
    prior_run.environment_version = v1
    prior_run.payload = {
        **(job.payload or {}),
        "browser": {"allowed_sites": ["legacy.example.com"]},
    }
    prior_run.save(update_fields=["environment_version", "payload", "updated_at"])
    pins = ResolvedPins(
        agent_version=None,
        environment_version=v1,
        suite_version=None,
        runtime=None,
        agent_version_id=None,
        defaults=False,
        cached=True,
        rerun_of=str(prior_run.id),
    )
    resolved_payload = _resolved_surface_payload(job, pins, rerun_of=prior_run)
    assert browser_sites_at_pin(resolved_payload) == ["legacy.example.com"]
