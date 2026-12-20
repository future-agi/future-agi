#!/usr/bin/env python3
"""Unit and parity tests for scripts/sync-connector-catalog.py."""

from __future__ import annotations

import copy
import gzip
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "sync-connector-catalog.py"
GOLDEN_BUNDLE = (
    REPO_ROOT
    / "agentcc-gateway"
    / "internal"
    / "connectorcatalog"
    / "emit"
    / "testdata"
    / "golden"
    / "catalog.json"
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("sync_connector_catalog", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync_mod = _load_module()


def _make_bundle(doc: dict[str, Any]) -> bytes:
    out = copy.deepcopy(doc)
    out["sha256"] = sync_mod.compute_bundle_digest(out)
    return (json.dumps(out, indent=2) + "\n").encode("utf-8")


def _rest_origin_errors(app_id: str, origin: str) -> list[str]:
    """Validate the golden bundle with one active REST provider calling origin."""
    doc = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
    doc["providers"] = [
        {
            "app": app_id,
            "id": "futureagi-rest",
            "kind": "rest",
            "lifecycle": {"status": "active"},
            "auth": {
                "credentialParts": [
                    {"in": "header", "name": "Authorization", "secret": True}
                ]
            },
            "tools": {
                "items": [
                    {
                        "name": "probe",
                        "inputSchema": {"type": "object", "x-origin": origin},
                    }
                ]
            },
        }
    ]
    _, errs = sync_mod.parse_and_validate_bundle(_make_bundle(doc), f"test-{app_id}")
    return errs


class TestSyncConnectorCatalog(unittest.TestCase):
    def test_jcs_digest_matches_go_golden_bundle(self) -> None:
        raw = GOLDEN_BUNDLE.read_bytes()
        doc, errs = sync_mod.parse_and_validate_bundle(raw, str(GOLDEN_BUNDLE))
        self.assertEqual(errs, [], f"golden bundle validation failed: {errs}")
        self.assertEqual(sync_mod.compute_bundle_digest(doc), doc["sha256"])

    def test_check_parity_passes_on_identical_bundles(self) -> None:
        raw = GOLDEN_BUNDLE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            gw.parent.mkdir(parents=True)
            dj.parent.mkdir(parents=True)
            gw.write_bytes(raw)
            dj.write_bytes(raw)
            (dj.parent / "README.md").write_text("generated copy\n", encoding="utf-8")

            ok, msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertTrue(ok, msgs)
            self.assertIn("byte-for-byte", msgs[0])

    def test_check_detects_provider_default_and_client_source_drift_and_sync_repairs(
        self,
    ) -> None:
        base_doc = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
        gw_raw = GOLDEN_BUNDLE.read_bytes()

        drifted = copy.deepcopy(base_doc)
        drifted["version"] = "2026.12.09.1"
        # Simulate extra Django-only provider, changed defaultProvider, and rewritten clientSources.
        drifted["apps"][0]["defaultProvider"] = "hand-edited-provider"
        extra_provider = copy.deepcopy(drifted["providers"][0])
        extra_provider["app"] = "apify"
        extra_provider["id"] = "managed-vendor"
        drifted["providers"].append(extra_provider)
        for prov in drifted["providers"]:
            oauth2 = (prov.get("auth") or {}).get("oauth2")
            if isinstance(oauth2, dict):
                oauth2["clientSources"] = ["platform", "org"]
                break
        dj_raw = _make_bundle(drifted)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            gw.parent.mkdir(parents=True)
            dj.parent.mkdir(parents=True)
            gw.write_bytes(gw_raw)
            dj.write_bytes(dj_raw)

            ok, msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertFalse(ok)
            joined = "\n".join(msgs)
            self.assertIn("version mismatch", joined)
            self.assertIn("defaultProvider differs on 1 app(s)", joined)
            self.assertIn("extra provider(s): apify/managed-vendor", joined)
            self.assertIn("clientSources differs", joined)

            # Sync repairs Django copy back to byte-for-byte equality.
            sync_ok, sync_msgs = sync_mod.sync_bundle(gw, dj)
            self.assertTrue(sync_ok, sync_msgs)
            self.assertEqual(dj.read_bytes(), gw_raw)

            ok_after, after_msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertTrue(ok_after, after_msgs)

    def test_check_refuses_one_sided_bundle_and_stray_files(self) -> None:
        raw = GOLDEN_BUNDLE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            gw.parent.mkdir(parents=True)
            dj.parent.mkdir(parents=True)
            gw.write_bytes(raw)

            ok, msgs = sync_mod.check_parity(gw, dj)
            self.assertFalse(ok)
            self.assertTrue(any("missing" in m for m in msgs), msgs)

            dj.write_bytes(raw)
            (dj.parent / "hand-notes.json").write_text("{}\n", encoding="utf-8")
            ok_stray, stray_msgs = sync_mod.check_parity(gw, dj)
            self.assertFalse(ok_stray)
            self.assertTrue(
                any("unexpected entry" in m for m in stray_msgs), stray_msgs
            )

    def test_check_refuses_tampered_sha256(self) -> None:
        doc = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
        doc["sha256"] = "0" * 64
        bad_raw = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            gw.parent.mkdir(parents=True)
            dj.parent.mkdir(parents=True)
            gw.write_bytes(bad_raw)
            dj.write_bytes(bad_raw)

            ok, msgs = sync_mod.check_parity(gw, dj)
            self.assertFalse(ok)
            self.assertTrue(
                any("does not match canonical record digest" in m for m in msgs), msgs
            )

    def test_repo_parity_check_succeeds(self) -> None:
        # The repository commits both bundles as catalog.json.gz; the check must
        # compare them, not skip.
        ok, msgs = sync_mod.check_parity(
            sync_mod.DEFAULT_GATEWAY_BUNDLE,
            sync_mod.DEFAULT_DJANGO_BUNDLE,
            require_present=True,
        )
        self.assertTrue(ok, msgs)
        self.assertIn("byte-for-byte", msgs[0])

    def test_check_parity_compares_gzip_bundles(self) -> None:
        raw = GOLDEN_BUNDLE.read_bytes()
        drifted = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
        drifted["apps"][0]["defaultProvider"] = "hand-edited-provider"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            gw.parent.mkdir(parents=True)
            dj.parent.mkdir(parents=True)
            (gw.parent / "catalog.json.gz").write_bytes(gzip.compress(raw))
            (dj.parent / "catalog.json.gz").write_bytes(gzip.compress(raw))
            (dj.parent / "README.md").write_text("generated copy\n", encoding="utf-8")

            ok, msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertTrue(ok, msgs)
            self.assertIn("byte-for-byte", msgs[0])

            (dj.parent / "catalog.json.gz").write_bytes(
                gzip.compress(_make_bundle(drifted))
            )
            ok_drift, drift_msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertFalse(ok_drift, drift_msgs)
            joined = "\n".join(drift_msgs)
            self.assertIn("differs from", joined)
            self.assertIn("defaultProvider differs on 1 app(s)", joined)

            # --sync copies the gzip gateway bundle to the Django .gz path.
            sync_ok, sync_msgs = sync_mod.sync_bundle(gw, dj)
            self.assertTrue(sync_ok, sync_msgs)
            self.assertEqual(
                (dj.parent / "catalog.json.gz").read_bytes(),
                (gw.parent / "catalog.json.gz").read_bytes(),
            )
            self.assertFalse(dj.exists())
            ok_after, after_msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertTrue(ok_after, after_msgs)

    def test_require_present_refuses_missing_bundles_in_both_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = root / "gateway" / "dist" / "catalog.json"
            dj = root / "django" / "connector_catalog" / "catalog.json"
            ok, msgs = sync_mod.check_parity(gw, dj)
            self.assertTrue(ok, msgs)
            self.assertIn("skipped", msgs[0])
            ok_req, req_msgs = sync_mod.check_parity(gw, dj, require_present=True)
            self.assertFalse(ok_req, req_msgs)

    def test_bundle_validation_admits_production_dev_hosts(self) -> None:
        # Mirrors the gateway's runtime L1 rule: the TLD is not checked, and
        # known vendor production hosts with a "dev" label load.
        for app_id, origin in (
            ("depot", "https://api.depot.dev"),
            ("e2b", "https://api.e2b.dev"),
            ("azure-devops", "https://dev.azure.com"),
            ("dev-to", "https://dev.to"),
            ("zuplo", "https://dev.zuplo.com"),
        ):
            errs = _rest_origin_errors(app_id, origin)
            self.assertEqual(errs, [], f"{origin} should load, got: {errs}")
        for app_id, origin, want in (
            ("acme", "https://dev.acme.com", "'dev'"),
            ("acme", "https://api.staging.acme.dev", "'staging'"),
            ("acme", "https://sandbox-api.acme.io", "'sandbox-api'"),
            ("harbor-registry", "https://registry.goharbor.io", "registry.goharbor.io"),
        ):
            errs = _rest_origin_errors(app_id, origin)
            self.assertTrue(
                any(want in e for e in errs),
                f"expected error mentioning {want!r} for {origin}, got: {errs}",
            )

    def test_bundle_validation_refuses_fixed_selfhosted_and_test_rest_origins(
        self,
    ) -> None:
        for app_id, origin, want in (
            ("jenkins", "https://ci.jenkins.io", "ci.jenkins.io"),
            ("discourse", "https://meta.discourse.org", "meta.discourse.org"),
            ("coder-workspaces", "https://dev.coder.com", "dev.coder.com"),
            ("forgejo", "https://codeberg.org", "codeberg.org"),
            ("worldpay", "https://try.access.worldpay.com", "try.access.worldpay.com"),
            ("woodpecker", "https://ci.woodpecker-ci.org", "ci.woodpecker-ci.org"),
            (
                "gerrit-code-review",
                "https://gerrit-review.googlesource.com",
                "gerrit-review.googlesource.com",
            ),
        ):
            doc = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
            doc["providers"] = [
                {
                    "app": app_id,
                    "id": "futureagi-rest",
                    "kind": "rest",
                    "lifecycle": {"status": "active"},
                    "auth": {
                        "credentialParts": [
                            {"in": "header", "name": "Authorization", "secret": True}
                        ]
                    },
                    "tools": {
                        "items": [
                            {
                                "name": "probe",
                                "inputSchema": {"type": "object", "x-origin": origin},
                            }
                        ]
                    },
                }
            ]
            doc["sha256"] = sync_mod.compute_bundle_digest(doc)
            raw = (json.dumps(doc) + "\n").encode("utf-8")
            _, errs = sync_mod.parse_and_validate_bundle(raw, f"test-{app_id}")
            self.assertTrue(
                any(want in e for e in errs),
                f"expected error mentioning {want!r} for {app_id}, got: {errs}",
            )

    def test_repo_unreachable_hosts_match_sunset_bundle(self) -> None:
        gw_file = sync_mod.resolve_bundle(sync_mod.DEFAULT_GATEWAY_BUNDLE)
        self.assertIsNotNone(gw_file)
        doc, errs = sync_mod.parse_and_validate_bundle(
            sync_mod.read_bundle_bytes(gw_file), str(gw_file)
        )
        self.assertEqual(errs, [])
        self.assertEqual(sync_mod.check_unreachable_host_lists(doc), [])

    def test_check_bundle_against_dead_hosts_rejects_dead_and_passes_repo(self) -> None:
        gw_file = sync_mod.resolve_bundle(sync_mod.DEFAULT_GATEWAY_BUNDLE)
        self.assertIsNotNone(gw_file)
        doc, errs = sync_mod.parse_and_validate_bundle(
            sync_mod.read_bundle_bytes(gw_file), str(gw_file)
        )
        self.assertEqual(errs, [])
        self.assertEqual(sync_mod.check_bundle_against_dead_hosts(doc), [])

        with tempfile.TemporaryDirectory() as tmp:
            dead_path = Path(tmp) / "dead-hosts.json"
            dead_path.write_text(
                json.dumps(
                    {
                        "schema": "connector-dead-hosts/v1",
                        "hosts": ["mcp.dead.example"],
                        "endpoints": ["https://mcp.live.example/404"],
                    }
                ),
                encoding="utf-8",
            )
            bad = copy.deepcopy(doc)
            bad["providers"] = [
                {
                    "app": "dead-app",
                    "id": "vendor-mcp",
                    "kind": "vendor_mcp",
                    "transport": {
                        "kind": "http",
                        "url": "https://mcp.dead.example/mcp",
                    },
                }
            ]
            bad_errs = sync_mod.check_bundle_against_dead_hosts(
                bad, dead_hosts_path=dead_path
            )
            self.assertEqual(len(bad_errs), 1)
            self.assertIn("mcp.dead.example", bad_errs[0])


if __name__ == "__main__":
    unittest.main()
