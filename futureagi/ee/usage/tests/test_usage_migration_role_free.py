"""Static check: ee/usage migrations stay role-free.

Self-hosted EE installs run every ee/usage migration and have none of the
receiver's database roles, so a GRANT, REVOKE, row-security POLICY, ROLE
statement or SECURITY DEFINER function there would fail `migrate` there (or
hand a function its owner's rights). Such steps belong to receiver-only
migrations, which self-hosted installs never run.

What is matched, so that SQL is caught and prose is not:
- Only Python string literals are scanned (parsed with `ast`), so comments
  drop out. Literals Django never executes as SQL are skipped: docstrings,
  the `UPDATE_SAFETY` declaration (reviewed prose), anything inside a
  `models.*(...)` call (field names, labels, choices) and anything inside a
  `migrations.*(...)` operation other than RunSQL/RunPython (model and field
  names). A RunSQL/RunPython or any other call nested in such an operation
  (for example in SeparateDatabaseAndState) is still scanned.
- In the remaining literals, SQL `--` comments are removed, but only outside
  single-quoted strings; text after an unclosed quote is kept, so an unsure
  case is scanned rather than stripped. A keyword then matches
  case-insensitively only as a whole SQL word: not touching a letter, digit,
  `_`, `"` or `-`; SECURITY DEFINER may be split by any whitespace. A `$` is
  a boundary, so a keyword right after a dollar-quote tag (`$$GRANT`,
  `$q$GRANT`) matches; the cost is a false hit on an identifier containing
  `$` next to the word, which fails closed. So `GRANT SELECT ...`,
  `grant all ...`, `SET ROLE x`, `CREATE POLICY ...` and an
  `EXECUTE 'grant ...'` inside a DO block match, while `eelicensegrant`,
  `deploy_role_idx`, `pg_has_role(...)`, a quoted identifier `"role"` and the
  word `role-free` do not. An unquoted raw-SQL column named `role` or
  `policy` would be a hit: telling it apart needs a SQL parser, so quote it.
"""

