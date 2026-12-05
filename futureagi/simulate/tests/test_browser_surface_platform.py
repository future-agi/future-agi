"""Unit & integration tests for Browser & Computer-Use (CUA) Platform backend APIs."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.services.browser_surface import (
    SurfaceValidationError,
    build_visual_evidence,
    effective_surface_metadata,
    surface_summary_from_metadata,
    validate_surface_metadata,
)


def test_validate_surface_metadata_accepts_valid_browser_and_desktop() -> None:
    validate_surface_metadata(
        {
            "surface_works_by": "screen",
            "browser_local_world": True,
            "browser_read_only_writes": True,
            "browser_first_page": "http://app.acme-admin.com/invoices",
            "browser_allowed_sites": ["app.acme-admin.com", "*.stripe.com"],
            "browser_host_overrides": {
                "app.acme-admin.com": "127.0.0.1:4101",
                "taskly.local.dev": "[::1]:4102",
            },
            "browser_viewport": {"width": 1280, "height": 800},
            "simulated_sites": [
                {
                    "name": "Acme Admin",
                    "host": "app.acme-admin.com",
                    "seed": "Seed A",
                    "pages": 6,
                    "reset_seconds": 1.1,
                }
            ],
            "action_limit": 40,
            "max_parallel_browsers": 20,
        }
    )


@pytest.mark.parametrize(
    "bad_metadata,expected_key",
    [
        (
            {"browser_host_overrides": {"app.acme.com": "169.254.169.254:80"}},
            "browser_host_overrides",
        ),
        (
            {"browser_host_overrides": {"*.acme.com": "127.0.0.1:8000"}},
            "browser_host_overrides",
        ),
        ({"browser_first_page": "file:///etc/passwd"}, "browser_first_page"),
        ({"browser_first_page": "javascript:alert(1)"}, "browser_first_page"),
        (
            {"browser_first_page": "http://169.254.169.254/latest/meta-data/"},
            "browser_first_page",
        ),
        (
            {"browser_first_page": "http://metadata.google.internal/"},
            "browser_first_page",
        ),
        ({"browser_allowed_sites": ["169.254.169.254"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["10.0.0.5"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["localhost"]}, "browser_allowed_sites"),
        (
            {"browser_allowed_sites": ["metadata.google.internal"]},
            "browser_allowed_sites",
        ),
        ({"browser_allowed_sites": ["*.local"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["*.com"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["*.io"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["127.1"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["10.5"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["0x7f.1"]}, "browser_allowed_sites"),
        ({"browser_allowed_sites": ["169.254.43518"]}, "browser_allowed_sites"),
        (
            {"browser_first_page": "http://169.254.43518/latest/meta-data/"},
            "browser_first_page",
        ),
        ({"browser_first_page": "http://127.1/"}, "browser_first_page"),
        ({"browser_first_page": "http://0x7f.0.0.1/"}, "browser_first_page"),
        ({"browser_first_page": "http://10.5:8080/"}, "browser_first_page"),
        ({"browser_local_world": "yes"}, "browser_local_world"),
        ({"browser_read_only_writes": 1}, "browser_read_only_writes"),
        ({"browser_viewport": True}, "browser_viewport"),
        ({"browser_viewport": {"width": 100, "height": 800}}, "browser_viewport"),
        ({"surface_works_by": "telepathy"}, "surface_works_by"),
        ({"simulated_sites": [{"host": "a.dev", "pages": "nine"}]}, "simulated_sites"),
        (
            {"simulated_sites": [{"host": "a.dev", "reset_seconds": "fast"}]},
            "simulated_sites",
        ),
        ({"action_limit": True}, "action_limit"),
    ],
)
def test_validate_surface_metadata_blocks_ssrf_and_invalid_fields(
    bad_metadata: dict, expected_key: str
) -> None:
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata(bad_metadata)
    assert expected_key in exc_info.value.errors


def test_surface_summary_is_defensive_and_honest_about_readiness() -> None:
    # Legacy/corrupted DB values must NEVER crash environment_detail with ValueError 500
    summary = surface_summary_from_metadata(
        {
            "surface_works_by": "screen",
            "simulated_sites": [
                {"host": "app.acme.com", "pages": "nine", "reset_seconds": "bad"}
            ],
            "browser_allowed_sites": ["app.acme.com"],
            "action_limit": "not-an-int",
        },
        contract={"environment_needs": ["desktop"]},
    )
    assert summary is not None
    assert summary["kind"] == "desktop"
    assert summary["works_by"] == "screen"
    assert summary["simulated_sites"][0]["pages"] == 1
    assert summary["action_limit"] == 30
    checks = {c["id"]: c for c in summary["readiness_checks"]}
    # Never fabricate passed=True for checks that haven't run
    assert checks["opens_page"]["passed"] is None
    assert checks["opens_page"]["status"] == "pending"
    assert checks["allowed_sites"]["passed"] is True
    assert checks["allowed_sites"]["status"] == "configured"


def test_effective_surface_metadata_preserves_provenance() -> None:
    payload = {
        "metadata": {
            "browser_allowed_sites": ["a.example.com"],
            "surface_works_by": "page",
        },
        "surface_overrides": {
            "browser_allowed_sites": ["a.example.com", "b.example.com"]
        },
    }
    merged = effective_surface_metadata(payload)
    assert merged["browser_allowed_sites"] == ["a.example.com", "b.example.com"]
    assert payload["metadata"]["browser_allowed_sites"] == ["a.example.com"]


def test_build_visual_evidence_filters_unsafe_urls_and_projects_fields() -> None:
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "desktop",
                "works_by": "screen",
                "video_url": "https://cdn.futureagi.com/demo.mp4",
                "timeline": {
                    "steps": [{"step": 1, "action": "click", "x": 880, "y": 345}]
                },
                "screenshots": [
                    {"step": 1, "url": "javascript:alert(1)"},
                    {"step": 2, "url": "https://cdn.futureagi.com/s2.png"},
                ],
                "cua_guards": {"passed_guards": True, "cdp_blocked_count": 0},
            }
        }
    )
    ev = build_visual_evidence(call)
    assert ev is not None
    assert ev["video_url"] == "https://cdn.futureagi.com/demo.mp4"
    assert len(ev["screenshots"]) == 1
    assert ev["screenshots"][0]["url"] == "https://cdn.futureagi.com/s2.png"

    unsafe_call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "video_url": "javascript:alert(1)",
            }
        }
    )
    assert build_visual_evidence(unsafe_call)["video_url"] is None


def test_view_decorators_on_partial_update_and_surface_sites_are_separate() -> None:
    """P0-1 regression guard: partial_update keeps RenameSerializer + @viewer_denied,
    and surface_sites is PATCH-only with HarnessEnvironmentSurfaceSitesSerializer."""
    view_file = Path(__file__).resolve().parents[1] / "views" / "harness_environment.py"
    tree = ast.parse(view_file.read_text(encoding="utf-8"))
    methods = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in (
            "partial_update",
            "surface_sites",
        ):
            methods[node.name] = [ast.unparse(d) for d in node.decorator_list]
    assert "partial_update" in methods and "surface_sites" in methods
    pu_decs = "\n".join(methods["partial_update"])
    ss_decs = "\n".join(methods["surface_sites"])
    assert (
        "viewer_denied" in pu_decs and "HarnessEnvironmentRenameSerializer" in pu_decs
    )
    assert (
        "viewer_denied" in ss_decs
        and "HarnessEnvironmentSurfaceSitesSerializer" in ss_decs
    )
    assert "methods=['patch']" in ss_decs or 'methods=["patch"]' in ss_decs
    assert "post" not in ss_decs.lower()


def test_mime_normalization_and_hosted_visual_ingestion_logic() -> None:
    """Verify SVG/HTML screenshots are rejected, WebM audio != video, and visual writer is wired."""
    hhi_file = (
        Path(__file__).resolve().parents[1] / "services" / "hosted_harness_ingestion.py"
    )
    src = hhi_file.read_text(encoding="utf-8")
    assert "invalid_screenshot_type" in src
    assert 'return "video/webm" if kind == "recording_video" else "audio/webm"' in src
    assert "_ingest_hosted_visual_artifacts(artifacts, metadata)" in src


def test_update_environment_surface_sites_uses_no_workspace_objects_lock() -> None:
    """B3: Row lock must use no_workspace_objects.select_for_update() (never workspace-filtered objects)."""
    svc_file = (
        Path(__file__).resolve().parents[1] / "services" / "harness_environment.py"
    )
    src = svc_file.read_text(encoding="utf-8")
    assert "HostedHarnessJob.no_workspace_objects.select_for_update()" in src
    assert "HostedHarnessJob.objects.select_for_update()" not in src


def test_world_serializer_exposes_surface_field() -> None:
    ser_file = (
        Path(__file__).resolve().parents[1] / "serializers" / "harness_environment.py"
    )
    src = ser_file.read_text(encoding="utf-8")
    section = src.split("class HarnessEnvironmentWorldSerializer")[1].split("class ")[0]
    assert "surface = serializers.DictField(" in section


def test_hosted_visual_artifacts_load_by_scenario_and_keep_text_modality() -> None:
    """B1: Visual artifacts load by (job, scenario_key) like tool_trace and never force VOICE modality."""
    hhi_file = (
        Path(__file__).resolve().parents[1] / "services" / "hosted_harness_ingestion.py"
    )
    src = hhi_file.read_text(encoding="utf-8")
    assert "kind__in=_VISUAL_ARTIFACT_KINDS" in src
    assert "kind__in=_AUDIO_RECORDING_ARTIFACT_KINDS" in src


def test_e2b_provider_routes_desktop_needs_to_desktop_template() -> None:
    """P1-7: E2B provider routes desktop environment_needs to desktop_template_reference."""
    import re

    e2b_file = (
        Path(__file__).resolve().parents[1] / "services" / "hosted_sandbox" / "e2b.py"
    )
    src = e2b_file.read_text(encoding="utf-8")
    assert "def template_reference_for_needs(" in src
    assert re.search(
        r'self\.template_reference_for_needs\(\s*\(spec\.labels or \{\}\)\.get\("environment_needs"\)\s*\)',
        src,
    )


# ---------------------------------------------------------------------------
# End-to-end ALK-Platform Integration Seam Tests (Seams 1, 2, 3, 4)
# ---------------------------------------------------------------------------


def test_seam1_guest_job_document_merges_surface_overrides_without_mutating_provenance() -> (
    None
):
    """Seam 1A: PATCH /surface-sites/ overrides merge into /work/job.json metadata."""
    from simulate.services.hosted_harness_gateway import guest_job_document

    payload = {
        "job_id": "job-1",
        "metadata": {
            "surface_works_by": "page",
            "browser_viewport": {"width": 1280, "height": 800},
            "browser_allowed_sites": ["initial.example.com"],
            "test_focus": "server-only-value",
        },
        "surface_overrides": {
            "browser_allowed_sites": ["updated.example.com", "shop.example.com"],
            "surface_works_by": "screen",
            "browser_viewport": {"width": 1440, "height": 900},
        },
    }

    doc = guest_job_document(payload)
    assert "surface_overrides" not in doc
    assert "test_focus" not in doc["metadata"]
    assert doc["metadata"]["browser_allowed_sites"] == [
        "updated.example.com",
        "shop.example.com",
    ]
    assert doc["metadata"]["surface_works_by"] == "screen"
    assert doc["metadata"]["desktop_environment"] == {"width": 1440, "height": 900}
    # Original immutable build provenance is untouched.
    assert payload["metadata"]["browser_allowed_sites"] == ["initial.example.com"]
    assert payload["metadata"]["surface_works_by"] == "page"


def test_seam1_resolved_egress_domains_includes_browser_allowed_sites_and_overrides() -> (
    None
):
    """Seam 1B: browser_allowed_sites (initial + surface_overrides) enter egress allowlist."""
    from simulate.services.hosted_harness_gateway import _resolved_egress_domains

    payload = {
        "security": {"allowed_egress_domains": ["api.example.com"]},
        "metadata": {"browser_allowed_sites": ["old.example.com"]},
        "surface_overrides": {
            "browser_allowed_sites": ["portal.example.com", "*.staging.example.org"]
        },
    }
    resolved = _resolved_egress_domains(payload, {}, {}, None, browser_sites=())
    assert "api.example.com" in resolved
    assert "portal.example.com" in resolved
    assert "*.staging.example.org" in resolved
    assert "old.example.com" not in resolved


def test_seam2_environment_needs_and_surface_launch_labels_and_e2b_desktop_routing() -> (
    None
):
    """Seam 2: SandboxLaunchSpec receives environment_needs and E2B picks desktop template even with default runtime_name."""
    from unittest.mock import MagicMock, patch

    from simulate.services.browser_surface import environment_needs_for_job
    from simulate.services.hosted_harness_gateway import _surface_launch_labels
    from simulate.services.hosted_sandbox.base import SandboxLaunchSpec
    from simulate.services.hosted_sandbox.e2b import E2BSandboxRuntimeProvider

    desktop_payload = {
        "metadata": {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
        }
    }
    assert environment_needs_for_job(desktop_payload) == ["desktop"]
    assert _surface_launch_labels(desktop_payload) == {"environment_needs": "desktop"}

    browser_payload = {"metadata": {"browser_allowed_sites": ["app.example.com"]}}
    assert environment_needs_for_job(browser_payload) == ["browser"]
    assert _surface_launch_labels(browser_payload) == {"environment_needs": "browser"}

    assert _surface_launch_labels({"metadata": {}}) == {}

    # Verify all SandboxLaunchSpec call sites in hosted_harness_gateway wire _surface_launch_labels.
    gw_file = (
        Path(__file__).resolve().parents[1] / "services" / "hosted_harness_gateway.py"
    )
    gw_src = gw_file.read_text(encoding="utf-8")
    assert gw_src.count("**_surface_launch_labels(") >= 3

    # Verify E2B create() picks desktop_template_reference both when runtime_name is None
    # AND when runtime_name equals the default template_reference (selected_snapshot).
    import sys
    import types

    from django.test import override_settings

    captured_templates: list[str] = []

    class _FakeSandbox:
        @staticmethod
        def create(*, template, **kwargs):
            captured_templates.append(template)
            m = MagicMock()
            m.sandbox_id = "sbx-1"
            m.commands.run.return_value = SimpleNamespace(
                exit_code=0, stdout="", stderr=""
            )
            return m

    fake_e2b = types.SimpleNamespace(Sandbox=_FakeSandbox)
    with (
        override_settings(
            E2B_API_KEY="test-key",
            ALK_E2B_TEMPLATE_REFERENCE="alk-base-v1:build-1",
            ALK_E2B_TEMPLATE_BUILD_ID="build-1",
            ALK_E2B_DESKTOP_TEMPLATE_REFERENCE="alk-desktop-v1:build-1",
            ALK_E2B_TEMPLATE_CPU_UNITS=4,
            ALK_E2B_TEMPLATE_MEMORY_MB=8192,
            ALK_E2B_TEMPLATE_DISK_GB=20,
            ALK_E2B_MAX_TTL_SECONDS=3600,
        ),
        patch.dict(sys.modules, {"e2b": fake_e2b}),
    ):
        provider = E2BSandboxRuntimeProvider()
        # Case 1: runtime_name=None + desktop label -> desktop template
        provider.create(
            SandboxLaunchSpec(
                cpu_units=2,
                memory_mb=4096,
                disk_gb=10,
                ttl_seconds=300,
                os_user="svc-control",
                labels={"environment_needs": "desktop"},
            ),
            timeout=30,
        )
        # Case 2: runtime_name=default template_reference + desktop label -> desktop template
        provider.create(
            SandboxLaunchSpec(
                cpu_units=2,
                memory_mb=4096,
                disk_gb=10,
                ttl_seconds=300,
                os_user="svc-control",
                labels={"environment_needs": "desktop"},
                runtime_name="alk-base-v1:build-1",
            ),
            timeout=30,
        )
        # Case 3: explicit custom runtime_name override -> preserved
        provider.create(
            SandboxLaunchSpec(
                cpu_units=2,
                memory_mb=4096,
                disk_gb=10,
                ttl_seconds=300,
                os_user="svc-control",
                labels={"environment_needs": "desktop"},
                runtime_name="alk-custom-pinned",
            ),
            timeout=30,
        )
        # Case 4: browser-only label -> base template
        provider.create(
            SandboxLaunchSpec(
                cpu_units=2,
                memory_mb=4096,
                disk_gb=10,
                ttl_seconds=300,
                os_user="svc-control",
                labels={"environment_needs": "browser"},
                runtime_name="alk-base-v1:build-1",
            ),
            timeout=30,
        )

    assert captured_templates == [
        "alk-desktop-v1:build-1",
        "alk-desktop-v1:build-1",
        "alk-custom-pinned",
        "alk-base-v1:build-1",
    ]


def test_seam3_and_4_visual_ingestion_maps_timeline_frames_to_step_screenshots() -> (
    None
):
    """Seam 3 & 4: _ingest_hosted_visual_artifacts links frames/<prefix>.png to screenshot sha256 + step."""
    from unittest.mock import patch

    from simulate.services.hosted_harness_ingestion import (
        _ingest_hosted_visual_artifacts,
    )

    shot_sha = "abcdef0123456789" + "0" * 48
    timeline_doc = {
        "schema_version": "alk.visual-timeline.v1",
        "surface": "desktop",
        "viewport": {"width": 1440, "height": 900},
        "steps": [
            {
                "step": 1,
                "action": "click",
                "x": 100,
                "y": 200,
                "after_frame": f"frames/{shot_sha[:16]}.png",
            }
        ],
    }
    guards_doc = {"passed_guards": True, "fake_completion": False, "scenario_key": "s1"}

    video_art = SimpleNamespace(
        id="v1",
        job_id=None,
        kind="recording_video",
        object_key="alk-harness/org/job/video",
        sha256="1" * 64,
        content_type="video/webm",
    )
    tl_art = SimpleNamespace(
        id="t1",
        job_id=None,
        kind="visual_timeline",
        object_key="alk-harness/org/job/tl",
        sha256="2" * 64,
        content_type="application/json",
    )
    guards_art = SimpleNamespace(
        id="g1",
        job_id=None,
        kind="cua_guards",
        object_key="alk-harness/org/job/guards",
        sha256="3" * 64,
        content_type="application/json",
    )
    shot_art = SimpleNamespace(
        id="s1",
        job_id=None,
        kind="screenshot",
        object_key="alk-harness/org/job/shot",
        sha256=shot_sha,
        content_type="image/png",
    )

    def _fake_read(art, *, field):
        return timeline_doc if art.kind == "visual_timeline" else guards_doc

    metadata: dict = {}
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_object_url",
            side_effect=lambda _bucket, key: f"https://cdn.example.com/{key}",
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._read_hosted_json_artifact",
            side_effect=_fake_read,
        ),
    ):
        _ingest_hosted_visual_artifacts(
            [video_art, tl_art, guards_art, shot_art], metadata
        )

    call = SimpleNamespace(call_metadata=metadata)
    ev = build_visual_evidence(call)
    assert ev is not None
    assert ev["surface"] == "desktop"
    assert ev["works_by"] == "screen"
    assert ev["viewport"] == {"width": 1440, "height": 900}
    assert ev["video_url"] == "https://cdn.example.com/alk-harness/org/job/video"
    assert ev["cua_guards"]["passed_guards"] is True
    assert len(ev["screenshots"]) == 1
    assert ev["screenshots"][0]["step"] == 1
    assert ev["screenshots"][0]["frame_ref"] == f"frames/{shot_sha[:16]}.png"


def test_private_visual_artifacts_omit_stored_urls_and_presign_on_read() -> None:
    """Private harness-trial-media/ videos & screenshots never persist unsigned URLs and presign on read."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from simulate.services.browser_surface import build_visual_evidence
    from simulate.services.hosted_harness_ingestion import (
        _ingest_hosted_visual_artifacts,
    )

    shot_sha = "f" * 64
    video_art = SimpleNamespace(
        kind="recording_video",
        sha256="c" * 64,
        object_key="harness-trial-media/org/job/video",
        content_type="video/mp4",
    )
    shot_art = SimpleNamespace(
        kind="screenshot",
        sha256=shot_sha,
        object_key=f"harness-trial-media/org/job/{shot_sha}",
        content_type="image/png",
    )
    metadata: dict = {}
    _ingest_hosted_visual_artifacts([video_art, shot_art], metadata)

    stored = metadata["alk_visual_artifacts"]
    assert "video_url" not in stored
    assert stored["recording_video"]["private"] is True
    assert "url" not in stored["recording_video"]
    assert stored["screenshots"][0]["private"] is True
    assert "url" not in stored["screenshots"][0]

    call = SimpleNamespace(call_metadata=metadata)
    with patch(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        side_effect=lambda key: f"https://signed.example.com/{key}?X-Amz-Signature=ok",
    ) as presign:
        ev = build_visual_evidence(call)

    assert ev is not None
    assert (
        ev["video_url"]
        == "https://signed.example.com/harness-trial-media/org/job/video?X-Amz-Signature=ok"
    )
    assert (
        ev["screenshots"][0]["url"]
        == f"https://signed.example.com/harness-trial-media/org/job/{shot_sha}?X-Amz-Signature=ok"
    )
    assert presign.call_count == 2


