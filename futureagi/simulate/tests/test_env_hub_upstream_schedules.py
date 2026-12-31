"""Tests for Env Hub upstream Temporal schedules and activity tasks."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from unittest.mock import patch

import pytest
from django.test import override_settings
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
    MATERIALIZE_UPSTREAM,
    SWEEP_STALE_UPSTREAM,
    WARM_TIER1_UPSTREAM,
    discover_upstream_pins,
    evict_upstream_pins,
    health_check_upstream_pins,
    materialize_upstream_pin,
    sweep_stale_upstream_pins,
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
    assert len(schedules) == 5

    by_id = {cfg.schedule_id: cfg for cfg in schedules}
    assert set(by_id.keys()) == {
        "env-hub-upstream-discover",
        "env-hub-upstream-health",
        "env-hub-upstream-warm",
        "env-hub-upstream-evict",
        "env-hub-upstream-sweep-stale",
    }

    assert by_id["env-hub-upstream-discover"].activity_name == DISCOVER_UPSTREAM
    assert by_id["env-hub-upstream-discover"].interval_seconds == 3600

    assert by_id["env-hub-upstream-health"].activity_name == HEALTH_CHECK_UPSTREAM
    assert by_id["env-hub-upstream-health"].interval_seconds == 21600

    assert by_id["env-hub-upstream-warm"].activity_name == WARM_TIER1_UPSTREAM
    assert by_id["env-hub-upstream-warm"].cron_expression is not None

    assert by_id["env-hub-upstream-evict"].activity_name == EVICT_UPSTREAM
    assert by_id["env-hub-upstream-evict"].cron_expression is not None

    assert by_id["env-hub-upstream-sweep-stale"].activity_name == SWEEP_STALE_UPSTREAM
    assert by_id["env-hub-upstream-sweep-stale"].interval_seconds == 600

    for cfg in schedules:
        assert cfg.overlap_policy == ScheduleOverlapPolicy.SKIP
        assert cfg.queue == "tasks_s"
        assert cfg.description
        assert cfg.paused is True

    assert MATERIALIZE_UPSTREAM == "env_hub.upstream.materialize"


def test_schedules_module_does_not_import_simulate() -> None:
    source_path = Path(upstream_schedules.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("simulate")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("simulate")


@pytest.mark.django_db(transaction=True)
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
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


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=False)
def test_all_five_activities_skip_with_zero_db_or_http_when_flag_off(
    django_assert_num_queries,
) -> None:
    class _ExplodingSource:
        def discover(self):
            raise AssertionError("Must not call discover when flag is off")

        def head(self, ref):
            raise AssertionError("Must not call head when flag is off")

    with (
        django_assert_num_queries(0),
        patch(
            "simulate.tasks.env_hub_upstream.close_old_connections",
            side_effect=AssertionError("Must not touch DB when flag is off"),
        ),
    ):
        assert discover_upstream_pins(sources=[_ExplodingSource()]) == {
            "status": "skipped",
            "reason": "flag_off",
        }
        assert health_check_upstream_pins(sources=[_ExplodingSource()]) == {
            "status": "skipped",
            "reason": "flag_off",
        }
        assert warm_tier1_upstream_pins() == {
            "status": "skipped",
            "reason": "flag_off",
        }
        assert evict_upstream_pins() == {
            "status": "skipped",
            "reason": "flag_off",
        }
        assert materialize_upstream_pin("00000000-0000-0000-0000-000000000000") == {
            "status": "skipped",
            "reason": "flag_off",
        }
        assert sweep_stale_upstream_pins() == {
            "status": "skipped",
            "reason": "flag_off",
        }


@pytest.mark.django_db(transaction=True)
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_materialize_upstream_pin_activity_resets_state_on_failure() -> None:
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="SchedOrg/fail-mat",
        revision=SHA_A,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.MATERIALIZING,
    )

    class _CrashMat:
        def request(self, p: EnvHubUpstreamPin) -> str:
            return "wf"

        def execute_materialization(self, p: EnvHubUpstreamPin) -> object:
            raise RuntimeError("boom")

    register_materializer(_CrashMat())
    try:
        with pytest.raises(RuntimeError, match="boom"):
            materialize_upstream_pin(str(pin.id))
    finally:
        register_materializer(None)

    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.FAILED
    assert pin.last_error_code == "MATERIALIZATION_FAILED"
    assert "boom" in pin.last_error_message
