"""Unit tests for the honest BM25-IDF Dynamic Tool Router and catalog index."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MOD_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "connector_tool_router.py"
)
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
    assert summary["unserved_rest_connector_count"] == 80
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

    # Every mcp-remote connector AND every vendor_mcp-only app (no REST runtime
    # provider in catalog.json) must have 0 fabricated REST tools
    for mcp_slug in (
        "bannerbear",
        "baseten",
        "ahrefs",
        "dataforseo",
        "assemblyai",
        "easypost",
        "amazon",
        "github",
        "slack",
        "linear",
        "notion",
        "stripe",
        "salesforce",
        "snowflake",
        "datadog",
    ):
        conn = router.get_connector(mcp_slug)
        assert conn is not None
        assert conn["adapterKind"] == "mcp-remote"
        assert conn["tools"] == []
        assert conn["restRuntimeServed"] is False

    # Never report unreviewed catalog-listed connectors as verified
    seen_sigs = set()
    for slug, conn in router.connectors_by_slug.items():
        assert conn["verified"] is False
        assert conn["securityTier"] != "tier1_verified"
        if conn["adapterKind"] in ("mcp-remote", "mcp-local"):
            assert len(conn["tools"]) == 0
        else:
            assert str(conn["baseUrl"]).startswith("https://")
            sig = tuple(
                sorted((t["name"], t["method"], t["path"]) for t in conn["tools"])
            )
            assert sig not in seen_sigs, f"Cloned toolset signature on {slug}"
            seen_sigs.add(sig)

    # Dead/unreachable hosts are classified honestly and excluded from default routing
    for dead_slug in ("marketo", "clarifai", "akeneo"):
        conn = router.get_connector(dead_slug)
        assert conn is not None
        assert conn["endpointStatus"] in ("unreachable", "placeholder_or_demo")

    # Shopify and all 8 tenant-specific REST apps declare customer host_selector,
    # so they are reachable and served by the REST runtime
    for tenant_slug in (
        "shopify",
        "okta",
        "auth0",
        "jira",
        "confluence",
        "elasticsearch",
        "ghost-cms",
        "metabase",
        "woocommerce",
    ):
        conn = router.get_connector(tenant_slug)
        assert conn is not None, f"Missing tenant connector {tenant_slug}"
        assert conn["endpointStatus"] == "reachable"
        assert conn["restRuntimeServed"] is True
        assert len(conn["tools"]) >= 2

    # Flagship REST-served connectors stay reachable with indexed tools
    for slug in (
        "zoho-crm",
        "shopify",
        "quickbooks",
        "aws-s3",
        "aws-lambda",
        "bamboohr",
        "openai",
        "anthropic",
        "google-gemini",
        "brave-search",
        "future-agi-traceai",
        "twilio",
        "okta",
        "jira",
    ):
        conn = router.get_connector(slug)
        assert conn is not None, f"Missing REST connector {slug}"
        assert conn["endpointStatus"] == "reachable"
        assert conn["restRuntimeServed"] is True
        assert len(conn["tools"]) >= 2


def test_bm25_idf_routing_accuracy_latency_and_unreachable_exclusion():
    router = get_connector_tool_router()
    queries = [
        (
            "run Future AGI TraceAI standalone eval",
            "future-agi-traceai__run_standalone_eval",
        ),
        ("invoke AWS Lambda function", "aws-lambda__invoke_function"),
        ("send an SMS via Twilio", "twilio__send_sms"),
        ("list Okta enterprise users", "okta__list_users"),
        ("get Jira current user myself", "jira__get_myself"),
        ("run Brave Search web query", "brave-search__web_search"),
    ]
    hits = 0
    for q, expected in queries:
        res = router.route(q, top_k=5)
        assert res["verified_connectors"] == 0
        assert res["unserved_rest_connector_count"] == 80
        assert res["catalog_inline_tools"] == 25480
        names = [m["name"] for m in res["matches"]]
        if expected in names:
            hits += 1
        for m in res["matches"]:
            assert m["verified"] is False
            assert m["endpoint_status"] == "reachable"
        assert res["token_reduction_pct"] >= 99.9, (
            f"Low token reduction for {q}: {res['token_reduction_pct']}"
        )
        assert res["latency_ms"] < 25.0, f"Slow routing for {q}: {res['latency_ms']}ms"
    assert hits == len(queries), (
        f"Expected {len(queries)}/{len(queries)} Top-5 recall, got {hits}/{len(queries)}"
    )

    # Default routing excludes dead hosts AND never leaks unserved vendor_mcp-only REST tools
    for query, blocked_slug in (
        ("marketo leads programs", "marketo"),
        ("clarifai inference", "clarifai"),
        ("akeneo products", "akeneo"),
        ("create a GitHub pull request", "github"),
        ("issue a Stripe payment refund", "stripe"),
        ("post a message to a Slack channel", "slack"),
    ):
        res = router.route(query, top_k=10)
        assert not any(m["connector"] == blocked_slug for m in res["matches"]), (
            f"Unserved or unreachable connector {blocked_slug} leaked into route results"
        )

    # Ensure zero fabricated bannerbear/baseten tools ever appear
    pr_res = router.route("invoke AWS Lambda function", top_k=8)
    assert pr_res["matches"][0]["name"] == "aws-lambda__invoke_function"
    assert not any(
        m["connector"] in ("bannerbear", "baseten") for m in pr_res["matches"]
    )


def test_tenant_scoping_and_read_only_enforcement():
    router = get_connector_tool_router()
    res = router.route(
        "list or invoke aws lambda function or send twilio sms",
        top_k=10,
        allowed_connectors={"aws-lambda", "twilio"},
        denied_tools={"aws-lambda__invoke_function"},
        read_only_only=True,
    )
    for m in res["matches"]:
        assert m["connector"] in {"aws-lambda", "twilio"}
        assert m["name"] != "aws-lambda__invoke_function"
        assert m["read_only"] is True
        assert m["destructive"] is False
        assert m["verified"] is False


if __name__ == "__main__":
    test_catalog_honesty_and_zero_fabrication_invariants()
    test_bm25_idf_routing_accuracy_latency_and_unreachable_exclusion()
    test_tenant_scoping_and_read_only_enforcement()
    print("ALL 3 PYTHON CONNECTOR_TOOL_ROUTER TESTS PASSED!")