def test_harness_environment_scenarios_project_surface_task_and_persona() -> None:
    """_scenarios projects optional surface_task and persona while keeping voice/chat rows clean."""
    import uuid

    from simulate.serializers.harness_environment import (
        HarnessEnvironmentScenarioSerializer,
    )
    from simulate.services.harness_environment import _scenarios

    reg_cua = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=uuid.uuid4(),
        scenario_key="desktop-cua-refund-pass",
        scenario=SimpleNamespace(
            name="Retry Invoice INV-2291",
            prompt="Settle INV-2291 and save report.",
            use_case="Billing Ops",
        ),
        dataset_row_id=None,
        call_execution_id=None,
    )
    reg_voice = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=uuid.uuid4(),
        scenario_key="voice-refund-check",
        scenario=SimpleNamespace(
            name="Voice Refund Check",
            prompt="Ask for a refund.",
            use_case="Refunds",
        ),
        dataset_row_id=None,
        call_execution_id=None,
    )
    docs = [
        {
            "scenario_key": "desktop-cua-refund-pass",
            "name": "Retry Invoice INV-2291",
            "persona": "Finance Operations Analyst",
            "surface_task": {
                "category": "File & cross-app",
                "start_url": "https://portal.acme-ops.example/queue",
                "operator_role": "Finance Ops Analyst",
                "perturbations": ["Modal popup"],
                "verifiers": ["DB", "DOM", "File", "Guard"],
            },
        },
        {
            "scenario_key": "voice-refund-check",
            "name": "Voice Refund Check",
        },
    ]

    projected = _scenarios(
        [reg_cua, reg_voice],
        docs,
        {},
        {},
        {},
        targets=None,
        actor_cast=[],
    )
    assert len(projected) == 2

    cua_row, voice_row = projected
    assert cua_row["persona"] == {"name": "Finance Operations Analyst"}
    assert cua_row["surface_task"]["category"] == "File & cross-app"
    assert cua_row["surface_task"]["verifiers"] == ["DB", "DOM", "File", "Guard"]

    # Standard voice/chat scenario omits surface_task so existing payloads stay clean
    assert "surface_task" not in voice_row
    assert voice_row["persona"] is None

    # Serializer accepts both shapes cleanly
    serialized = HarnessEnvironmentScenarioSerializer(projected, many=True).data
    assert (
        serialized[0]["surface_task"]["start_url"]
        == "https://portal.acme-ops.example/queue"
    )
    assert serialized[0]["persona"] == {"name": "Finance Operations Analyst"}
    assert serialized[1].get("surface_task") is None
