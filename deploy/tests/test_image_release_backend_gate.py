"""release-images.yml builds and publishes only after a full backend run at
the tag SHA (OME-1646): the backend_tests job calls Backend CI with scope
full, every build and publishing job needs it, and nothing bypasses it."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / ".github" / "workflows" / "release-images.yml"
BACKEND_CI = ROOT / ".github" / "workflows" / "backend-ci.yml"
HAVE_YAML = importlib.util.find_spec("yaml") is not None  # CI installs PyYAML

GATE = "backend_tests"
# Jobs that run before or beside the gate and publish nothing.
UPSTREAM = {"guard", "approve", GATE}


def load(path: Path) -> dict:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def needs(job: dict) -> list[str]:
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else list(value)


def triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as True.
    return workflow.get("on", workflow.get(True))


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class ReleaseBackendGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.release = load(RELEASE)
        self.jobs = self.release["jobs"]

    def ancestors(self, name: str) -> set[str]:
        seen: set[str] = set()
        stack = needs(self.jobs[name])
        while stack:
            job = stack.pop()
            if job not in seen:
                seen.add(job)
                stack.extend(needs(self.jobs[job]))
        return seen

    def test_gate_calls_backend_ci_with_full_scope(self) -> None:
        gate = self.jobs[GATE]
        self.assertEqual(gate["uses"], "./.github/workflows/backend-ci.yml")
        # The called jobs are listed as "<caller job> / <job>": the terminal
        # inventory check finds the shard jobs by this prefix.
        self.assertNotIn("name", gate)
        self.assertEqual(
            gate.get("with"), {"scope": "full", "job_prefix": f"{GATE} / "}
        )
        self.assertEqual(needs(gate), ["guard", "approve"])
        # Nothing can switch the gate off.
        self.assertNotIn("if", gate)
        self.assertNotIn("continue-on-error", gate)

    def test_every_build_and_publishing_job_needs_the_gate(self) -> None:
        for name, job in self.jobs.items():
            if name in UPSTREAM:
                continue
            with self.subTest(job=name):
                self.assertIn(GATE, self.ancestors(name))
                if "approve" in needs(job):
                    self.assertIn(GATE, needs(job))

    def test_status_overriding_conditions_require_the_gate(self) -> None:
        # always() / !cancelled() would otherwise run past a red gate.
        for name, job in self.jobs.items():
            if name in UPSTREAM:
                continue
            cond = str(job.get("if", ""))
            if "always()" not in cond and "!cancelled()" not in cond:
                continue
            with self.subTest(job=name):
                # The gate itself, or a need that must succeed and that
                # requires the gate (it skips when the gate did not pass).
                gated_needs = [
                    n
                    for n in needs(job)
                    if n == GATE
                    or (GATE in needs(self.jobs[n]) and n not in UPSTREAM)
                ]
                self.assertTrue(
                    any(f"needs.{n}.result == 'success'" in cond for n in gated_needs),
                    cond,
                )

    def test_build_needs_guard_approve_and_gate(self) -> None:
        self.assertEqual(needs(self.jobs["build"]), ["guard", "approve", GATE])

    def test_no_bypass_input(self) -> None:
        inputs = triggers(self.release)["workflow_dispatch"]["inputs"]
        # ee_sha only pins the EE commit dispatch-ee sends, after the gate.
        self.assertEqual(set(inputs), {"version", "components", "bootstrap", "ee_sha"})


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class BackendCiFullScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ci = load(BACKEND_CI)
        self.on = triggers(self.ci)

    def test_triggers_and_required_check_are_unchanged(self) -> None:
        self.assertEqual(
            set(self.on), {"pull_request", "push", "workflow_call", "workflow_dispatch"}
        )
        self.assertEqual(self.ci["jobs"]["backend-tests"]["name"], "Backend Tests Pass")
        self.assertEqual(list(self.ci["jobs"])[-1], "backend-tests")

    def test_scope_input_on_both_entry_points(self) -> None:
        self.assertEqual(self.on["workflow_call"]["inputs"]["scope"]["default"], "")
        self.assertIn("full", self.on["workflow_dispatch"]["inputs"]["scope"]["options"])

    def test_scope_reaches_the_planner(self) -> None:
        steps = self.ci["jobs"]["changes"]["steps"]
        (filt,) = [s for s in steps if s.get("id") == "filter"]
        self.assertEqual(
            filt["env"]["CI_FORCE_SCOPE"], "${{ inputs.scope == 'full' && 'full' || '' }}"
        )

    def test_full_scope_uploads_the_per_sha_certification(self) -> None:
        job = self.ci["jobs"]["certification"]
        self.assertIn("inputs.scope == 'full'", job["if"])
        self.assertIn("backend-tests", needs(job))
        uploads = [s for s in job["steps"] if "upload-artifact" in str(s.get("uses", ""))]
        self.assertEqual(
            [s["with"]["name"] for s in uploads], ["backend-certification-${{ github.sha }}"]
        )
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        self.assertIn(".github/scripts/backend_certification.py", runs)
        self.assertIn("needs.backend-tests.result", str(job["steps"]))


if __name__ == "__main__":
    unittest.main()
