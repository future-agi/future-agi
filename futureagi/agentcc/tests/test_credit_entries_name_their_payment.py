"""A top-up in the credit ledger names the card payment that its receipt is for."""

import csv
import io

import pytest

from ee.usage.services import managed_credits as ledger

pytestmark = pytest.mark.django_db

ENTRIES = "/agentcc/managed-credits/entries/"
PAYMENT = "pi_test_1"


@pytest.fixture
def bought(organization):
    """Credits bought by card and given back in part, and a grant."""
    ledger.fulfil_topup(
        organization,
        payment=ledger.TopupPayment(
            source=ledger.TopupSource.CHECKOUT_SESSION,
            object_id="cs_test_1",
            amount_micros=25_000_000,
            mode=ledger.StripeMode.TEST,
            payment_intent_id=PAYMENT,
        ),
    )
    ledger.reverse_topup(
        organization,
        refund_id="re_test_1",
        payment_intent_id=PAYMENT,
        amount_micros=5_000_000,
        mode=ledger.StripeMode.TEST,
    )
    ledger.grant(
        organization,
        1_000_000,
        idempotency_key="test:grant",
        note="",
        actor=None,
        staff_authorized=True,
    )


def test_an_entry_names_its_payment(auth_client, bought):
    entries = auth_client.get(ENTRIES).json()["result"]["entries"]

    assert {e["kind"]: e["payment_id"] for e in entries} == {
        "topup": PAYMENT,
        "topup_reversal": PAYMENT,
        "grant": "",
    }


def test_the_download_names_it_in_a_new_last_column(auth_client, bought):
    reply = auth_client.get(ENTRIES, {"format": "csv"})
    text = b"".join(reply.streaming_content).decode()
    header, *rows = csv.reader(io.StringIO(text))

    # A reader that counts the columns finds the older ones where they were.
    assert header[-2:] == ["stripe_ref", "payment_id"]
    kind = header.index("kind")
    assert {row[kind]: row[-1] for row in rows} == {
        "topup": PAYMENT,
        "topup_reversal": PAYMENT,
        "grant": "",
    }
