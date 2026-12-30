"""Planner and executor of ClickHouse trace retention, against a fake store."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest import mock

import pytest

from tracer.services.trajectdb import retention

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
GIB = 1024**3


class FakeCH:
    """Answers the retention queries from canned data and records ALTERs."""

    def __init__(
        self,
        partitions=None,
        projects=None,
        matched=1,
        pending=((0, 0),),
        free=10**15,
        disks=("default",),
        engine="MergeTree",
    ):
        self.partitions = partitions or {}
        self.projects = projects or {}
        self.matched = matched
        self.pending = list(pending)
        self.free = free
        self.disks = disks
        self.engine = engine
        self.calls: list[tuple[str, dict, dict | None]] = []
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True

    @property
    def alters(self):
        return [call for call in self.calls if call[0].startswith("ALTER")]

    def execute(self, query, params=None, settings=None):
        params = params or {}
        self.calls.append((query, params, settings))
        if "%" in query.replace("%(", ""):
            raise AssertionError(f"literal % in {query}")
        if query.startswith("ALTER"):
            return []
        if query == "SELECT currentDatabase()":
            return [("db",)]
        if "FROM system.tables" in query:
            return [(self.engine,)] if self.engine else []
        if "system.mutations" in query:
            return [self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]]
        if "system.disks" in query:
            return [(self.free,)]
        if "DISTINCT disk_name" in query:
            return [(disk,) for disk in self.disks]
        if "FROM system.parts" in query:
            return list(self.partitions.get(params["table"], []))
        if "DISTINCT project_id" in query:
            table = query.split("FROM ")[1].split()[0]
            return [(p,) for p in self.projects.get((table, params["pid"]), [])]
        if query.startswith("SELECT count()"):
            return [(self.matched,)]
        raise AssertionError(f"unexpected query {query}")


CONTRACT_DAYS = (
    "ee.usage.services.retention_policy._resolve_active_contract_retention_days"
)
PLAN_CONFIG = "ee.usage.services.retention_policy._resolve_plan_config_for_org_id"
_UNSET = object()


def _plan_config_for(plan: str | None):
    from ee.usage.services.retention_policy import (
        PLAN_RETENTION_CONFIGS,
        PLAN_TO_RETENTION_TIER,
    )

    tier = PLAN_TO_RETENTION_TIER.get(plan or "")
    return PLAN_RETENTION_CONFIGS[tier] if tier is not None else None


def _window(*, plan="free", limit=30, contract=None, plan_config=_UNSET):
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = limit
    module = mock.Mock(Entitlements=entitlements)
    contract_mock = (
        mock.patch(CONTRACT_DAYS, side_effect=contract)
        if isinstance(contract, Exception)
        else mock.patch(CONTRACT_DAYS, return_value=contract)
    )
    resolved_cfg = _plan_config_for(plan) if plan_config is _UNSET else plan_config
    plan_config_mock = (
        mock.patch(PLAN_CONFIG, side_effect=resolved_cfg)
        if isinstance(resolved_cfg, Exception)
        else mock.patch(PLAN_CONFIG, return_value=resolved_cfg)
    )
    with (
        mock.patch.dict("sys.modules", {"ee.usage.services.entitlements": module}),
        contract_mock,
        plan_config_mock,
        mock.patch.object(retention, "subscription_plan", return_value=plan),
    ):
        return retention.policy_window("org")


def test_strict_contract_lookup_reraises():
    from ee.usage.models.custom_billing import OrganizationBillingContract
    from ee.usage.services.retention_policy import (
        _resolve_active_contract_retention_days,
    )

    with mock.patch.object(
        OrganizationBillingContract,
        "objects",
        mock.Mock(**{"filter.side_effect": RuntimeError}),
    ):
        assert _resolve_active_contract_retention_days("org", "traces") is None
        with pytest.raises(RuntimeError):
            _resolve_active_contract_retention_days("org", "traces", strict=True)


