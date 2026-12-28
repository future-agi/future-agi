"""Tests for Env Hub upstream Temporal schedules and activity tasks."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from temporalio.client import ScheduleOverlapPolicy

from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import (
    NoOpMaterializer,
    register_materializer,
)
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.tasks.env_hub_upstream import (
    DISCOVER_UPSTREAM,
    EVICT_UPSTREAM,
    HEALTH_CHECK_UPSTREAM,
    WARM_TIER1_UPSTREAM,
    discover_upstream_pins,
    evict_upstream_pins,
    health_check_upstream_pins,
    warm_tier1_upstream_pins,
)
from tfc.temporal.schedules import env_hub_upstream as upstream_schedules

SHA_A = "e" * 40


@dataclass
class StubSource:
    probes: list[UpstreamProbe]

    def discover(self) -> Iterator[UpstreamProbe]:
        return iter(self.probes)

    def head(self, ref: UpstreamRef) -> HeadResult:
        return HeadResult(status=HeadStatus.HEALTHY, current_revision=ref.revision)


def test_schedules_config_matches_activities_and_overlap_policy() -> None:
    schedules = upstream_schedules.ENV_HUB_UPSTREAM_SCHEDULES
    assert len(schedules) == 4

    by_id = {cfg.schedule_id: cfg for cfg in schedules}
    assert set(by_id.keys()) == {
        "env-hub-upstream-discover",
        "env-hub-upstream-health",
        "env-hub-upstream-warm",
        "env-hub-upstream-evict",
    }

    assert by_id["env-hub-upstream-discover"].activity_name == DISCOVER_UPSTREAM
    assert by_id["env-hub-upstream-discover"].interval_seconds == 3600

    assert by_id["env-hub-upstream-health"].activity_name == HEALTH_CHECK_UPSTREAM
    assert by_id["env-hub-upstream-health"].interval_seconds == 21600

    assert by_id["env-hub-upstream-warm"].activity_name == WARM_TIER1_UPSTREAM
    assert by_id["env-hub-upstream-warm"].cron_expression is not None

    assert by_id["env-hub-upstream-evict"].activity_name == EVICT_UPSTREAM
    assert by_id["env-hub-upstream-evict"].cron_expression is not None

    for cfg in schedules:
        assert cfg.overlap_policy == ScheduleOverlapPolicy.SKIP
        assert cfg.queue == "tasks_s"
        assert cfg.description


def test_schedules_module_does_not_import_simulate() -> None:
    source_path = Path(upstream_schedules.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("simulate")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("simulate")


@pytest.mark.django_db
def test_temporal_activities_execute_end_to_end() -> None:
    # No sources configured -> clean skipped response.
    skipped_discover = discover_upstream_pins(sources=[])
    assert skipped_discover["status"] == "skipped"
    skipped_health = health_check_upstream_pins(sources=[])
    assert skipped_health["status"] == "skipped"

    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="SchedOrg/demo-env",
        revision=SHA_A,
    )
    src = StubSource(probes=[UpstreamProbe(ref=ref, card_license="Apache-2.0")])

    discover_res = discover_upstream_pins(sources=[src])
    assert discover_res["status"] == "ok"
    assert discover_res["discovered"] == 1
    assert discover_res["indexed"] == 1

    health_res = health_check_upstream_pins(sources=[src])
    assert health_res["status"] == "ok"
    assert health_res["guard_tripped"] is False

    # Warm Tier 1 unsealed pin.
    t1_pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="SchedOrg/unsealed-featured",
        revision=SHA_A,
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.POINTER,
        featured=True,
    )
    try:
        register_materializer(NoOpMaterializer())
        warm_res = warm_tier1_upstream_pins(limit=10)
    finally:
        register_materializer(None)

    assert warm_res["status"] == "ok"
    assert warm_res["requested"] == 1
    t1_pin.refresh_from_db()
    assert t1_pin.state == UpstreamPinState.MATERIALIZING

    evict_res = evict_upstream_pins()
    assert evict_res["status"] == "ok"
    assert evict_res["hard_deleted"] == 0
