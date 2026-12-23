"""Value-free SQL fingerprints for query log lines."""

import pytest

from tfc.utils.sql_fingerprint import (
    error_log_fields,
    normalize_sql,
    query_log_fields,
    sql_fingerprint,
)

pytestmark = pytest.mark.unit

LITERAL = "person-lit-5be1@x.test"
BASE = f"SELECT count() FROM spans WHERE email = '{LITERAL}' AND n IN (1, 2, 3)"
# Same shape: other literals, another IN-list length, extra whitespace,
# line and block comments.
SAME_SHAPE = (
    "SELECT count()\n  FROM spans /* note */ WHERE email = 'other@y.test'"
    "   AND n IN (7, 8)  -- trailing note"
)


def test_literals_are_replaced_and_whitespace_collapsed():
    assert normalize_sql(BASE) == (
        "SELECT count() FROM spans WHERE email = ? AND n IN (?...)"
    )


def test_digest_is_stable_across_literals_whitespace_and_comments():
    base = sql_fingerprint(BASE)
    same = sql_fingerprint(SAME_SHAPE)

    assert same == base
    assert len(base.digest) == 16
    int(base.digest, 16)
    assert base.tables == ("spans",)
    assert base.kind == "SELECT"
    assert sql_fingerprint(BASE.replace("(1, 2, 3)", "(4)")) == base


@pytest.mark.parametrize(
    "other",
    [
        BASE.replace("FROM spans", "FROM traces"),
        BASE.replace("count()", "sum(n)"),
        BASE.replace(" AND n IN (1, 2, 3)", ""),
        BASE.replace("email = ", "user_id = "),
    ],
)
def test_digest_differs_across_structurally_different_queries(other):
    assert sql_fingerprint(other).digest != sql_fingerprint(BASE).digest


def test_placeholders_and_identifiers_survive():
    query = (
        "SELECT * FROM spans WHERE project_id = toUUID(%(project_id)s) "
        "AND id = {span_id:String} AND toUInt64(n) > 10 AND t1.x = 0x1F"
    )

    assert normalize_sql(query) == (
        "SELECT * FROM spans WHERE project_id = toUUID(%(project_id)s) "
        "AND id = {span_id:String} AND toUInt64(n) > ? AND t1.x = ?"
    )


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT 1 FROM spans WHERE note = 'it''s {LITERAL}'",
        f"SELECT 1 FROM spans WHERE note = 'a\\' {LITERAL}'",
        f"SELECT 1 FROM spans WHERE note = '-- {LITERAL}' AND n = 1",
        f"SELECT 1 FROM spans WHERE note = '{LITERAL}",
        f'SELECT 1 FROM spans WHERE "{LITERAL}',
        f"SELECT 1 FROM spans /* {LITERAL}",
        f"SELECT 1 FROM spans -- {LITERAL}",
        f"SELECT 1 FROM spans WHERE n = 1.5e3 AND email = '{LITERAL}'",
    ],
    ids=[
        "doubled-quote",
        "backslash-escape",
        "comment-marker-in-string",
        "unterminated-string",
        "unterminated-identifier",
        "unterminated-comment",
        "line-comment",
        "float",
    ],
)
def test_no_literal_text_remains(query):
    fingerprint = sql_fingerprint(query)

    assert LITERAL not in normalize_sql(query)
    assert "5be1" not in normalize_sql(query)
    assert fingerprint.tables == ("spans",)
    assert fingerprint.kind == "SELECT"


def test_tables_come_from_joins_and_inserts():
    joined = sql_fingerprint(
        "WITH s AS (SELECT 1) SELECT * FROM db.spans AS a JOIN traces b ON 1 = 1"
    )
    inserted = sql_fingerprint("INSERT INTO spans (a, b) VALUES")

    assert joined.tables == ("db.spans", "traces")
    assert joined.kind == "WITH"
    assert inserted.tables == ("spans",)
    assert inserted.kind == "INSERT"


@pytest.mark.parametrize("query", [None, b"SELECT 1", 42, object()])
def test_non_string_input_is_unavailable_without_raising(query):
    fingerprint = sql_fingerprint(query)

    assert fingerprint.digest == "unavailable"
    assert fingerprint.tables == ()
    assert fingerprint.kind == "OTHER"


def test_log_fields_carry_no_text():
    fields = query_log_fields(BASE)

    assert fields == {
        "query_fingerprint": sql_fingerprint(BASE).digest,
        "query_tables": ["spans"],
        "query_kind": "SELECT",
    }
    assert LITERAL not in repr(fields)


def test_error_fields_carry_type_and_code_only():
    class DriverError(Exception):
        code = 62

    fields = error_log_fields(DriverError(f"Syntax error near '{LITERAL}'"))

    assert fields == {"error_type": "DriverError", "error_code": 62}
    assert error_log_fields(ValueError(LITERAL)) == {
        "error_type": "ValueError",
        "error_code": None,
    }
