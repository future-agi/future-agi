"""Staff's page of contracts: a contract from before Pricing V2 counts when staff says so.

The real page with a real database. ``Companies`` stands in for the part of the Cloud
billing package that keeps the answer; ``TestWithTheBillingPackage`` uses the real one.
"""

from datetime import date
from uuid import uuid4

import pytest
from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.user import User
from ee.usage import admin as usage_admin
from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanEntitlement,
    SubscriptionTier,
)

pytestmark = pytest.mark.django_db

PAGE = admin.site._registry[OrganizationBillingContract]


class Companies:
    """One contract that was active at the update."""

    def __init__(self):
        self.waits, self.since, self.invoiced, self.by = True, None, "", []

    def contract_is_undecided(self, _org_id):
        return self.waits

    def contract_counts_since(self, _org_id):
        return self.since

    def count_contract(self, _org_id, *, by):
        if not self.waits:
            return False
        self.waits, self.since = False, date(2027, 1, 4)
        self.by.append(by)
        return True

    def take_back_contract(self, _org_id, *, by):
        if not self.invoiced:
            self.waits, self.since = True, None
            self.by.append(by)
        return self.invoiced


@pytest.fixture
def companies(monkeypatch):
    stand_in = Companies()
    monkeypatch.setattr(usage_admin, "_contracts_from_before", lambda: stand_in)
    return stand_in


@pytest.fixture
def staff():
    return User.objects.create_superuser(
        email=f"staff-{uuid4().hex[:8]}@example.com", password=None, name="Staff"
    )


@pytest.fixture
def contract():
    org = Organization.objects.create(name="Acme")
    return OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        plan_display_name="Acme",
        status="active",
    )


@pytest.fixture
def request_of(staff):
    def make(user=staff):
        request = RequestFactory().post("/admin/")
        request.user, request.session = user, {}
        request._messages = FallbackStorage(request)
        return request

    return make


def _said(request):
    return [(message.level, str(message)) for message in request._messages]


def _run(name, request, contract):
    chosen = OrganizationBillingContract.objects.filter(pk=contract.pk)
    getattr(PAGE, name)(request, chosen)
    return _said(request)


def _save(request, contract, *changed):
    form = type("Form", (), {"changed_data": list(changed)})()
    PAGE.save_model(request, contract, form, change=True)
    return _said(request)


def test_on_the_page_itself(companies, contract, staff, client):
    """The list shows it, the action is in its menu and works, the form shows it too."""
    client.force_login(staff)
    page = reverse("admin:usage_organizationbillingcontract_changelist")
    form = reverse("admin:usage_organizationbillingcontract_change", args=[contract.pk])

    shown = client.get(page).content.decode()
    assert "Counts for billing" in shown and "Not yet: it was there" in shown
    assert usage_admin.COUNT_CONTRACT in shown
    assert usage_admin.TAKE_BACK_CONTRACT in shown

    answer = client.post(
        page,
        {"action": "action_count_contracts", "_selected_action": [contract.pk]},
        follow=True,
    ).content.decode()
    assert "Counts and is invoiced from now on: Acme" in answer
    assert "Yes, since 04 Jan 2027" in client.get(form).content.decode()


def test_the_mark_is_not_among_the_overrides(contract, staff, client):
    row = PlanEntitlement.all_objects.update_or_create(
        organization=contract.organization,
        feature="existed_before_pricing_v2",
        plan="custom",
        defaults={"value_bool": False},
    )[0]
    client.force_login(staff)

    shown = client.get(reverse("admin:usage_planentitlement_changelist"))
    assert "existed_before_pricing_v2" not in shown.content.decode()
    opened = client.get(
        reverse("admin:usage_planentitlement_change", args=[row.pk]), follow=True
    )
    assert "existed_before_pricing_v2" not in opened.content.decode()


def test_the_page_says_whether_it_counts(companies, contract):
    assert PAGE.counts_for_billing(contract).startswith("Not yet")
    companies.waits = False
    assert PAGE.counts_for_billing(contract) == "Yes"
    companies.since = date(2027, 1, 4)
    assert PAGE.counts_for_billing(contract) == "Yes, since 04 Jan 2027"


@pytest.mark.parametrize(
    "field",
    ["contract_price_usd", "plan_key", "next_invoice_date", "contract_end_date"],
)
def test_a_save_asks_for_the_action_and_decides_nothing(
    companies, contract, request_of, field
):
    [(level, text)] = _save(request_of(), contract, field)

    assert level == messages.WARNING
    assert usage_admin.COUNT_CONTRACT in text and "Acme" in text
    assert companies.waits


