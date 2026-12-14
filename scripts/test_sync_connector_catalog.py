#!/usr/bin/env python3
"""Unit and parity tests for scripts/sync-connector-catalog.py."""

from __future__ import annotations

import copy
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
        ok, msgs = sync_mod.check_parity(
            sync_mod.DEFAULT_GATEWAY_BUNDLE,
            sync_mod.DEFAULT_DJANGO_BUNDLE,
        )
        self.assertTrue(ok, msgs)

    def test_bundle_validation_refuses_fixed_selfhosted_and_test_rest_origins(
        self,
    ) -> None:
        for app_id, origin, want in (
            ("jenkins", "https://ci.jenkins.io", "ci.jenkins.io"),
            ("discourse", "https://meta.discourse.org", "meta.discourse.org"),
            ("coder-workspaces", "https://dev.coder.com", "dev.coder.com"),
            ("forgejo", "https://codeberg.org", "codeberg.org"),
            ("worldpay", "https://try.access.worldpay.com", "try.access.worldpay.com"),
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


if __name__ == "__main__":
    unittest.main()
