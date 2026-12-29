"""release-images.yml builds and publishes only after a full backend run at
the tag SHA (OME-1646): the backend_tests job calls Backend CI with scope
full, every build and publishing job needs it, and nothing bypasses it. Only a
dispatch that builds nothing (bump, docs, update-manifest) skips it, and then
no job that builds an image can run."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / ".github" / "workflows" / "release-images.yml"
BACKEND_CI = ROOT / ".github" / "workflows" / "backend-ci.yml"
HAVE_YAML = importlib.util.find_spec("yaml") is not None  # CI installs PyYAML

GATE = "backend_tests"
# Jobs that run before or beside the gate and publish nothing.
UPSTREAM = {"guard", "approve", GATE}
# The components that build nothing, and the only jobs that accept a gate the
# guard declared not needed for them. Every other job requires its success.
NO_BUILD = {"bump", "docs", "update-manifest"}
ACCEPT_NO_GATE = {
    "release-worker",
    "release-insights-agent",
    "bump-deployment",
    "dispatch-docs",
    "build-digests",
    "update-manifest",
}
PASSED = f"needs.{GATE}.result == 'success'"
PASSED_OR_NOT_NEEDED = (
    f"({PASSED} || (needs.guard.outputs.backend_gate == 'not-needed'"
    f" && needs.{GATE}.result == 'skipped'))"
)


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
        # Only the guard's literal `not-needed` switches the gate off, never on
        # a tag push. An empty or unknown output runs it.
        self.assertEqual(
            gate["if"],
            "github.event_name == 'push'"
            " || needs.guard.outputs.backend_gate != 'not-needed'",
        )
        self.assertEqual(
            self.jobs["guard"]["outputs"]["backend_gate"],
            "${{ steps.v.outputs.backend_gate }}",
        )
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
                    if n == GATE or (GATE in needs(self.jobs[n]) and n not in UPSTREAM)
                ]
                self.assertTrue(
                    any(f"needs.{n}.result == 'success'" in cond for n in gated_needs),
                    cond,
                )

    def test_only_the_no_build_jobs_accept_a_gate_that_was_not_needed(self) -> None:
        for name, job in self.jobs.items():
            if name in UPSTREAM:
                continue
            cond = " ".join(str(job.get("if", "")).split())
            with self.subTest(job=name):
                if name in ACCEPT_NO_GATE:
                    self.assertEqual(cond.count(PASSED_OR_NOT_NEEDED), 1, cond)
                    cond = cond.replace(PASSED_OR_NOT_NEEDED, "")
                else:
                    self.assertNotIn("backend_gate", cond)
                # Whatever else reads the gate requires its success.
                self.assertEqual(cond.count(f"needs.{GATE}."), cond.count(PASSED), cond)

    def test_build_needs_guard_approve_and_gate(self) -> None:
        self.assertEqual(needs(self.jobs["build"]), ["guard", "approve", GATE])

    def test_no_bypass_input(self) -> None:
        inputs = triggers(self.release)["workflow_dispatch"]["inputs"]
        # ee_sha pins the EE commit dispatch-ee sends; allow_stale_ee logs an
        # explicit hotfix override for the EE lockstep check (never bypasses the backend gate).
        self.assertEqual(
            set(inputs),
            {"version", "components", "bootstrap", "ee_sha", "allow_stale_ee"},
        )


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
@unittest.skipUnless(shutil.which("jq"), "jq unavailable")
class ReleaseGateRunTests(unittest.TestCase):
    """The real guard script, then every job's real `if`, for each selection."""

    TAG = "refs/tags/v9.9.9"

    @classmethod
    def setUpClass(cls) -> None:
        cls.jobs = load(RELEASE)["jobs"]
        script = cls.jobs["guard"]["steps"][0]["run"]
        (names,) = re.findall(r'^all="([a-z -]+)"$', script, re.MULTILINE)
        cls.components = names.split()

    def guard(self, event: str, components: str = "") -> dict[str, str]:
        """The guard's outputs, with Docker Hub, git and gh stubbed."""
        script = self.jobs["guard"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            stubs = Path(tmp) / "bin"
            stubs.mkdir()
            for name, answer in {
                "git": "0000\trefs/tags/v9.9.9\n",
                "curl": "404",
            }.items():
                (stubs / name).write_text(f"#!/bin/sh\nprintf '{answer}'\n")
                (stubs / name).chmod(0o755)
            output = Path(tmp) / "output"
            output.touch()
            subprocess.run(
                ["bash", "-c", script],
                env={
                    "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
                    "GITHUB_OUTPUT": str(output),
                    "GITHUB_EVENT_NAME": event,
                    "GITHUB_REF": self.TAG,
                    "GITHUB_REF_NAME": "v9.9.9",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "future-agi/future-agi",
                    "REQUESTED_VERSION": "" if event == "push" else "v9.9.9",
                    "REQUESTED_COMPONENTS": components,
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def run_jobs(
        self, event: str, outputs: dict[str, str], gate: str | None = None
    ) -> dict[str, str]:
        """Each job's result when everything that runs succeeds. `gate` forces
        the gate's result, whatever its own condition says."""
        results: dict[str, str] = {}

        def ancestors(name: str) -> set[str]:
            direct = needs(self.jobs[name])
            return set(direct).union(*(ancestors(n) for n in direct))

        def runs(name: str) -> bool:
            job = self.jobs[name]
            cond = " ".join(str(job.get("if", "true")).split())
            cond = cond.removeprefix("${{").removesuffix("}}").strip()
            # GitHub puts success() in front of a condition with no status function.
            if not re.search(r"\b(always|cancelled|failure|success)\(\)", cond):
                cond = f"success() && ({cond})"
            cond = re.sub(r"needs\.([\w-]+)\.result", r"result('\1')", cond)
            cond = re.sub(r"needs\.guard\.outputs\.(\w+)", r"output('\1')", cond)
            cond = re.sub(r"vars\.\w+", "'set'", cond)
            cond = cond.replace("github.event_name", repr(event))
            cond = re.sub(r"!(?!=)", " not ", cond)
            cond = cond.replace("&&", " and ").replace("||", " or ")

            def result(need: str) -> str:
                self.assertIn(need, needs(job), f"{name} reads a job it does not need")
                return results[need]

            return bool(
                eval(  # noqa: S307 - this repository's own workflow conditions
                    cond.strip(),
                    {"__builtins__": {}},
                    {
                        "true": True,
                        "result": result,
                        "output": lambda key: outputs.get(key, ""),
                        "contains": lambda text, part: part in text,
                        "always": lambda: True,
                        "cancelled": lambda: False,
                        "success": lambda: all(
                            results[n] == "success" for n in needs(job)
                        ),
                        "failure": lambda: any(
                            results[n] == "failure" for n in ancestors(name)
                        ),
                    },
                )
            )

        def visit(name: str) -> None:
            if name in results:
                return
            for need in needs(self.jobs[name]):
                visit(need)
            if name == GATE and gate is not None:
                results[name] = gate
            else:
                results[name] = "success" if runs(name) else "skipped"

        for name in self.jobs:
            visit(name)
        return results

    def ran(self, *args, **kwargs) -> set[str]:
        results = self.run_jobs(*args, **kwargs)
        return {name for name, result in results.items() if result == "success"}

    def test_a_dispatch_that_builds_nothing_skips_the_gate_and_every_build(
        self,
    ) -> None:
        manifest = {"build-digests", "update-manifest"}
        for components, expected in {
            "": {"release-worker", "release-insights-agent", "bump-deployment"},
            "bump": {"release-worker", "release-insights-agent", "bump-deployment"},
            "docs": {"dispatch-docs"},
            "update-manifest": manifest,
            "docs, update-manifest": manifest | {"dispatch-docs"},
            "update-manifest,docs": manifest | {"dispatch-docs"},
        }.items():
            with self.subTest(components=components):
                outputs = self.guard("workflow_dispatch", components)
                self.assertEqual(outputs["backend_gate"], "not-needed")
                self.assertEqual(
                    self.ran("workflow_dispatch", outputs),
                    {"guard", "approve"} | expected,
                )

    def test_a_tag_push_and_every_other_dispatch_run_the_gate(self) -> None:
        selections = [("push", "")]
        for component in self.components:
            if component in NO_BUILD:
                continue
            selections.append(("workflow_dispatch", component))
            # One component that builds is enough, wherever it is listed.
            selections.append(("workflow_dispatch", f"docs,{component}"))
            selections.append(("workflow_dispatch", f"{component},update-manifest"))
        self.assertEqual(
            len(selections), 1 + 3 * (len(self.components) - len(NO_BUILD))
        )
        for event, components in selections:
            with self.subTest(event=event, components=components):
                outputs = self.guard(event, components)
                self.assertEqual(outputs["backend_gate"], "required")
                ran = self.ran(event, outputs)
                self.assertIn(GATE, ran)
                self.assertGreater(ran, UPSTREAM)
                # A gate that did not pass stops everything, a skipped one too.
                for result in ("failure", "cancelled", "skipped"):
                    self.assertEqual(
                        self.ran(event, outputs, gate=result),
                        {"guard", "approve"},
                        result,
                    )

    def test_a_missing_or_wrong_guard_output_never_opens_a_build(self) -> None:
        everything = json.dumps(self.components, separators=(",", ":"))
        for event in ("push", "workflow_dispatch"):
            # No output: the gate runs.
            self.assertIn(GATE, self.ran(event, {"components": everything}))
            # Even if the guard wrongly said `not-needed` for every component,
            # a gate that did not run reaches no job that builds an image.
            wrong = {"components": everything, "backend_gate": "not-needed"}
            with self.subTest(event=event):
                self.assertLessEqual(
                    self.ran(event, wrong, gate="skipped"),
                    {"guard", "approve"} | ACCEPT_NO_GATE,
                )
        self.assertIn(GATE, self.ran("push", wrong))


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
        self.assertIn(
            "full", self.on["workflow_dispatch"]["inputs"]["scope"]["options"]
        )

    def test_scope_reaches_the_planner(self) -> None:
        steps = self.ci["jobs"]["changes"]["steps"]
        (filt,) = [s for s in steps if s.get("id") == "filter"]
        self.assertEqual(
            filt["env"]["CI_FORCE_SCOPE"],
            "${{ inputs.scope == 'full' && 'full' || '' }}",
        )

    def test_full_scope_uploads_the_per_sha_certification(self) -> None:
        job = self.ci["jobs"]["certification"]
        self.assertIn("inputs.scope == 'full'", job["if"])
        self.assertIn("backend-tests", needs(job))
        uploads = [
            s for s in job["steps"] if "upload-artifact" in str(s.get("uses", ""))
        ]
        self.assertEqual(
            [s["with"]["name"] for s in uploads],
            ["backend-certification-${{ github.sha }}"],
        )
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        self.assertIn(".github/scripts/backend_certification.py", runs)
        self.assertIn("needs.backend-tests.result", str(job["steps"]))


if __name__ == "__main__":
    unittest.main()
