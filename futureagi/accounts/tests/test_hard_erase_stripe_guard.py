"""Tests for fail-closed Stripe subscription checks during organization hard erase."""

from __future__ import annotations

import io
import json
import uuid
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, OperationalError, connection, transaction
from django.db.models import ProtectedError
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.offboarding import hard_erase_organization
from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

TEST_KEY = "sk_test_" + "a" * 24
LIVE_KEY = "sk_live_" + "b" * 24
COMMAND = "accounts.management.commands.hard_erase_organization"
REMOVE_GATEWAY = f"{COMMAND}.remove_gateway_content"


def _attach_sub(org: Organization, **kwargs) -> OrganizationSubscription:
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free",
        defaults={"description": "Free tier", "base_price": 0},
    )
    return OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        **kwargs,
    )


def _make_org(suffix: str) -> Organization:
    org = Organization.objects.create(name=f"Stripe Guard Org {suffix}")
    owner = User.objects.create(
        email=f"owner-{suffix}@example.com",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws = Workspace.no_workspace_objects.create(
        name=f"WS {suffix}", organization=org, created_by=owner
    )
    WorkspaceMembership.objects.create(
        workspace=ws,
        user=owner,
        role="owner",
        level=Level.OWNER,
        is_active=True,
    )
    return org


def _fake_list_response(subs: list[dict[str, str]]) -> SimpleNamespace:
    items = [SimpleNamespace(**s) for s in subs]
    return SimpleNamespace(data=items, auto_paging_iter=lambda: iter(items))


class _FakeStripeClient:
    def __init__(
        self,
        subs_by_customer: dict[str, list[dict[str, str]]],
        *,
        cancel_fails=False,
        remain_after_cancel=False,
    ):
        self._subs = {
            cid: [dict(s) for s in items] for cid, items in subs_by_customer.items()
        }
        self._cancel_fails = cancel_fails
        self._remain_after_cancel = remain_after_cancel
        self.list_calls: list[dict] = []
        self.cancel_calls: list[str] = []
        self.subscriptions = SimpleNamespace(
            list=self._list,
            cancel=self._cancel,
        )

    def _list(self, *, params: dict):
        self.list_calls.append(dict(params))
        return _fake_list_response(self._subs.get(params["customer"], []))

    def _cancel(self, sub_id: str):
        self.cancel_calls.append(sub_id)
        if self._cancel_fails:
            raise RuntimeError("Stripe cancel failed")
        for items in self._subs.values():
            for item in items:
                if item["id"] == sub_id:
                    if not self._remain_after_cancel:
                        item["status"] = "canceled"
                    return SimpleNamespace(id=sub_id, status="canceled")
        return SimpleNamespace(id=sub_id, status="canceled")


@pytest.mark.parametrize(
    "status",
    ["active", "trialing", "past_due", "unpaid", "incomplete", "paused"],
)
@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_hard_erase_refuses_any_non_ended_stripe_subscription(status):
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_test="cus_test_blocking",
    )
    fake = _FakeStripeClient({"cus_test_blocking": [{"id": "sub_1", "status": status}]})

    with patch("tfc.stripe_client.stripe_client", return_value=fake):
        with pytest.raises(HardEraseRefused, match=f"sub_1 \\({status}"):
            hard_erase_organization(org)

        with pytest.raises(CommandError, match="non-ended Stripe subscription"):
            call_command(
                "hard_erase_organization",
                organization_id=str(org.pk),
                skip_gateway=True,
            )

    assert Organization.objects.filter(pk=org.pk).exists()
    assert fake.cancel_calls == []


