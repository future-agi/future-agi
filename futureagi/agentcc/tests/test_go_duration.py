"""go_duration_seconds reads what Go's time.ParseDuration reads."""

from decimal import Decimal

import pytest

from agentcc.services.go_duration import go_duration_seconds

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("0", "0"),
        ("5m", "300"),
        ("1h30m", "5400"),
        ("1.5h", "5400"),
        (".5s", "0.5"),
        ("2.s", "2"),
        ("+3s", "3"),
        ("-5m", "-300"),
        ("59ns", "0.000000059"),
        ("10us", "0.00001"),
        ("10\N{MICRO SIGN}s", "0.00001"),
        ("10\N{GREEK SMALL LETTER MU}s", "0.00001"),
        ("999.5ms", "0.9995"),
    ],
)
def test_reads(value, seconds):
    assert go_duration_seconds(value) == Decimal(seconds)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "5",
        "s",
        ".s",
        "5 m",
        " 5m",
        "5m\n",
        "1d",
        "5M",
        "٥m",
        "300000h9999999h",
        5,
        None,
    ],
)
def test_refuses(value):
    assert go_duration_seconds(value) is None
