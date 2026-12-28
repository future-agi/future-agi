"""The lines of the downloaded credit statement add up to its closing balance."""

import csv
import io
from decimal import Decimal

from agentcc.views.managed_credits import statement_csv_rows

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