@override_settings(
    STRIPE_SECRET_KEY=TEST_KEY,
    STRIPE_LIVE_SECRET_KEY=LIVE_KEY,
    STRIPE_TEST_SECRET_KEY=TEST_KEY,
)
def test_hard_erase_checks_both_live_and_test_stripe_customers():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_live="cus_live_1",
        stripe_customer_id_test="cus_test_1",
    )
    live_client = _FakeStripeClient(
        {"cus_live_1": [{"id": "sub_live_old", "status": "canceled"}]}
    )
    test_client = _FakeStripeClient(
        {"cus_test_1": [{"id": "sub_test_active", "status": "active"}]}
    )

    def client_factory(api_key: str):
        return live_client if api_key == LIVE_KEY else test_client

    with patch("tfc.stripe_client.stripe_client", side_effect=client_factory):
        with pytest.raises(HardEraseRefused, match="sub_test_active"):
            hard_erase_organization(org)

    assert Organization.objects.filter(pk=org.pk).exists()
    assert len(live_client.list_calls) == 1
    assert len(test_client.list_calls) == 1


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_hard_erase_with_cancel_stripe_subscriptions_cancels_and_erases():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_test="cus_test_cancel",
    )
    fake = _FakeStripeClient(
        {
            "cus_test_cancel": [
                {"id": "sub_active_1", "status": "active"},
                {"id": "sub_canceled_old", "status": "canceled"},
            ]
        }
    )

    out = io.StringIO()
    with patch("tfc.stripe_client.stripe_client", return_value=fake):
        call_command(
            "hard_erase_organization",
            organization_id=str(org.pk),
            cancel_stripe_subscriptions=True,
            skip_gateway=True,
            stdout=out,
        )

    assert not Organization.objects.filter(pk=org.pk).exists()
    assert fake.cancel_calls == ["sub_active_1"]
    # Before the erase, again right before the cancel, and once to verify it.
    assert len(fake.list_calls) == 3
    payload = json.loads(out.getvalue())
    assert payload["erased"] is True
    assert payload["stripe"]["status"] == "cancelled"
    assert [
        s["subscription_id"] for s in payload["stripe"]["cancelled_subscriptions"]
    ] == ["sub_active_1"]


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_hard_erase_refuses_if_verification_after_cancel_still_finds_active_sub():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_test="cus_test_sticky",
    )
    fake = _FakeStripeClient(
        {"cus_test_sticky": [{"id": "sub_sticky", "status": "active"}]},
        remain_after_cancel=True,
    )

    with patch("tfc.stripe_client.stripe_client", return_value=fake):
        with pytest.raises(HardEraseRefused, match="still remain"):
            hard_erase_organization(org, cancel_stripe_subscriptions=True)

    assert Organization.objects.filter(pk=org.pk).exists()


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_hard_erase_fails_closed_on_stripe_api_error():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_test="cus_test_err",
    )
    failing_client = MagicMock()
    failing_client.subscriptions.list.side_effect = ConnectionError("stripe timeout")

    with patch("tfc.stripe_client.stripe_client", return_value=failing_client):
        with pytest.raises(
            HardEraseRefused, match="unable to verify Stripe subscriptions"
        ):
            hard_erase_organization(org)

        with pytest.raises(CommandError, match="unable to verify Stripe subscriptions"):
            call_command(
                "hard_erase_organization",
                organization_id=str(org.pk),
                skip_gateway=True,
            )

    assert Organization.objects.filter(pk=org.pk).exists()


@override_settings(STRIPE_SECRET_KEY="")
def test_hard_erase_fails_closed_when_customer_present_but_no_matching_key():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_live="cus_live_nokey",
    )

    with pytest.raises(HardEraseRefused, match="no matching live Stripe API key"):
        hard_erase_organization(org)
    assert Organization.objects.filter(pk=org.pk).exists()

    # Emergency override --skip-stripe-check explicitly bypasses Stripe check.
    out = io.StringIO()
    call_command(
        "hard_erase_organization",
        organization_id=str(org.pk),
        skip_stripe_check=True,
        skip_gateway=True,
        stdout=out,
    )
    assert not Organization.objects.filter(pk=org.pk).exists()
    assert json.loads(out.getvalue())["stripe"]["status"] == "skipped"


@override_settings(STRIPE_SECRET_KEY="")
def test_hard_erase_without_stripe_customer_succeeds_without_stripe_calls():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(org)

    with patch("tfc.stripe_client.stripe_client") as mock_client:
        hard_erase_organization(org)

    mock_client.assert_not_called()
    assert not Organization.objects.filter(pk=org.pk).exists()


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_hard_erase_allows_ended_subscriptions():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(
        org,
        stripe_customer_id_test="cus_test_ended",
    )
    fake = _FakeStripeClient(
        {
            "cus_test_ended": [
                {"id": "sub_1", "status": "canceled"},
                {"id": "sub_2", "status": "incomplete_expired"},
            ]
        }
    )

    with patch("tfc.stripe_client.stripe_client", return_value=fake):
        hard_erase_organization(org)

    assert not Organization.objects.filter(pk=org.pk).exists()
    assert fake.cancel_calls == []


def _refused_by_wallet_ledger(org):
    from ee.usage.services import managed_credits

    managed_credits.grant(
        org, 5_000_000, idempotency_key="wallet", actor=None, note="Wallet"
    )
    return nullcontext()


def _refused_by_preflight(_org):
    return patch(
        "accounts.services.hard_erase._check_closure",
        side_effect=HardEraseRefused("Hard erase refused: shared workspace"),
    )


def _refused_by_deferred_constraint(org):
    """The database sees this one only at the commit."""
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE stripe_guard_child (organization_id uuid REFERENCES "
            f"{Organization._meta.db_table} (id) DEFERRABLE INITIALLY DEFERRED)"
        )
        cursor.execute("INSERT INTO stripe_guard_child VALUES (%s)", [str(org.pk)])
    return nullcontext()


