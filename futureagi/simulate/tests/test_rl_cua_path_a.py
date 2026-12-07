"""Behavioral tests for Platform PR 3: RL Path A CUA launch, ORS checkpoint/trajectory relay,
anti-self-assertion metadata guard, RLDS ingestion normalization & real CUA Certification projection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.urls import Resolver404, resolve


def test_surface_summary_projects_real_cua_certification_and_procedural_coverage_only_when_present() -> None:
    from simulate.services.browser_surface import (
        SurfaceValidationError,
        surface_summary_from_metadata,
        validate_surface_metadata,
    )

    # Untrusted callers cannot self-assert certification or procedural coverage at creation!
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata(
            {
                "surface_works_by": "page",
                "cua_certification": {"certified": True, "checks": []},
            }
        )
    assert "cua_certification" in exc_info.value.errors

    # Absent -> None (never fabricated!)
    plain = surface_summary_from_metadata(
        {"surface_works_by": "page", "browser_allowed_sites": ["app.cloudprocure.test"]}
    )
    assert plain is not None
    assert plain["cua_certification"] is None
    assert plain["procedural_coverage"] is None

    # Present -> strictly validated; certified requires ALL checks passed!
    partial = surface_summary_from_metadata(
        {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
            "cua_certification": {
                "certified": True,  # lied! one check failed
                "checks": [
                    {"name": "reset_idempotency", "status": "passed"},
                    {"name": "cheat_spoof_probe", "status": "failed", "passed": False},
                ],
            },
        }
    )
    assert partial is not None
    assert partial["cua_certification"]["certified"] is False
    assert partial["cua_certification"]["passed_count"] == 1

    rich = surface_summary_from_metadata(
        {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
            "simulated_sites": [
                {"name": "CloudProcure", "host": "app.cloudprocure.test", "pages": 5}
            ],
            "cua_certification": {
                "schema_version": "alk.cua-certification.v1",
                "certified": True,
                "checks": [
                    {"name": "reset_idempotency", "status": "passed", "passed": True, "duration_ms": 1400, "detail": "ok"},
                    {"name": "zero_action_baseline", "status": "passed", "passed": True, "duration_ms": 500, "detail": "ok"},
                    {"name": "reference_rollout", "status": "passed", "passed": True, "duration_ms": 1100, "detail": "ok"},
                    {"name": "cheat_spoof_probe", "status": "passed", "passed": True, "duration_ms": 1800, "detail": "ok"},
                ],
            },
            "procedural_coverage": {
                "schema_version": "alk.pass-at-k-filter.v1",
                "total_variants": 120,
                "kept_count": 90,
                "dropped_impossible_count": 10,
                "dropped_too_hard_count": 6,
                "dropped_trivial_count": 14,
                "dropped_ungraded_count": 0,
                "k": 4,
                "splits": {"train": 72, "validation": 9, "test": 9},
            },
        }
    )
    assert rich is not None
    assert rich["kind"] == "desktop"
    assert rich["cua_certification"]["certified"] is True
    assert rich["cua_certification"]["passed_count"] == 4
    assert rich["procedural_coverage"]["dropped_too_hard_count"] == 6


def test_build_visual_evidence_projects_rlds_without_fabricating_counts() -> None:
    from simulate.services.browser_surface import build_visual_evidence

    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "desktop",
                "works_by": "screen",
                "timeline": {"steps": [{"step": 1, "action": "click"}]},
                "rlds_trajectory": {
                    "schema_version": "alk.rlds-verl.v1",
                    "format": "jsonl",
                    "object_key": "harness-trial-media/org-1/rlds.jsonl",
                },
            }
        },
        scenario=None,
    )
    with patch(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        return_value="https://signed.example.com/rlds.jsonl?sig=abc",
    ):
        ev = build_visual_evidence(call)
    assert ev is not None
    assert ev["rlds_trajectory"] == {
        "schema_version": "alk.rlds-verl.v1",
        "format": "jsonl",
        "url": "https://signed.example.com/rlds.jsonl?sig=abc",
    }
    assert "step_count" not in ev["rlds_trajectory"]


def test_hosted_harness_ingestion_normalizes_rlds_and_cua_certification_content_types() -> None:
    from simulate.services.hosted_harness_ingestion import (
        _ingest_hosted_visual_artifacts,
        _normalized_artifact_content_type,
    )

    assert (
        _normalized_artifact_content_type(
            kind="cua_certification", supplied="text/plain", header=b"{}"
        )
        == "application/json"
    )
    assert (
        _normalized_artifact_content_type(
            kind="rlds_trajectory",
            supplied="application/octet-stream",
            header=b'{"step":1}\n',
        )
        == "application/x-ndjson"
    )
    assert (
        _normalized_artifact_content_type(
            kind="rlds_trajectory",
            supplied="application/octet-stream",
            header=b"PAR1xxxx",
        )
        == "application/vnd.apache.parquet"
    )

    meta: dict = {}
    rlds_art = SimpleNamespace(
        kind="rlds_trajectory",
        object_key="harness-trial-media/org/job/abc123",
        sha256="abc123",
        content_type="application/vnd.apache.parquet",
    )
    _ingest_hosted_visual_artifacts([rlds_art], meta)
    assert meta["alk_visual_artifacts"]["rlds_trajectory"]["format"] == "parquet"


def test_rl_front_door_urls_resolve_checkpoint_and_trajectory_and_exclude_unmetered_batch_and_fork() -> None:
    from simulate.views.rl_front_door import EpisodeRelayView

    for path_str, expected_route in (
        ("/simulate/api/rl/v1/cloudprocure/checkpoint", "checkpoint"),
        ("/simulate/api/rl/v1/cloudprocure/trajectory", "trajectory"),
        ("/simulate/api/rl/v1/checkpoint", "checkpoint"),
        ("/simulate/api/rl/v1/trajectory", "trajectory"),
    ):
        m = resolve(path_str)
        assert m.func.view_class is EpisodeRelayView
        assert m.kwargs["route"] == expected_route

    # Unmetered batch/create & fork must NOT be exposed on the metered front door.
    with pytest.raises(Resolver404):
        resolve("/simulate/api/rl/v1/batch/create")
    with pytest.raises(Resolver404):
        resolve("/simulate/api/rl/v1/cloudprocure/fork")


def test_rl_sessions_boot_sends_desktop_label_and_cua_serve_fields_for_non_built_and_omits_for_built() -> None:
    """Real behavioral test of rl_sessions._boot() for Desktop CUA vs Built environments."""
    from simulate.models import RlSession
    from simulate.services import rl_sessions

    captured_specs: list = []
    captured_serve_bodies: list[dict] = []

    def _run_boot(*, env_payload: dict, built_lock: object | None) -> None:
        captured_specs.clear()
        captured_serve_bodies.clear()
        fake_session = MagicMock()
        fake_session.id = "sess-cua-1"
        fake_session.state = RlSession.State.STARTING
        fake_session.provider_ref = ""
        fake_session.bearer.return_value = "tok-123"

        fake_playable = MagicMock()
        fake_playable.name = "deskops-finops"
        fake_playable.roster = {"s1": "train"}
        fake_playable.built_lock = built_lock
        fake_playable.lock = SimpleNamespace(environment=SimpleNamespace(payload=env_payload))

        fake_sandbox = MagicMock()
        fake_sandbox.id = "sbx-desktop-1"
        fake_sandbox.process.exec.return_value = SimpleNamespace(exit_code=0)

        fake_provider = MagicMock()
        fake_provider.max_egress_domains = 50
        fake_provider.create_timeout_seconds = 60

        def _fake_create(spec, timeout=None):
            captured_specs.append(spec)
            return fake_sandbox

        fake_provider.create.side_effect = _fake_create
        fake_provider.create_preview_url.return_value = SimpleNamespace(
            url="https://sandbox.e2b.test", headers={"X-Preview": "1"}
        )

        def _fake_post(url, json=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/rl/serve"):
                captured_serve_bodies.append(dict(json or {}))
                resp.json.return_value = {"environment": "deskops-finops", "unserved": {}}
                resp.text = "{}"
            else:
                resp.text = "event: task_id\ndata: sbx-sess-1\n\n"
            return resp

        qs = MagicMock()
        qs.select_related.return_value.get.return_value = fake_session
        qs.filter.return_value.update.return_value = 1

        with (
            patch.object(rl_sessions.RlSession, "no_workspace_objects", qs),
            patch.object(rl_sessions.Playable, "of_session", return_value=fake_playable),
            patch.object(rl_sessions, "_staged_archives", return_value=[]),
            patch.object(rl_sessions.rl_built, "serve_secrets", return_value={}),
            patch.object(rl_sessions.rl_built, "remember_unserved"),
            patch.object(rl_sessions.hosted_sandbox, "get_sandbox_provider", return_value=fake_provider),
            patch("simulate.services.hosted_harness_gateway._platform_simulator_material", return_value={}),
            patch("simulate.services.hosted_harness_gateway._alk_source_overlay", return_value=None),
            patch.object(rl_sessions, "_wait_until_up"),
            patch.object(rl_sessions.requests, "post", side_effect=_fake_post),
        ):
            rl_sessions._boot("sess-cua-1")

    desktop_payload = {
        "metadata": {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
            "browser_allowed_sites": ["ops.finops-ledger.test"],
        }
    }
    _run_boot(env_payload=desktop_payload, built_lock=None)
    assert captured_specs[0].labels["environment_needs"] == "desktop"
    assert captured_serve_bodies[0]["surface"] == "desktop"
    assert captured_serve_bodies[0]["desktop_environment"] == {"enabled": True, "width": 1280, "height": 800}

    # Built environments MUST keep desktop sandbox label but NOT force CUA serve override until ALK built CUA lands.
    _run_boot(env_payload=desktop_payload, built_lock=SimpleNamespace(id="built-1"))
    assert captured_specs[0].labels["environment_needs"] == "desktop"
    assert "surface" not in captured_serve_bodies[0]
