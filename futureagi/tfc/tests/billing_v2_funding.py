"""Test organizations hold wallet credits under Billing V2. pytest.ini loads this as a plugin.

With the Cloud V2 billing package checked out, ``check_usage`` asks its
Developer-plan admission (``entitlements_v2.check_v2_usage_admission``) whether
a free org may use a billable feature. A Developer org has no allowance for
most dimensions (ee ``billing.yaml`` ``pricing_v2.usage_rates``; a dimension
with no V2 rate, such as ``text_sim_tokens``, needs a positive credit), so the
answer rests on the org's wallet: the $10 signup credit a new org gets once its
row commits (ee ``billing/signals.py``), plus top-ups. Test organizations never
commit, so they would read as $0 and every billable call would be refused with
DEVELOPER_CREDITS_EXHAUSTED.

An org with no ``ManagedCreditAccount`` row therefore reads as holding
``TEST_WALLET_MICROS`` of promotional credit. The admission itself is unchanged
and still runs; an org whose test creates its own account reads that account.
Not applied to the cloud suite (``ee/cloud/tests``), which tests the wallet
itself, or to a test that requests ``billing_v2_unfunded_orgs``. Without the
Cloud V2 package nothing changes. To run without this plugin:
``pytest -p no:tfc.tests.billing_v2_funding``.

pytest imports this module before Django settings exist, so Django and the
billing modules are imported inside the fixture.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# What a test organization holds in Pricing V2 wallet credits: enough that no
# test's own usage reaches it.
TEST_WALLET_MICROS = 1_000_000_000  # $1,000

_EE_CLOUD_DIR = Path(__file__).resolve().parents[2] / "ee" / "cloud"


@pytest.fixture
def billing_v2_unfunded_orgs():
    """Request this to keep test organizations without wallet credits, as a
    brand-new Developer org whose signup credit has not landed yet."""


@pytest.fixture(autouse=True)
def _billing_v2_test_orgs_funded(request):
    """Give each test organization the wallet credits a real Cloud org has.

    Uses its own MonkeyPatch, not the ``monkeypatch`` fixture: an autouse
    fixture that requests ``monkeypatch`` creates it before the database
    fixtures, so a test's own monkeypatches would be undone only after the
    database teardown (a test that points the connection at a proxy would
    then flush through the closed proxy).
    """
    entitlements_v2 = _funding_target(request)
    if entitlements_v2 is None:
        yield
        return
    read_wallet = entitlements_v2.get_org_wallet_balances

    def funded_wallet(org):
        wallet = read_wallet(org)
        org_pk = getattr(org, "pk", None) or getattr(org, "id", None)
        if org_pk is None:
            return wallet
        try:
            from ee.usage.models.managed_credits import ManagedCreditAccount

            if ManagedCreditAccount.objects.filter(organization_id=org_pk).exists():
                return wallet
        except Exception:
            return wallet
        usd = TEST_WALLET_MICROS / 1_000_000
        return {
            **wallet,
            "total_usd": usd,
            "promo_usd": usd,
            "total_micros": TEST_WALLET_MICROS,
            "promo_micros": TEST_WALLET_MICROS,
            "frozen": False,
        }

    patcher = pytest.MonkeyPatch()
    patcher.setattr(entitlements_v2, "get_org_wallet_balances", funded_wallet)
    try:
        yield
    finally:
        patcher.undo()


def _funding_target(request):
    """The Cloud V2 entitlements module to fund, or None for an unfunded test."""
    if "billing_v2_unfunded_orgs" in request.fixturenames:
        return None
    if Path(str(request.node.path)).resolve().is_relative_to(_EE_CLOUD_DIR):
        return None
    try:
        from ee.cloud.billing import entitlements_v2
    except ImportError:
        return None
    if getattr(entitlements_v2, "get_org_wallet_balances", None) is None:
        return None
    return entitlements_v2
