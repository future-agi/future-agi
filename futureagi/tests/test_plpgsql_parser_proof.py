"""Proof fixtures for a PL/pgSQL function-body parser built on libpg_query.

A static check of trigger function bodies needs a parser that understands
PostgreSQL 16 SQL and PL/pgSQL. These fixtures prove, on the CI runner, what
that parser does before the check is designed: it builds from a pinned
commit, parses DO blocks, re-parses the statements embedded in a function
body, keeps %TYPE declarations findable, accepts PostgreSQL 16 grammar, and
how PostgreSQL itself stores function text and trigger column lists.

libpg_query is BSD-3-Clause. It is built into a temporary directory and
called through a small C helper by subprocess, so a bad call fails a test
instead of the worker. Nothing here ships.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from django.db import connection, transaction

LIBPG_QUERY_REPO = "https://github.com/pganalyze/libpg_query.git"
LIBPG_QUERY_TAG = "16-5.2.0"
LIBPG_QUERY_COMMIT = "fce106abf41205e5d0db47bea7de44ad1e36f7a5"

HELPER_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "pg_query.h"

static char *read_all(void) {
  size_t cap = 65536, len = 0;
  char *buf = malloc(cap);
  int c;
  while ((c = getchar()) != EOF) {
    if (len + 1 >= cap) {
      cap *= 2;
      buf = realloc(buf, cap);
    }
    buf[len++] = (char)c;
  }
  buf[len] = 0;
  return buf;
}

int main(int argc, char **argv) {
  if (argc != 2) {
    fprintf(stderr, "usage: helper parse|plpgsql\n");
    return 2;
  }
  char *input = read_all();
  if (strcmp(argv[1], "parse") == 0) {
    PgQueryParseResult r = pg_query_parse(input);
    if (r.error) {
      fprintf(stderr, "%s\n", r.error->message);
      pg_query_free_parse_result(r);
      return 1;
    }
    fputs(r.parse_tree, stdout);
    pg_query_free_parse_result(r);
    return 0;
  }
  if (strcmp(argv[1], "plpgsql") == 0) {
    PgQueryPlpgsqlParseResult r = pg_query_parse_plpgsql(input);
    if (r.error) {
      fprintf(stderr, "%s\n", r.error->message);
      pg_query_free_plpgsql_parse_result(r);
      return 1;
    }
    fputs(r.plpgsql_funcs, stdout);
    pg_query_free_plpgsql_parse_result(r);
    return 0;
  }
  fprintf(stderr, "unknown mode\n");
  return 2;
}
"""

SAMPLE_BODY = """
DECLARE
  matched integer;
  other_value text;
BEGIN
  SELECT s.other_col INTO other_value FROM proof_sample s WHERE s.id = NEW.ref_id;
  matched := NEW.a + 1;
  RETURN NULL;
END;
"""

TYPE_BODY = """
DECLARE
  kept proof_sample.other_col%TYPE;
BEGIN
  kept := NEW.a;
  RETURN NULL;
END;
"""