@pytest.mark.parametrize("field", [None, "internal_notes", "wire_instructions"])
def test_a_save_of_something_else_asks_nothing(companies, contract, request_of, field):
    assert _save(request_of(), contract, *[field] if field else []) == []


def test_nothing_is_asked_about_a_contract_that_counts(companies, contract, request_of):
    companies.waits = False
    assert _save(request_of(), contract, "contract_price_usd") == []


def test_who_said_it_and_when_is_in_the_history(companies, contract, request_of, staff):
    [(level, text)] = _run("action_count_contracts", request_of(), contract)

    assert (level, "Acme" in text) == (messages.SUCCESS, True)
    assert companies.by == [str(staff.pk)]
    entry = LogEntry.objects.get(object_id=str(contract.pk))
    assert (entry.user_id, entry.action_time is not None) == (staff.pk, True)
    assert "counts" in entry.change_message

    [(level, _text)] = _run("action_count_contracts", request_of(), contract)
    assert level == messages.INFO
    assert LogEntry.objects.filter(object_id=str(contract.pk)).count() == 1


def test_it_can_be_taken_back_until_something_was_invoiced(
    companies, contract, request_of
):
    _run("action_count_contracts", request_of(), contract)
    companies.invoiced = "It was invoiced already (CTR-1)."
    [(level, text)] = _run("action_take_back_contracts", request_of(), contract)
    assert (level, "CTR-1" in text, companies.waits) == (messages.ERROR, True, False)

    companies.invoiced = ""
    [(level, _text)] = _run("action_take_back_contracts", request_of(), contract)
    assert (level, companies.waits) == (messages.SUCCESS, True)
    assert LogEntry.objects.filter(object_id=str(contract.pk)).count() == 2


def test_an_older_plan_with_a_price_goes_on(companies, contract, request_of):
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.update_or_create(
        organization=contract.organization,
        defaults={"subscription_tier": tier, "plan": "scale", "status": "active"},
    )

    said = _run("action_count_contracts", request_of(), contract)

    assert [level for level, _text in said] == [messages.SUCCESS, messages.WARNING]
    assert "Move the organization off that plan first" in said[1][1]


def test_only_staff_with_the_right_for_money_can_say_it(
    companies, contract, request_of
):
    other = User.objects.create_user(
        email=f"viewer-{uuid4().hex[:8]}@example.com", password=None, name="Viewer"
    )
    other.is_staff = True
    other.save()

    with pytest.raises(usage_admin.PermissionDenied):
        _run("action_count_contracts", request_of(other), contract)
    assert companies.waits
    assert "action_count_contracts" not in PAGE.get_actions(request_of(other))


def test_the_actions_are_there_only_with_the_billing_package(
    companies, contract, request_of, monkeypatch
):
    assert "action_count_contracts" in PAGE.get_actions(request_of())
    monkeypatch.setattr(usage_admin, "_contracts_from_before", lambda: None)
    assert "action_count_contracts" not in PAGE.get_actions(request_of())
    assert PAGE.counts_for_billing(contract) == "-"
    assert _save(request_of(), contract, "contract_price_usd") == []


class TestWithTheBillingPackage:
    @pytest.fixture(autouse=True)
    def real(self, contract):
        existing_companies = usage_admin._contracts_from_before()
        if existing_companies is None:
            pytest.skip("the Cloud billing package is not installed")
        PlanEntitlement.all_objects.update_or_create(
            organization=contract.organization,
            feature=existing_companies.MARKER_FEATURE,
            plan=existing_companies.MARKER_PLAN,
            defaults={"value_bool": True, "value_int": 1},
        )
        self.companies = existing_companies

    def test_save_say_and_take_back(self, contract, request_of):
        org_id = str(contract.organization_id)
        contract.contract_price_usd = 700
        assert len(_save(request_of(), contract, "contract_price_usd")) == 1
        assert self.companies.contract_is_undecided(org_id)

        _run("action_count_contracts", request_of(), contract)
        assert not self.companies.contract_is_undecided(org_id)
        assert PAGE.counts_for_billing(contract).startswith("Yes, since")

        _run("action_take_back_contracts", request_of(), contract)
        assert self.companies.contract_is_undecided(org_id)
