"""Unit tests for the 400-connector zero-fabrication BM25-IDF Dynamic Tool Router."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "services" / "connector_tool_router.py"
_SPEC = importlib.util.spec_from_file_location("connector_tool_router", _MOD_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)
get_connector_tool_router = _MOD.get_connector_tool_router


def test_catalog_scale_and_zero_fabrication_invariants():
    router = get_connector_tool_router()
    summary = router.parity_summary()
    assert summary["connector_count"] == 2404
    assert summary["tool_count"] == 27033
    assert len(summary["verticals"]) == 28

    # Deduplicated: amazon kept as mcp-remote, amazon-seller purged
    assert router.get_connector("amazon") is not None
    assert router.get_connector("amazon-seller") is None

    # Every mcp-remote connector must have 0 fabricated REST tools
    for mcp_slug in ("bannerbear", "baseten", "ahrefs", "dataforseo", "assemblyai", "easypost", "amazon"):
        conn = router.get_connector(mcp_slug)
        assert conn is not None
        assert conn["adapterKind"] == "mcp-remote"
        assert conn["tools"] == []
        assert str(conn.get("mcpEndpoint") or "").startswith("https://")

    # Every native verified REST/GraphQL connector has unique real endpoints
    seen_sigs = set()
    for slug, conn in router.connectors_by_slug.items():
        if conn["adapterKind"] in ("mcp-remote", "mcp-local"):
            assert len(conn["tools"]) == 0
        else:
            assert str(conn["baseUrl"]).startswith("https://")
            sig = tuple(sorted((t["name"], t["method"], t["path"]) for t in conn["tools"]))
            assert sig not in seen_sigs, f"Cloned toolset signature on {slug}"
            seen_sigs.add(sig)

    for slug in (
        "github", "slack", "jira", "confluence", "linear", "notion",
        "salesforce", "hubspot", "zoho-crm", "stripe", "shopify", "quickbooks",
        "snowflake", "google-bigquery", "aws-s3", "aws-lambda", "datadog",
        "sentry", "pagerduty", "okta", "bamboohr", "docusign", "openai",
        "anthropic", "google-gemini", "brave-search", "future-agi-traceai",
    ):
        conn = router.get_connector(slug)
        assert conn is not None, f"Missing flagship connector {slug}"
        assert len(conn["tools"]) >= 2


def test_bm25_idf_routing_accuracy_latency_and_token_reduction():
    router = get_connector_tool_router()
    queries = [
        ("create a GitHub pull request", "github__create_pull_request"),
        ("post a message to a Slack channel", "slack__post_message"),
        ("search Jira issues with JQL", "jira__search_issues_jql"),
        ("issue a Stripe payment refund", "stripe__create_refund"),
        ("run a Salesforce SOQL query", "salesforce__query_soql"),
        ("run Future AGI TraceAI standalone eval", "future-agi-traceai__run_standalone_eval"),
        ("invoke AWS Lambda function", "aws-lambda__invoke_function"),
        ("send an SMS via Twilio", "twilio__send_sms"),
        ("list Okta security system logs", "okta__list_system_logs"),
        ("submit Snowflake SQL query statement", "snowflake__submit_sql_statement"),
    ]
    hits = 0
    for q, expected in queries:
        res = router.route(q, top_k=5)
        names = [m["name"] for m in res["matches"]]
        if expected in names:
            hits += 1
        assert res["token_reduction_pct"] >= 99.9, f"Low token reduction for {q}: {res['token_reduction_pct']}"
        assert res["latency_ms"] < 25.0, f"Slow routing for {q}: {res['latency_ms']}ms"
    assert hits == len(queries), f"Expected {len(queries)}/{len(queries)} Top-5 recall, got {hits}/{len(queries)}"

    # Ensure zero fabricated bannerbear/baseten PR tools ever appear
    pr_res = router.route("create a GitHub pull request", top_k=8)
    assert pr_res["matches"][0]["name"] == "github__create_pull_request"
    assert not any(m["connector"] in ("bannerbear", "baseten") for m in pr_res["matches"])


def test_tenant_scoping_and_read_only_enforcement():
    router = get_connector_tool_router()
    res = router.route(
        "delete issue or refund stripe payment",
        top_k=10,
        allowed_connectors={"github", "stripe"},
        denied_tools={"stripe__create_refund"},
        read_only_only=True,
    )
    for m in res["matches"]:
        assert m["connector"] in {"github", "stripe"}
        assert m["name"] != "stripe__create_refund"
        assert m["read_only"] is True
        assert m["destructive"] is False


if __name__ == "__main__":
    test_catalog_scale_and_zero_fabrication_invariants()
    test_bm25_idf_routing_accuracy_latency_and_token_reduction()
    test_tenant_scoping_and_read_only_enforcement()
    print("ALL 3 PYTHON CONNECTOR_TOOL_ROUTER TESTS PASSED!")
