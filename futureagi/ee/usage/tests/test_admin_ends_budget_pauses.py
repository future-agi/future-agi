"""When staff remove or raise a limit in the admin, the pause it set ends with it.

"Delete selected" removes the rows for good, so the regular check of the budgets has
nothing left that leads it to the pause.
"""

import sys
from types import ModuleType
from uuid import uuid4

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.user import User
from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.usage import UsageBudget

pytestmark = pytest.mark.django_db

BUDGETS = "admin:usage_usagebudget_changelist"
CONTRACTS = "admin:usage_organizationbillingcontract_changelist"
SCOPE = "gateway_requests"


@pytest.fixture
def staff():
    return User.objects.create_superuser(
        email=f"staff-{uuid4().hex[:8]}@example.com", password=None, name="Staff"
    )


@pytest.fixture
def delete_selected(client, staff, django_capture_on_commit_callbacks):
    client.force_login(staff)

    def run(page, *rows):
        with django_capture_on_commit_callbacks(execute=True):
            answer = client.post(
                reverse(page),
                {
                    "action": "delete_selected",
                    "_selected_action": [row.pk for row in rows],
                    "post": "yes",
                },
                follow=True,
            )
        assert answer.status_code == 200

    return run


@pytest.fixture
def org():
    return Organization.objects.create(name=f"Acme {uuid4().hex[:6]}")


def _budget(org, scope=SCOPE, action="pause", limit=5):
    return UsageBudget.objects.create(
        organization=org,
        name=f"{scope} {action} {limit}",
        scope=scope,
        threshold_value=limit,
        action=action,
    )


def _contract(org, cap=100):
    return OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        plan_display_name="Acme",
        status="active",
        hard_spend_cap_usd=cap,
    )


@pytest.fixture
def request_of_staff(staff):
    request = RequestFactory().post("/admin/")
    request.user, request.session = staff, {}
    request._messages = FallbackStorage(request)
    return request


@pytest.fixture
def raise_cap(request_of_staff, django_capture_on_commit_callbacks):
    def run(contract, cap, *changed):
        contract.hard_spend_cap_usd = cap
        form = type("Form", (), {"changed_data": list(changed)})()
        page = admin.site._registry[OrganizationBillingContract]
        with django_capture_on_commit_callbacks(execute=True):
            page.save_model(request_of_staff, contract, form, change=True)

    return run


class TestWhatIsAsked:
    """With a stand-in for the billing package that keeps the pauses."""

    @pytest.fixture
    def settled(self, monkeypatch):
        calls = []
        package = ModuleType("ee.cloud.billing.budget_enforcement")

        def settle_budget_flags(org_id, scope, *, limit_changed=False):
            left = UsageBudget.objects.filter(organization_id=org_id, scope=scope)
            calls.append((org_id, scope, limit_changed, left.count()))
            if scope == "storage":
                raise RuntimeError("no Redis")

        package.settle_budget_flags = settle_budget_flags
        for name in ("ee.cloud", "ee.cloud.billing"):
            if name not in sys.modules:
                parent = ModuleType(name)
                parent.__path__ = []
                monkeypatch.setitem(sys.modules, name, parent)
        monkeypatch.setitem(sys.modules, package.__name__, package)
        return calls

    def test_each_kind_of_usage_once_after_its_budgets_are_gone(
        self, delete_selected, settled, org
    ):
        other = Organization.objects.create(name="Other")
        delete_selected(
            BUDGETS,
            _budget(org),
            _budget(org, action="notify", limit=3),
            _budget(org, "total_spend", action="warn"),
            _budget(other),
        )

        assert sorted(settled) == sorted(
            [
                (str(org.id), SCOPE, True, 0),
                (str(org.id), "total_spend", False, 0),
                (str(other.id), SCOPE, True, 0),
            ]
        )

    def test_a_failure_is_told_and_stops_no_other(
        self, request_of_staff, settled, org, django_capture_on_commit_callbacks
    ):
        _budget(org, "storage")
        _budget(org)
        with django_capture_on_commit_callbacks(execute=True):
            admin.site._registry[UsageBudget].delete_queryset(
                request_of_staff, UsageBudget.objects.filter(organization=org)
            )
        said = [str(message) for message in request_of_staff._messages]

        assert not UsageBudget.all_objects.filter(organization=org).exists()
        assert {scope for _, scope, *_ in settled} == {"storage", SCOPE}
        assert len([text for text in said if "may still be on" in text]) == 1

    def test_a_contract(self, delete_selected, raise_cap, settled, org):
        contract = _contract(org)
        raise_cap(contract, 200, "internal_notes")
        assert settled == []
        raise_cap(contract, 300, "hard_spend_cap_usd")
        delete_selected(CONTRACTS, contract)

        assert settled == [(str(org.id), "total_spend", True, 0)] * 2


class TestWithTheBillingPackage:
    @pytest.fixture
    def redis(self, org):
        pytest.importorskip("ee.cloud.billing.budget_enforcement")
        from ee.usage.services.emitter import get_redis

        client = get_redis()
        yield client
        for key in client.scan_iter(f"*{org.id}*"):
            client.delete(key)

    @pytest.fixture
    def pause(self, redis, org):
        def run(scope):
            for flag in ("pause", "warn"):
                redis.set(f"{flag}:{org.id}:{scope}", "{}")

        return run

    def test_no_budget_is_left(self, delete_selected, redis, pause, org):
        budget = _budget(org)
        pause(SCOPE)
        delete_selected(BUDGETS, budget)

        assert redis.get(f"pause:{org.id}:{SCOPE}") is None

    def test_another_budget_that_is_reached_goes_on_pausing(
        self, delete_selected, redis, pause, org, monkeypatch
    ):
        from ee.cloud.billing import budget_enforcement

        monkeypatch.setattr(
            budget_enforcement, "_send_threshold_emails", lambda *a, **k: None
        )
        monkeypatch.setattr(
            budget_enforcement, "_fire_budget_action", lambda *a, **k: None
        )
        _budget(org, limit=3)
        higher = _budget(org, limit=5)
        redis.set(f"usage:{org.id}:{SCOPE}:{budget_enforcement.current_period()}", 10)
        pause(SCOPE)
        delete_selected(BUDGETS, higher)

        assert redis.get(f"pause:{org.id}:{SCOPE}") is not None

    def test_the_contract_is_gone(self, delete_selected, redis, pause, org):
        contract = _contract(org)
        pause("total_spend")
        delete_selected(CONTRACTS, contract)

        assert redis.get(f"pause:{org.id}:total_spend") is None

    def test_a_raised_contract_limit_while_a_part_cannot_be_measured(
        self, raise_cap, redis, pause, org, monkeypatch
    ):
        from ee.cloud.billing import budget_enforcement

        monkeypatch.setenv("BILLING_V2_CONTRACT_SPEND_CAPS_ENABLED", "true")
        monkeypatch.setattr(
            budget_enforcement, "_is_below_every_pause", lambda *a, **k: False
        )
        contract = _contract(org)
        pause("total_spend")
        budget_enforcement.evaluate_budgets_catchup(
            str(org.id), "total_spend", budget_enforcement.current_period()
        )
        assert redis.get(f"pause:{org.id}:total_spend") is not None

        raise_cap(contract, 5000, "hard_spend_cap_usd")

        assert redis.get(f"pause:{org.id}:total_spend") is None
