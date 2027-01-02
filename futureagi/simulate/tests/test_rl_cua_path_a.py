"""Behavioral tests for Platform PR 3: RL Path A CUA launch, ORS checkpoint/trajectory relay,
anti-self-assertion metadata guard, RLDS ingestion normalization & real CUA Certification projection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.urls import Resolver404, resolve


def test_surface_summary_projects_real_cua_certification_and_procedural_coverage_only_when_present() -> (
    None
):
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

    # Untrusted callers cannot self-assert certification or procedural coverage in metadata!
    forged = surface_summary_from_metadata(
        {
            "surface_works_by": "page",
            "browser_allowed_sites": ["app.cloudprocure.test"],
            "cua_certification": {
                "certified": True,
                "checks": [{"name": "x", "passed": True}],
            },
            "procedural_coverage": {"total_variants": 10, "kept_count": 10},
        }
    )
    assert forged is not None
    assert forged["cua_certification"] is None
    assert forged["procedural_coverage"] is None

    # Present via stage_outputs arguments -> strictly validated; certified requires ALL checks passed!
    partial = surface_summary_from_metadata(
        {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
        },
        certification={
            "certified": True,  # lied! one check failed
            "checks": [
                {"name": "reset_idempotency", "status": "passed"},
                {"name": "cheat_spoof_probe", "status": "failed", "passed": False},
            ],
        },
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
        },
        certification={
            "schema_version": "alk.cua-certification.v1",
            "certified": True,
            "checks": [
                {
                    "name": "reset_idempotency",
                    "status": "passed",
                    "passed": True,
                    "duration_ms": 1400,
                    "detail": "ok",
                },
                {
                    "name": "zero_action_baseline",
                    "status": "passed",
                    "passed": True,
                    "duration_ms": 500,
                    "detail": "ok",
                },
                {
                    "name": "reference_rollout",
                    "status": "passed",
                    "passed": True,
                    "duration_ms": 1100,
                    "detail": "ok",
                },
                {
                    "name": "cheat_spoof_probe",
                    "status": "passed",
                    "passed": True,
                    "duration_ms": 1800,
                    "detail": "ok",
                },
            ],
        },
        coverage={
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
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id="org-1")
        ),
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


def test_hosted_harness_ingestion_normalizes_rlds_and_rejects_per_call_cua_certification() -> (
    None
):
    import io

    from simulate.services.hosted_harness_gateway import HostedHarnessError
    from simulate.services.hosted_harness_ingestion import (
        _ingest_hosted_visual_artifacts,
        _normalized_artifact_content_type,
        ingest_artifact,
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        ingest_artifact(
            SimpleNamespace(id="attempt-1"),
            digest="0" * 64,
            kind="cua_certification",
            size=2,
            content_type="application/json",
            scenario_key=None,
            stream=io.BytesIO(b"{}"),
        )
    assert exc_info.value.code == "artifact_kind_unknown"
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
        size=128,
    )
    _ingest_hosted_visual_artifacts([rlds_art], meta)
    assert meta["alk_visual_artifacts"]["rlds_trajectory"]["format"] == "parquet"


def test_rl_front_door_urls_resolve_checkpoint_and_trajectory_and_exclude_unmetered_batch_and_fork() -> (
    None
):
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


@pytest.mark.django_db
def test_rl_sessions_boot_sends_desktop_label_and_cua_serve_fields_for_built_and_non_built() -> (
    None
):
    """Real behavioral test of rl_sessions._boot() for Desktop CUA on both non-built and built locks."""
    from django.utils import timezone

    from simulate.models import RlSession
    from simulate.services import rl_sessions

    captured_specs: list = []
    captured_serve_bodies: list[dict] = []

    def _run_boot(
        *,
        env_payload: dict,
        built_lock: object | None,
        stage_outputs: list[dict] | None = None,
    ) -> None:
        captured_specs.clear()
        captured_serve_bodies.clear()
        fake_session = MagicMock()
        fake_session.id = "sess-cua-1"
        fake_session.organization_id = None
        fake_session.created_at = timezone.now()
        fake_session.state = RlSession.State.STARTING
        fake_session.provider_ref = ""
        fake_session.bearer.return_value = "tok-123"

        fake_playable = MagicMock()
        fake_playable.name = "deskops-finops"
        fake_playable.roster = {"s1": "train"}
        fake_playable.built_lock = built_lock
        fake_playable.lock = SimpleNamespace(
            environment=SimpleNamespace(
                payload=env_payload,
                stage_outputs=stage_outputs or [],
            )
        )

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
                resp.json.return_value = {
                    "environment": "deskops-finops",
                    "unserved": {},
                }
                resp.text = "{}"
            else:
                resp.text = "event: task_id\ndata: sbx-sess-1\n\n"
            return resp

        qs = MagicMock()
        qs.select_related.return_value.get.return_value = fake_session
        qs.filter.return_value.update.return_value = 1

        with (
            patch.object(rl_sessions.RlSession, "no_workspace_objects", qs),
            patch.object(
                rl_sessions.Playable, "of_session", return_value=fake_playable
            ),
            patch.object(rl_sessions, "_staged_archives", return_value=[]),
            patch.object(
                rl_sessions.rl_built,
                "active_bundle_identity",
                return_value=(None, None),
            ),
            patch.object(rl_sessions.rl_built, "serve_secrets", return_value={}),
            patch.object(rl_sessions.rl_built, "remember_unserved"),
            patch.object(
                rl_sessions.hosted_sandbox,
                "get_sandbox_provider",
                return_value=fake_provider,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._platform_simulator_material",
                return_value={},
            ),
            patch(
                "simulate.services.hosted_harness_gateway._alk_source_overlay",
                return_value=None,
            ),
            patch.object(
                rl_sessions,
                "_wait_until_up",
                return_value={"status": "ok", "isolation": "per_user"},
            ),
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
    assert captured_serve_bodies[0]["desktop_environment"] == {
        "enabled": True,
        "width": 1280,
        "height": 800,
    }

    # Built CUA locks derive surface from authored_contract_data and send surface + desktop_environment (not browser_sites).
    desktop_contract = [
        {
            "kind": "contract",
            "data": {"modality": "chat", "environment_needs": ["desktop"]},
        }
    ]
    _run_boot(
        env_payload={
            "metadata": {},
            "browser": {"allowed_sites": ["ops.finops-ledger.com"]},
        },
        built_lock=SimpleNamespace(id="built-1"),
        stage_outputs=desktop_contract,
    )
    assert captured_specs[0].labels["environment_needs"] == "desktop"
    assert captured_serve_bodies[0]["surface"] == "desktop"
    assert captured_serve_bodies[0]["desktop_environment"] == {
        "enabled": True,
        "width": 1280,
        "height": 800,
    }
    assert "browser_sites" not in captured_serve_bodies[0]

    # Built lock with desktop declared in payload aligns sandbox label and rl/serve surface.
    _run_boot(
        env_payload=desktop_payload,
        built_lock=SimpleNamespace(id="built-2"),
        stage_outputs=[],
    )
    assert captured_specs[0].labels["environment_needs"] == "desktop"
    assert captured_serve_bodies[0]["surface"] == "desktop"
    assert captured_serve_bodies[0]["desktop_environment"] == {
        "enabled": True,
        "width": 1280,
        "height": 800,
    }
    assert "browser_sites" not in captured_serve_bodies[0]


def test_rl_built_refusal_blocks_uncertified_and_live_site_and_allows_certified() -> (
    None
):
    from simulate.services import rl_built

    def _lock(payload: dict, stage_outputs: list[dict]) -> SimpleNamespace:
        return SimpleNamespace(
            id="lock-1",
            environment=SimpleNamespace(payload=payload, stage_outputs=stage_outputs),
        )

    sim_payload = {
        "metadata": {
            "simulated_sites": [
                {"name": "Taskly", "host": "taskly.acme.test", "pages": 3}
            ],
        }
    }
    with (
        patch.object(
            rl_built, "sealed_pair", return_value=SimpleNamespace(key="pair-1")
        ),
        patch.object(rl_built, "_runtime_kind", return_value="process"),
    ):
        uncert = rl_built.refusal(
            _lock(
                sim_payload,
                [
                    {
                        "kind": "cua_certification",
                        "data": {
                            "schema_version": "alk.cua-certification.v1",
                            "certified": False,
                            "checks": [
                                {
                                    "name": "zero_action_baseline",
                                    "status": "failed",
                                    "passed": False,
                                }
                            ],
                        },
                    }
                ],
            )
        )
        assert uncert is not None
        assert uncert.code == "environment_cua_uncertified"
        assert uncert.status_code == 409

        cert = rl_built.refusal(
            _lock(
                sim_payload,
                [
                    {
                        "kind": "cua_certification",
                        "data": {
                            "schema_version": "alk.cua-certification.v1",
                            "certified": True,
                            "checks": [
                                {
                                    "name": "reset_idempotency",
                                    "status": "passed",
                                    "passed": True,
                                },
                                {
                                    "name": "zero_action_baseline",
                                    "status": "passed",
                                    "passed": True,
                                },
                                {
                                    "name": "reference_rollout",
                                    "status": "passed",
                                    "passed": True,
                                },
                                {
                                    "name": "cheat_spoof_probe",
                                    "status": "passed",
                                    "passed": True,
                                },
                            ],
                        },
                    }
                ],
            )
        )
        assert cert is None

        missing_cert = rl_built.refusal(_lock(sim_payload, []))
        assert missing_cert is not None
        assert missing_cert.code == "environment_cua_uncertified"
        assert missing_cert.status_code == 409
        assert (
            missing_cert.message
            == "This environment has no CUA certification; it can run evals but cannot be served for RL."
        )

        live = rl_built.refusal(
            _lock(
                {"browser": {"allowed_sites": ["live.example.com"]}, "metadata": {}},
                [],
            )
        )
        assert live is not None
        assert live.code == "environment_live_site"
        assert live.status_code == 409


def test_own_playable_refuses_release_backed_live_site_and_uncertified_locks() -> None:
    from simulate.services import rl_sessions
    from simulate.services.hosted_harness import HostedHarnessError

    def _run_own_playable(env_payload: dict, stage_outputs: list[dict]) -> None:
        release_lock = SimpleNamespace(
            id="rel-lock-1",
            environment=SimpleNamespace(
                payload=env_payload, stage_outputs=stage_outputs
            ),
        )
        published_qs = MagicMock()
        published_qs.select_related.return_value.filter.return_value.first.return_value = release_lock
        named_qs = MagicMock()
        named_qs.filter.return_value.values.return_value = ["digest-1"]
        with (
            patch.object(rl_sessions, "_published_locks", return_value=published_qs),
            patch.object(rl_sessions, "_named_releases", return_value=named_qs),
        ):
            rl_sessions._own_playable(SimpleNamespace(), "live-shop")

    with pytest.raises(HostedHarnessError) as live_exc:
        _run_own_playable(
            {"browser": {"allowed_sites": ["live.example.com"]}, "metadata": {}},
            [],
        )
    assert live_exc.value.code == "environment_live_site"
    assert live_exc.value.status_code == 409

    with pytest.raises(HostedHarnessError) as uncert_exc:
        _run_own_playable(
            {
                "metadata": {
                    "simulated_sites": [
                        {"name": "Shop", "host": "shop.acme.test", "pages": 2}
                    ]
                }
            },
            [
                {
                    "kind": "cua_certification",
                    "data": {
                        "schema_version": "alk.cua-certification.v1",
                        "certified": False,
                        "checks": [
                            {
                                "name": "reset_idempotency",
                                "status": "failed",
                                "passed": False,
                            }
                        ],
                    },
                }
            ],
        )
    assert uncert_exc.value.code == "environment_cua_uncertified"
    assert uncert_exc.value.status_code == 409

    with pytest.raises(HostedHarnessError) as missing_cert_exc:
        _run_own_playable(
            {
                "metadata": {
                    "simulated_sites": [
                        {"name": "Shop", "host": "shop.acme.test", "pages": 2}
                    ]
                }
            },
            [],
        )
    assert missing_cert_exc.value.code == "environment_cua_uncertified"
    assert missing_cert_exc.value.status_code == 409
    assert (
        missing_cert_exc.value.message
        == "This environment has no CUA certification; it can run evals but cannot be served for RL."
    )


def _passing_cua_certification_stage() -> dict:
    return {
        "kind": "cua_certification",
        "data": {
            "schema_version": "alk.cua-certification.v1",
            "certified": True,
            "rl_eligible": True,
            "checks": [
                {
                    "name": "reset_idempotency",
                    "status": "passed",
                    "passed": True,
                },
                {
                    "name": "zero_action_baseline",
                    "status": "passed",
                    "passed": True,
                },
                {
                    "name": "reference_rollout",
                    "status": "passed",
                    "passed": True,
                },
                {
                    "name": "cheat_spoof_probe",
                    "status": "passed",
                    "passed": True,
                },
            ],
        },
    }


@pytest.mark.parametrize(
    ("payload", "stage_outputs"),
    [
        (
            {
                "metadata": {
                    "simulated_sites": [
                        {"name": "Taskly", "host": "taskly.acme.test", "pages": 3}
                    ]
                }
            },
            [],
        ),
        (
            {"metadata": {"surface_works_by": "page"}},
            [{"kind": "cua_certification", "data": None}],
        ),
        (
            {
                "metadata": {
                    "surface_works_by": "screen",
                    "desktop_environment": {"width": 1280, "height": 800},
                }
            },
            [],
        ),
        (
            {"metadata": {}},
            [
                {
                    "kind": "contract",
                    "data": {"modality": "chat", "environment_needs": ["desktop"]},
                }
            ],
        ),
        (
            {"metadata": {}},
            [
                {
                    "kind": "contract",
                    "data": {"modality": "chat", "environment_needs": ["browser"]},
                }
            ],
        ),
        (
            # Forged metadata certification without a real stage output must still fail closed.
            {
                "metadata": {
                    "simulated_sites": [
                        {"name": "Taskly", "host": "taskly.acme.test", "pages": 3}
                    ],
                    "cua_certification": {
                        "certified": True,
                        "checks": [{"name": "reset_idempotency", "passed": True}],
                    },
                }
            },
            [],
        ),
    ],
)
def test_cua_rl_refusal_fails_closed_when_certification_missing(
    payload: dict, stage_outputs: list[dict]
) -> None:
    from simulate.services.rl_built import cua_rl_refusal

    job = SimpleNamespace(payload=payload, stage_outputs=stage_outputs)
    refusal = cua_rl_refusal(job)
    assert refusal is not None
    assert refusal.code == "environment_cua_uncertified"
    assert refusal.status_code == 409
    assert (
        refusal.message
        == "This environment has no CUA certification; it can run evals but cannot be served for RL."
    )


@pytest.mark.parametrize(
    ("payload", "stage_outputs"),
    [
        (
            {
                "metadata": {
                    "simulated_sites": [
                        {"name": "Taskly", "host": "taskly.acme.test", "pages": 3}
                    ]
                }
            },
            [_passing_cua_certification_stage()],
        ),
        (
            {
                "metadata": {
                    "surface_works_by": "screen",
                    "desktop_environment": {"width": 1280, "height": 800},
                }
            },
            [_passing_cua_certification_stage()],
        ),
    ],
)
def test_cua_rl_refusal_allows_certified_cua_environment(
    payload: dict, stage_outputs: list[dict]
) -> None:
    from simulate.services.rl_built import cua_rl_refusal

    job = SimpleNamespace(payload=payload, stage_outputs=stage_outputs)
    assert cua_rl_refusal(job) is None


@pytest.mark.parametrize(
    "cert_data",
    [
        {
            "schema_version": "alk.cua-certification.v1",
            "certified": False,
            "rl_eligible": False,
            "checks": [
                {
                    "name": "zero_action_baseline",
                    "status": "failed",
                    "passed": False,
                }
            ],
        },
        {
            "schema_version": "alk.cua-certification.v1",
            "certified": True,
            "checks": [
                {"name": "reset_idempotency", "status": "passed", "passed": True},
                {"name": "cheat_spoof_probe", "status": "failed", "passed": False},
            ],
        },
    ],
)
def test_cua_rl_refusal_blocks_failed_cua_certification(cert_data: dict) -> None:
    from simulate.services.rl_built import cua_rl_refusal

    job = SimpleNamespace(
        payload={
            "metadata": {
                "simulated_sites": [
                    {"name": "Taskly", "host": "taskly.acme.test", "pages": 3}
                ]
            }
        },
        stage_outputs=[{"kind": "cua_certification", "data": cert_data}],
    )
    refusal = cua_rl_refusal(job)
    assert refusal is not None
    assert refusal.code == "environment_cua_uncertified"
    assert refusal.status_code == 409
    assert (
        refusal.message
        == "This environment failed CUA certification; it can run evals but cannot be served for RL."
    )


@pytest.mark.parametrize(
    ("payload", "stage_outputs"),
    [
        ({"metadata": {}}, []),
        (
            {"metadata": {}},
            [
                {
                    "kind": "contract",
                    "data": {"modality": "chat", "environment_needs": []},
                }
            ],
        ),
        (
            {"modality": "voice", "metadata": {}},
            [
                {
                    "kind": "contract",
                    "data": {"modality": "voice", "environment_needs": []},
                }
            ],
        ),
        ({"metadata": {"desktop_environment": {"enabled": False}}}, []),
    ],
)
def test_cua_rl_refusal_allows_non_cua_environment_without_certification(
    payload: dict, stage_outputs: list[dict]
) -> None:
    from simulate.services.rl_built import cua_rl_refusal

    job = SimpleNamespace(payload=payload, stage_outputs=stage_outputs)
    assert cua_rl_refusal(job) is None


def test_rl_sessions_record_call_stores_visual_digest_pointers_without_image_bytes() -> (
    None
):
    import json

    from simulate.services import rl_sessions

    captured_updates: list[dict] = []
    fake_session = SimpleNamespace(
        moves=[], finished_at=None, speech_tool="say", moves_truncated=False
    )

    class _FakeQS:
        def select_for_update(self, *args, **kwargs):
            return self

        def select_related(self, *args, **kwargs):
            return self

        def get(self, **kwargs):
            return fake_session

        def filter(self, **kwargs):
            return self

        def update(self, **kwargs):
            captured_updates.append(kwargs)
            return 1

    answer_payload = {
        "ok": True,
        "output": {
            "blocks": [{"type": "text", "text": "Clicked submit"}],
            "observation": {
                "screenshot_digest": "sha256:" + "a" * 64,
                "rlds_digest": "sha256:" + "b" * 64,
                "screenshot_png_b64": "iVBORw0KGgoAAAANSUhEUg==",
            },
            "finished": False,
        },
    }
    sse_stream = f"event: end\ndata: {json.dumps(answer_payload)}\n\n".encode()
    req_body = json.dumps(
        {"name": "browser_click", "input": {"x": 10, "y": 20}}
    ).encode("utf-8")

    with (
        patch.object(rl_sessions.RlSession, "no_workspace_objects", _FakeQS()),
        patch.object(rl_sessions.transaction, "atomic"),
    ):
        rl_sessions.record_call("sess-1", req_body, sse_stream)

    assert len(captured_updates) == 1
    moves = captured_updates[0]["moves"]
    assert len(moves) == 1
    assert moves[0]["output"] == "Clicked submit"
    assert moves[0]["screenshot_digest"] == "sha256:" + "a" * 64
    assert moves[0]["rlds_digest"] == "sha256:" + "b" * 64
    assert "screenshot_png_b64" not in moves[0]
    assert "iVBORw0KGgo" not in json.dumps(moves[0])
