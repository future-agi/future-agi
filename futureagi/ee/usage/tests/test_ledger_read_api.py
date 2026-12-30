"""BL-LEDGER phase 2a: billing-ledger-read-v1 views (balance, receipts, gateway spend).

Every 200 body is validated against the signed schema (vendored byte for byte
in ``ee/usage/contracts``), and the RA properties of contract section 6 that
phase 2a serves are tested: RA1, RA2, RA3, RA4, RA5, RA6, RA7, RA8, RA9, RA10.
"""

import json
import re
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from django.urls import Resolver404
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.models.usage import Invoice
from ee.usage.services import ledger_reads, stripe_records
from ee.usage.services import managed_credits as mc
from ee.usage.tests.ledger_support import (
    CONTRACTS_DIR,
    FakeGateway,
    patched_gateway,
    spend_record,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.integration
BASE = "/usage/ledger/v1"
INTERNAL = (
    "landed_cost_micros",
    "upstream_fee_bps",
    "processing_fee_bps",
    "markup_bps",
    "markup_percent",
    "upstream_key_id",
    "payment_fee_micros",
    "note",
    "upstream_cost_micros",
    "served_upstream_provider",
    "created_by",
)


def _schema():
    root = json.loads(
        (CONTRACTS_DIR / "billing-ledger-read-v1.schema.json").read_text()
    )
    public = json.loads(
        (CONTRACTS_DIR / "price-catalog-public-v1.schema.json").read_text()
    )
    registry = Registry().with_resources(
        [
            (public["$id"], Resource.from_contents(public)),
            (root["$id"], Resource.from_contents(root)),
        ]
    )
    return root, registry


def _validate(defn, body):
    root, registry = _schema()
    Draft202012Validator(
        {"$ref": f"{root['$id']}#/$defs/{defn}"}, registry=registry
    ).validate(body)


def _topup(org, object_id, amount):
    return mc.fulfil_topup(
        org,
        payment=mc.TopupPayment(
            source=mc.TopupSource.CHECKOUT_SESSION,
            object_id=object_id,
            amount_micros=amount,
            mode=mc.StripeMode.TEST,
            payment_intent_id=f"pi_{object_id}",
            payment_fee_micros=123,
        ),
    )


def _member(org, workspace, *, org_level, ws_level=None):
    user = User.objects.create_user(
        email=f"m-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=org_level,
        is_active=True,
    )
    if ws_level is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            role="Workspace Admin",
            level=ws_level,
            is_active=True,
            organization_membership=membership,
        )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def history(organization, workspace):
    """A wallet with top-ups, managed spend (two keys), a refund and a receipt invoice."""
    _topup(organization, "cs_test_r1", 20_000_000)
    _topup(organization, "cs_test_r2", 5_000_000)
    # Usage defaults to the current UTC month, as does the refund below.
    ts_ms = int(datetime.now(UTC).timestamp() * 1000)
    for i in range(4):
        mc.settle_spend(
            spend_record(
                organization,
                f"req_ra_{i}",
                billed=1_000_000 + i,
                api_key_id=f"key_{i % 2}",
                ts_ms=ts_ms,
            ),
            workspace_id=str(workspace.pk) if i % 2 == 0 else None,
        )
    mc.refund(organization, "req_ra_1", 500_000, reason="retry", actor=None)
    stripe_records.upsert_invoice_mirror(
        organization,
        mode="test",
        stripe_invoice_id="in_1TestR1",
        kind="topup",
        status="paid",
        period_start=None,
        period_end=None,
        subtotal_cents=500,
        tax_cents=0,
        total_cents=500,
        amount_due_cents=0,
        hosted_invoice_url="https://invoice.stripe.example/r1",
        invoice_pdf_url="https://invoice.stripe.example/r1.pdf",
        stripe_created_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    return organization


class TestBalance:
    def test_balance_shape_and_ra1(self, auth_client, history):
        with patched_gateway(FakeGateway()):
            mc.push_granted(history)
            response = auth_client.get(f"{BASE}/balance/")
        assert response.status_code == 200, response.content
        body = response.json()
        _validate("Balance", body)
        led = mc.ledger_balance(history)
        spent = sum(1_000_000 + i for i in range(4)) - 500_000
        assert body["balance_micros"] == led.balance_micros == 25_000_000 - spent
        assert body["remaining"]["purchased_micros"] == 25_000_000 - spent
        assert body["gateway"]["state"] == "ok"
        assert body["refusing"] is False and body["funding"] == "prepaid_only"

    def test_managed_off_gives_na_and_nulls_ra8(self, auth_client, history):
        with patched_gateway(FakeGateway(managed_off=True)):
            body = auth_client.get(f"{BASE}/balance/").json()
        _validate("Balance", body)
        assert body["gateway"] == {
            "state": "na_managed_off",
            "granted_total_micros": None,
            "granted_version": None,
            "spent_micros": None,
            "held_micros": None,
            "available_micros": None,
        }

    def test_unreachable_gateway_still_answers_200(self, auth_client, history):
        from agentcc.services.gateway_client import GatewayClientError

        class Down(FakeGateway):
            def request(self, *a, **k):
                raise GatewayClientError("Cannot connect")

        with patched_gateway(Down()):
            response = auth_client.get(f"{BASE}/balance/")
        assert (
            response.status_code == 200
            and response.json()["gateway"]["state"] == "unreachable"
        )


class TestEntries:
    def test_receipts_and_gateway_spend_ra9(self, auth_client, history):
        response = auth_client.get(f"{BASE}/entries/", {"kind": "topup"})
        assert response.status_code == 200
        body = response.json()
        _validate("EntriesPage", body)
        assert {e["stripe_ref"] for e in body["entries"]} == {
            "cs_test_r1",
            "cs_test_r2",
        }
        spend = auth_client.get(
            f"{BASE}/entries/", {"product": "gateway", "kind": "spend"}
        ).json()
        _validate("EntriesPage", spend)
        assert len(spend["entries"]) == 4
        assert all(
            e["dimension"] == "managed_spend" and e["request_id"]
            for e in spend["entries"]
        )
        raw = json.dumps(body) + json.dumps(spend)
        for name in INTERNAL:
            assert f'"{name}"' not in raw

    def test_pagination_each_entry_once_in_order_ra7(self, auth_client, history):
        seen, cursor = [], None
        while True:
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = auth_client.get(f"{BASE}/entries/", params).json()
            _validate("EntriesPage", page)
            seen.extend(page["entries"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        keys = [(e["occurred_at"], e["id"]) for e in seen]
        assert (
            len(keys)
            == len(set(keys))
            == ManagedCreditEntry.objects.filter(organization=history).count()
        )
        assert keys == sorted(keys, reverse=True)

    def test_bad_queries(self, auth_client, history):
        first = auth_client.get(f"{BASE}/entries/", {"limit": 1}).json()
        reused = auth_client.get(
            f"{BASE}/entries/",
            {"limit": 1, "kind": "spend", "cursor": first["next_cursor"]},
        )
        assert (
            reused.status_code == 400
            and reused.json()["error"]["code"] == "invalid_cursor"
        )
        for params, code in (
            ({"nope": "1"}, "invalid_query"),
            ({"period": "2026-13"}, "invalid_period"),
            ({"limit": 201}, "invalid_query"),
            ({"kind": "bogus"}, "invalid_query"),
        ):
            response = auth_client.get(f"{BASE}/entries/", params)
            assert response.status_code == 400
            _validate("Error", response.json())
            assert response.json()["error"]["code"] == code

    def test_csv_has_every_row(self, auth_client, history):
        response = auth_client.get(f"{BASE}/entries/", {"format": "csv"})
        assert response.status_code == 200 and response["Content-Type"].startswith(
            "text/csv"
        )
        lines = response.content.decode().strip().splitlines()
        assert lines[0].startswith("id,kind,amount_micros")
        assert (
            len(lines) - 1
            == ManagedCreditEntry.objects.filter(organization=history).count()
        )


class TestUsage:
    def test_gateway_spend_sums_ra2_ra3(self, auth_client, history):
        response = auth_client.get(f"{BASE}/usage/", {"group_by": "dimension,api_key"})
        assert response.status_code == 200, response.content
        body = response.json()
        _validate("Usage", body)
        expected = -sum(
            e.amount_micros
            for e in ManagedCreditEntry.objects.filter(
                organization=history, kind__in=["spend", "usage_debit", "refund"]
            )
        )
        assert (
            body["totals"]["amount_micros"]
            == expected
            == sum(1_000_000 + i for i in range(4)) - 500_000
        )
        assert sum(r["amount_micros"] for r in body["rows"]) == expected
        for row in [*body["rows"], body["totals"]]:
            assert sum(row["funded"].values()) == row["amount_micros"]
        assert {r["api_key_id"] for r in body["rows"]} == {"key_0", "key_1"}
        assert all(r["amount_source"] == "ledger" for r in body["rows"])

    def test_workspace_admin_reads_own_workspace_ra4_ra10(
        self, auth_client, history, workspace
    ):
        owner = auth_client.get(f"{BASE}/usage/", {"group_by": "workspace"}).json()
        ws_admin = _member(
            history, workspace, org_level=Level.MEMBER, ws_level=Level.WORKSPACE_ADMIN
        )
        mine = ws_admin.get(
            f"{BASE}/workspaces/{workspace.pk}/usage/", {"group_by": "workspace"}
        )
        assert mine.status_code == 200, mine.content
        _validate("Usage", mine.json())
        owner_rows = [
            r for r in owner["rows"] if r["workspace_id"] == str(workspace.pk)
        ]
        assert mine.json()["rows"] == owner_rows
        entries = ws_admin.get(f"{BASE}/workspaces/{workspace.pk}/entries/").json()
        _validate("EntriesPage", entries)
        assert {e["kind"] for e in entries["entries"]} <= {
            "spend",
            "usage_debit",
            "refund",
        }
        for route in ("balance", "entries", "usage", "invoices"):
            response = ws_admin.get(f"{BASE}/{route}/")
            assert response.status_code == 403, route
            assert response.json()["error"]["code"] == "forbidden"

    def test_member_and_viewer_are_refused_ra10(self, history, workspace):
        for level in (Level.MEMBER, Level.VIEWER):
            client = _member(history, workspace, org_level=level)
            for route in (
                "balance/",
                "entries/",
                "usage/",
                "invoices/",
                f"workspaces/{workspace.pk}/usage/",
            ):
                assert client.get(f"{BASE}/{route}").status_code == 403, (level, route)

    def test_other_orgs_never_appear_ra5(self, auth_client, history, user):
        other = Organization.objects.create(name="Org B")
        other_ws = Workspace.no_workspace_objects.create(
            name="b", organization=other, created_by=user
        )
        _topup(other, "cs_test_orgb", 7_000_000)
        mc.settle_spend(spend_record(other, "req_orgb"), workspace_id=str(other_ws.pk))
        bodies = [
            auth_client.get(f"{BASE}/{route}/").content.decode()
            for route in ("entries", "usage", "invoices")
        ]
        for text in bodies:
            assert (
                "cs_test_orgb" not in text
                and "req_orgb" not in text
                and str(other.pk) not in text
            )
        assert (
            auth_client.get(f"{BASE}/workspaces/{other_ws.pk}/usage/").status_code
            == 404
        )


@pytest.fixture
def cloud_addresses(monkeypatch):
    """The billing service's own addresses, which this suite runs without."""
    monkeypatch.setattr(ledger_reads, "resolve", lambda path: None)


@pytest.fixture
def without_billing_service(monkeypatch):
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.stripe_service", None)


class TestWhatIsNotIncluded:
    """An empty list and a total of 0 must not read as "nothing was used"."""

    PLATFORM = [{"what": "platform_usage", "read": "/usage/v2/usage-overview/"}]

    def test_usage_names_the_platform_usage(self, auth_client, cloud_addresses):
        body = auth_client.get(f"{BASE}/usage/").json()
        _validate("Usage", body)
        assert (body["rows"], body["totals"]["amount_micros"]) == ([], 0)
        assert body["not_included"] == self.PLATFORM

    def test_a_workspace_reads_the_same(self, auth_client, workspace, cloud_addresses):
        body = auth_client.get(f"{BASE}/workspaces/{workspace.pk}/usage/").json()
        _validate("Usage", body)
        assert body["not_included"] == self.PLATFORM

    def test_a_csv_document_says_it_in_a_header(self, auth_client, history):
        response = auth_client.get(f"{BASE}/usage/", {"format": "csv"})
        assert response["X-Not-Included"] == "platform_usage"
        entries = auth_client.get(f"{BASE}/entries/", {"format": "csv"})
        assert "X-Not-Included" not in entries

    @pytest.mark.parametrize(
        ("path", "cutover", "missing"),
        [
            ("ledger", datetime(2026, 11, 1, tzinfo=UTC), False),
            ("ledger", datetime(2026, 11, 2, tzinfo=UTC), True),
            ("ledger", None, True),
            ("legacy", datetime(2026, 11, 1, tzinfo=UTC), True),
        ],
        ids=["since the first", "since the second", "no day", "not cut over"],
    )
    def test_nothing_is_missing_from_the_cutover_on(
        self, auth_client, history, path, cutover, missing
    ):
        ManagedCreditAccount.objects.filter(organization=history).update(
            billing_path=path, cutover_at=cutover
        )
        params = {"period": "2026-11"}
        body = auth_client.get(f"{BASE}/usage/", params).json()
        _validate("Usage", body)
        assert bool(body["not_included"]) is missing
        csv = auth_client.get(f"{BASE}/usage/", {**params, "format": "csv"})
        assert ("X-Not-Included" in csv) is missing

    def test_invoices_name_where_they_are(
        self, auth_client, cloud_addresses, without_billing_service
    ):
        body = auth_client.get(f"{BASE}/invoices/").json()
        _validate("InvoicesPage", body)
        assert body["invoices"] == []
        assert body["not_included"] == [
            {"what": "invoices", "read": "/usage/v2/invoices/"}
        ]

    def test_no_address_is_named_that_this_server_does_not_have(
        self, auth_client, monkeypatch, without_billing_service
    ):
        monkeypatch.setattr(
            ledger_reads, "resolve", Mock(side_effect=Resolver404({"path": ""}))
        )
        body = auth_client.get(f"{BASE}/invoices/").json()
        _validate("InvoicesPage", body)
        assert body["not_included"] == [{"what": "invoices", "read": None}]


class TestInvoices:
    def test_receipt_invoice_mirror(self, auth_client, history):
        response = auth_client.get(f"{BASE}/invoices/")
        assert response.status_code == 200
        body = response.json()
        _validate("InvoicesPage", body)
        (invoice,) = body["invoices"]
        assert (invoice["kind"], invoice["status"], invoice["total_cents"]) == (
            "topup",
            "paid",
            500,
        )


JUNE = datetime(2026, 6, 1, tzinfo=UTC)
IN_ANOTHER_PLACE = [{"what": "invoices", "read": "/usage/v2/invoices/"}]


def _issued(number, *, created=None, **changed):
    return {
        "stripe_invoice_id": f"in_{number}",
        "kind": "plan",
        "status": "paid",
        "currency": "usd",
        "period_start": date(2026, 6, 1),
        "period_end": date(2026, 7, 1),
        "subtotal_cents": 2900,
        "tax_cents": 551,
        "total_cents": 3451,
        "amount_due_cents": 3451,
        "hosted_invoice_url": "https://pay.example/i",
        "invoice_pdf_url": "",
        "stripe_created_at": created or JUNE + timedelta(days=number),
        **changed,
    }


@pytest.fixture
def billing_service(monkeypatch, cloud_addresses):
    """The private billing service, answering with ``(invoices, is_whole)``."""
    read = Mock(return_value=([], True))
    module = ModuleType("ee.cloud.billing.stripe_service")
    module.StripeService = SimpleNamespace(invoices_for_ledger=read)
    for name in ("ee.cloud", "ee.cloud.billing"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, ModuleType(name))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return read


def _invoices(client, **params):
    response = client.get(f"{BASE}/invoices/", params)
    assert response.status_code == 200, response.content
    body = response.json()
    _validate("InvoicesPage", body)
    return body


class TestInvoicesOfTheBillingPage:
    def test_every_invoice_once_the_newest_first(self, auth_client, billing_service):
        # Two of them were made in the same second.
        rows = [_issued(n) for n in range(1, 6)] + [_issued(9, created=JUNE)] * 2
        rows.append(_issued(8, created=JUNE))
        billing_service.return_value = (rows, True)

        seen, cursor = [], None
        while True:
            page = _invoices(
                auth_client, limit=2, **({"cursor": cursor} if cursor else {})
            )
            assert page["not_included"] == []
            assert len(page["invoices"]) <= 2
            seen += [row["stripe_invoice_id"] for row in page["invoices"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert seen == ["in_5", "in_4", "in_3", "in_2", "in_1", "in_9", "in_8"]

    def test_the_amounts_are_the_ones_of_the_provider(
        self, auth_client, billing_service, organization
    ):
        billing_service.return_value = ([_issued(1)], True)
        (row,) = _invoices(auth_client)["invoices"]
        assert row == {
            "stripe_invoice_id": "in_1",
            "mode": "test",
            "kind": "plan",
            "status": "paid",
            "period_start": "2026-06-01",
            "period_end": "2026-07-01",
            "currency": "usd",
            "subtotal_cents": 2900,
            "tax_cents": 551,
            "total_cents": 3451,
            "amount_due_cents": 3451,
            "hosted_invoice_url": "https://pay.example/i",
            "invoice_pdf_url": None,
            "statement_url": None,
            "created_at": "2026-06-02T00:00:00Z",
        }
        billing_service.assert_called_once_with(str(organization.pk))

    def test_a_kind_leaves_the_others_out(self, auth_client, billing_service):
        rows = [_issued(1, kind="usage"), _issued(2), _issued(3, kind="one_off")]
        billing_service.return_value = (rows, True)
        body = _invoices(auth_client, kind="usage,one_off")
        ids = [row["stripe_invoice_id"] for row in body["invoices"]]
        assert ids == ["in_3", "in_1"]

    @pytest.mark.parametrize("how", ["raises", "a part"])
    def test_a_provider_that_is_away_is_not_no_invoices(
        self, auth_client, billing_service, history, how
    ):
        """What is known stays, and the answer says that there can be more."""
        if how == "raises":
            billing_service.side_effect = ConnectionError
            expected = {"in_1TestR1"}
        else:
            billing_service.return_value = ([_issued(1)], False)
            expected = {"in_1TestR1", "in_1"}
        body = _invoices(auth_client)
        assert {row["stripe_invoice_id"] for row in body["invoices"]} == expected
        assert body["not_included"] == IN_ANOTHER_PLACE

    @pytest.mark.parametrize(
        "changed",
        [{"currency": "eur"}, {"tax_cents": -5}, {"stripe_invoice_id": "ch_1"}],
        ids=["another currency", "a tax given back", "no invoice"],
    )
    def test_one_that_cannot_be_stated_here_is_named_and_hides_no_other(
        self, auth_client, billing_service, changed
    ):
        billing_service.return_value = ([_issued(1, **changed), _issued(2)], True)
        body = _invoices(auth_client)
        assert [row["stripe_invoice_id"] for row in body["invoices"]] == ["in_2"]
        assert body["not_included"] == IN_ANOTHER_PLACE

    @pytest.mark.parametrize("linked", [True, False])
    def test_a_month_that_the_provider_has_no_invoice_for(
        self, auth_client, billing_service, organization, linked
    ):
        Invoice.objects.create(
            organization=organization,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
            plan="payg",
            platform_fee=0,
            usage_total=3,
            subtotal=3,
            total=3,
            status="paid",
            stripe_invoice_id="in_1" if linked else None,
        )
        billing_service.return_value = ([_issued(1)], True)
        body = _invoices(auth_client)
        assert body["not_included"] == ([] if linked else IN_ANOTHER_PLACE)
        # Also when the filter leaves the linked one out.
        body = _invoices(auth_client, kind="usage")
        assert body["not_included"] == ([] if linked else IN_ANOTHER_PLACE)

    def test_nobody_without_the_right_makes_the_provider_work(
        self, billing_service, organization, workspace
    ):
        client = _member(organization, workspace, org_level=Level.MEMBER)
        assert client.get(f"{BASE}/invoices/").status_code == 403
        billing_service.assert_not_called()

    def test_a_bad_query_is_refused_before_the_provider_is_asked(
        self, auth_client, billing_service
    ):
        cursor = ledger_reads.encode_cursor
        for params in (
            {"kind": "bogus"},
            {"limit": 101},
            {"cursor": "x"},
            {"cursor": cursor(datetime(2026, 6, 1), "in_1", {})},
            {"cursor": cursor(JUNE, "in_1", {"kind": "plan"})},
        ):
            response = auth_client.get(f"{BASE}/invoices/", params)
            assert response.status_code == 400, params
            _validate("Error", response.json())
        billing_service.assert_not_called()


def test_unauthenticated_is_401():
    from rest_framework.test import APIClient

    response = APIClient().get(f"{BASE}/balance/")
    assert response.status_code == 401


def test_no_stripe_import_in_the_ledger_ra6():
    """No Stripe import in this tree (BL-LEDGER acceptance); reads never call Stripe."""
    root = Path(__file__).resolve().parents[1]
    pattern = re.compile(r"^\s*(import stripe|from stripe\b)", re.M)
    # The ledger's code (the owner-only switch_stripe_collection_method command
    # predates it and is not a ledger path).
    files = [
        *root.joinpath("services").glob("*.py"),
        *root.joinpath("models").glob("*.py"),
        *root.joinpath("views").glob("*.py"),
        *root.joinpath("migrations").glob("003*.py"),
        root / "urls.py",
    ]
    assert len(files) > 20
    offenders = [
        str(p.relative_to(root))
        for p in files
        if pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.fixture(autouse=True)
def _mount_ledger_catalog():
    from ee.usage.tests.ledger_support import with_catalog

    with with_catalog():
        yield
