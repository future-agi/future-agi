"""Cloud's per-plan cap on hosted sandbox jobs comes from plan entitlements."""

import pytest

from accounts.models.organization import Organization
from ee.usage.deployment import DeploymentMode
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import entitlements
from ee.usage.services.config import BillingConfig
from ee.usage.services.sandbox_job_limit import EntitlementJobLimitResolver
from simulate.services import sandbox_job_limit_registry, sandbox_limits

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

# billing.yaml in the cloud overlay and the Django Admin rows use this key.
FEATURE = "max_hosted_sandbox_jobs"


@pytest.fixture(autouse=True)
def cloud(settings, monkeypatch):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 50
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5
    monkeypatch.setattr(sandbox_limits, "is_oss", lambda: False)
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(entitlements, "_get_cached_plan", lambda org_id, **kw: "boost")
    # Only the rows a test creates, whether or not the overlay is checked out.
    monkeypatch.setattr(BillingConfig, "get", classmethod(lambda cls: cls._empty()))


@pytest.fixture
def org():
    return Organization.objects.create(name="sandbox-limit-org")


def _row(value, *, organization=None, plan="boost"):
    PlanEntitlement.objects.create(
        feature=FEATURE, plan=plan, value_int=value, organization=organization
    )


def test_ee_registers_its_limit_resolver_at_startup():
    assert isinstance(
        sandbox_job_limit_registry.get_org_job_limit_resolver(),
        EntitlementJobLimitResolver,
    )


PLAN_ROWS = {"free": 3, "payg": 4, "boost": 6, "scale": 8, "enterprise": 9}


@pytest.mark.parametrize("plan", PLAN_ROWS)
def test_each_plan_gets_its_own_limit(org, monkeypatch, plan):
    monkeypatch.setattr(entitlements, "_get_cached_plan", lambda org_id, **kw: plan)
    for name, value in PLAN_ROWS.items():
        _row(value, plan=name)
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == PLAN_ROWS[plan]


def test_an_org_row_beats_its_plan_default(org):
    _row(10)
    _row(12, organization=org)
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 12


def test_an_unlimited_plan_is_capped_at_the_platform_limit(org):
    _row(-1)
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 50


def test_nothing_configured_keeps_the_default_limit(org):
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 5


def test_an_org_row_of_zero_disables_hosted_jobs(org):
    _row(0, organization=org)
    with pytest.raises(sandbox_limits.OrgSandboxLimitDisabled):
        sandbox_limits.resolve_org_hosted_job_limit(org.id)


def test_a_self_hosted_license_has_no_plan_cap(org, monkeypatch):
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))
    _row(10)
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 5


def test_a_failed_entitlement_lookup_falls_to_the_floor(org, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("billing down")

    monkeypatch.setattr(entitlements.Entitlements, "get_entitlement", fail)
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 2


@pytest.mark.parametrize("plan,expected", [("payg", 4), ("startup", 4), ("scale", 8)])
def test_with_no_rows_the_billing_config_sets_the_limit(
    org, monkeypatch, plan, expected
):
    # A fresh deploy has no rows until someone runs sync_billing_config.
    config = BillingConfig._empty()
    config._schema.entitlements[FEATURE] = {"free": 3, "payg": 4, "scale": 8}
    monkeypatch.setattr(BillingConfig, "get", classmethod(lambda cls: config))
    monkeypatch.setattr(entitlements, "_get_cached_plan", lambda org_id, **kw: plan)
    assert not PlanEntitlement.objects.filter(feature=FEATURE).exists()
    assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == expected
