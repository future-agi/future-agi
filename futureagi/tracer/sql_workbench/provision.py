"""TrajectDB RBAC statements for SQL Workbench and direct BI readers."""

from __future__ import annotations

import re
import ipaddress

from .catalog import Scope

SAFE_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
TABLES = (
    "spans",
    "traces",
    "curated_traces",
    "curated_trace_sessions",
    "curated_end_users",
    "tracer_eval_logger_v2",
    "scores",
    "derived_metrics",
    "derived_metric_results",
    "derived_metric_commits",
)


def _literal(value):
    """A quoted text for an operator's statement. The routes of TrajectDB read a
    backslash in a literal differently, so a text with one is refused."""
    text = str(value)
    if "\\" in text:
        raise ValueError("A backslash is not allowed here.")
    return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"


def name(value):
    if not isinstance(value, str) or not SAFE_NAME.fullmatch(value):
        raise ValueError("Use lowercase SQL names (letters, digits, underscore; at most 48 characters).")
    return value


def service_access_ddl(*, database="default", principal="ro_sql_workbench", password="", cidr="127.0.0.1/32", eval_table="tracer_eval_logger_v2", include_derived_metrics=True, estimate=False):
    """Return idempotency-free operator statements for the read-only role."""
    database, principal = name(database), name(principal)
    if principal != "ro_sql_workbench":
        raise ValueError("The SQL Workbench service role must be ro_sql_workbench.")
    statements = [f"CREATE ROLE {principal}", f"GRANT SELECT ON {database}.spans TO {principal}"]
    for table in TABLES[1:]:
        if table.startswith("derived_metric") and not include_derived_metrics:
            continue
        statements.append(f"GRANT SELECT ON {database}.{table} TO {principal}")
    return statements


def direct_access_ddl(scope: Scope, *, database="default", principal="bi_reader", password="", cidr="127.0.0.1/32"):
    principal = name(principal)
    try:
        network = ipaddress.ip_network(cidr, strict=True)
    except ValueError as exc:
        raise ValueError("client-cidr must be a valid network.") from exc
    if network.prefixlen == 0:
        raise ValueError("Restrict the BI role to a specific client network.")
    if (
        not isinstance(password, str)
        or len(password) < 24
        or not password.isascii()
        or not password.isprintable()
    ):
        raise ValueError("Supply a printable BI API key of at least 24 characters.")
    project = _literal(scope.project_id)
    org = _literal(scope.organization_id)
    statements = [f"CREATE ROLE {principal} API_KEY {_literal(password)}"]
    for table in TABLES:
        statements.append(f"GRANT SELECT ON {name(database)}.{table} TO {principal}")
    statements.extend(
        [
            f"CREATE POLICY pol_org_{principal} ON '*' FOR {principal} USING org_id = {org}",
            f"CREATE POLICY pol_proj_{principal} ON '*' FOR {principal} USING project_id = {project}",
        ]
    )
    return statements
