"""End-to-end tests for six-suite qualification planning, execution, and bootstrap readiness."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import yaml
except ImportError:  # the contracts (3.9) job has no PyYAML
    yaml = None

from deploy.tests.test_update_qualify_assembly import SyntheticExecutor, all_assertions
from deploy.update.manifest import canonical_json
from deploy.update.settings import load_settings
from deploy.update.trust import Verifier
from scripts import build_update_compatibility_proof as proof_builder
from scripts import rehearse_update_compatibility as producer
from scripts import update_rehearsal_milestone as milestones
from scripts import update_rehearsal_qualification as qualification
from scripts import update_rehearsal_shipping as shipping

ROOT = Path(__file__).resolve().parents[2]


class SixSuiteQualificationPlanAndExecTests(unittest.TestCase):
    def _pair_refs(self) -> tuple[str, str]:
        return (
            f"futureagi/standalone:v1.68.0@sha256:{'1' * 64}",
            f"futureagi/standalone:v1.68.1@sha256:{'2' * 64}",
        )

    def test_milestone_plan_plans_all_six_suites_for_qualification(self) -> None:
        source_ref, target_ref = self._pair_refs()
        self.assertIn("qualification", milestones.MILESTONES)

        planned = milestones.plan(
            4200,
            through="qualification",
            source_ref=source_ref,
            target_ref=target_ref,
            platform="linux/amd64",
        )
        self.assertEqual(planned["milestone"], "qualification")
        self.assertEqual(planned["source_image"], source_ref)
        self.assertEqual(planned["target_image"], target_ref)
        self.assertEqual(planned["platform"], "linux/amd64")
        self.assertEqual(
            planned["qualification_suites"],
            {suite: "planned" for suite in producer.SUITES},
        )
        self.assertEqual(len(planned["qualification_suites"]), 6)

        with self.assertRaises(producer.RehearsalError):
            milestones.plan(4200, through="qualification")

    def test_milestone_plans_and_selection_avoid_shipping_executor_unavailable(
        self,
    ) -> None:
        source_ref, target_ref = self._pair_refs()
        args = SimpleNamespace(
            source_ref=source_ref,
            target_ref=target_ref,
            platform="linux/amd64",
            boot_timeout=4200,
            docker_context="colima-fagi-update",
            run_id=99,
        )
        with tempfile.TemporaryDirectory() as tmp:
            plans_dir = Path(tmp) / "plans"
            plans = producer.milestone_plans(milestones, args, plans_dir)

            self.assertEqual(set(plans), set(milestones.MILESTONES))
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
            for bounded in milestones.BOUNDED_MILESTONES:
                self.assertFalse(summary[bounded]["plans_six_suites"])

            dry_milestone = json.loads(
                (plans_dir / "qualification" / "milestone.json").read_bytes()
            )
            self.assertEqual(dry_milestone["status"], "planned")
            self.assertFalse(dry_milestone["eligible"])
            self.assertEqual(
                dry_milestone["qualification_suites"],
                {suite: "planned" for suite in producer.SUITES},
            )

    def test_qualification_init_handles_already_digest_pinned_image_refs(self) -> None:
        executor = SyntheticExecutor()
        target = copy.deepcopy(executor.target)
        executor.row.release.version = executor.row.release.manifest["version"]
        src_comp = executor.row.release.manifest["components"]["standalone"]
        tgt_comp = target["components"]["standalone"]
        src_comp["image"] = f"{src_comp['image']}@{src_comp['digest']}"
        tgt_comp["image"] = f"{tgt_comp['image']}@{tgt_comp['digest']}"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = producer.QualificationSession(
                executor.row,
                target,
                root / "rows",
                run_id=42,
                deadline=10**12,
                registry=producer.load_high_volume_registry(),
            )
            args = SimpleNamespace(
                qualification=session,
                row=executor.row,
                target=target,
                out=root / "milestone-out",
                workspace=root / "workspace",
                docker_context="colima-fagi-update",
                boot_timeout=4200,
                budgets=producer.Budgets(),
                deadline=10**12,
                registry=producer.load_high_volume_registry(),
            )
            args.out.mkdir(mode=0o700)
            args.workspace.mkdir(mode=0o700)
            driver = qualification.QualificationRehearsal(args)
            self.assertEqual(driver.source_image, src_comp["image"])
            self.assertEqual(driver.target_image, tgt_comp["image"])
            self.assertEqual(driver.source_image.count("@sha256:"), 1)
            self.assertEqual(driver.target_image.count("@sha256:"), 1)

            bad_target = copy.deepcopy(target)
            bad_target["components"]["standalone"]["digest"] = "sha256:" + "f" * 64
            args.target = bad_target
            args.out = root / "milestone-out-bad"
            args.out.mkdir(mode=0o700)
            with self.assertRaises(producer.RehearsalError):
                qualification.QualificationRehearsal(args)

    def test_produce_product_executes_all_six_suites_without_shipping_executor_unavailable(
        self,
    ) -> None:
        executor = SyntheticExecutor()
        executed_suites: list[str] = []

        class FakeQualificationDriver:
            def __init__(self, args: SimpleNamespace) -> None:
                self.args = args
                self.cleanup_verified = False
                self._diagnostic_data = {
                    "active_phase": "complete",
                    "phase_timings": [
                        {"phase": suite, "outcome": "passed"}
                        for suite in producer.SUITES
                    ],
                }

            def execute(self) -> None:
                sink = self.args.qualification
                sink.prepare_reference(executor)
                all_assertions(sink)
                executed_suites.extend(
                    suite
                    for suite in producer.SUITES
                    if sink.executed_cases.cases[suite]
                )
                sink.capture(executor)

            def cleanup(self) -> None:
                executor.cleanup_verified = True
                self.cleanup_verified = True

        with (
            tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp,
            mock.patch.object(producer, "_validate_context"),
            mock.patch(
                "scripts.update_rehearsal_resources._native_amd64_actions",
                return_value=True,
            ),
            mock.patch.object(
                qualification, "QualificationRehearsal", FakeQualificationDriver
            ),
        ):
            root = Path(tmp)
            workspace = root / "workspace"
            output = root / "evidence"
            workspace.mkdir(mode=0o700)

            policy = producer.produce(
                executor.target,
                [executor.row],
                workspace,
                output,
                run_id=777,
                docker_context="default",
                purpose="product",
            )

            self.assertEqual(executed_suites, list(producer.SUITES))
            self.assertTrue(policy["compatibility"]["automatic_apply"])
            self.assertFalse((output / "failure.json").exists())
            self.assertFalse((output / "manual.json").exists())
            self.assertTrue((output / "evidence.json").is_file())
            self.assertTrue((output / "policy.json").is_file())

            milestone_doc = json.loads(
                (workspace / "product-milestone-0" / "milestone.json").read_bytes()
            )
            self.assertEqual(milestone_doc["status"], "passed")
            self.assertFalse(milestone_doc["eligible"])
            self.assertEqual(
                milestone_doc["qualification_suites"],
                {suite: "passed" for suite in producer.SUITES},
            )

            verifier = Verifier(load_settings(ROOT, environ={}), host_only=True)
            with mock.patch.object(
                verifier, "verify", return_value=SimpleNamespace(verified=True)
            ):
                proof_raw, manifest_raw = proof_builder.build(
                    executor.target,
                    policy,
                    output,
                    run_id=777,
                    verifier=verifier,
                )
            self.assertTrue(
                json.loads(manifest_raw)["compatibility"]["automatic_apply"]
            )
            self.assertEqual(json.loads(proof_raw)["schema_version"], 2)

    def test_seed_reference_table_seeds_model_hub_row_before_cell(self) -> None:
        ship_driver = object.__new__(shipping.ShippingRehearsal)
        calls: list[tuple[str, int]] = []
        entry = {
            "database": "postgres",
            "app_label": "model_hub",
            "model": "Cell",
            "table": "model_hub_cell",
        }
        with (
            mock.patch.object(
                ship_driver,
                "seed_model_hub_row_reference",
                side_effect=lambda rows: calls.append(("row", rows)),
            ),
            mock.patch.object(
                ship_driver,
                "seed_model_hub_cell_reference",
                side_effect=lambda rows: calls.append(("cell", rows)),
            ),
        ):
            ship_driver.seed_reference_table(entry, 100000)
        self.assertEqual(calls, [("row", 100000), ("cell", 100000)])

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_one_command_production_bootstrap_workflow_and_docs_are_wired(self) -> None:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/release-update-manifest.yml").read_text()
        )
        on_block = workflow.get("on", workflow.get(True))
        dispatch_inputs = on_block["workflow_dispatch"]["inputs"]
        self.assertIn("version", dispatch_inputs)
        self.assertIn("bootstrap", dispatch_inputs)
        self.assertEqual(dispatch_inputs["bootstrap"]["type"], "boolean")
        self.assertIs(dispatch_inputs["bootstrap"]["default"], False)

        readme = (ROOT / "deploy/update/README.md").read_text()
        self.assertIn("gh workflow run release-update-manifest.yml", readme)
        self.assertIn("-f bootstrap=true", readme)
        self.assertIn("./bin/update check", readme)

        proof_wf = (
            ROOT / ".github/workflows/update-compatibility-proof.yml"
        ).read_text()
        self.assertIn("scripts/update_rehearsal_qualification.py", proof_wf)
        self.assertIn("test_update_qualification_*.py", proof_wf)
        self.assertNotIn("Until that plan exists this job refuses.", proof_wf)

    def _run_product_cli(
        self,
        driver_cls,
        executor: SyntheticExecutor,
        *,
        run_id: int = 888,
    ) -> tuple[int, dict[str, bytes], Path]:
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            root = Path(tmp)
            candidate_path = root / "candidate.json"
            candidate_path.write_bytes(canonical_json(executor.target))
            workspace = root / "rehearsal-workspace"
            output = root / "evidence"
            env_patch = {
                "GITHUB_ACTIONS": "true",
                "RUNNER_ARCH": "X64",
                "GITHUB_REPOSITORY": producer.REPOSITORY,
                "GITHUB_RUN_ID": str(run_id),
                "GITHUB_REF": f"refs/tags/{executor.target['version']}",
                "GITHUB_SHA": executor.target["source_sha"],
                "GITHUB_EVENT_NAME": "push",
            }
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch.object(producer, "_validate_context"),
                mock.patch.object(producer.Verifier, "require_host"),
                mock.patch.object(
                    producer, "select_predecessors", return_value=[executor.row]
                ),
                mock.patch(
                    "scripts.update_rehearsal_resources._native_amd64_actions",
                    return_value=True,
                ),
                mock.patch.object(qualification, "QualificationRehearsal", driver_cls),
            ):
                code = producer.main(
                    [
                        "--target",
                        str(candidate_path),
                        "--workspace",
                        str(workspace),
                        "--output",
                        str(output),
                        "--run-id",
                        str(run_id),
                        "--docker-context",
                        "default",
                        "--platform",
                        "linux/amd64",
                        "--purpose",
                        "product",
                        "--startup-timeout-seconds",
                        "4200",
                        "--rehearsal-timeout-seconds",
                        "19800",
                    ]
                )
            # Snapshot outputs before TemporaryDirectory exits.
            out_copy = {
                p.name: p.read_bytes() for p in sorted(output.iterdir()) if p.is_file()
            }
            return code, out_copy, output

    def test_product_cli_emits_passing_evidence_and_packages_proof(self) -> None:
        executor = SyntheticExecutor()
        executed_suites: list[str] = []

        class PassingDriver:
            def __init__(self, args: SimpleNamespace) -> None:
                self.args = args
                self.cleanup_verified = False
                self._diagnostic_data = {
                    "active_phase": "complete",
                    "phase_timings": [
                        {"phase": suite, "outcome": "passed"}
                        for suite in producer.SUITES
                    ],
                }

            def execute(self) -> None:
                sink = self.args.qualification
                sink.prepare_reference(executor)
                all_assertions(sink)
                executed_suites.extend(
                    suite
                    for suite in producer.SUITES
                    if sink.executed_cases.cases[suite]
                )
                sink.capture(executor)

            def cleanup(self) -> None:
                executor.cleanup_verified = True
                self.cleanup_verified = True

        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            root = Path(tmp)
            candidate_path = root / "candidate.json"
            candidate_path.write_bytes(canonical_json(executor.target))
            workspace = root / "rehearsal-workspace"
            output = root / "evidence"
            run_id = 888
            env_patch = {
                "GITHUB_ACTIONS": "true",
                "RUNNER_ARCH": "X64",
                "GITHUB_REPOSITORY": producer.REPOSITORY,
                "GITHUB_RUN_ID": str(run_id),
                "GITHUB_REF": f"refs/tags/{executor.target['version']}",
                "GITHUB_SHA": executor.target["source_sha"],
                "GITHUB_EVENT_NAME": "push",
            }
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch.object(producer, "_validate_context"),
                mock.patch.object(producer.Verifier, "require_host"),
                mock.patch.object(
                    producer, "select_predecessors", return_value=[executor.row]
                ),
                mock.patch(
                    "scripts.update_rehearsal_resources._native_amd64_actions",
                    return_value=True,
                ),
                mock.patch.object(
                    qualification, "QualificationRehearsal", PassingDriver
                ),
            ):
                code = producer.main(
                    [
                        "--target",
                        str(candidate_path),
                        "--workspace",
                        str(workspace),
                        "--output",
                        str(output),
                        "--run-id",
                        str(run_id),
                        "--docker-context",
                        "default",
                        "--platform",
                        "linux/amd64",
                        "--purpose",
                        "product",
                        "--startup-timeout-seconds",
                        "4200",
                        "--rehearsal-timeout-seconds",
                        "19800",
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(executed_suites, list(producer.SUITES))
            self.assertFalse((output / "manual.json").exists())
            self.assertFalse((output / "failure.json").exists())
            self.assertTrue((output / "evidence.json").is_file())
            self.assertTrue((output / "policy.json").is_file())

            evidence_doc = json.loads((output / "evidence.json").read_bytes())
            self.assertEqual(evidence_doc["run_id"], run_id)
            self.assertEqual(len(evidence_doc["rows"]), 1)
            policy_doc = json.loads((output / "policy.json").read_bytes())
            self.assertTrue(policy_doc["compatibility"]["automatic_apply"])

            verifier = Verifier(load_settings(ROOT, environ={}), host_only=True)
            with mock.patch.object(
                verifier, "verify", return_value=SimpleNamespace(verified=True)
            ):
                proof_raw, manifest_raw = proof_builder.build(
                    executor.target,
                    policy_doc,
                    output,
                    run_id=run_id,
                    verifier=verifier,
                )
            self.assertEqual(json.loads(proof_raw)["schema_version"], 2)
            self.assertTrue(
                json.loads(manifest_raw)["compatibility"]["automatic_apply"]
            )

    def test_product_cli_propagates_suite_failure_and_never_emits_evidence(
        self,
    ) -> None:
        executor = SyntheticExecutor()

        class FailingSuiteDriver:
            def __init__(self, args: SimpleNamespace) -> None:
                self.args = args
                self.cleanup_verified = False
                self._diagnostic_data = {
                    "active_phase": "source_assertions",
                    "phase_timings": [],
                }

            def execute(self) -> None:
                sink = self.args.qualification
                sink.prepare_reference(executor)
                layout = producer.topology_profile("standalone", ())
                first_case = min(producer.required_cases(producer.SUITES[0], layout))

                def broken() -> None:
                    raise producer.RehearsalError("synthetic suite assertion failed")

                sink.check(producer.SUITES[0], first_case, broken)

            def cleanup(self) -> None:
                executor.cleanup_verified = True
                self.cleanup_verified = True

        code, files, _ = self._run_product_cli(FailingSuiteDriver, executor, run_id=889)
        self.assertEqual(code, 2)
        self.assertNotIn("evidence.json", files)
        self.assertNotIn("policy.json", files)
        self.assertIn("manual.json", files)
        self.assertIn("failure.json", files)
        self.assertIn("diagnostics.json", files)

        manual = json.loads(files["manual.json"])
        failure = json.loads(files["failure.json"])
        self.assertFalse(manual["eligible"])
        self.assertEqual(manual["reason"], "suite_failed")
        self.assertEqual(failure["reason"], "suite_failed")
        self.assertEqual(failure["suites"][producer.SUITES[0]], "failed")
        self.assertEqual(failure["stage"], "source_assertions")
        self.assertEqual(
            failure["milestone_outcome"]["failure"]["stage"], "source_assertions"
        )

    def test_product_cli_preserves_timeout_reason_and_pre_reference_stage(self) -> None:
        executor = SyntheticExecutor()

        class TimedOutDriver:
            def __init__(self, args: SimpleNamespace) -> None:
                self.args = args
                self.cleanup_verified = False
                self._diagnostic_data = {
                    "active_phase": "install_and_boot_source",
                    "phase_timings": [],
                }

            def execute(self) -> None:
                raise producer.ManualRelease("suite_timed_out")

            def cleanup(self) -> None:
                self.cleanup_verified = True

        code, files, _ = self._run_product_cli(TimedOutDriver, executor, run_id=890)
        self.assertEqual(code, 2)
        self.assertNotIn("evidence.json", files)
        self.assertNotIn("policy.json", files)
        manual = json.loads(files["manual.json"])
        failure = json.loads(files["failure.json"])
        diagnostics = json.loads(files["diagnostics.json"])
        self.assertEqual(manual["reason"], "suite_timed_out")
        self.assertEqual(failure["reason"], "suite_timed_out")
        self.assertEqual(failure["refusal_code"], "suite_timed_out")
        self.assertEqual(failure["stage"], "install_and_boot_source")
        self.assertEqual(
            diagnostics["product"]["milestone_outcome"]["failure"]["stage"],
            "install_and_boot_source",
        )
