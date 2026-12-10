"""Unit tests for the honest BM25-IDF Dynamic Tool Router and catalog index."""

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


def test_catalog_honesty_and_zero_fabrication_invariants():
    router = get_connector_tool_router()
    summary = router.parity_summary()
    # Dynamic honesty counts derived from catalog.json — never hardcoded "2404 verified / 27033".
    assert summary["catalog_listed_connector_count"] == 2404
    assert summary["catalog_provider_count"] == 2469
    assert summary["verified_connector_count"] == 0
    assert summary["unverified_connector_count"] == 2404
    assert summary["catalog_inline_tool_count"] == 25480
    assert summary["unreachable_or_placeholder_connector_count"] > 450
    assert (
        summary["connector_count"]
        + summary["unreachable_or_placeholder_connector_count"]
        == summary["catalog_listed_connector_count"]
    )
    assert summary["tool_count"] == router.reachable_tool_count
    assert summary["tool_count"] < 27033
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

    # Never report unreviewed catalog-listed connectors as verified
    seen_sigs = set()
    for slug, conn in router.connectors_by_slug.items():
        assert conn["verified"] is False
        assert conn["securityTier"] != "tier1_verified"
        if conn["adapterKind"] in ("mcp-remote", "mcp-local"):
            assert len(conn["tools"]) == 0
        else:
            assert str(conn["baseUrl"]).startswith("https://")
            sig = tuple(sorted((t["name"], t["method"], t["path"]) for t in conn["tools"]))
            assert sig not in seen_sigs, f"Cloned toolset signature on {slug}"
            seen_sigs.add(sig)

    # Dead/demo/placeholder hosts are classified honestly and excluded from default routing
    for dead_slug in ("marketo", "clarifai", "akeneo", "jira", "okta"):
        conn = router.get_connector(dead_slug)
        assert conn is not None
        assert conn["endpointStatus"] in ("unreachable", "placeholder_or_demo")

    # Shopify declares a customer host_selector, so it stays reachable
    assert router.get_connector("shopify")["endpointStatus"] == "reachable"

    for slug in (
        "github", "slack", "linear", "notion",
        "salesforce", "hubspot", "zoho-crm", "stripe", "shopify", "quickbooks",
        "snowflake", "google-bigquery", "aws-s3", "aws-lambda", "datadog",
        "sentry", "pagerduty", "bamboohr", "docusign", "openai",
        "anthropic", "google-gemini", "brave-search", "future-agi-traceai",
    ):
        conn = router.get_connector(slug)
        assert conn is not None, f"Missing flagship connector {slug}"
        assert conn["endpointStatus"] == "reachable"
        assert len(conn["tools"]) >= 2


def test_bm25_idf_routing_accuracy_latency_and_unreachable_exclusion():
    router = get_connector_tool_router()
    queries = [
        ("create a GitHub pull request", "github__create_pull_request"),
        ("post a message to a Slack channel", "slack__post_message"),
        ("issue a Stripe payment refund", "stripe__create_refund"),
        ("run a Salesforce SOQL query", "salesforce__query_soql"),
        ("run Future AGI TraceAI standalone eval", "future-agi-traceai__run_standalone_eval"),
        ("invoke AWS Lambda function", "aws-lambda__invoke_function"),
        ("send an SMS via Twilio", "twilio__send_sms"),
        ("submit Snowflake SQL query statement", "snowflake__submit_sql_statement"),
    ]
    hits = 0
    for q, expected in queries:
        res = router.route(q, top_k=5)
        assert res["verified_connectors"] == 0
        assert res["catalog_inline_tools"] == 25480
        names = [m["name"] for m in res["matches"]]
        if expected in names:
            hits += 1
        for m in res["matches"]:
            assert m["verified"] is False
            assert m["endpoint_status"] == "reachable"
        assert res["token_reduction_pct"] >= 99.9, f"Low token reduction for {q}: {res['token_reduction_pct']}"
        assert res["latency_ms"] < 25.0, f"Slow routing for {q}: {res['latency_ms']}ms"
    assert hits == len(queries), f"Expected {len(queries)}/{len(queries)} Top-5 recall, got {hits}/{len(queries)}"

    # Default routing excludes dead/placeholder hosts (marketo, clarifai, akeneo, okta, jira)
    for query, blocked_slug in (
        ("marketo leads programs", "marketo"),
        ("clarifai inference", "clarifai"),
        ("akeneo products", "akeneo"),
        ("list Okta security system logs", "okta"),
        ("search Jira issues with JQL", "jira"),
    ):
        res = router.route(query, top_k=10)
        assert not any(m["connector"] == blocked_slug for m in res["matches"]), (
            f"Blocked connector {blocked_slug} leaked into default route results"
        )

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
        assert m["verified"] is False


if __name__ == "__main__":
    test_catalog_honesty_and_zero_fabrication_invariants()
    test_bm25_idf_routing_accuracy_latency_and_unreachable_exclusion()
    test_tenant_scoping_and_read_only_enforcement()
    print("ALL 3 PYTHON CONNECTOR_TOOL_ROUTER TESTS PASSED!")
