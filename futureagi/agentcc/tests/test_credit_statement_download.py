"""The lines of the downloaded credit statement add up to its closing balance."""

import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest

from agentcc.views.managed_credits import statement_csv_rows
from ee.usage.services import managed_credits as ledger
from ee.usage.tests.ledger_support import (
    FakeGateway,
    patched_gateway,
    spend_record,
)

STATEMENT = {
    "opening_balance": Decimal("10.000000"),
    "credits_by_kind": {
        "topup": Decimal("25.000000"),
        "topup_reversal": Decimal("-5.000000"),
    },
    "spend_by_model": [
        {
            "model": "model-a",
            "count": 3,
            "spend_usd": Decimal("7.250000"),
            "estimated": False,
        },
        {
            "model": "model-b",
            "count": 1,
            "spend_usd": Decimal("0.000000"),
            "estimated": True,
        },
    ],
    "usage_by_dimension": [],
    "closing_balance": Decimal("22.750000"),
}


def test_the_lines_add_up_to_the_closing_balance():
    text = io.StringIO()
    csv.writer(text).writerows(statement_csv_rows(STATEMENT))
    *lines, closing = csv.reader(io.StringIO(text.getvalue()))

    assert sum(Decimal(line[3]) for line in lines) == Decimal(closing[3])


def test_spend_has_a_minus_and_no_spend_has_none():
    spend = [row for row in statement_csv_rows(STATEMENT) if row[0] == "spend"]

    assert spend == [
        ["spend", "model-a", 3, "-7.250000", "false"],
        ["spend", "model-b", 1, "0.000000", "true"],
    ]


URL = "/agentcc/managed-credits/statement/"


def _use(org, dimension, micros, *, at, seq=1, funding="wallet"):
    ledger.debit_usage(
        org,
        dimension=dimension,
        product="platform",
        unit="run",
        quantity=Decimal(10),
        amount_micros=micros,
        period=f"{at:%Y-%m}",
        seq=seq,
        funding_source=funding,
        occurred_at=at,
        price_catalog_version="test",
    )


@pytest.fixture
def granted_at(organization):
    """100 USD granted now, of which 2.50 went to a model at the same time."""
    with patched_gateway(FakeGateway()):
        entry, _ = ledger.grant(
            organization,
            100_000_000,
            idempotency_key="test:grant",
            note="",
            actor=None,
            staff_authorized=True,
        )
        at = entry.occurred_at
        ledger.settle_spend(
            spend_record(
                organization,
                billed=2_500_000,
                ts_ms=int(at.timestamp() * 1000),
            )
        )
        yield at


@pytest.fixture
def download(auth_client, granted_at):
    def lines(at=granted_at):
        reply = auth_client.get(URL, {"month": f"{at:%Y-%m}", "format": "csv"})
        assert reply.status_code == 200
        text = b"".join(reply.streaming_content).decode()
        header, *rows = csv.reader(io.StringIO(text))
        return [dict(zip(header, row, strict=True)) for row in rows]

    return lines


def _adds_up(lines):
    *parts, closing = lines
    assert closing["line"] == "closing_balance"
    total = sum(Decimal(part["amount_usd"]) for part in parts)
    # ``platform_usage`` is a positive summary of the debit detail rows; do
    # not count that summary a second time when reconciling the ledger.
    total -= sum(
        Decimal(part["amount_usd"])
        for part in parts
        if part["line"] == "platform_usage"
    )
    assert total == Decimal(closing["amount_usd"])
    return total


def _usage(lines):
    return [tuple(line.values()) for line in lines if line["line"] == "usage_debit"]


@pytest.mark.django_db
def test_platform_usage_paid_from_credits_has_its_own_lines(
    organization, granted_at, download
):
    next_month = granted_at.replace(day=1) + timedelta(days=32)
    _use(organization, "eval_judge_runs", 30_000_000, at=granted_at)
    _use(organization, "eval_judge_runs", 1_000_000, at=granted_at, seq=2)
    _use(organization, "gateway_requests", 4_000_000, at=granted_at)
    _use(organization, "eval_judge_runs", 9_000_000, at=next_month)

    lines = download()
    assert _usage(lines) == [
        ("usage_debit", "eval_judge_runs", "", "-31.000000", ""),
        ("usage_debit", "gateway_requests", "", "-4.000000", ""),
    ]
    assert _adds_up(lines) == Decimal("62.5")

    lines = download(next_month)
    assert _usage(lines) == [("usage_debit", "eval_judge_runs", "", "-9.000000", "")]
    assert _adds_up(lines) == Decimal("53.5")


@pytest.mark.django_db
def test_usage_beyond_the_credits_adds_up_too(organization, granted_at, download):
    _use(organization, "eval_judge_runs", 120_000_000, at=granted_at)

    assert _adds_up(download()) == Decimal("-22.5")
    assert ledger.ledger_balance(organization).balance_micros == -22_500_000


@pytest.mark.django_db
def test_a_month_without_platform_usage_has_no_such_line(download):
    lines = download()

    assert _usage(lines) == []
    assert _adds_up(lines) == Decimal("97.5")


@pytest.mark.django_db
def test_the_json_answer_keeps_its_fields(organization, granted_at, auth_client):
    _use(organization, "eval_judge_runs", 30_000_000, at=granted_at)

    reply = auth_client.get(URL, {"month": f"{granted_at:%Y-%m}"})
    statement = reply.json()["result"]

    assert set(statement) == {
        "month",
        "currency",
        "opening_balance",
        "credits_by_kind",
        "spend_by_model",
        "platform_usage_usd",
        "platform_usage_count",
        "other_adjustments_usd",
        "closing_balance",
    }
    assert Decimal(str(statement["closing_balance"])) == Decimal("67.5")
