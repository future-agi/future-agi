"""Verify frontend/vercel.json serves Content-Security-Policy on HTML routes."""

import json
import pathlib

import pytest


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
