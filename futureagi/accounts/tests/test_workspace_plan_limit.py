"""Workspace create honours the plan / contract workspace limit (OME-1588).

Pure unit tests: the ORM, deployment mode and entitlement readers are
replaced, so no database is needed.
"""

import sys
import types
import uuid
from types import SimpleNamespace

import pytest

from accounts.views import workspace as ws_views
from tfc.ee_gating import FeatureUnavailable


class _CountQS:
    def __init__(self, count):
        self._count = count
        self.filters = []

    def filter(self, **kwargs):
        self.filters.append(kwargs)
        return self

    def count(self):
        return self._count


class _LockQS:
    def __init__(self):
        self.locked = []

    def select_for_update(self, **kwargs):
        self.locked.append(kwargs)
        return self

    def filter(self, **kwargs):
        return self

    def first(self):
        return None


@pytest.fixture
def org():
    return SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())


@pytest.fixture
def env(monkeypatch):
    """Cloud deployment, `active` workspaces, plan entitlement `limit`."""
    state = {"cloud": True, "active": 1, "limit": 1, "calls": []}
    lock = _LockQS()
    workspaces = _CountQS(0)

    from ee.usage import deployment
    from ee.usage.services import entitlements

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: state["cloud"])
    )

    def get_entitlement(org_id, feature, use_cache=True):
        state["calls"].append((org_id, feature, use_cache))
        return state["limit"]

    monkeypatch.setattr(
        entitlements.Entitlements, "get_entitlement", staticmethod(get_entitlement)
    )
    monkeypatch.setattr(ws_views.Organization, "objects", lock, raising=False)

    def workspace_filter(**kwargs):
        workspaces._count = state["active"]
        return workspaces.filter(**kwargs)

    monkeypatch.setattr(
        ws_views.Workspace, "objects", SimpleNamespace(filter=workspace_filter)
    )
    # No V2 reader installed unless a test adds one.
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", None)
    state["lock"] = lock
    state["workspaces"] = workspaces
    return state


def _install_v2(monkeypatch, result):
    mod = types.ModuleType("ee.cloud.billing.entitlements_v2")
    seen = []

    def check_v2_limit(organization, resource, *, current_or_requested, increment):
        seen.append((resource, current_or_requested, increment))
        if isinstance(result, Exception):
            raise result
        return result

    mod.check_v2_limit = check_v2_limit
    pkg = types.ModuleType("ee.cloud.billing")
    pkg.entitlements_v2 = mod
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", mod)
    return seen


def test_developer_second_workspace_is_refused_with_upgrade_link(org, env):
    env["active"], env["limit"] = 1, 1

    with pytest.raises(FeatureUnavailable) as exc:
        ws_views.enforce_workspace_plan_limit(org)

    err = exc.value
    assert err.status_code == 402
    assert err.error_code == "ENTITLEMENT_LIMIT"
    assert err.feature == "workspaces"
    assert "allows 1 workspace" in str(err.detail)
    assert "Upgrade your plan" in str(err.detail)
    assert err.metadata == {
        "resource": "workspaces",
        "current_usage": 1,
        "limit": 1,
        "upgrade_url": "/dashboard/settings/pricing",
    }
    assert err.upgrade_cta["url"] == "/dashboard/settings/pricing"
    # The count reads live state and only active workspaces count.
    assert env["calls"] == [(str(org.id), "workspaces", False)]
    assert env["workspaces"].filters == [{"organization": org, "is_active": True}]


def test_count_is_taken_under_an_org_row_lock(org, env):
    env["active"], env["limit"] = 0, 1
    ws_views.enforce_workspace_plan_limit(org)
    assert env["lock"].locked == [{"no_key": True}]


@pytest.mark.parametrize(
    "active,limit",
    [(0, 1), (2, 3), (9, 10)],
)
def test_below_the_plan_limit_is_allowed(org, env, active, limit):
    env["active"], env["limit"] = active, limit
    ws_views.enforce_workspace_plan_limit(org)


@pytest.mark.parametrize(
    "active,limit",
    [(3, 3), (10, 10), (12, 10)],
)
def test_at_or_over_the_plan_limit_is_refused(org, env, active, limit):
    env["active"], env["limit"] = active, limit
    with pytest.raises(FeatureUnavailable) as exc:
        ws_views.enforce_workspace_plan_limit(org)
    assert exc.value.metadata["limit"] == limit


@pytest.mark.parametrize("limit", [-1, None, True])
def test_unlimited_or_unconfigured_limit_does_not_cap(org, env, limit):
    env["active"], env["limit"] = 50, limit
    ws_views.enforce_workspace_plan_limit(org)


def test_self_hosted_is_uncapped_and_never_reads_entitlements(org, env):
    env["cloud"], env["active"], env["limit"] = False, 5, 1
    ws_views.enforce_workspace_plan_limit(org)
    assert env["calls"] == []
    assert env["lock"].locked == []


def test_contract_override_from_v2_reader_wins(org, env, monkeypatch):
    # Plan entitlement says 1, the contract allows 150.
    env["active"], env["limit"] = 149, 1
    seen = _install_v2(monkeypatch, {"allowed": True, "limit": 150})
    ws_views.enforce_workspace_plan_limit(org)
    assert seen == [("workspaces", 149, 1)]
    assert env["calls"] == []


def test_v2_refusal_reports_the_contract_limit(org, env, monkeypatch):
    env["active"], env["limit"] = 150, -1
    _install_v2(monkeypatch, {"allowed": False, "limit": 150})
    with pytest.raises(FeatureUnavailable) as exc:
        ws_views.enforce_workspace_plan_limit(org)
    assert exc.value.metadata["limit"] == 150
    assert "allows 150 workspaces" in str(exc.value.detail)


def test_v2_refusal_always_refuses(org, env, monkeypatch):
    env["active"], env["limit"] = 3, -1
    _install_v2(monkeypatch, {"allowed": False, "limit": 10})
    with pytest.raises(FeatureUnavailable):
        ws_views.enforce_workspace_plan_limit(org)


def test_v2_error_falls_back_to_plan_entitlement(org, env, monkeypatch):
    env["active"], env["limit"] = 1, 1
    _install_v2(monkeypatch, RuntimeError("billing down"))
    with pytest.raises(FeatureUnavailable) as exc:
        ws_views.enforce_workspace_plan_limit(org)
    assert exc.value.error_code == "ENTITLEMENT_LIMIT"


def test_entitlement_service_error_fails_closed(org, env, monkeypatch):
    from ee.usage.services import entitlements

    def boom(*args, **kwargs):
        raise RuntimeError("redis down")

    monkeypatch.setattr(
        entitlements.Entitlements, "get_entitlement", staticmethod(boom)
    )
    with pytest.raises(FeatureUnavailable) as exc:
        ws_views.enforce_workspace_plan_limit(org)
    assert "unavailable" in str(exc.value.detail)


def test_workspace_create_runs_the_limit_check_before_creating():
    import inspect

    src = inspect.getsource(ws_views.WorkspaceManagementView.post)
    assert src.index("enforce_workspace_plan_limit(organization)") < src.index(
        "Workspace.objects.create("
    )
