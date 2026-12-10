"""Number filter operands: an oversized number is refused, not raised."""

import pytest

from tracer.utils.filters import FilterEngine


@pytest.mark.parametrize(
    "op,value",
    [
        ("greater_than", 10**400),
        ("equals", -(10**400)),
        ("between", [0, 10**400]),
        ("not_between", [10**400, 1]),
    ],
)
def test_oversized_number_operand_is_refused(op, value):
    assert FilterEngine._numeric_filter_operands(op, value) is None


def test_ordinary_number_operands_are_returned():
    assert FilterEngine._numeric_filter_operands("equals", "3") == [3.0]
    assert FilterEngine._numeric_filter_operands("between", [1, 2]) == [1.0, 2.0]
