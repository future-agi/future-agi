"""Tests for Steps 1.7, 3.9, and 4.7: contract-based surface routing, CUA recordings
requirement, desktop unpaired refusal, live-site summary/metadata, and scenario surface columns."""

from __future__ import annotations

import uuid

import pytest

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.serializers.harness_environment import HarnessScenarioRowSerializer
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.browser_sites import refuse_unpaired_browser_agent
from simulate.services.browser_surface import surface_summary_from_metadata
from simulate.services.harness_scenario_actions import archived_snapshot
from simulate.services.harness_scenarios import index_scenarios, scenario_row
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _surface_launch_labels


def _base_job_payload(**overrides):
    payload = {
        "source": {
            "kind": "github",
            "repository": "acme/browser-agent",
            "ref": "main",
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "scenario_count": 5,
        "artifacts": {"level": "traces-and-recordings"},
        "metadata": {},
    }
    payload.update(overrides)
    return payload


def test_desktop_declared_only_in_contract_gets_desktop_template_label() -> None:
    payload = {"metadata": {}}
    contract = {"modality": "chat", "environment_needs": ["desktop"]}
    assert _surface_launch_labels(payload) == {}
    assert _surface_launch_labels(payload, contract=contract) == {
        "environment_needs": "desktop"
    }


@pytest.mark.parametrize("bad_level", ["metadata-only", "traces"])
@pytest.mark.parametrize(
    "surface_kwargs",
    [
        {"browser": {"allowed_sites": ["app.acme.com"]}},
        {"metadata": {"desktop_environment": True}},
    ],
)
def test_cua_jobs_require_recordings_artifact_level(
    bad_level: str, surface_kwargs: dict
) -> None:
    payload = _base_job_payload(
        artifacts={"level": bad_level},
        **surface_kwargs,
    )
    serializer = HarnessJobCreateSerializer(data=payload)
    assert not serializer.is_valid()
    assert "artifacts" in serializer.errors
    assert "cua_recordings_required" in str(serializer.errors["artifacts"])


@pytest.mark.parametrize("good_level", ["traces-and-recordings", "full"])
def test_cua_jobs_accept_recordings_and_full_levels(good_level: str) -> None:
    payload = _base_job_payload(
        artifacts={"level": good_level},
        metadata={"desktop_environment": True},
    )
    serializer = HarnessJobCreateSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


def test_refuse_unpaired_browser_agent_covers_desktop(monkeypatch) -> None:
    desktop_contract = {"modality": "chat", "environment_needs": ["desktop"]}
    monkeypatch.setattr(
        "simulate.services.agent_contracts.stored_version_contract",
        lambda _vid: desktop_contract,
    )

    # Unpaired (no sites, default desktop_enabled=None) -> 422
    with pytest.raises(HostedHarnessError) as exc_info:
        refuse_unpaired_browser_agent(uuid.uuid4(), [])
    assert exc_info.value.code == "browser_environment_required"
    assert exc_info.value.status_code == 422

    # Sites present, but desktop explicitly disabled -> 422
    with pytest.raises(HostedHarnessError) as exc_info2:
        refuse_unpaired_browser_agent(
            uuid.uuid4(), ["app.acme.com"], desktop_enabled=False
        )
    assert exc_info2.value.code == "browser_environment_required"
    assert exc_info2.value.status_code == 422

    # Desktop explicitly enabled -> allowed
    refuse_unpaired_browser_agent(uuid.uuid4(), [], desktop_enabled=True)


def test_live_sites_flag_and_rl_blocked_reason_on_summary_and_job_create() -> None:
    # Live site (allowed site not covered by simulated_sites)
    live_summary = surface_summary_from_metadata(
        {"surface_works_by": "page", "browser_allowed_sites": ["live.acme.com"]}
    )
    assert live_summary is not None
    assert live_summary["live_sites"] is True
    assert live_summary["rl_blocked_reason"] == "live_site"

    # Simulated site covers allowed site -> live_sites is False
    sim_summary = surface_summary_from_metadata(
        {
            "surface_works_by": "page",
            "browser_allowed_sites": ["portal.acme.com"],
            "simulated_sites": [
                {"name": "Portal", "host": "portal.acme.com", "pages": 3}
            ],
        }
    )
    assert sim_summary is not None
    assert sim_summary["live_sites"] is False
    assert sim_summary["rl_blocked_reason"] is None

    # Job create stamps rl_blocked_reason="live_site" in validated metadata
    payload = _base_job_payload(browser={"allowed_sites": ["live.acme.com"]})
    serializer = HarnessJobCreateSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["metadata"]["rl_blocked_reason"] == "live_site"


def test_metadata_for_read_clears_stale_live_site_reason_when_simulated() -> None:
    from types import SimpleNamespace

    from simulate.services.harness_provider import _metadata_for_read

    job = SimpleNamespace(
        name="",
        run_test_id=None,
        stage_outputs=[],
        payload={
            "metadata": {
                "rl_blocked_reason": "live_site",
                "simulated_sites": [
                    {"name": "Portal", "host": "portal.acme.com", "pages": 2}
                ],
            },
            "browser": {"allowed_sites": ["portal.acme.com"]},
        },
    )
    meta = _metadata_for_read(job)
    assert "rl_blocked_reason" not in meta


def test_is_cua_certification_passed_single_source_of_truth() -> None:
    from simulate.services.browser_surface import is_cua_certification_passed

    assert is_cua_certification_passed(None) is False
    assert is_cua_certification_passed({"certified": True, "checks": []}) is False
    assert (
        is_cua_certification_passed(
            {
                "certified": True,
                "checks": [
                    {"name": "reset_idempotency", "status": "passed", "passed": True},
                    {"name": "cheat_spoof_probe", "status": "failed", "passed": False},
                ],
            }
        )
        is False
    )
    assert (
        is_cua_certification_passed(
            {
                "certified": True,
                "checks": [
                    {"name": "reset_idempotency", "status": "passed", "passed": True},
                ],
            }
        )
        is True
    )


@pytest.mark.django_db
def test_index_scenarios_populates_surface_kind_surface_task_and_archived_snapshot(
    workspace,
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cua-idx-{uuid.uuid4().hex[:8]}",
        request_digest="a" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=1,
        scenario_count=2,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["desktop"]},
            }
        ],
    )
    browser_task = {
        "category": "form_fill",
        "start_url": "https://portal.acme.test/orders",
        "verifiers": ["db", "dom"],
    }
    desktop_task = {
        "category": "desktop_workflow",
        "verifiers": ["file"],
        "input_files": [{"name": "report.pdf", "target": "desktop"}],
    }
    docs = [
        {
            "scenario_key": "browser-order",
            "name": "Browser Order",
            "instruction": "Submit order in portal",
            "surface_task": browser_task,
        },
        {
            "scenario_key": "desktop-file",
            "name": "Desktop File",
            "instruction": "Process report.pdf on desktop",
            "surface_task": desktop_task,
        },
    ]

    count = index_scenarios(job, docs)
    assert count == 2

    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
    }
    assert rows["browser-order"].surface_kind == "browser"
    assert rows["browser-order"].surface_task == browser_task
    assert rows["desktop-file"].surface_kind == "desktop"
    assert rows["desktop-file"].surface_task == desktop_task

    # Scenario row & serializer expose both fields read-only
    projected = scenario_row(
        rows["browser-order"], targets=None, fault_targets=[], actor_cast=[]
    )
    assert projected["surface_kind"] == "browser"
    assert projected["surface_task"] == browser_task
    ser = HarnessScenarioRowSerializer(projected)
    assert ser.data["surface_kind"] == "browser"
    assert ser.data["surface_task"] == browser_task

    # Archived snapshot preserves surface_task even if archived_content predated it
    rows["browser-order"].archived_content = [
        {"scenario_key": "browser-order"},
        "folder-key",
    ]
    snap_doc, folder_key = archived_snapshot(rows["browser-order"])
    assert folder_key == "folder-key"
    assert snap_doc["surface_task"] == browser_task