import ast
import re
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
KEYWORD = re.compile(
    r'(?<![\w"-])(GRANT|REVOKE|POLICY|ROLE|SECURITY\s+DEFINER)(?![\w"-])',
    re.IGNORECASE,
)
# A single-quoted string (to its close, or to the end if unclosed) is kept;
# a `--` comment outside one is removed.
QUOTED_OR_COMMENT = re.compile(r"'(?:[^']|'')*'?|--[^\n]*")
SQL_OPERATIONS = {"RunSQL", "RunPython"}
DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _is_str(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _callee(node):
    """(owner, name) of a call such as `migrations.RunSQL(...)`."""
    if not isinstance(node, ast.Call):
        return None, None
    if isinstance(node.func, ast.Attribute):
        return getattr(node.func.value, "id", None), node.func.attr
    return None, getattr(node.func, "id", None)


def _walk_operation_literals(node):
    """The node and its children, stopping at any call that is not a
    non-SQL `migrations.*` or `models.*` call (so RunSQL, RunPython and
    helper calls nested in the operation are still scanned)."""
    yield node
    for child in ast.iter_child_nodes(node):
        owner, name = _callee(child)
        if isinstance(child, ast.Call) and (
            owner not in ("migrations", "models") or name in SQL_OPERATIONS
        ):
            continue
        yield from _walk_operation_literals(child)


def _not_sql(tree):
    """Ids of every node that is never executed as SQL."""
    skipped = set()
    for node in ast.walk(tree):
        prose = None
        owner, name = _callee(node)
        if isinstance(node, DOCSTRING_OWNERS) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and _is_str(first.value):
                prose = first.value
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = getattr(node, "targets", [getattr(node, "target", None)])
            if any(getattr(t, "id", None) == "UPDATE_SAFETY" for t in targets):
                prose = node.value
        elif owner == "models":
            prose = node
        elif owner == "migrations" and name not in SQL_OPERATIONS:
            skipped.update(id(n) for n in _walk_operation_literals(node))
        if prose is not None:
            skipped.update(id(child) for child in ast.walk(prose))
    return skipped


def _strip_comments(sql):
    return QUOTED_OR_COMMENT.sub(
        lambda m: "" if m.group(0).startswith("--") else m.group(0), sql
    )


def role_statements(source):
    tree = ast.parse(source)
    skipped = _not_sql(tree)
    hits = []
    for node in ast.walk(tree):
        if _is_str(node) and id(node) not in skipped:
            sql = _strip_comments(node.value)
            hits += [match.group(0) for match in KEYWORD.finditer(sql)]
    return hits


def test_usage_migrations_are_role_free():
    files = sorted(MIGRATIONS.glob("*.py"))
    names = {path.stem for path in files}
    # A wrong path must not pass vacuously.
    assert {
        "0026_deployment_telemetry",
        "0032_telemetry_window_contract",
        "0034_telemetry_credential",
        "0035_telemetry_suppression",
        "0036_telemetry_act_record",
    } <= names
    offenders = {
        path.name: hits
        for path in files
        if (hits := role_statements(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        'SQL = "GRANT SELECT ON usage_x TO intake"',
        'SQL = ["revoke all on usage_x from public"]',
        'migrations.RunSQL("CREATE POLICY p ON usage_x USING (true)")',
        'SQL = "SET LOCAL ROLE receiver"',
        'SQL = "CREATE FUNCTION f() RETURNS int LANGUAGE sql SECURITY\\n'
        '    DEFINER AS $$ SELECT 1 $$"',
        "SQL = \"DO $$ BEGIN EXECUTE 'grant usage on schema s to r'; END $$\"",
        'SQL = f"GRANT SELECT ON {TABLE} TO intake"',
        'def f():\n    x = 1\n    run("ALTER TABLE usage_x ENABLE ROW LEVEL '
        'SECURITY; CREATE POLICY p ON usage_x")',
        # Right after a dollar-quote tag.
        'SQL = "DO $$BEGIN EXECUTE $q$GRANT SELECT ON t TO r$q$; END$$"',
        # A `--` inside a quoted string is not a comment.
        "SQL = \"SELECT '--'; GRANT SELECT ON t TO r\"",
        "SQL = \"SELECT 'it''s -- fine'; REVOKE ALL ON t FROM r\"",
        # A RunSQL nested in a skipped operation is still scanned.
        "migrations.SeparateDatabaseAndState(\n"
        '    database_operations=[migrations.RunSQL("GRANT ALL ON t TO r")],\n'
        '    state_operations=[migrations.AddField("m", "role", None)],\n'
        ")",
        'SeparateDatabaseAndState(database_operations=[RunSQL("SET ROLE r")])',
        "migrations.SeparateDatabaseAndState(\n"
        '    database_operations=[_op("GRANT ALL ON t TO r")])',
    ],
)
def test_role_statements_are_found(source):
    assert role_statements(source)


@pytest.mark.parametrize(
    "source",
    [
        '"""Module docstring: the intake role gets SELECT."""',
        "# GRANT SELECT is applied by the receiver build\nX = 1",
        'def f():\n    """Runs as the table owner role."""\n',
        'UPDATE_SAFETY = {"mitigation": "Role-free: no GRANT, REVOKE or POLICY."}',
        'F = models.CharField(choices=[("role_add", "Role Add")])',
        'SQL = "CREATE INDEX deploy_role_idx ON usage_x (role_id)"',
        "SQL = \"SELECT pg_has_role('x', 'member')\"",
        "SQL = 'SELECT \"role\" FROM usage_x'",
        'SQL = "SELECT 1 -- the grant procedure rotates this"',
        'NAME = "0014_eelicensegrant_eelicenseinstance"',
        'MESSAGE = "this table is role-free"',
        'migrations.AddField(model_name="m", name="role", field=None)',
        'migrations.CreateModel(name="M", fields=[("policy", models.TextField())])',
        'migrations.RunSQL("SELECT 1", state_operations=[\n'
        '    migrations.RemoveField(model_name="m", name="role")])',
    ],
)
def test_prose_and_identifiers_are_not_role_statements(source):
    assert role_statements(source) == []
