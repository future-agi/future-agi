"""ClickHouse 25.3 canonical text of JSON numeric attribute values.

A measurement of the sampling design's canonical form of a numeric attribute
``{"k": <number>}`` on ClickHouse 25.3.14.14 compared the canonical text
(``fixed``) with ``toString`` of the bit-exact original double (``twin``). Two
defects showed up in the band [2^64, 1e21):

* Go's ``encoding/json`` writes an integral double there as a bare 20- or
  21-digit integer. ClickHouse rejects that token, ``JSONExtractRaw`` returns
  ``''``, ``JSONExtractFloat('')`` is 0, and every such value collides on ``'0'``.
* Python's ``repr`` form of the same band also misses the twin (counts only).

``CURRENT_PREFIX`` is the expression as measured. ``CORRECTED_PREFIX`` is the
corrected design. Both exist only here and in the probe harness, not in product
code; the harness copies ``CORRECTED_PREFIX`` verbatim.

The Python and Go tokens are hardcoded and checked in Python alone: the backend
test job has no Go toolchain. The ClickHouse tests prove that the current
expression collapses the Go band onto ``'0'``, and that the corrected one gives
each double one exact key in both forms, never ``'0'`` for a nonzero value, and
a ``'!nc:'`` marker instead of a value when a token cannot be read. Behaviour
the measurement did not cover is recorded as JUnit properties, with the server
version: the test compose image tag floats within 25.3.
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
from contextlib import ExitStack
from decimal import Decimal
from typing import Any, NamedTuple

import pytest

from conftest import _ch_test_native_client

pytestmark = pytest.mark.integration

# Every query runs with the parser the measurement ran with.
SETTINGS = {"allow_simdjson": 1}
SENTINEL = "!nc:"
POW2_53 = 2**53

# The measured expression, verbatim from the probe harness.
CURRENT_PREFIX = (
    "WITH JSONExtractRaw(d,'k') AS r, JSONType(d,'k') AS cls,"
    "(cls='Double' OR abs(JSONExtractFloat(r)) < 9007199254740992) AS small,"
    "if(small,toString(JSONExtractFloat(r)),r) AS fixed,"
    "toString(reinterpretAsFloat64(unhex(bits))) AS twin "
)

CORRECTED_PREFIX = """WITH
  JSONExtractRaw(d, 'k') AS r,
  toString(JSONType(d, 'k')) AS cls,
  toString(reinterpretAsFloat64(unhex(bits))) AS twin,
  isValidJSON(d) AS valid,
  (valid AND JSONHas(d, 'k')) AS present,
  (present AND cls IN ('Int64', 'UInt64', 'Double')) AS num,
  countMatches(d, '[{,][[:space:]]*"k"[[:space:]]*:') AS nk,
  if(nk = 1, extract(d, '[{,][[:space:]]*"k"[[:space:]]*:[[:space:]]*([^,}[:space:]]*)[[:space:]]*[,}]'), '') AS tok,
  match(tok, '^-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][-+]?[0-9]+)?$') AS tok_ok,
  (num AND tok_ok AND isFinite(JSONExtractFloat(d, 'k')) AND JSONExtractFloat(tok) = JSONExtractFloat(d, 'k')) AS agree,
  match(d, '^[[:space:]]*([{]|[{][^{}]*,)[[:space:]]*"k"[[:space:]]*:') AS root_key,
  ((NOT valid) AND root_key AND match(tok, '^-?[1-9][0-9]*$')) AS rescue,
  multiIf(agree OR rescue, tok, num AND tok = '' AND cls IN ('Int64', 'UInt64'), r, '') AS src,
  match(src, '^-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][-+]?[0-9]+)?$') AS ok,
  startsWith(src, '-') AS neg,
  extract(src, '^-?([0-9]+)') AS ip,
  extract(src, '^-?[0-9]+[.]([0-9]+)') AS fp,
  extract(src, '[eE]([-+]?[0-9]+)$') AS es,
  replaceRegexpOne(extract(es, '([0-9]+)$'), '^0+', '') AS ed,
  (length(ed) <= 5) AS eok,
  (toInt64OrZero(if(eok AND ed != '', ed, '0')) * if(startsWith(es, '-'), -1, 1)) AS ex,
  concat(ip, fp) AS dg,
  replaceRegexpOne(dg, '^0+', '') AS dg1,
  replaceRegexpOne(dg1, '0+$', '') AS sig,
  (toInt64(length(ip)) + ex - (toInt64(length(dg)) - toInt64(length(dg1)))) AS p,
  (ok AND sig = '') AS is_zero,
  (ok AND sig != '' AND eok AND p <= 309 AND (p > 16 OR (p = 16 AND substring(concat(sig, '0000000000000000'), 1, 16) >= '9007199254740992'))) AS big,
  toUInt64(greatest(least(p, 309), 0)) AS pc,
  concat(if(neg, '-', ''), substring(concat(sig, repeat('0', toUInt64(greatest(toInt64(pc) - toInt64(length(sig)), 0)))), 1, pc), if(toInt64(length(sig)) > toInt64(pc), concat('.', substring(sig, pc + 1)), '')) AS big_str,
  (num AND ok AND (NOT is_zero) AND (NOT big) AND eok AND p <= 309) AS small,
  multiIf(present AND (NOT num), r, num AND is_zero, if(neg, '-0', '0'), big, big_str, small, toString(JSONExtractFloat(r)), concat('!nc:', tok, '|', r)) AS fixed