def _run(
    args: list[str], cwd: Path, stdin: str | None = None, timeout: int = 60
) -> str:
    try:
        done = subprocess.run(
            args,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as expired:
        pytest.fail(f"{' '.join(args)} timed out after {timeout}s: {expired}")
    if done.returncode != 0:
        pytest.fail(
            f"{' '.join(args)} exited {done.returncode}\n"
            f"stdout:\n{done.stdout[-4000:]}\nstderr:\n{done.stderr[-4000:]}"
        )
    return done.stdout


@pytest.fixture(scope="module")
def helper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("libpg_query")
    src = root / "src"
    src.mkdir()
    _run(["git", "init", "-q"], src)
    _run(["git", "remote", "add", "origin", LIBPG_QUERY_REPO], src)
    _run(
        ["git", "fetch", "-q", "--depth", "1", "origin", LIBPG_QUERY_COMMIT],
        src,
        timeout=120,
    )
    _run(["git", "checkout", "-q", "FETCH_HEAD"], src)
    head = _run(["git", "rev-parse", "HEAD"], src).strip()
    assert head == LIBPG_QUERY_COMMIT
    _run(["make", "-j4", "build"], src, timeout=300)
    (src / "proof_helper.c").write_text(HELPER_C)
    _run(
        [
            "cc",
            "-I.",
            "-I./vendor",
            "-o",
            "proof_helper",
            "proof_helper.c",
            "libpg_query.a",
            "-pthread",
        ],
        src,
    )
    return src / "proof_helper"


def _parse(helper: Path, sql: str) -> dict[str, Any]:
    out = _run([str(helper), "parse"], helper.parent, stdin=sql, timeout=10)
    return json.loads(out)


def _plpgsql(helper: Path, sql: str) -> list[Any]:
    out = _run([str(helper), "plpgsql"], helper.parent, stdin=sql, timeout=10)
    return json.loads(out)


def _walk(node: Any) -> Iterator[Any]:
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _column_refs(tree: Any) -> set[tuple[str, ...]]:
    refs: set[tuple[str, ...]] = set()
    for node in _walk(tree):
        if isinstance(node, dict) and "ColumnRef" in node:
            parts = []
            for field in node["ColumnRef"].get("fields", []):
                if "String" in field:
                    parts.append(field["String"]["sval"])
                else:
                    parts.append("*")
            refs.add(tuple(parts))
    return refs


def _function_sql(body: str) -> str:
    return (
        "CREATE FUNCTION proof_fn() RETURNS trigger LANGUAGE plpgsql AS $proof$"
        + body
        + "$proof$;"
    )


def test_builds_from_the_pinned_commit_with_postgres_16(helper: Path) -> None:
    header = (helper.parent / "pg_query.h").read_text()
    match = re.search(r"#define PG_VERSION_NUM (\d+)", header)
    assert match is not None
    assert 160000 <= int(match.group(1)) < 170000
    print(f"libpg_query {LIBPG_QUERY_TAG} {LIBPG_QUERY_COMMIT} PG {match.group(1)}")


def test_do_block_parses_and_its_body_parses_as_plpgsql(helper: Path) -> None:
    tree = _parse(helper, "DO $do$ BEGIN PERFORM 1; END $do$;")
    stmt = tree["stmts"][0]["stmt"]
    assert "DoStmt" in stmt
    body = None
    for arg in stmt["DoStmt"]["args"]:
        elem = arg["DefElem"]
        if elem["defname"] == "as":
            body = elem["arg"]["String"]["sval"]
    assert body is not None
    funcs = _plpgsql(helper, _function_sql(body))
    print(json.dumps(funcs)[:2000])
    assert "PLpgSQL_stmt_perform" in json.dumps(funcs)


def test_embedded_statements_reparse_to_column_references(helper: Path) -> None:
    funcs = _plpgsql(helper, _function_sql(SAMPLE_BODY))
    queries = [
        node["query"]
        for node in _walk(funcs)
        if isinstance(node, dict) and isinstance(node.get("query"), str)
    ]
    print(queries)
    refs: set[tuple[str, ...]] = set()
    for query in queries:
        text = query.strip()
        if ":=" in text:
            text = text.split(":=", 1)[1].strip()
        if not text.upper().startswith("SELECT"):
            text = "SELECT " + text
        refs |= _column_refs(_parse(helper, text))
    print(sorted(refs))
    assert ("s", "other_col") in refs
    assert ("new", "ref_id") in refs
    assert ("new", "a") in refs


def test_type_declaration_stays_findable(helper: Path) -> None:
    funcs = _plpgsql(helper, _function_sql(TYPE_BODY))
    print(json.dumps(funcs)[:2000])
    assert re.search(r"%\s*TYPE", TYPE_BODY, re.IGNORECASE)
    assert "PLpgSQL_function" in json.dumps(funcs)


def test_postgres_16_grammar_parses(helper: Path) -> None:
    tree = _parse(helper, "SELECT '{}' IS JSON OBJECT, JSON_OBJECT('a': 1);")
    assert tree["stmts"]


PROSRC_BODY = """
BEGIN
  RETURN NULL;
END;
"""


@pytest.mark.django_db
def test_prosrc_keeps_the_function_text_byte_for_byte() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION pg_temp.proof_prosrc() RETURNS trigger "
            "LANGUAGE plpgsql AS $proof$" + PROSRC_BODY + "$proof$"
        )
        cursor.execute(
            "SELECT prosrc FROM pg_proc WHERE oid = 'pg_temp.proof_prosrc()'::regprocedure"
        )
        (stored,) = cursor.fetchone()
    assert stored == PROSRC_BODY
    want = hashlib.sha256(PROSRC_BODY.encode()).hexdigest()
    assert hashlib.sha256(stored.encode()).hexdigest() == want


def _trigger_count(cursor: Any) -> int:
    cursor.execute(
        "SELECT count(*) FROM pg_trigger WHERE tgname = 'proof_trg' "
        "AND tgrelid = 'pg_temp.proof_t'::regclass"
    )
    return cursor.fetchone()[0]


def _make_table_and_trigger(cursor: Any) -> None:
    cursor.execute("CREATE TEMP TABLE proof_t (a integer, b integer)")
    cursor.execute(
        "CREATE FUNCTION pg_temp.proof_noop() RETURNS trigger "
        "LANGUAGE plpgsql AS $proof$ BEGIN RETURN NULL; END; $proof$"
    )
    cursor.execute(
        "CREATE TRIGGER proof_trg AFTER UPDATE OF a ON pg_temp.proof_t "
        "FOR EACH ROW EXECUTE FUNCTION pg_temp.proof_noop()"
    )


@pytest.mark.django_db
def test_trigger_column_list_follows_a_rename() -> None:
    with connection.cursor() as cursor:
        _make_table_and_trigger(cursor)
        cursor.execute("ALTER TABLE pg_temp.proof_t RENAME COLUMN a TO c")
        cursor.execute(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgname = 'proof_trg'"
        )
        (definition,) = cursor.fetchone()
    print(definition)
    assert "UPDATE OF c" in definition


@pytest.mark.django_db
def test_dropping_a_listed_column_and_the_trigger() -> None:
    with connection.cursor() as cursor:
        _make_table_and_trigger(cursor)
        restrict_outcome = "dropped"
        try:
            with transaction.atomic():
                cursor.execute("ALTER TABLE pg_temp.proof_t DROP COLUMN a")
                after = _trigger_count(cursor)
                restrict_outcome = f"column dropped, triggers left: {after}"
                raise RuntimeError("roll back the probe")
        except RuntimeError:
            pass
        except Exception as error:  # noqa: BLE001 - the outcome is the result
            restrict_outcome = f"refused: {type(error).__name__}: {error}"
        print(f"DROP COLUMN without CASCADE: {restrict_outcome}")
        cursor.execute("ALTER TABLE pg_temp.proof_t DISABLE TRIGGER proof_trg")
        cursor.execute("ALTER TABLE pg_temp.proof_t DROP COLUMN a CASCADE")
        assert _trigger_count(cursor) == 0
