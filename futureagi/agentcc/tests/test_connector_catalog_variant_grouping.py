from agentcc.services.connector_catalog_filter import (
    canonical_product_key,
    group_catalog_apps_by_vendor,
    summarize_catalog_counts,
)


def test_group_catalog_apps_by_vendor_merges_variants_ready_first():
    apps = [
        {
            "id": "linear",
            "name": "Linear",
            "status": "coming_soon",
            "providers": [
                {"id": "linear-rest", "transport": "rest", "auth_type": "oauth2"}
            ],
        },
        {
            "id": "linear_mcp",
            "name": "Linear MCP",
            "status": "connectable",
            "providers": [
                {
                    "id": "linear-mcp",
                    "transport": "mcp",
                    "auth_type": "oauth2",
                    "connect": {"served": True},
                }
            ],
        },
        {
            "id": "slack",
            "name": "Slack",
            "status": "connectable",
            "providers": [
                {"id": "slack-mcp", "transport": "mcp", "auth_type": "api_key"}
            ],
        },
    ]

    assert canonical_product_key({"id": "linear_mcp"}) == "linear"
    grouped = group_catalog_apps_by_vendor(apps)
    assert len(grouped) == 2
    linear = next(g for g in grouped if g["canonical_id"] == "linear")
    assert linear["variant_ids"] == ["linear", "linear_mcp"]
    assert linear["status"] == "connectable"
    assert linear["connection_methods"][0]["id"] == "linear_mcp"

    summary = summarize_catalog_counts(apps)
    assert summary["total"] == 3
    assert summary["unique_apps"] == 2
    assert summary["connection_methods"] == 3
