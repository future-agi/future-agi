"""Verify frontend/vercel.json serves Content-Security-Policy on HTML routes."""

import json
import pathlib

import pytest

# The product embeds these in iframes: the HubSpot meeting scheduler (Pricing)
# and Arcade demos (synthetic data, knowledge base, workbench help).
PRODUCT_FRAME_HOSTS = (
    "https://meetings.hubspot.com",
    "https://demo.arcade.software",
    "https://app.arcade.software",
)


def _frame_src(csp):
    for directive in (part.strip() for part in csp.split(";")):
        if directive.startswith("frame-src "):
            return set(directive.split()[1:])
    return set()


@pytest.mark.unit
def test_vercel_html_rule_includes_content_security_policy():
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    vercel_cfg = json.loads(
        (repo_root / "frontend" / "vercel.json").read_text(encoding="utf-8")
    )
    html_rules = [
        r for r in vercel_cfg.get("headers", []) if "html|htm" in r.get("source", "")
    ]
    assert html_rules, "Expected an html|htm header rule in frontend/vercel.json"
    for rule in html_rules:
        headers = {h["key"]: h["value"] for h in rule.get("headers", [])}
        csp = headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        frame_src = _frame_src(csp)
        for host in PRODUCT_FRAME_HOSTS:
            assert host in frame_src, f"{host} missing from frame-src"