@pytest.mark.parametrize("through", ["service", "command"])
@pytest.mark.parametrize(
    "refused_by",
    [_refused_by_wallet_ledger, _refused_by_preflight, _refused_by_deferred_constraint],
)
@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_refused_erase_cancels_no_subscription(refused_by, through):
    org = _make_org(uuid.uuid4().hex[:8])
    org_id = org.pk
    _attach_sub(org, stripe_customer_id_test="cus_test_keep")
    fake = _FakeStripeClient(
        {"cus_test_keep": [{"id": "sub_paid", "status": "active"}]}
    )

    with (
        refused_by(org),
        patch("tfc.stripe_client.stripe_client", return_value=fake),
        pytest.raises((HardEraseRefused, CommandError, DatabaseError, ProtectedError)),
    ):
        if through == "service":
            hard_erase_organization(org, cancel_stripe_subscriptions=True)
        else:
            call_command(
                "hard_erase_organization",
                organization_id=str(org_id),
                cancel_stripe_subscriptions=True,
                skip_gateway=True,
            )

    assert fake.list_calls  # Stripe was read, and only read.
    assert fake.cancel_calls == []
    assert Organization.objects.filter(pk=org_id).exists()


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_dry_run_and_gateway_refusal_cancel_no_subscription():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(org, stripe_customer_id_test="cus_test_keep")
    fake = _FakeStripeClient(
        {"cus_test_keep": [{"id": "sub_paid", "status": "active"}]}
    )
    options = {"organization_id": str(org.pk), "cancel_stripe_subscriptions": True}

    with patch("tfc.stripe_client.stripe_client", return_value=fake):
        call_command(
            "hard_erase_organization", dry_run=True, stdout=io.StringIO(), **options
        )
        with (
            patch(REMOVE_GATEWAY, side_effect=HardEraseRefused("gateway is down")),
            pytest.raises(CommandError, match="gateway is down"),
        ):
            call_command("hard_erase_organization", **options)

    assert fake.cancel_calls == []
    assert Organization.objects.filter(pk=org.pk).exists()


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_subscriptions_are_cancelled_after_rows_and_gateway():
    org = _make_org(uuid.uuid4().hex[:8])
    org_id = org.pk
    _attach_sub(org, stripe_customer_id_test="cus_test_order")
    fake = _FakeStripeClient({"cus_test_order": [{"id": "sub_1", "status": "active"}]})
    steps = []
    cancel = fake.subscriptions.cancel

    def remove(_org_id):
        steps.append(("gateway", Organization.objects.filter(pk=org_id).exists()))
        return {"files": 0, "responses": 0}

    def cancel_last(sub_id):
        steps.append(("stripe", Organization.objects.filter(pk=org_id).exists()))
        return cancel(sub_id)

    fake.subscriptions.cancel = cancel_last
    with (
        patch("tfc.stripe_client.stripe_client", return_value=fake),
        patch(REMOVE_GATEWAY, side_effect=remove),
    ):
        call_command(
            "hard_erase_organization",
            organization_id=str(org_id),
            cancel_stripe_subscriptions=True,
            stdout=io.StringIO(),
        )
    assert steps == [("gateway", False), ("stripe", False)]


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_failed_cancel_rolls_back_and_says_what_is_gone():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(org, stripe_customer_id_test="cus_test_fail")
    fake = _FakeStripeClient(
        {"cus_test_fail": [{"id": "sub_1", "status": "active"}]}, cancel_fails=True
    )
    with (
        patch("tfc.stripe_client.stripe_client", return_value=fake),
        patch(REMOVE_GATEWAY, return_value={"files": 1, "responses": 0}),
        patch(f"{COMMAND}.resume_gateway_content", return_value=True) as resume,
        pytest.raises(CommandError, match="gateway are gone.*failed to cancel"),
    ):
        call_command(
            "hard_erase_organization",
            organization_id=str(org.pk),
            cancel_stripe_subscriptions=True,
        )
    resume.assert_called_once_with(str(org.pk))
    assert Organization.objects.filter(pk=org.pk).exists()


@override_settings(STRIPE_SECRET_KEY=TEST_KEY)
def test_failed_commit_names_the_cancelled_subscriptions():
    org = _make_org(uuid.uuid4().hex[:8])
    _attach_sub(org, stripe_customer_id_test="cus_test_commit")
    fake = _FakeStripeClient({"cus_test_commit": [{"id": "sub_1", "status": "active"}]})

    @contextmanager
    def lost_commit():
        with transaction.atomic():
            yield
            raise OperationalError("the connection is lost")

    with (
        patch("tfc.stripe_client.stripe_client", return_value=fake),
        patch(f"{COMMAND}.transaction") as command_transaction,
        pytest.raises(CommandError, match="Run this again.*already cancelled: sub_1"),
    ):
        command_transaction.atomic.side_effect = [lost_commit(), transaction.atomic()]
        call_command(
            "hard_erase_organization",
            organization_id=str(org.pk),
            cancel_stripe_subscriptions=True,
            skip_gateway=True,
        )
    assert Organization.objects.filter(pk=org.pk).exists()
