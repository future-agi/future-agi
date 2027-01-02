"""Fail-closed release promotion gate and six-suite qualification handoff tests."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.tests.test_update_compatibility import default_v2
from deploy.tests.test_update_qualify_assembly import SyntheticExecutor, all_assertions
from deploy.tests.test_update_release_static import load as load_yaml
from deploy.update.compatibility import PROOF_ASSET
from deploy.update.manifest import (
    BUNDLE_ASSET,
    MANIFEST_ASSET,
    canonical_json,
    parse_image_ref,
)
from deploy.update.settings import load_settings
from deploy.update.trust import Verification, Verifier
from scripts import build_update_compatibility_proof as packager
from scripts import rehearse_update_compatibility as producer
from scripts import update_rehearsal_milestone as milestones
from scripts import update_rehearsal_qualification as qualification
from scripts import verify_release_update_manifest as gate

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _cosign_bin() -> str | None:
    return shutil.which("cosign")


def _sign_with_ephemeral_cosign(
    directory: Path, manifest_path: Path
) -> tuple[Path, Path]:
    cosign = _cosign_bin()
    assert cosign is not None
    env = {**os.environ, "COSIGN_PASSWORD": ""}
    key_prefix = directory / "ephemeral"
    gen = subprocess.run(
        [cosign, "generate-key-pair", "--output-key-prefix", str(key_prefix)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr
    bundle_path = directory / BUNDLE_ASSET
    sign = subprocess.run(
        [
            cosign,
            "sign-blob",
            "--yes",
            "--use-signing-config=false",
            "--tlog-upload=false",
            "--key",
            str(directory / "ephemeral.key"),
            "--bundle",
            str(bundle_path),
            str(manifest_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert sign.returncode == 0, sign.stderr
    return directory / "ephemeral.pub", bundle_path


def _release_metadata(
    version: str,
    asset_names: list[str],
    *,
    is_draft: bool = False,
    is_prerelease: bool = False,
) -> dict:
    return {
        "tagName": version,
        "isDraft": is_draft,
        "isPrerelease": is_prerelease,
        "assets": [{"name": name} for name in asset_names],
    }


def _fake_verifier(verified: bool = True, error: str = "") -> Verifier:
    verifier = mock.Mock(spec=Verifier)
    verifier.verify.return_value = Verification(
        verified=verified,
        method="keyless",
        signer="https://github.com/future-agi/future-agi/.github/workflows/release-update-manifest.yml@refs/tags/v1.69.0",
        issuer="https://token.actions.githubusercontent.com",
        error=error,
    )
    return verifier


class PromotionGateVerificationTests(unittest.TestCase):
    def _write_bootstrap_release(
        self, directory: Path, version: str = "v1.69.0", *, channel: str = "stable"
    ) -> dict:
        manifest = default_v2(version=version)
        manifest["channel"] = channel
        (directory / MANIFEST_ASSET).write_bytes(canonical_json(manifest))
        (directory / BUNDLE_ASSET).write_bytes(
            b'{"mediaType":"application/vnd.dev.sigstore.bundle+json"}\n'
        )
        return manifest

    def test_refuses_invalid_version_repository_and_sha(self) -> None:
        with self.assertRaises(gate.PromotionGateError) as exc:
            gate.verify_release_manifest("not-a-version")
        self.assertEqual(exc.exception.code, "invalid_version")

        with self.assertRaises(gate.PromotionGateError) as exc:
            gate.verify_release_manifest("v1.69.0", repository="evil/future-agi")
        self.assertEqual(exc.exception.code, "noncanonical_repository")

        with self.assertRaises(gate.PromotionGateError) as exc:
            gate.verify_release_manifest("v1.69.0", expected_sha="not-a-sha")
        self.assertEqual(exc.exception.code, "invalid_expected_sha")

    def test_refuses_draft_prerelease_mismatch_and_missing_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            self._write_bootstrap_release(assets)

            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.69.0",
                    release_metadata=_release_metadata(
                        "v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET], is_draft=True
                    ),
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "release_is_draft")

            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.69.0",
                    release_metadata=_release_metadata(
                        "v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET], is_prerelease=True
                    ),
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "release_prerelease_mismatch")

            for partial in ([], [MANIFEST_ASSET], [BUNDLE_ASSET]):
                with self.subTest(assets=partial):
                    with self.assertRaises(gate.PromotionGateError) as exc:
                        gate.verify_release_manifest(
                            "v1.69.0",
                            release_metadata=_release_metadata("v1.69.0", partial),
                            assets_dir=assets,
                            verifier=_fake_verifier(),
                        )
                    self.assertEqual(
                        exc.exception.code, "missing_signed_manifest_assets"
                    )

    def test_refuses_manifest_version_channel_sha_and_signature_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            manifest = self._write_bootstrap_release(assets, version="v1.69.0")
            meta = _release_metadata("v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET])

            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.69.0",
                    expected_sha="f" * 40,
                    release_metadata=meta,
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "manifest_sha_mismatch")

            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.69.0",
                    expected_sha=manifest["source_sha"],
                    release_metadata=meta,
                    assets_dir=assets,
                    verifier=_fake_verifier(verified=False, error="bad signature"),
                )
            self.assertEqual(exc.exception.code, "signature_verification_failed")

            # Version inside manifest differs from release tag.
            meta_other = _release_metadata("v1.70.0", [MANIFEST_ASSET, BUNDLE_ASSET])
            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.70.0",
                    release_metadata=meta_other,
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "manifest_version_mismatch")

    def test_refuses_symlinked_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            real_manifest = root / "real.json"
            real_manifest.write_bytes(canonical_json(default_v2(version="v1.69.0")))
            (assets / MANIFEST_ASSET).symlink_to(real_manifest)
            (assets / BUNDLE_ASSET).write_bytes(b"{}\n")
            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    "v1.69.0",
                    release_metadata=_release_metadata(
                        "v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET]
                    ),
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "asset_symlink_refused")

    def test_bootstrap_manifest_verifies_without_proof_asset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            manifest = self._write_bootstrap_release(assets, version="v1.69.0")
            meta = _release_metadata("v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET])
            receipt = gate.verify_release_manifest(
                "v1.69.0",
                expected_sha=manifest["source_sha"],
                release_metadata=meta,
                assets_dir=assets,
                verifier=_fake_verifier(),
            )
            self.assertTrue(receipt["verified"])
            self.assertEqual(receipt["version"], "v1.69.0")
            self.assertFalse(receipt["automatic_apply"])
            self.assertFalse(receipt["proof_verified"])
            self.assertIsNone(receipt["proof_sha256"])

    def test_real_cosign_verifies_signed_bootstrap_and_refuses_tampering_via_cli(
        self,
    ) -> None:
        if _cosign_bin() is None:
            self.skipTest("cosign not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir(mode=0o700)
            manifest = default_v2(version="v1.69.0")
            manifest_path = assets / MANIFEST_ASSET
            manifest_path.write_bytes(canonical_json(manifest))
            pub_key, _ = _sign_with_ephemeral_cosign(assets, manifest_path)
            meta_path = root / "release.json"
            meta_path.write_text(
                json.dumps(
                    _release_metadata("v1.69.0", [MANIFEST_ASSET, BUNDLE_ASSET])
                ),
                encoding="utf-8",
            )

            passed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "scripts" / "verify_release_update_manifest.py"),
                    "--version",
                    "v1.69.0",
                    "--expected-sha",
                    manifest["source_sha"],
                    "--release-json",
                    str(meta_path),
                    "--assets-dir",
                    str(assets),
                    "--public-key",
                    str(pub_key),
                    "--offline",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(passed.returncode, 0, passed.stderr)
            receipt = json.loads(passed.stdout)
            self.assertTrue(receipt["verified"])
            self.assertEqual(
                receipt["manifest_sha256"],
                hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            )

            # Tamper with one manifest field after signing: must fail closed (rc 2).
            tampered = copy.deepcopy(manifest)
            tampered["source_sha"] = "f" * 40
            manifest_path.write_bytes(canonical_json(tampered))
            failed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "scripts" / "verify_release_update_manifest.py"),
                    "--version",
                    "v1.69.0",
                    "--release-json",
                    str(meta_path),
                    "--assets-dir",
                    str(assets),
                    "--public-key",
                    str(pub_key),
                    "--offline",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(failed.returncode, 2)
            error_payload = json.loads(failed.stderr)
            self.assertFalse(error_payload["verified"])
            self.assertEqual(error_payload["code"], "signature_verification_failed")

    def test_certified_release_requires_and_verifies_compatibility_proof(self) -> None:
        executor = SyntheticExecutor()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence_dir = root / "evidence"

            def run_milestone(name: str, args: SimpleNamespace) -> int:
                if args.dry_run:
                    args.out.mkdir(parents=True)
                    (args.out / "job-plan.json").write_bytes(
                        canonical_json(
                            {
                                "milestone": name,
                                "source_image": args.source_ref,
                                "target_image": args.target_ref,
                                "platform": args.platform,
                                "qualification_suites": producer.SIX_SUITES_PLANNED,
                            }
                        )
                    )
                    return 0
                args.qualification.prepare_reference(executor)
                all_assertions(args.qualification)
                args.qualification.capture(executor)
                executor.cleanup_verified = True
                return 0

            fake_module = SimpleNamespace(
                MILESTONES=("qualification",), run_milestone=run_milestone
            )
            with (
                mock.patch.object(producer, "_validate_context"),
                mock.patch.object(producer, "milestone_api", return_value=fake_module),
            ):
                work_dir = root / "work"
                work_dir.mkdir(mode=0o700)
                producer.produce(
                    executor.target, [executor.row], work_dir, evidence_dir, run_id=99
                )

            verifier = Verifier(load_settings(root, environ={}), host_only=True)
            with mock.patch.object(
                verifier, "verify", return_value=Verification(True, method="keyless")
            ):
                proof_bytes, manifest_bytes = packager.build(
                    executor.target,
                    json.loads((evidence_dir / "policy.json").read_bytes()),
                    evidence_dir,
                    run_id=99,
                    verifier=verifier,
                )

            assets = root / "release-assets"
            assets.mkdir(mode=0o700)
            (assets / MANIFEST_ASSET).write_bytes(manifest_bytes)
            (assets / BUNDLE_ASSET).write_bytes(b"{}\n")
            (assets / PROOF_ASSET).write_bytes(proof_bytes)
            version = executor.target["version"]

            # Missing proof asset on a certified release must fail closed.
            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    version,
                    release_metadata=_release_metadata(
                        version, [MANIFEST_ASSET, BUNDLE_ASSET]
                    ),
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "missing_compatibility_proof_asset")

            # Valid proof asset passes and reports proof_verified=True.
            receipt = gate.verify_release_manifest(
                version,
                expected_sha=executor.target["source_sha"],
                release_metadata=_release_metadata(
                    version, [MANIFEST_ASSET, BUNDLE_ASSET, PROOF_ASSET]
                ),
                assets_dir=assets,
                verifier=_fake_verifier(),
            )
            self.assertTrue(receipt["verified"])
            self.assertTrue(receipt["automatic_apply"])
            self.assertTrue(receipt["proof_verified"])
            self.assertEqual(
                receipt["proof_sha256"], hashlib.sha256(proof_bytes).hexdigest()
            )

            # Tampered proof asset fails closed.
            (assets / PROOF_ASSET).write_bytes(b'{"tampered":true}\n')
            with self.assertRaises(gate.PromotionGateError) as exc:
                gate.verify_release_manifest(
                    version,
                    release_metadata=_release_metadata(
                        version, [MANIFEST_ASSET, BUNDLE_ASSET, PROOF_ASSET]
                    ),
                    assets_dir=assets,
                    verifier=_fake_verifier(),
                )
            self.assertEqual(exc.exception.code, "compatibility_proof_invalid")


class BootstrapPredecessorQualificationHandoffTests(unittest.TestCase):
    def test_bootstrap_signed_predecessor_flows_through_six_suite_qualification(
        self,
    ) -> None:
        executor = SyntheticExecutor()
        # Simulate a bootstrap (uncertified/manual) signed predecessor release:
        # automatic_apply=False, validation=None, release_proof=None.
        bootstrap_manifest = default_v2(
            version=executor.row.release.manifest["version"]
        )
        bootstrap_manifest["source_sha"] = executor.row.release.manifest["source_sha"]
        bootstrap_manifest["deployment"] = copy.deepcopy(
            executor.row.release.manifest["deployment"]
        )
        bootstrap_manifest["components"] = copy.deepcopy(
            executor.row.release.manifest["components"]
        )
        bootstrap_manifest["compatibility"]["automatic_apply"] = False
        bootstrap_manifest["compatibility"]["validation"] = None
        bootstrap_raw = canonical_json(bootstrap_manifest)
        bootstrap_release = SimpleNamespace(
            version=bootstrap_manifest["version"],
            manifest=bootstrap_manifest,
            raw_manifest=bootstrap_raw,
            raw_bundle=b'{"bootstrap":true}\n',
            release_proof=None,
            proof_reason_codes=(),
        )
        discovery = mock.Mock()
        discovery._begin.return_value = time.monotonic() + 60
        discovery._records.return_value = [
            {
                "tag_name": bootstrap_manifest["version"],
                "draft": False,
                "prerelease": False,
                "assets": [{"name": MANIFEST_ASSET}, {"name": BUNDLE_ASSET}],
            }
        ]
        discovery.refresh.return_value = SimpleNamespace(
            complete=True, candidate=bootstrap_release
        )

        rows = producer.select_predecessors(
            executor.target, discovery, platform="linux/amd64"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].release.version, bootstrap_manifest["version"])
        self.assertEqual(rows[0].layout_source_sha, bootstrap_manifest["source_sha"])
        self.assertEqual(rows[0].dependencies, ())

        # Verify the real MILESTONES registry plans all six suites for this exact pair.
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            root = Path(tmp)
            source_component = bootstrap_manifest["components"]["standalone"]
            target_component = executor.target["components"]["standalone"]
            source_ref = source_component["image"] + "@" + source_component["digest"]
            target_ref = target_component["image"] + "@" + target_component["digest"]
            args = SimpleNamespace(
                source_ref=source_ref,
                target_ref=target_ref,
                platform="linux/amd64",
                deployment_dir=None,
                reference_scale="registered-100k",
                boot_timeout=4200,
                docker_context="default",
                run_id=101,
            )
            plans = producer.milestone_plans(milestones, args, root / "plans")
            selected, reason, summary = producer.select_qualification_milestone(
                plans,
                source_ref=source_ref,
                target_ref=target_ref,
                platform="linux/amd64",
            )
            self.assertEqual(selected, "qualification")
            self.assertIsNone(reason)
            self.assertTrue(summary["qualification"]["plans_six_suites"])
            self.assertTrue(summary["qualification"]["pins_requested_pair"])

    def test_qualification_rehearsal_normalizes_already_digest_pinned_images(
        self,
    ) -> None:
        fixture = SyntheticExecutor()
        pinned_source = copy.deepcopy(fixture.row.release.manifest)
        s_comp = pinned_source["components"]["standalone"]
        s_comp["image"] = s_comp["image"] + "@" + s_comp["digest"]
        pinned_target = copy.deepcopy(fixture.target)
        t_comp = pinned_target["components"]["standalone"]
        t_comp["image"] = t_comp["image"] + "@" + t_comp["digest"]

        release = SimpleNamespace(
            **{
                **vars(fixture.row.release),
                "manifest": pinned_source,
                "version": pinned_source["version"],
            }
        )
        row = replace(fixture.row, release=release)
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            out = Path(tmp) / "out"
            out.mkdir(mode=0o700)
            args = SimpleNamespace(
                out=out,
                docker_context="default",
                boot_timeout=4200,
                budgets=producer.Budgets(),
                row=row,
                target=pinned_target,
                registry=producer.load_high_volume_registry(),
                qualification=None,
                deadline=time.monotonic() + 19800,
            )
            driver = qualification.QualificationRehearsal(args)
            self.assertEqual(driver.source_image, s_comp["image"])
            self.assertEqual(driver.target_image, t_comp["image"])
            self.assertEqual(
                parse_image_ref(driver.source_image).digest, s_comp["digest"]
            )
            self.assertEqual(
                parse_image_ref(driver.target_image).digest, t_comp["digest"]
            )

            # Mismatched embedded digest must fail closed.
            bad_target = copy.deepcopy(pinned_target)
            bad_target["components"]["standalone"]["image"] = (
                fixture.target["components"]["standalone"]["image"]
                + "@sha256:"
                + "0" * 64
            )
            bad_out = Path(tmp) / "bad-out"
            bad_out.mkdir(mode=0o700)
            bad_args = SimpleNamespace(
                **{**vars(args), "out": bad_out, "target": bad_target}
            )
            with self.assertRaisesRegex(
                producer.RehearsalError, "manifest component digest mismatch"
            ):
                qualification.QualificationRehearsal(bad_args)


class ReleasePromotionWorkflowWiringTests(unittest.TestCase):
    def test_release_images_gates_bump_and_docs_promotion_on_verified_manifest(
        self,
    ) -> None:
        doc = load_yaml(WORKFLOWS / "release-images.yml")
        jobs = doc["jobs"]

        bump = jobs["bump-deployment"]
        bump_needs = (
            bump["needs"] if isinstance(bump["needs"], list) else [bump["needs"]]
        )
        self.assertIn("update-manifest", bump_needs)
        bump_if = " ".join(str(bump["if"]).split())
        self.assertIn("needs.update-manifest.result == 'success'", bump_if)
        self.assertIn(
            "!contains(needs.guard.outputs.components, '\"update-manifest\"')",
            bump_if,
        )
        self.assertIn("needs.update-manifest.result == 'skipped'", bump_if)
        self.assertNotIn("continue-on-error", bump)

        bump_steps = bump["steps"]
        verify_idx = next(
            i
            for i, s in enumerate(bump_steps)
            if s.get("name") == "Verify signed update manifest before promotion"
        )
        open_pr_idx = next(
            i for i, s in enumerate(bump_steps) if s.get("name") == "Open bump PR"
        )
        self.assertLess(verify_idx, open_pr_idx)
        self.assertIn(
            "verify_release_update_manifest.py", bump_steps[verify_idx]["run"]
        )
        self.assertNotIn("continue-on-error", bump_steps[verify_idx])

        docs = jobs["dispatch-docs"]
        docs_needs = (
            docs["needs"] if isinstance(docs["needs"], list) else [docs["needs"]]
        )
        self.assertIn("update-manifest", docs_needs)
        docs_steps = docs["steps"]
        docs_verify_idx = next(
            i
            for i, s in enumerate(docs_steps)
            if s.get("name") == "Verify signed update manifest before promotion"
        )
        docs_dispatch_idx = next(
            i
            for i, s in enumerate(docs_steps)
            if s.get("name") == "Dispatch platform-release to docs"
        )
        self.assertLess(docs_verify_idx, docs_dispatch_idx)
        self.assertIn(
            "verify_release_update_manifest.py", docs_steps[docs_verify_idx]["run"]
        )
        self.assertNotIn("continue-on-error", docs)
        self.assertNotIn("continue-on-error", docs_steps[docs_verify_idx])

    def test_bump_deployment_if_never_bypasses_failed_update_manifest_on_dispatch(
        self,
    ) -> None:
        doc = load_yaml(WORKFLOWS / "release-images.yml")
        expr = " ".join(str(doc["jobs"]["bump-deployment"]["if"]).split())

        def eval_bump_if(
            *,
            event_name: str,
            components: str,
            update_manifest: str,
            dispatch_ee: str = "success",
            simulation_runner: str = "success",
            backend_tests: str = "success",
            backend_gate: str = "required",
        ) -> bool:
            python_expr = (
                expr.replace("always()", "True")
                .replace("needs.guard.result", "'success'")
                .replace("needs.backend_tests.result", repr(backend_tests))
                .replace("needs.guard.outputs.backend_gate", repr(backend_gate))
                .replace("needs.release-worker.result", "'success'")
                .replace("needs.update-manifest.result", repr(update_manifest))
                .replace("needs.dispatch-ee.result", repr(dispatch_ee))
                .replace("needs.simulation-runner.result", repr(simulation_runner))
                .replace("github.event_name", repr(event_name))
                .replace(
                    "!contains(needs.guard.outputs.components, '\"update-manifest\"')",
                    repr('"update-manifest"' not in components),
                )
                .replace("&&", " and ")
                .replace("||", " or ")
            )
            return bool(eval(python_expr, {"__builtins__": {}}, {}))

        # Tag push requires update-manifest == success.
        self.assertTrue(
            eval_bump_if(
                event_name="push",
                components='["bump","update-manifest"]',
                update_manifest="success",
            )
        )
        for bad in ("failure", "cancelled", "skipped"):
            self.assertFalse(
                eval_bump_if(
                    event_name="push",
                    components='["bump","update-manifest"]',
                    update_manifest=bad,
                ),
                f"push with update-manifest={bad} must be blocked",
            )

        # workflow_dispatch selecting update-manifest MUST fail closed on failure/cancel/skip.
        for bad in ("failure", "cancelled", "skipped"):
            self.assertFalse(
                eval_bump_if(
                    event_name="workflow_dispatch",
                    components='["bump","update-manifest"]',
                    update_manifest=bad,
                ),
                f"workflow_dispatch with update-manifest={bad} must be blocked",
            )
        self.assertTrue(
            eval_bump_if(
                event_name="workflow_dispatch",
                components='["bump","update-manifest"]',
                update_manifest="success",
            )
        )

        # The bump-only dispatch builds nothing, so the guard says the backend
        # suite is not needed. Its skip counts only together with that.
        for backend_gate, backend_tests, allowed in (
            ("not-needed", "skipped", True),
            ("not-needed", "failure", False),
            ("not-needed", "cancelled", False),
            ("required", "skipped", False),
            ("", "skipped", False),
        ):
            self.assertIs(
                eval_bump_if(
                    event_name="workflow_dispatch",
                    components='["bump"]',
                    update_manifest="skipped",
                    dispatch_ee="skipped",
                    simulation_runner="skipped",
                    backend_tests=backend_tests,
                    backend_gate=backend_gate,
                ),
                allowed,
                f"backend_gate={backend_gate} backend_tests={backend_tests}",
            )

        # Single-component workflow_dispatch (components=bump only, update-manifest skipped)
        # is allowed into the job where verify_release_update_manifest.py gates promotion.
        self.assertTrue(
            eval_bump_if(
                event_name="workflow_dispatch",
                components='["bump"]',
                update_manifest="skipped",
                dispatch_ee="skipped",
                simulation_runner="skipped",
            )
        )
        self.assertFalse(
            eval_bump_if(
                event_name="workflow_dispatch",
                components='["bump"]',
                update_manifest="failure",
                dispatch_ee="skipped",
                simulation_runner="skipped",
            )
        )

    def test_release_update_manifest_verifies_live_assets_after_upload(self) -> None:
        doc = load_yaml(WORKFLOWS / "release-update-manifest.yml")
        steps = doc["jobs"]["publish"]["steps"]
        upload_idx = next(
            i
            for i, s in enumerate(steps)
            if "gh release upload" in str(s.get("run", ""))
        )
        verify_idx = next(
            i
            for i, s in enumerate(steps)
            if s.get("name") == "Verify published release manifest assets"
        )
        self.assertLess(upload_idx, verify_idx)
        self.assertIn("verify_release_update_manifest.py", steps[verify_idx]["run"])
        self.assertIn("--expected-sha", steps[verify_idx]["run"])
        self.assertNotIn("continue-on-error", steps[verify_idx])

    def test_update_compatibility_proof_runs_qualification_and_promotion_contracts(
        self,
    ) -> None:
        doc = load_yaml(WORKFLOWS / "update-compatibility-proof.yml")
        paths = doc["on"]["pull_request"]["paths"]
        for required_path in (
            "scripts/update_rehearsal_qualification.py",
            "scripts/update_rehearsal_resources.py",
            "scripts/update_rehearsal_spool.py",
            "scripts/verify_release_update_manifest.py",
            "deploy/tests/test_update_qualification_*.py",
            "deploy/tests/test_update_promotion_gate.py",
        ):
            self.assertIn(required_path, paths)

        contracts_run = "\n".join(
            str(s.get("run", "")) for s in doc["jobs"]["contracts"]["steps"]
        )
        self.assertIn("test_update_qualification_*.py", contracts_run)
        self.assertIn("test_update_promotion_gate.py", contracts_run)


if __name__ == "__main__":
    unittest.main()
