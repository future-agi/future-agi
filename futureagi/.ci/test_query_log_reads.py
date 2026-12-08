"""Every test read of system.query_log must be safe under pytest-xdist.

Each xdist worker owns a ClickHouse database, but system.query_log is
server-wide. A read that selects by time, kind or query text sees the other
workers' statements. A read is safe when it filters by this database or by an
id the test sets itself.
"""

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FUTUREAGI = ROOT / "futureagi"

READ = re.compile(r"\bfrom\s+system\.query_log\b", re.IGNORECASE)
# The database filter, or an equality / IN / bound-prefix filter on an id the
# test sets. A literal LIKE prefix is shared between workers and does not count.
SAFE = re.compile(
    r"current_database\s*=|currentDatabase\(\)"
    r"|\bquery_id\s*(=|IN)\s*[%{]"
    r"|\bquery_id\s+LIKE\s+[%{]"
    r"|startsWith\(\s*query_id\s*,\s*[%{]"
    r"|\blog_comment\s*=\s*[%{]",
    re.IGNORECASE,
)

# (path, statement text) -> why no filter is needed.
ALLOWED = {
    (
        "futureagi/tracer/sql_workbench/tests/test_clickhouse.py",
        "SELECT count() FROM system.query_log",
    ): "privilege-denial probe and a count() > 0 control; extra rows change neither",
    (
        "futureagi/tests/stress/ch_asserts.py",
        " FROM system.query_log WHERE ",
    ): "the WHERE built beside it selects by the test's log_comment",
    (
        "futureagi/tracer/tests/test_trace_rollup_scalar_references.py",
        "FROM system.query_log WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND is_initial_query AND position(query, 'first_llm_contents') > 0 "
        "AND position(query, {project_id:String}) > 0 "
        "ORDER BY event_time_microseconds DESC LIMIT 1",
    ): "selects by the project id of a uuid4 project only this test creates",
}

# Fixed in the PR that adds the database filter to that file; delete this line
# once that PR has landed.
PENDING = {"futureagi/tracer/tests/test_derived_metric_forward_history_clickhouse.py"}


def files_under_tests():
    for path in sorted(FUTUREAGI.rglob("*.py")):
        relative = path.relative_to(ROOT)
        if "tests" in relative.parts[:-1] and not {".venv", "node_modules"} & set(
            relative.parts
        ):
            yield path, relative.as_posix()


def reads(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and READ.search(node.value)
        ):
            yield node.lineno, node.value


class QueryLogReadsTest(unittest.TestCase):
    def test_every_read_filters_by_database_or_a_unique_id(self):
        unsafe = []
        seen = 0
        for path, relative in files_under_tests():
            if relative in PENDING:
                continue
            for line, statement in reads(path):
                seen += 1
                if SAFE.search(statement):
                    continue
                if any(key[0] == relative and key[1] in statement for key in ALLOWED):
                    continue
                unsafe.append(f"{relative}:{line}")
        self.assertGreater(seen, 0, "the scan found no query_log read at all")
        self.assertEqual(
            unsafe,
            [],
            "add `current_database = currentDatabase()` (or select by a query_id "
            "or log_comment only this test sets) to each read",
        )

    def test_a_read_without_a_filter_is_caught(self):
        statement = (
            "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
            "AND event_time >= %(since)s"
        )
        self.assertTrue(READ.search(statement))
        self.assertFalse(SAFE.search(statement))
        for fixed in (
            statement + " AND current_database = currentDatabase()",
            "SELECT 1 FROM system.query_log WHERE query_id IN %(ids)s",
        ):
            self.assertTrue(SAFE.search(fixed), fixed)
        self.assertFalse(
            SAFE.search(
                "SELECT 1 FROM system.query_log WHERE query_id LIKE 'shared-%%'"
            )
        )

    def test_allowed_and_pending_entries_still_exist(self):
        for path, _ in ALLOWED:
            self.assertTrue((ROOT / path).is_file(), path)
        for path in PENDING:
            self.assertTrue((ROOT / path).is_file(), path)