"""
"""Corrected canonical text of the JSON number at key ``k``.

A parse failure never becomes a value, and ``|x| >= 2^53`` is keyed by its exact
decimal value rather than through Float64. The probe harness copies this constant verbatim, so keep it free of percent signs
and backslashes, and keep the aliases ``r``, ``cls``, ``small``, ``fixed``,
``twin`` and ``big`` that the harness reads.

* The token text ``tok`` is read only where exactly one ``"k":`` occurs. It is
  used when it agrees with the parsed value or, in a document the parser
  rejected, when it is a top-level integer: the one shape rejected for range.
* ``|x| >= 2^53`` (``big``): the exact decimal value of the token, built from its
  digits. Below that (``small``): ``toString(JSONExtractFloat(r))`` as measured.
  Zero: ``'0'``, or ``'-0'`` when the token has a minus sign.
* A non-number returns ``r`` unchanged. Anything else returns
  ``'!nc:' || tok || '|' || r``, never a value: a parse failure never reaches
  ``small`` or the zero branch.
"""


class Double(NamedTuple):
    name: str
    value: float  # the double both tokens must encode
    py: str  # Python repr(value)
    go: str  # Go json.Marshal(value)


# name: (Python repr token, Go encoding/json token). The Go tokens are hardcoded;
# test_tokens_are_both_forms_of_the_intended_double re-derives them in Python.
_TOKENS = {
    "pow2_53_minus_1": ("9007199254740991.0", "9007199254740991"),
    "pow2_53": ("9007199254740992.0", "9007199254740992"),
    "pow2_53_plus_2": ("9007199254740994.0", "9007199254740994"),
    "control_e18": ("1.2345678901234568e+18", "1234567890123456800"),
    "pow2_63": ("9.223372036854776e+18", "9223372036854776000"),
    "pow2_64_minus_2048": ("1.844674407370955e+19", "18446744073709550000"),
    "pow2_64": ("1.8446744073709552e+19", "18446744073709552000"),
    "pow2_64_plus_2_12": ("1.8446744073709556e+19", "18446744073709556000"),
    "e20": ("1e+20", "100000000000000000000"),
    "e21_minus_ulp": ("9.999999999999999e+20", "999999999999999900000"),
    "e21": ("1e+21", "1e+21"),
    "dbl_max": ("1.7976931348623157e+308", "1.7976931348623157e+308"),
    "neg_pow2_63_minus_2048": ("-9.223372036854778e+18", "-9223372036854778000"),
    "neg_e19": ("-1e+19", "-10000000000000000000"),
    "neg_pow2_64": ("-1.8446744073709552e+19", "-18446744073709552000"),
    "neg_e20": ("-1e+20", "-100000000000000000000"),
    "neg_pow2_53_minus_1": ("-9007199254740991.0", "-9007199254740991"),
    "neg_1_5": ("-1.5", "-1.5"),
    "three": ("3.0", "3"),
    "point1_plus_point2": ("0.30000000000000004", "0.30000000000000004"),
    "subnormal_min": ("5e-324", "5e-324"),
    "subnormal_1e_310": ("1e-310", "1e-310"),
    "neg_zero": ("-0.0", "-0"),
    "pos_zero": ("0.0", "0"),
}
_INTENDED = {
    "pow2_53_minus_1": float(2**53 - 1),
    "pow2_53": float(2**53),
    "pow2_53_plus_2": float(2**53 + 2),
    "control_e18": 1.2345678901234568e18,
    "pow2_63": float(2**63),
    "pow2_64_minus_2048": float(2**64 - 2048),
    "pow2_64": float(2**64),
    "pow2_64_plus_2_12": float(2**64 + 2**12),
    "e20": 1e20,
    "e21_minus_ulp": math.nextafter(1e21, 0.0),
    "e21": 1e21,
    "dbl_max": sys.float_info.max,
    "neg_pow2_63_minus_2048": math.nextafter(-(2.0**63), -math.inf),
    "neg_e19": -1e19,
    "neg_pow2_64": -float(2**64),
    "neg_e20": -1e20,
    "neg_pow2_53_minus_1": -float(2**53 - 1),
    "neg_1_5": -1.5,
    "three": 3.0,
    "point1_plus_point2": 0.1 + 0.2,
    "subnormal_min": 5e-324,
    "subnormal_1e_310": 1e-310,
    "neg_zero": -0.0,
    "pos_zero": 0.0,
}
DOUBLES = [Double(name, _INTENDED[name], *tokens) for name, tokens in _TOKENS.items()]

# Go tokens in the rejected band (r == ''): integral doubles in [2^64, 1e21).
GO_BAND = ("pow2_64", "pow2_64_plus_2_12", "e20", "e21_minus_ulp")

# Integer and decimal literals: the key of a big one is the token's exact value.
LITERALS = {
    "int_pow2_53_plus_1": "9007199254740993",
    "int_pow2_63": "9223372036854775808",
    "int_uint64_max": "18446744073709551615",
    "int_pow2_64": "18446744073709551616",
    "int_int64_min": "-9223372036854775808",
    "int_neg_pow2_64": "-18446744073709551616",
    "int_30_digits": "123456789012345678901234567890",
    "dec_1_5e16": "1.5e16",
    "dec_pow2_53_plus_1_5": "9007199254740993.5",
    "int_100": "100",
    "int_zero": "0",
}

# Documents whose key k must give the marker, never a value.
FAILURES = {
    "leading_zero": '{"k":01}',
    "trailing_dot": '{"k":1.}',
    "nan": '{"k":NaN}',
    "exponent_overflow": '{"k":1e99999}',
    "exponent_six_digits": '{"k":1e-1000000}',
    "above_dbl_max": '{"k":1.8e308}',
    "key_absent": '{"j":1}',
    "nested_key_only": '{"a":{"k":9223372036854775807}}',
    "nested_key_only_rejected": '{"a":{"k":18446744073709552000}}',
    "nested_key_then_band_token": '{"a":{"k":1},"k":18446744073709552000}',
    "truncated_band_token": '{"k":18446744073709552',
}

# Readable small tokens in documents another key makes the parser reject.
# name: (document, the value a parser that accepted the document would read).
REJECTED_DOCUMENTS = {
    "rejected_document_small": ('{"k":1.5,"z":18446744073709552000}', 1.5),
    "rejected_document_int": ('{"k":5,"z":18446744073709552000}', 5.0),
}

NON_NUMBERS = {
    "string_value": '{"k":"12"}',
    "bool_value": '{"k":true}',
    "null_value": '{"k":null}',
}


def _bits(value: float) -> str:
    return struct.pack("<d", value).hex()


def _doc(token: str) -> str:
    return '{"k":' + token + "}"


def _exact(token: str) -> str:
    """The exact decimal value of a number token, without exponent or padding."""
    text = format(Decimal(token), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _kind(token: str) -> str:
    number = Decimal(token)
    if number == 0:
        return "zero"
    return "big" if abs(number) >= POW2_53 else "small"


def _go_json(value: float) -> str:
    """Go encoding/json text of a float64: shortest digits, 'f' form in [1e-6, 1e21)."""
    if value == 0:
        return "-0" if math.copysign(1.0, value) < 0 else "0"
    if 1e-6 <= abs(value) < 1e21:
        return _exact(repr(value))
    # repr uses the exponent form here too; Go drops a leading zero of a
    # negative two-digit exponent (e-07 becomes e-7).
    return repr(value).replace("e-0", "e-")


def _rows() -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for case in DOUBLES:
        rows.append((f"{case.name}/py", _doc(case.py), _bits(case.value)))
        rows.append((f"{case.name}/go", _doc(case.go), _bits(case.value)))
    for name, token in LITERALS.items():
        rows.append((f"{name}/literal", _doc(token), _bits(float(token))))
    for name, document in {**FAILURES, **NON_NUMBERS}.items():
        rows.append((name, document, _bits(0.0)))
    for name, (document, value) in REJECTED_DOCUMENTS.items():
        rows.append((name, document, _bits(value)))
    return rows


_ROW_SOURCE = (
    " FROM (SELECT tupleElement(t, 1) AS row_id, tupleElement(t, 2) AS d,"
    " tupleElement(t, 3) AS bits FROM (SELECT arrayJoin(%(rows)s) AS t))"
)
_COLUMNS = ("row_id", "d", "r", "cls", "small", "fixed", "twin", "direct", "valid")


def _evaluate(client: Any, prefix: str) -> dict[str, dict[str, Any]]:
    """Run ``prefix`` over every row; ``direct`` is the two-argument extract."""
    sql = (
        prefix
        + "SELECT row_id, d, r, toString(cls), small, fixed, twin,"
        + " toString(JSONExtractFloat(d, 'k')), isValidJSON(d)"
        + _ROW_SOURCE
    )
    result = client.execute(sql, {"rows": _rows()}, settings=SETTINGS)
    return {row[0]: dict(zip(_COLUMNS, row, strict=True)) for row in result}


@pytest.fixture(scope="module")
def ch():
    with ExitStack() as stack:
        try:
            client = stack.enter_context(_ch_test_native_client(database="default"))
        except pytest.skip.Exception as exc:
            # The CI job names its sidecar, so a skip there would hide the check.
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(f"ClickHouse 25.3 sidecar required in CI: {exc}")
            raise
        yield client


@pytest.fixture(scope="module")
def current_rows(ch):
    return _evaluate(ch, CURRENT_PREFIX)


@pytest.fixture(scope="module")
def corrected_rows(ch):
    return _evaluate(ch, CORRECTED_PREFIX)


@pytest.mark.parametrize("case", DOUBLES, ids=[case.name for case in DOUBLES])
def test_tokens_are_both_forms_of_the_intended_double(case):
    assert repr(case.value) == case.py
    assert _bits(float(case.py)) == _bits(case.value)
    assert _bits(float(case.go)) == _bits(case.value)
    assert _go_json(case.value) == case.go
    assert _kind(case.py) == _kind(case.go)
    if _kind(case.py) == "big":
        assert _exact(case.py) == _exact(case.go)


def test_rows_are_unique_and_doubles_distinct():
    names = [row[0] for row in _rows()]
    assert len(names) == len(set(names))
    assert len({_bits(case.value) for case in DOUBLES}) == len(DOUBLES)
    assert set(GO_BAND) <= set(_TOKENS)


# Behaviour the measurement did not cover: recorded, not asserted.
_PROBE_DOCUMENTS = {
    "go": _doc("18446744073709552000"),
    "go_neg": _doc("-9223372036854778000"),
    "go_neg_zero": _doc("-0"),
    "py": _doc("1.8446744073709552e+19"),
    "absent": '{"j":1}',
}
_PROBES = {
    "version": "version()",
    "jsontype_type": "toTypeName(JSONType(%(go)s, 'k'))",
    "jsontype_go": "toString(JSONType(%(go)s, 'k'))",
    "jsontype_absent": "toString(JSONType(%(absent)s, 'k'))",
    "raw_go": "JSONExtractRaw(%(go)s, 'k')",
    "raw_absent": "JSONExtractRaw(%(absent)s, 'k')",
    "valid_go": "toString(isValidJSON(%(go)s))",
    "valid_go_neg": "toString(isValidJSON(%(go_neg)s))",
    "jsontype_go_neg_zero": "toString(JSONType(%(go_neg_zero)s, 'k'))",
    "raw_go_neg_zero": "JSONExtractRaw(%(go_neg_zero)s, 'k')",
    "raw_py": "JSONExtractRaw(%(py)s, 'k')",
    "float_py": "toString(JSONExtractFloat(%(py)s, 'k'))",
    "float_py_reparsed": "toString(JSONExtractFloat(JSONExtractRaw(%(py)s, 'k')))",
    "text_negative_zero": "toString(-0.0)",
    "text_1e20": "toString(1e20)",
    "text_1e21": "toString(1e21)",
    "text_5e_324": "toString(reinterpretAsFloat64(toUInt64(1)))",
    "text_0_30000000000000004": "toString(0.30000000000000004)",
}


@pytest.fixture
def record(request, record_testsuite_property):
    """Record an observed value in the JUnit report under this test's id.

    ``record_property`` is dropped under the ``xunit2`` JUnit family the
    suite uses; suite properties are kept, so the key carries the test id.
    """

    def _record(key, value):
        record_testsuite_property(f"{request.node.nodeid}::{key}", value)

    return _record


def test_server_is_clickhouse_25_3(ch, record):
    sql = "SELECT " + ", ".join(_PROBES.values())
    values = ch.execute(sql, _PROBE_DOCUMENTS, settings=SETTINGS)[0]
    observed = dict(zip(_PROBES, values, strict=True))
    record("clickhouse_probes", json.dumps(observed, sort_keys=True))
    assert observed["version"].startswith("25.3."), observed["version"]


@pytest.mark.parametrize("name", GO_BAND, ids=list(GO_BAND))
def test_current_maps_go_band_token_to_zero(name, current_rows, record):
    row = current_rows[f"{name}/go"]
    record("row", json.dumps(row))
    # Precondition: ClickHouse rejects a Go integer token above UInt64 max.
    assert row["r"] == "", f"precondition: {row['d']} was parsed: {row}"
    assert row["fixed"] == "0", row


def test_current_collides_distinct_go_band_values(current_rows):
    keys = {name: current_rows[f"{name}/go"]["fixed"] for name in GO_BAND}
    assert set(keys.values()) == {"0"}, keys


def test_current_rows_are_recorded(current_rows, record):
    """The Python band, negative band and -0.0 results are inferred: record them."""
    record("current", json.dumps(current_rows, sort_keys=True))
    assert len(current_rows) == len(_rows())


@pytest.mark.parametrize("case", DOUBLES, ids=[case.name for case in DOUBLES])
def test_corrected_double_has_one_key(case, corrected_rows, record):
    py = corrected_rows[f"{case.name}/py"]
    go = corrected_rows[f"{case.name}/go"]
    record("rows", json.dumps([py, go]))
    for row in (py, go):
        assert not row["fixed"].startswith(SENTINEL), row
    assert py["fixed"] == go["fixed"], (py, go)
    kind = _kind(case.py)
    if kind == "zero":
        assert py["fixed"] == ("-0" if case.py.startswith("-") else "0"), py
    elif kind == "big":
        assert py["fixed"] == _exact(case.py), py
    else:
        assert (py["fixed"], go["fixed"]) == (py["twin"], go["twin"]), (py, go)
    if case.value != 0:
        assert py["fixed"] != "0", py


def test_corrected_keys_separate_every_double(corrected_rows):
    owners: dict[str, set[str]] = {}
    for case in DOUBLES:
        for form in ("py", "go"):
            key = corrected_rows[f"{case.name}/{form}"]["fixed"]
            owners.setdefault(key, set()).add(_bits(case.value))
    assert all(len(bits) == 1 for bits in owners.values()), owners
    assert len(owners) == len(DOUBLES), owners


@pytest.mark.parametrize("name", LITERALS, ids=list(LITERALS))
def test_corrected_literal_exact_value(name, corrected_rows, record):
    token = LITERALS[name]
    row = corrected_rows[f"{name}/literal"]
    record("row", json.dumps(row))
    kind = _kind(token)
    if kind == "zero":
        assert row["fixed"] == "0", row
    elif kind == "big":
        assert row["fixed"] == _exact(token), row
    else:
        assert row["fixed"] == row["twin"], row


@pytest.mark.parametrize("name", FAILURES, ids=list(FAILURES))
def test_corrected_marks_unreadable_token(name, corrected_rows, record):
    row = corrected_rows[name]
    record("row", json.dumps(row))
    assert row["fixed"].startswith(SENTINEL), row


@pytest.mark.parametrize("name", REJECTED_DOCUMENTS, ids=list(REJECTED_DOCUMENTS))
def test_corrected_rejected_document_gives_no_value(name, corrected_rows):
    row = corrected_rows[name]
    if row["valid"]:
        # A parser that accepts the document reads the token like any other.
        assert row["fixed"] == row["twin"], row
    else:
        assert row["fixed"].startswith(SENTINEL), row


@pytest.mark.parametrize("name", NON_NUMBERS, ids=list(NON_NUMBERS))
def test_corrected_keeps_non_numbers_unchanged(name, corrected_rows):
    row = corrected_rows[name]
    assert row["r"] and row["fixed"] == row["r"], row


def test_corrected_rows_are_recorded(corrected_rows, record):
    record("corrected", json.dumps(corrected_rows, sort_keys=True))
    assert len(corrected_rows) == len(_rows())
