"""Exercise complete Git object diffs and the immutable policy loader offline."""

import ast
import contextlib
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent.parent
scope = runpy.run_path(str(SCRIPTS / "ci_scope.py"))
plan = scope["plan"]
ACCEPTANCE = "deploy/tests/update_e2e/acceptance.py"
GIT = shutil.which("git")


def group_plan(*args, **kwargs):
    """plan() with the merge-group narrowing switched on (MERGE_GROUP_SCOPE)."""
    return plan(*args, group_scope=True, **kwargs)


def rehearsal(path):
    """(tooling, built) for one changed path."""
    return scope["rehearsal_inputs"]({path.encode()})


def rehearsal_modules():
    """Every repository file the acceptance driver imports, directly or not."""
    seen = set()
    queue = [ACCEPTANCE]
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        for node in ast.walk(ast.parse((ROOT / path).read_text())):
            if isinstance(node, ast.Import):
                found = [(alias.name, []) for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level:
                # `from .readiness import x` inside deploy/update/apply.py.
                package = Path(path).parent
                for _ in range(node.level - 1):
                    package = package.parent
                prefix = ".".join(package.parts)
                module = prefix + ("." + node.module if node.module else "")
                found = [(module, [alias.name for alias in node.names])]
            elif isinstance(node, ast.ImportFrom) and node.module:
                found = [(node.module, [alias.name for alias in node.names])]
            else:
                continue
            for module, names in found:
                if module.split(".")[0] not in ("deploy", "scripts"):
                    continue
                base = module.replace(".", "/")
                for candidate in [
                    base + ".py",
                    base + "/__init__.py",
                    *(base + "/" + name + ".py" for name in names),
                ]:
                    if (ROOT / candidate).is_file():
                        queue.append(candidate)
    return sorted(seen)


# The static gate's whole-repository scan. Backend CI's required update-safety
# job runs both on every pull request with a diff (pinned by
# test_the_static_gates_repository_scan_runs_in_backend_ci_on_every_pr), so
# their reads do not need the pull request list.
UPDATE_CI_STATIC_GATE = {
    "deploy/tests/test_update_safety_gate.py",
    "scripts/check_update_safety.py",
}
# Tests read this planner's lists as data; its patterns name no file it reads.
UPDATE_CI_POLICY = ".github/scripts/ci_scope.py"
# Directories the update code names as a component, image or service, or as a
# scratch fixture, not as a tree it reads.
UPDATE_CI_NAMES = {
    "agentcc-gateway",
    "api_contracts",
    "docs",
    "fi-collector",
    "frontend",
    "futureagi",
    "futureagi/code-executor",
    "load",
    "services",
}
# Glob literals that are workflow text a test pins, not files it reads.
UPDATE_CI_PINNED_TEXT = {
    ("deploy/tests/update_e2e/test_acceptance_ci.py", pattern)
    for pattern in ("**/*.py", "**/*.go", "**/*.sql", "**/*.sh")
}
# Inputs the push list never covered either. The pull request list does not
# widen for them; a merge group covers .github/, the nightly run the rest.
UPDATE_CI_PUSH_GAPS = (
    ".github/workflows/*",
    "*.md",
    ".release-please-manifest.json",
    "CITATION.cff",
    "LICENSE",
    "frontend/.env.example",
    "frontend/README.md",
    "frontend/docker-compose.yml",
)


def update_ci_ordinary_inputs():
    """{tracked path: sources} for Update CI's ordinary jobs, and the
    exemptions the derivation used.

    The seeds are what the jobs gated on the ordinary output run: each tracked
    file their steps name, the modules their unittest discovery finds, the
    unit chunks and the local actions. Python seeds pull in what they import
    and every tracked .py file they name, at any depth. Each Python module
    then names inputs four ways: a string or a `/` chain that is a tracked
    file, a tracked directory joined with another of its strings, a glob or
    rglob from the repository root, and a glob literal (a git pathspec).

    Not seen: a path built in an f-string or by os.walk/iterdir, a glob with a
    computed pattern, and reads inside shell or YAML inputs. UPDATE_CI_NAMES
    would also hide a future whole-tree read of a named directory.
    """
    tracked = subprocess.run(
        [GIT, "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    files = set(tracked)
    directories = {
        path.rsplit("/", depth)[0]
        for path in tracked
        for depth in range(1, path.count("/") + 1)
    }
    workflow = (SCRIPTS.parent / "workflows/update-ci.yml").read_text()
    jobs = re.findall(r"\n  ([a-z0-9-]+):\n", workflow.split("\njobs:\n", 1)[1])
    ordinary = [
        job
        for job in jobs
        if "needs.changes.outputs.ordinary != 'false'" in workflow_job(workflow, job)
    ]
    assert set(ordinary) == {
        "safety", "unit", "compose", "e2e", "daemon-storage", "backup"
    }, ordinary
    inputs = {}
    used = {"names": set(), "pinned": set()}

    def read(path, source):
        inputs.setdefault(path, set()).add(source)

    queue = []
    for job in ordinary:
        body = workflow_job(workflow, job)
        for token in re.findall(r"[\w./-]+", body):
            if token in files:
                queue.append(token)
        for directory, pattern in re.findall(
            r"discover -s (\S+) -p ['\"]?([^'\"\s]+)", body
        ):
            pattern = re.sub(r"\$\{[^}]*\}", "*", pattern)
            queue += [
                p.relative_to(ROOT).as_posix() for p in (ROOT / directory).glob(pattern)
            ]
        for action in re.findall(r"uses: \./(\S+)", body):
            queue += [path for path in tracked if path.startswith(action + "/")]
    chunks = "deploy/tests/update_unit_chunks.py"
    if chunks in queue:
        queue += [
            f"deploy/tests/{name}.py"
            for name in runpy.run_path(str(ROOT / chunks))["modules"]()
        ]
    assert len(queue) > 100, queue
    seeds = set(queue)
    seen = set()
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        read(path, "update-ci.yml" if path in seeds else "executed")
        if (
            not path.endswith(".py")
            or path in UPDATE_CI_STATIC_GATE
            or path == UPDATE_CI_POLICY
        ):
            continue
        tree = ast.parse((ROOT / path).read_text())
        strings, chains, assigned = set(), set(), {}
        nested = {
            id(node.left)
            for node in ast.walk(tree)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
        }

        def chain(node):
            parts = []
            while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if not (
                    isinstance(node.right, ast.Constant)
                    and isinstance(node.right.value, str)
                ):
                    return None
                parts.insert(0, node.right.value)
                node = node.left
            return "/".join(parts) if parts else None

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.add(node.value.removeprefix("./").strip("/"))
                # A path inside a command or a sentence.
                strings.update(
                    token
                    for token in re.findall(r"[\w./-]+", node.value)
                    if token.strip("/") in files
                )
            elif isinstance(node, ast.BinOp) and id(node) not in nested:
                joined = chain(node)
                if joined:
                    chains.add(joined)
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                assigned[node.targets[0].id] = chain(node.value)
        for name in strings | chains:
            if name in files:
                read(name, path)
                if name.endswith(".py"):
                    queue.append(name)
        # Imports: the module's own package, and deploy/tests and scripts on
        # sys.path as unittest discovery and the scripts set it.
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found = [(alias.name, []) for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level:
                package = Path(path).parent
                for _ in range(node.level - 1):
                    package = package.parent
                module = ".".join(package.parts) + (
                    "." + node.module if node.module else ""
                )
                found = [(module, [alias.name for alias in node.names])]
            elif isinstance(node, ast.ImportFrom) and node.module:
                found = [(node.module, [alias.name for alias in node.names])]
            else:
                continue
            for module, names in found:
                for prefix in ("", "deploy/tests/", "deploy/tests/update_e2e/", "scripts/"):
                    base = prefix + module.replace(".", "/")
                    for candidate in [
                        base + ".py",
                        base + "/__init__.py",
                        *(base + "/" + name + ".py" for name in names),
                    ]:
                        if candidate in files:
                            queue.append(candidate)
        # Walks from the repository root (ROOT, a root parameter, or a name
        # bound to a ROOT / ... chain); rglob("*") only walks scratch trees.
        walks = set()
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("glob", "rglob")
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value != "*"
            ):
                continue
            receiver = node.func.value
            if isinstance(receiver, ast.Name) and receiver.id in ("ROOT", "root"):
                base = ""
            elif isinstance(receiver, ast.Name):
                base = assigned.get(receiver.id)
            else:
                base = chain(receiver)
            if base is None or base and base not in directories:
                continue
            walks.add(base)
            pattern = ("**/" if node.func.attr == "rglob" else "") + node.args[0].value
            pattern = f"{base}/{pattern}" if base else pattern
            for tracked_path in tracked:
                if scope["glob_match"](pattern, tracked_path):
                    read(tracked_path, path)
        for name in strings | chains:
            if "*" in name and "/" in name and not re.search(r"\s", name):
                matched = [t for t in tracked if scope["glob_match"](name, t)]
                if matched and (path, name) in UPDATE_CI_PINNED_TEXT:
                    used["pinned"].add((path, name))
                elif matched:
                    for tracked_path in matched:
                        read(tracked_path, path)
            if name not in directories or name in walks:
                continue
            joined = [f"{name}/{other}" for other in strings | chains]
            joined = [other for other in joined if other in files]
            for other in joined:
                read(other, path)
            # Neither joined nor a prefix of a longer name: the whole tree,
            # unless it only names a component.
            longer = any(
                other.startswith(name + "/") for other in strings | chains
            )
            if joined or longer:
                continue
            if name in UPDATE_CI_NAMES:
                used["names"].add(name)
                continue
            for tracked_path in tracked:
                if tracked_path.startswith(name + "/"):
                    read(tracked_path, path)
    return inputs, used


def workflow_job(workflow, job):
    return re.split(
        r"\n  [a-z0-9-]+:\n", workflow.split(f"\n  {job}:\n", 1)[1], maxsplit=1
    )[0]


def decide(**env):
    """scripts/update-rehearsal-decision.sh, as the changes job runs it."""
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/update-rehearsal-decision.sh")],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


class UpdateCiAdmission(unittest.TestCase):
    """Every pull request starts Update CI; the changes job decides what runs."""

    WORKFLOW = (SCRIPTS.parent / "workflows/update-ci.yml").read_text()

    def triggers(self):
        return self.WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]

    def test_pull_requests_start_the_workflow_on_devs_path_list(self):
        # No wider than dev: a pull request touching none of these files does
        # not start Update CI. Only the host-update API contracts are push-only.
        pull_request = (
            self.triggers().split("  pull_request:\n", 1)[1].split("  push:\n", 1)[0]
        )
        push = self.triggers().split("  push:\n", 1)[1].split("  merge_group:", 1)[0]
        listed = re.findall(r'^      - "([^"]+)"$', pull_request, re.MULTILINE)
        pushed = re.findall(r'^      - "([^"]+)"$', push, re.MULTILINE)
        self.assertEqual(len(listed), 47)
        self.assertEqual(
            [path for path in pushed if path not in listed],
            ["api_contracts/host-update/**"],
        )
        self.assertEqual([path for path in listed if path not in pushed], [])
        self.assertIn("    branches: [dev, main]\n", pull_request)

    def test_the_policy_list_is_the_push_list(self):
        push = self.triggers().split("  push:\n", 1)[1].split("  merge_group:", 1)[0]
        listed = re.findall(r'^      - "([^"]+)"$', push, re.MULTILINE)
        self.assertGreater(len(listed), 40)
        self.assertEqual(list(scope["UPDATE_CI_PATHS"]), listed)

    def test_which_paths_select_the_ordinary_jobs(self):
        relevant = scope["update_ci_relevant"]
        group = scope["update_ci_group_relevant"]
        for path in (
            "bin/update",
            "deploy/update/apply.py",
            # Raising the floor retires and stales seed shapes; the PR that
            # does it must run the seed shape comparison.
            "deploy/update/upgrade-floor",
            "deploy/tests/test_update_plan.py",
            "scripts/check_update_safety.py",
            "scripts/update_rehearsal_spool.py",
            "docker-compose.yml",
            "futureagi/Dockerfile",
            "futureagi/tracer/migrations/0200_x.py",
            "futureagi/tracer/models/project.py",
            "futureagi/tfc/host_updates/status.py",
            ".github/workflows/update-ci.yml",
        ):
            self.assertTrue(relevant({path.encode()}), path)
            self.assertTrue(group({path.encode()}), path)
        # Product source the ordinary jobs do not read: a pull request leaves
        # it to Backend CI, but the push list and a merge group keep it.
        for path in (
            "futureagi/tracer/models.py",
            "futureagi/tracer/views/observation_span.py",
            "futureagi/tracer/models/dashboard.py",
            "fi-collector/main.go",
            "agentcc-gateway/internal/server.go",
            "scripts/check-staged-safety.mjs",
            "sdk/python/x.py",
            "migrations/x.sql",
            "tools/x.sh",
        ):
            self.assertFalse(relevant({path.encode()}), path)
            self.assertTrue(group({path.encode()}), path)
        for path in (
            "frontend/src/app.jsx",
            "README.md",
            "docs/page.mdx",
            "e2e/flows/a.spec.ts",
        ):
            self.assertFalse(relevant({path.encode()}), path)
            self.assertFalse(group({path.encode()}), path)

    def test_the_pull_request_list_only_narrows_the_push_list(self):
        # Every pattern it keeps is a push pattern, or it names only paths a
        # push pattern covers: the pull request list never selects a path the
        # push list does not.
        push, pr = scope["UPDATE_CI_PATHS"], scope["UPDATE_CI_PR_PATHS"]
        dropped = scope["UPDATE_CI_PR_DROPPED"]
        self.assertTrue(dropped <= set(push))
        self.assertFalse(dropped & set(pr))
        tracked = subprocess.run(
            [GIT, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
        ).stdout.split(b"\0")[:-1]
        for pattern in pr:
            if pattern in push:
                continue
            with self.subTest(pattern=pattern):
                named = [
                    path
                    for path in tracked
                    if scope["glob_match"](pattern, path.decode())
                ]
                self.assertTrue(named, "names no tracked file")
                for path in named:
                    self.assertTrue(scope["update_ci_group_relevant"]({path}), path)

    def test_every_ordinary_update_input_is_on_the_pull_request_list(self):
        # Derived from the jobs' code: what they run, what that imports, and
        # every tracked path that code names, walks or globs.
        inputs, used = update_ci_ordinary_inputs()
        relevant = scope["update_ci_relevant"]
        for module in (
            "deploy/tests/test_update_plan.py",
            "deploy/tests/update_e2e/backup_ci.py",
            "deploy/tests/update_e2e/native_storage_probe.py",
            "deploy/update/apply.py",
            "scripts/update-safety-base.sh",
            "scripts/update_rehearsal_spool.py",
            ".github/actions/setup-helm-tools/action.yml",
        ):
            self.assertIn(module, inputs)
        for read in (
            "futureagi/tracer/models/trace_session.py",
            "futureagi/tracer/migrations/0001_initial.py",
            "futureagi/Dockerfile",
            "deploy/update/deployment-files.txt",
        ):
            self.assertIn(read, inputs)
        gaps = []
        for path, sources in sorted(inputs.items()):
            with self.subTest(path=path):
                if relevant({path.encode()}):
                    continue
                # Only an input the push list never covered may stay off.
                self.assertFalse(
                    any(
                        scope["glob_match"](pattern, path)
                        for pattern in scope["UPDATE_CI_PATHS"]
                    ),
                    f"read by {sorted(sources)}; add it to UPDATE_CI_PR_PATHS",
                )
                self.assertTrue(
                    any(
                        scope["glob_match"](gap, path) for gap in UPDATE_CI_PUSH_GAPS
                    ),
                    f"read by {sorted(sources)}; add it to UPDATE_CI_PR_PATHS",
                )
                gaps.append(path)
        # No stale exemption or addition.
        for gap in UPDATE_CI_PUSH_GAPS:
            self.assertTrue(
                any(scope["glob_match"](gap, path) for path in gaps), gap
            )
        self.assertEqual(used["names"], UPDATE_CI_NAMES)
        self.assertEqual(used["pinned"], UPDATE_CI_PINNED_TEXT)
        for pattern in scope["UPDATE_CI_PR_PATHS"]:
            if pattern in scope["UPDATE_CI_PATHS"]:
                continue
            with self.subTest(addition=pattern):
                self.assertTrue(
                    any(scope["glob_match"](pattern, path) for path in inputs)
                )

    def test_the_static_gates_repository_scan_runs_in_backend_ci_on_every_pr(self):
        # The pull request list leaves the gate's whole-repository scan to
        # Backend CI: its required update-safety job runs the same module and
        # the same --static checks whenever the pull request has a diff.
        safety = workflow_job(self.WORKFLOW, "safety")
        commands = [
            line.strip()
            for line in safety.splitlines()
            if "scripts/" in line or "deploy/tests" in line
        ]
        self.assertEqual(
            commands,
            [
                "base=$(bash scripts/update-safety-base.sh)",
                "run: python -m unittest discover -s deploy/tests -p test_update_safety_gate.py -v",
                'python -I scripts/check_update_safety.py --static --base "$UPDATE_SAFETY_BASE" --json \\',
            ],
        )
        backend = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        job = workflow_job(backend, "update-safety")
        self.assertIn("needs.changes.outputs.update_safety == 'true'", job)
        self.assertIn("-p test_update_safety_gate.py", job)
        self.assertIn("check_update_safety.py \\\n            --static --django", job)
        required = workflow_job(backend, "backend-tests")
        self.assertIn("        update-safety,\n", required)
        self.assertNotIn("paths:", backend.split("\njobs:", 1)[0])
        # Any diff selects it, also one Backend CI leaves to the merge queue.
        with tempfile.TemporaryDirectory() as directory:
            original = os.getcwd()
            os.chdir(directory)
            try:
                git = lambda *a: subprocess.check_output(["git", *a], text=True).strip()
                git("init", "-q", "-b", "dev")
                git("config", "user.name", "fixture")
                git("config", "user.email", "fixture@example.invalid")
                Path("README.md").write_text("a")
                git("add", "-A")
                git("commit", "-qm", "base")
                base = git("rev-parse", "HEAD")
                for path in ("futureagi/tracer/x.py", "frontend/app.jsx"):
                    git("checkout", "-qB", "work", base)
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    Path(path).write_text("b")
                    git("add", "-A")
                    git("commit", "-qm", "change")
                    head = git("rev-parse", "HEAD")
                    git("checkout", "-q", "dev")
                    git("reset", "-q", "--hard", base)
                    git("merge", "-q", "--no-ff", "work", "-m", "event merge")
                    tested = git("rev-parse", "HEAD")
                    with self.subTest(path=path):
                        result = plan(
                            "pull_request", tested, base, head, "", backend_to_queue=True
                        )
                        self.assertTrue(result["flags"]["update_safety"])
                        self.assertFalse(result["flags"]["ordinary_update"])
            finally:
                os.chdir(original)

    def test_an_ordinary_pull_request_into_dev_with_no_matching_file_runs_nothing(self):
        # The decision for the Real jobs ...
        quiet = {
            "EVENT_NAME": "pull_request",
            "BASE_REF": "dev",
            "LABELLED": "false",
            "TOOLING_CHANGED": "false",
            "BUILT_CHANGED": "false",
        }
        self.assertEqual(decide(**quiet), {"upgrade": "false", "abc": "false"})
        # ... and the plan for the ordinary jobs, on a real pull request merge.
        with tempfile.TemporaryDirectory() as directory:
            original = os.getcwd()
            os.chdir(directory)
            try:
                git = lambda *a: subprocess.check_output(["git", *a], text=True).strip()
                git("init", "-q", "-b", "dev")
                git("config", "user.name", "fixture")
                git("config", "user.email", "fixture@example.invalid")
                Path("README.md").write_text("a")
                git("add", "-A")
                git("commit", "-qm", "base")
                base = git("rev-parse", "HEAD")
                git("checkout", "-qb", "work")
                Path("frontend").mkdir()
                Path("frontend/app.jsx").write_text("b")
                git("add", "-A")
                git("commit", "-qm", "frontend only")
                head = git("rev-parse", "HEAD")
                git("checkout", "-q", "dev")
                git("merge", "-q", "--no-ff", "work", "-m", "event merge")
                tested = git("rev-parse", "HEAD")
                flags = plan("pull_request", tested, base, head, "")["flags"]
                self.assertFalse(flags["ordinary_update"])
                # Backend source alone leaves them to Backend CI ...
                git("checkout", "-q", "work")
                Path("futureagi").mkdir()
                Path("futureagi/x.py").write_text("c")
                git("add", "-A")
                git("commit", "-qm", "backend")
                head = git("rev-parse", "HEAD")
                git("checkout", "-q", "dev")
                git("reset", "-q", "--hard", base)
                git("merge", "-q", "--no-ff", "work", "-m", "event merge")
                tested = git("rev-parse", "HEAD")
                self.assertFalse(
                    plan("pull_request", tested, base, head, "")["flags"][
                        "ordinary_update"
                    ]
                )
                # ... and a migration in the same pull request selects them.
                git("checkout", "-q", "work")
                Path("futureagi/app/migrations").mkdir(parents=True)
                Path("futureagi/app/migrations/0002_x.py").write_text("d")
                git("add", "-A")
                git("commit", "-qm", "backend")
                head = git("rev-parse", "HEAD")
                git("checkout", "-q", "dev")
                git("reset", "-q", "--hard", base)
                git("merge", "-q", "--no-ff", "work", "-m", "event merge")
                tested = git("rev-parse", "HEAD")
                self.assertTrue(
                    plan("pull_request", tested, base, head, "")["flags"][
                        "ordinary_update"
                    ]
                )
            finally:
                os.chdir(original)

    def test_a_labelled_pull_request_or_one_into_main_rehearses_whatever_it_touches(
        self,
    ):
        # Unit-proven only: this repository's own pull requests are neither.
        quiet = {
            "EVENT_NAME": "pull_request",
            "LABELLED": "false",
            "TOOLING_CHANGED": "false",
            "BUILT_CHANGED": "false",
        }
        both = {"upgrade": "true", "abc": "true"}
        self.assertEqual(
            decide(**{**quiet, "BASE_REF": "dev", "LABELLED": "true"}), both
        )
        self.assertEqual(decide(**{**quiet, "BASE_REF": "main"}), both)
        changes = workflow_job(self.WORKFLOW, "changes")
        self.assertIn("""--jq 'any(.labels[]; .name == "update-rehearsal")'""", changes)
        self.assertIn("BASE_REF: ${{ github.base_ref || github.ref_name }}", changes)

    def test_when_the_decision_fails_the_ordinary_jobs_run_and_real_jobs_only_off_pull_requests(
        self,
    ):
        for job, output in (
            ("automatic-upgrade", "upgrade"),
            ("automatic-a-b-c", "abc"),
        ):
            condition = (
                workflow_job(self.WORKFLOW, job)
                .split("    if: ", 1)[1]
                .split("\n", 1)[0]
            )
            self.assertIn(
                f"needs.changes.outputs.{output} == 'true' || (needs.changes.result != 'success'",
                condition,
            )
            # Fails closed on a pull request: a failed decision starts neither
            # ~3 h rehearsal there; push to dev and schedules still run them.
            self.assertIn("github.event_name != 'pull_request'", condition)
        # The Distributed case is PR-only. An unsuccessful planner must never
        # start it; the default success() condition on `needs` is deliberate.
        trials = workflow_job(self.WORKFLOW, "distributed-trials-upgrade")
        self.assertIn("    needs: changes\n", trials)
        self.assertIn(
            "    if: github.event_name == 'pull_request' && needs.changes.outputs.upgrade == 'true'\n",
            trials,
        )
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", trials)
        self.assertIn("persist-credentials: false", trials)
        names = re.findall(
            r"^  ([a-z0-9-]+):$", self.WORKFLOW.split("\njobs:\n", 1)[1], re.MULTILINE
        )
        rehearsals = {
            "automatic-upgrade",
            "automatic-a-b-c",
            "distributed-trials-upgrade",
        }
        ordinary = [n for n in names if n != "changes" and n not in rehearsals]
        self.assertGreaterEqual(len(ordinary), 6)
        for job in ordinary:
            head = workflow_job(self.WORKFLOW, job).split("    steps:", 1)[0]
            self.assertIn("    needs: changes\n", head, job)
            self.assertIn(
                "(needs.changes.result != 'success' || needs.changes.outputs.ordinary != 'false')",
                head,
                job,
            )

    def test_a_merge_group_never_starts_update_ci(self):
        # Update CI is not a required check, so a merge group run gates
        # nothing; the pull request and the push to dev run the same jobs.
        triggers = self.WORKFLOW.split("\npermissions:", 1)[0]
        self.assertNotIn("merge_group:", triggers)
        changes = workflow_job(self.WORKFLOW, "changes")
        self.assertNotIn("id: landed", changes)
        self.assertNotIn("LANDED_BASE_SHA", changes)


class RehearsalInputs(unittest.TestCase):
    """Which changed paths start the two Real update rehearsals."""

    def test_everything_the_rehearsals_import_starts_both(self):
        # Derived, not listed by hand: the driver and every module it imports
        # from scripts/ and deploy/, at any depth. The qualifier and its
        # update_rehearsal_* modules were missing from the list.
        modules = rehearsal_modules()
        for required in (
            ACCEPTANCE,
            # Reached only through relative imports inside deploy/update.
            "deploy/update/readiness.py",
            "scripts/rehearse_update_compatibility.py",
            "scripts/build_update_compatibility_proof.py",
            "scripts/update_rehearsal_qualification.py",
            "scripts/generate_update_manifest.py",
            "deploy/update/manifest.py",
        ):
            self.assertIn(required, modules)
        for path in modules:
            self.assertTrue(rehearsal(path)[0], path)
        for path in ("bin/update", "docker-compose.yml"):
            self.assertTrue(rehearsal(path)[0], path)
        # Update CI reads the policy and the decision from the base, so a
        # candidate's copy never runs in its own rehearsal.
        self.assertNotIn(".github/scripts/ci_scope.py", modules)
        for path in (".github/scripts/ci_scope.py", "scripts/update-rehearsal-decision.sh"):
            self.assertEqual(rehearsal(path), (False, False), path)

    def test_the_local_actions_of_the_two_jobs_start_both(self):
        workflow = (SCRIPTS.parent / "workflows/update-ci.yml").read_text()
        for job in ("automatic-upgrade", "automatic-a-b-c"):
            body = re.split(
                r"\n  [a-z0-9-]+:\n", workflow.split(f"\n  {job}:\n", 1)[1], maxsplit=1
            )[0]
            actions = re.findall(r"uses: \./(\S+)", body)
            self.assertTrue(actions, job)
            for action in actions:
                self.assertTrue(rehearsal(action + "/action.yml")[0], action)

    def test_the_updaters_frozen_runtime_schemas_start_both(self):
        for path in (
            "api_contracts/host-update/api-response.v1.schema.json",
            "api_contracts/host-update/public-status.v1.schema.json",
        ):
            self.assertTrue((ROOT / path).is_file(), path)
            self.assertEqual(rehearsal(path), (True, False), path)
            # ... and a pull request that changes only one starts Update CI.
            self.assertTrue(scope["update_ci_relevant"]({path.encode()}), path)

    def test_a_setup_action_only_change_is_admitted_and_rehearses(self):
        # The workflow admits every pull request; the policy then selects.
        path = ".github/actions/setup-helm-tools/action.yml"
        self.assertTrue((ROOT / path).is_file())
        self.assertEqual(rehearsal(path), (True, False))
        self.assertTrue(scope["update_ci_relevant"]({path.encode()}))

    def test_only_the_packaged_chart_starts_latest_stable(self):
        # acceptance.py packages deploy/helm/futureagi without hack/, ci/ and
        # dot-files; a change confined to those packages nothing new.
        chart = ROOT / "deploy/helm/futureagi"
        excluded = [
            str(p.relative_to(ROOT))
            for p in chart.rglob("*")
            if p.is_file()
            and (
                p.relative_to(chart).parts[0] in ("hack", "ci")
                or any(part.startswith(".") for part in p.relative_to(chart).parts)
            )
        ]
        self.assertGreater(len(excluded), 5)
        for path in excluded:
            self.assertEqual(rehearsal(path), (False, False), path)
        for path in (
            "deploy/helm/futureagi/Chart.yaml",
            "deploy/helm/futureagi/values.yaml",
        ):
            self.assertEqual(rehearsal(path), (False, True), path)
        # Prose and example values in the chart: packaged, but nothing the
        # job runs changes. Ordinary chart checks still cover them.
        for path in (
            "deploy/helm/futureagi/README.md",
            "deploy/helm/futureagi/UPGRADING.md",
            "deploy/helm/futureagi/LICENSE",
            "deploy/helm/futureagi/examples/README.md",
            "deploy/helm/futureagi/examples/cloud/gke.yaml",
        ):
            self.assertEqual(rehearsal(path), (False, False), path)
        acceptance = (ROOT / ACCEPTANCE).read_text()
        self.assertIn("relative.parts[0] in ('hack','ci')", acceptance)
        self.assertIn("any(p.startswith('.') for p in relative.parts)", acceptance)

    def test_the_runtime_json_list_is_what_the_rehearsal_modules_read(self):
        # Derived: a JSON file under deploy/update that a rehearsal module or
        # bin/update names is runtime input and must be listed; nothing else is.
        sources = "".join(
            (ROOT / path).read_text() for path in [*rehearsal_modules(), "bin/update"]
        )
        registers = sorted(
            str(path.relative_to(ROOT))
            for path in (ROOT / "deploy/update").rglob("*.json")
            if "__pycache__" not in path.parts
        )
        read = {path for path in registers if path.rsplit("/", 1)[-1] in sources}
        listed = {path.decode() for path in scope["RUNTIME_JSON"]}
        self.assertIn("deploy/update/release-policy.json", read)
        self.assertIn("deploy/update/high-volume-tables.json", read)
        self.assertEqual(listed, read)
        static = {path.decode() for path in scope["STATIC_GATE_REGISTERS"]}
        gate = (ROOT / "scripts/check_update_safety.py").read_text()
        # Known readers only: any other JSON file there (a read-only review
        # record, say) is inert and starts no rehearsal, without being listed.
        self.assertLessEqual(static | listed, set(registers))
        self.assertFalse(static & listed)
        for path in registers:
            self.assertEqual(rehearsal(path)[0], path in listed, path)
        for path in static:
            self.assertIn(path.rsplit("/", 1)[-1], gate, path)
        # A new JSON file there, such as a review record, starts nothing.
        for path in ("deploy/update/review.json", "deploy/update/reviews/2026-11.json"):
            self.assertEqual(rehearsal(path), (False, False), path)
        self.assertFalse(rehearsal("deploy/update/README.md")[0])
        self.assertTrue(rehearsal("deploy/update/apply.py")[0])

    def test_what_the_boot_installs_starts_latest_stable_only(self):
        for path in (
            # Only with an UPDATE_SAFETY declaration (rehearsal() passes
            # declared=True; the next test covers an undeclared one).
            "futureagi/tracer/migrations/0001_initial.py",
            "deploy/standalone/bin/bootstrap.py",
            "deploy/standalone/nginx.conf",
            "deploy/helm/futureagi/Chart.yaml",
            "futureagi/tfc/management/commands/bootstrap_install.py",
            "futureagi/tracer/services/clickhouse/oss_cdc_install.py",
            "futureagi/tracer/services/clickhouse/oss_native_bootstrap.py",
            "futureagi/tracer/services/clickhouse/oss_cdc_bootstrap.py",
            # bootstrap_install and the Standalone bootstrap install it at boot.
            "futureagi/tracer/services/clickhouse/oss_outbox_cdc.py",
            "futureagi/tracer/services/clickhouse/v2/apply_schema.py",
            "futureagi/tracer/services/clickhouse/v2/apply_schema_rewriter.py",
            "futureagi/tracer/services/clickhouse/v2/schema_topology.py",
            "futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql",
            "futureagi/scripts/property_catalog_oss/validate_clickhouse.sql",
        ):
            self.assertTrue((ROOT / path).is_file(), path)
            self.assertEqual(rehearsal(path), (False, True), path)
        schema = ROOT / "futureagi/tracer/services/clickhouse/v2/schema"
        files = [path for path in schema.rglob("*") if path.is_file()]
        self.assertGreater(len(files), 10)
        for path in files:
            self.assertTrue(rehearsal(str(path.relative_to(ROOT)))[1], path)
        # Each image the job builds: its Dockerfile is an input.
        acceptance = (ROOT / ACCEPTANCE).read_text()
        dockerfiles = re.findall(r"'([\w./-]*Dockerfile[\w.]*)'", acceptance)
        self.assertGreaterEqual(len(dockerfiles), 5)
        for path in dockerfiles:
            self.assertTrue(rehearsal(path)[1], path)

    def test_ordinary_source_starts_neither(self):
        # The product source inside the images, the settings and the locked
        # dependencies are left to the push to dev and the nightly run.
        for path in (
            "futureagi/tracer/views/observation_span.py",
            "futureagi/tracer/services/clickhouse/v2/span_reader.py",
            "futureagi/tfc/settings/settings.py",
            "futureagi/tfc/settings/runtime_setting_specs.py",
            "futureagi/uv.lock",
            "scripts/check-staged-safety.mjs",
            "frontend/src/app.jsx",
            "README.md",
        ):
            self.assertEqual(rehearsal(path), (False, False), path)

    def test_only_a_declared_migration_starts_latest_stable(self):
        inputs = scope["rehearsal_inputs"]
        migration = b"futureagi/tracer/migrations/0200_x.py"
        asked = []

        def declared(path):
            asked.append(path)
            return False

        self.assertEqual(inputs({migration}, declared), (False, False))
        self.assertEqual(asked, [migration])
        self.assertEqual(inputs({migration}, lambda path: True), (False, True))
        # Only a migration is read; nothing else asks.
        asked.clear()
        self.assertEqual(inputs({b"futureagi/Dockerfile"}, declared), (False, True))
        self.assertEqual(asked, [])
        # plan() reads the tested commit's copy:
        # CandidateScope.test_the_plan_reads_the_tested_commits_migration.


def bootstrap(workflow):
    text = (SCRIPTS.parent / "workflows" / workflow).read_text()
    step = text.split("        # Bootstrap is workflow policy;", 1)[1].split(
        "\n      - ", 1
    )[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1]).strip()


COLLECTOR_WORKFLOW = SCRIPTS.parent / "workflows/fi-collector-ci.yml"


def collector_filter():
    """fi-collector-ci.yml's merge-group selection script."""
    text = COLLECTOR_WORKFLOW.read_text()
    step = text.split("      - name: Select collector checks\n", 1)[1]
    step = step.split("\n\n", 1)[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


class MergeQueueOnlyE2E(unittest.TestCase):
    def check(self, event, base_ref, opt_in="", standalone=False):
        flags = {"any": True, "backend": True}
        moved = scope["merge_queue_only_e2e"](
            flags, event, base_ref, opt_in, standalone
        )
        return moved, flags

    def test_a_pull_request_into_dev_leaves_e2e_to_the_queue(self):
        moved, flags = self.check("pull_request", "dev")
        self.assertTrue(moved)
        self.assertFalse(flags["any"])
        self.assertTrue(flags["backend"])  # only E2E moves

    def test_everything_else_keeps_e2e(self):
        for args in (
            ("merge_group", "dev"),
            ("push", ""),
            ("schedule", ""),
            ("workflow_dispatch", ""),
            ("pull_request", "main"),
            ("pull_request", "release/1.2"),
            ("pull_request", "feature/x"),
            ("pull_request", "dev", "on"),
            ("pull_request", "dev", "", True),
        ):
            with self.subTest(args=args):
                moved, flags = self.check(*args)
                self.assertFalse(moved)
                self.assertTrue(flags["any"])

    def test_the_workflow_passes_the_switch_and_explains_the_skip(self):
        text = (ROOT / ".github/workflows/e2e-ci.yml").read_text()
        self.assertIn(
            "E2E_ON_PULL_REQUESTS: ${{ vars.E2E_ON_PULL_REQUESTS }}", text
        )
        self.assertIn("the merge queue runs E2E for every entry", text)


class CandidateScope(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original = os.getcwd()
        self.addCleanup(os.chdir, original)
        os.chdir(directory.name)
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.write("BRANCH_NAMING_CONVENTION.md")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True).strip()

    def write(self, path, data="text"):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def group(self, mode="qualified"):
        head = self.git("rev-parse", "HEAD")
        return plan("merge_group", head, self.base, head, mode)

    def test_group_is_union_not_last_parent_and_does_not_truncate_at_3000(self):
        for i in range(3001):
            self.write("new-root/file-" + str(i))
        self.write("futureagi/code-executor/Dockerfile.base")
        self.commit()
        self.write(".git-blame-ignore-revs")
        self.commit()
        result = self.group()
        self.assertEqual(result["path_count"], 3003)
        for key in (*scope["SUITES"], "executor_base", "update_safety"):
            self.assertTrue(result["flags"][key], key)

    def test_the_plan_reads_the_tested_commits_migration(self):
        # The base lacks the file, so reading any commit but the tested one
        # would fail open to True and the undeclared case would fail here.
        migration = "futureagi/app/migrations/0002_x.py"
        self.write(migration, "operations = []\n")
        self.commit()
        self.assertFalse(self.group()["flags"]["built"])
        for declaration in ("UPDATE_SAFETY = {}\n", "UPDATE_SAFETY: dict = {}\n"):
            self.write(migration, declaration + "operations = []\n")
            self.commit()
            self.assertTrue(self.group()["flags"]["built"], declaration)

    def test_rename_deletion_newline_and_shared_inputs(self):
        self.write("delete\nthis")
        self.write("unsafe\nname")
        self.base = self.commit()
        os.rename("unsafe\nname", ".git-blame-ignore-revs")
        os.remove("delete\nthis")
        head = self.commit()
        self.assertEqual(
            scope["changes"](self.base, head),
            {b"delete\nthis", b"unsafe\nname", b".git-blame-ignore-revs"},
        )
        for path in [
            "INSTALLATION.md",
            ".github/scripts/ci_scope.py",
            ".github/scripts/resolve-sdk-test-ref.py",
            ".github/scripts/test_resolve_sdk_test_ref.py",
            "api_contracts/new.json",
            "futureagi/tfc/temporal/test.py",
            "futureagi/app/models/agent_definition.py",
            "futureagi/simulation/project.py",
            "docs/rebuild-catalog",
            "new/lock",
        ]:
            self.base = self.git("rev-parse", "HEAD")
            self.write(path)
            self.commit()
            flags = self.group()["flags"]
            self.assertTrue(
                all(flags[k] for k in (*scope["SUITES"], "update_safety")), path
            )

    def test_error_feed_is_independent_of_the_ordinary_queue_plan(self):
        for path, needed in (
            ("docs/unrelated.md", False),
            ("frontend/src/api/errorFeed/error-feed.js", True),
            ("frontend/src/components/ComplexFilter/numeric-input.ts", True),
            ("frontend/src/api/project/observe-project-list.js", True),
            ("futureagi/tracer/services/feed_alerts/events.py", True),
            ("futureagi/tracer/services/grouping/publish.py", True),
            ("futureagi/tracer/queries/eval_clustering.py", True),
            ("futureagi/tracer/models/observation_span.py", True),
            ("futureagi/model_hub/models/evals_metric.py", True),
            ("futureagi/tracer/services/feed_escalation_settings.py", True),
            ("futureagi/tracer/apps.py", True),
            ("futureagi/tfc/permissions/utils.py", True),
            ("futureagi/tfc/constants/levels.py", True),
            ("futureagi/tfc/utils/api_contracts.py", True),
            ("futureagi/accounts/models/organization_membership.py", True),
            ("futureagi/accounts/views/rbac_views.py", True),
            ("e2e/drivers/error_feed_driver.py", True),
            ("e2e/lib/error-feed-settings.ts", True),
            ("e2e/harness/new-entitled.spec.ts", True),
            ("futureagi/tfc/temporal/drop_in/workflow.py", True),
            ("futureagi/ee/usage/models/usage.py", True),
            ("futureagi/tfc/licensing/types.py", True),
            ("e2e/lib/scope-actors.ts", True),
            ("e2e/flows/observe/unrelated.spec.ts", False),
        ):
            self.base = self.git("rev-parse", "HEAD")
            self.write(path)
            self.commit()
            self.assertEqual(self.group()["flags"]["error_feed_needed"], needed, path)

    def test_error_feed_scope_covers_first_party_imports_at_the_suite_boundaries(self):
        backend = ROOT / "futureagi"
        roots = [
            ROOT / "e2e/drivers/error_feed_driver.py",
            *sorted((backend / "tracer/services").glob("feed_escalation*.py")),
            backend / "tracer/services/feed_alerts/events.py",
            backend / "tracer/services/grouping/publish.py",
            backend / "tracer/views/feed/escalation_settings.py",
            backend / "tfc/permissions/utils.py",
        ]
        for entry in roots:
            # Include function-local imports and `from package import module`;
            # neither application imports nor a Django environment are needed.
            for node in ast.walk(ast.parse(entry.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    names = [
                        node.module,
                        *(f"{node.module}.{n.name}" for n in node.names),
                    ]
                elif isinstance(node, ast.Import):
                    names = [n.name for n in node.names]
                else:
                    continue
                for name in names:
                    module = backend.joinpath(*name.split("."))
                    for path in (module.with_suffix(".py"), module / "__init__.py"):
                        if path.is_file():
                            relative = path.relative_to(ROOT).as_posix()
                            self.assertTrue(
                                any(
                                    scope["glob_match"](pattern, relative)
                                    for pattern in scope["ERROR_FEED_PATHS"]
                                ),
                                f"{entry.name} imports {relative}",
                            )

    def test_report_only_and_group_labels(self):
        self.write(".git-blame-ignore-revs")
        self.commit()
        self.assertTrue(self.group("full")["flags"]["metrics"])
        flags = self.group()["flags"]
        self.assertFalse(flags["metrics"])
        self.assertFalse(flags["executor_base"])
        self.assertTrue(flags["update_safety"])
        self.assertTrue(
            flags["any"]
        )  # groups cannot prove the absence of a Standalone label
        for event in ("push", "schedule", "workflow_dispatch"):
            head = self.git("rev-parse", "HEAD")
            flags = plan(event, head, head, head, "qualified")["flags"]
            self.assertTrue(all(flags[k] for k in scope["SUITES"]))
            self.assertTrue(flags["error_feed_needed"])
            self.assertFalse(flags["executor_base"])

    def test_event_identities_required_but_unknown_impact_widens(self):
        self.write("x")
        head = self.commit()
        for arguments in [
            (self.base, self.base, head),
            (head, "", head),
            (head, self.base, ""),
            (head, "a" * 40, head),
            (head, self.base, self.base),
        ]:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                plan("merge_group", *arguments, "qualified")
        with patch.dict(
            plan.__globals__,
            changes=lambda *unused: (_ for _ in ()).throw(ValueError("diff")),
        ):
            self.assertTrue(all(self.group()["flags"].values()))

    def queue(self, ahead, own):
        """(landed, entry ahead, group head): a group of two entries on dev.

        merge_group.base_sha is the entry ahead, which has not landed.
        """
        landed = self.git("rev-parse", "HEAD")
        entry = landed
        if ahead:
            self.write(ahead, "ahead " + landed)
            entry = self.commit()
        self.write(own, "own " + landed)
        return landed, entry, self.commit()

    def test_merge_group_runs_update_ci_for_what_it_lands(self):
        for ahead, own, expected in (
            (None, "frontend/src/app.jsx", False),
            (None, "docs/page.mdx", False),
            ("frontend/src/a.jsx", "e2e/flows/a.spec.ts", False),
            (None, "deploy/update/apply.py", True),
            (None, "bin/update", True),
            (None, "scripts/update-rehearsal-decision.sh", True),
            (None, "docker-compose.yml", True),
            # Backend source is on the push list (futureagi/**, **/*.py),
            # though not on the pull request list.
            (None, "futureagi/tracer/views/observation_span.py", True),
            # Every CI definition, whether the pull request list names it or not.
            (None, ".github/workflows/e2e-ci.yml", True),
            (None, ".github/workflows/update-ci.yml", True),
            (None, ".github/actions/setup-node/action.yml", True),
            (None, ".github/scripts/ci_scope.py", True),
            (None, ".github/merge-queue/README.md", True),
            # The entry ahead lands with this group.
            ("deploy/update/apply.py", "frontend/src/app.jsx", True),
            (".github/workflows/e2e-ci.yml", "frontend/src/app.jsx", True),
        ):
            for mode in ("", "qualified"):
                with self.subTest(ahead=ahead, own=own, mode=mode):
                    landed, entry, head = self.queue(ahead, own)
                    result = group_plan(
                        "merge_group", head, entry, head, mode, landed=landed
                    )
                    self.assertIs(result["flags"]["ordinary_update"], expected)
                    self.assertEqual(result["update_diff_base"], landed)
                    # Only Update CI's ordinary jobs narrow.
                    self.assertTrue(result["flags"]["backend"])
                    self.assertTrue(result["flags"]["collector"])
        # The .github/ rule, not the pull request list, selects these.
        for path in (
            ".github/workflows/e2e-ci.yml",
            ".github/actions/setup-node/action.yml",
            ".github/merge-queue/README.md",
        ):
            self.assertFalse(scope["update_ci_relevant"]({path.encode()}), path)
            self.assertTrue(scope["update_ci_group_relevant"]({path.encode()}), path)
        # Planned from the event base alone, this group would skip the jobs.
        landed, entry, head = self.queue(
            "deploy/update/apply.py", "frontend/src/app.jsx"
        )
        result = group_plan("merge_group", head, entry, head, "", landed=entry)
        self.assertFalse(result["flags"]["ordinary_update"])
        result = group_plan("merge_group", head, entry, head, "", landed=landed)
        self.assertTrue(result["flags"]["ordinary_update"])

    def test_merge_group_narrowing_is_off_until_the_variable_opts_in(self):
        landed, entry, head = self.queue(None, "frontend/src/app.jsx")
        # Positive control: switched on, this group skips the ordinary jobs.
        result = group_plan("merge_group", head, entry, head, "", landed=landed)
        self.assertFalse(result["flags"]["ordinary_update"])
        self.assertEqual(result["update_diff_base"], landed)
        # Switched off (the default), in either CI_SCOPE_MODE, they all run.
        for mode in ("", "qualified"):
            with self.subTest(mode=mode):
                result = plan("merge_group", head, entry, head, mode, landed=landed)
                self.assertTrue(result["flags"]["ordinary_update"])
                self.assertIsNone(result["update_diff_base"])

    def test_a_pull_request_plan_ignores_the_landed_base(self):
        # The landed base predates the pull request's fork point, and its diff
        # to the head touches the Update CI list. Only update_diff_base tells
        # whether the planner read it: the landed diff covers the head's own
        # changes, so ordinary_update cannot.
        landed = self.git("rev-parse", "HEAD")
        self.write("deploy/update/apply.py")
        base = self.commit()
        for own, expected in (
            ("frontend/src/app.jsx", False),
            ("futureagi/tracer/migrations/0200_x.py", True),
        ):
            self.git("checkout", "-q", "-B", "work", base)
            self.write(own)
            head = self.commit()
            self.git("checkout", "-q", "dev")
            self.git("reset", "-q", "--hard", base)
            self.git("merge", "-q", "--no-ff", "work", "-m", "event merge")
            tested = self.git("rev-parse", "HEAD")
            for mode in ("", "qualified"):
                with self.subTest(own=own, mode=mode):
                    # Switched on, so only the event check keeps it out.
                    result = group_plan(
                        "pull_request", tested, base, head, mode, landed=landed
                    )
                    self.assertIs(result["flags"]["ordinary_update"], expected)
                    self.assertIsNone(result["update_diff_base"])
                    # Positive control: a group on the same tree reads it.
                    result = group_plan(
                        "merge_group", tested, base, tested, mode, landed=landed
                    )
                    self.assertEqual(result["update_diff_base"], landed)

    def test_merge_group_without_a_landed_base_runs_update_ci(self):
        self.git("checkout", "-qb", "side")
        self.write("side-file")
        side = self.commit()
        self.git("checkout", "-q", "dev")
        landed, entry, head = self.queue(None, "frontend/src/app.jsx")
        # Positive control: the same group with its landed base skips them.
        result = group_plan("merge_group", head, entry, head, "", landed=landed)
        self.assertFalse(result["flags"]["ordinary_update"])
        for unknown in (None, "", "not-a-sha", "0" * 40, "a" * 40, head, side):
            with self.subTest(landed=unknown):
                result = group_plan(
                    "merge_group", head, entry, head, "", landed=unknown
                )
                self.assertTrue(result["flags"]["ordinary_update"])
                self.assertIsNone(result["update_diff_base"])

        def unreadable(base, tip):
            if base == landed:
                raise ValueError("unavailable")
            return {b"frontend/src/app.jsx"}

        with patch.dict(plan.__globals__, changes=unreadable):
            result = group_plan("merge_group", head, entry, head, "", landed=landed)
            self.assertTrue(result["flags"]["ordinary_update"])
            self.assertIsNone(result["update_diff_base"])
        # Every other event ignores the landed base (pull requests: see
        # test_a_pull_request_plan_ignores_the_landed_base).
        for event in ("push", "schedule", "workflow_dispatch"):
            result = group_plan(event, head, head, head, "", landed=landed)
            self.assertTrue(result["flags"]["ordinary_update"], event)
            self.assertIsNone(result["update_diff_base"], event)

    def test_update_ci_loader_passes_the_landed_base_to_the_policy(self):
        driver = bootstrap("update-ci.yml")
        self.write(".github/scripts/ci_scope.py", (SCRIPTS / "ci_scope.py").read_text())
        landed = self.commit()
        self.write("frontend/src/app.jsx")
        entry = self.commit()
        self.write("docs/page.mdx")
        head = self.commit()

        def run(landed_base, switch="on"):
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "outputs"
                env = dict(
                    os.environ,
                    BASE_SHA=entry,
                    HEAD_SHA=head,
                    LANDED_BASE_SHA=landed_base,
                    MERGE_GROUP_SCOPE=switch,
                    CI_SCOPE_MODE="",
                    GITHUB_SHA=head,
                    GITHUB_EVENT_NAME="merge_group",
                    GITHUB_OUTPUT=str(output),
                    RUNNER_TEMP=temp,
                )
                subprocess.run(
                    ["bash", "-ec", driver], env=env, check=True, capture_output=True
                )
                return dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )

        result = run(landed)
        self.assertEqual(result["ordinary_update"], "false")
        self.assertEqual(json.loads(result["scope"])["update_diff_base"], landed)
        # The landed step failed or timed out: every ordinary job runs.
        self.assertEqual(run("")["ordinary_update"], "true")
        # Empty (an unset variable) or any value but exactly "on": all run.
        for switch in ("", "true", "On", "on "):
            with self.subTest(switch=switch):
                result = run(landed, switch)
                self.assertEqual(result["ordinary_update"], "true")
                self.assertIsNone(json.loads(result["scope"])["update_diff_base"])

    def collector(self, base, head, fetch=0, tested=None):
        """fi-collector-ci.yml's merge-group selection, as the runner runs it."""
        with tempfile.TemporaryDirectory() as temp:
            wrapper = Path(temp) / "git"
            wrapper.write_text(
                "#!/bin/sh\n"
                '[ "$1" = fetch ] && exit "$FAKE_FETCH_STATUS"\n'
                f'exec "{GIT}" "$@"\n'
            )
            wrapper.chmod(0o700)
            output = Path(temp) / "outputs"
            # The runner's default shell: bash --noprofile --norc -eo pipefail.
            shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
            subprocess.run(
                [*shell, collector_filter()],
                env=dict(
                    os.environ,
                    PATH=temp + os.pathsep + os.environ["PATH"],
                    FAKE_FETCH_STATUS=str(fetch),
                    BASE_SHA=base,
                    HEAD_SHA=head,
                    GITHUB_SHA=tested or head,
                    GITHUB_OUTPUT=str(output),
                ),
                check=True,
                capture_output=True,
            )
            return output.read_text()

    def test_collector_merge_group_runs_for_what_it_lands(self):
        for ahead, own, expected in (
            (None, "futureagi/accounts/views/user.py", "false"),
            (None, "futureagi/tracer/services/clickhouse/v2/span_reader.py", "false"),
            (None, "frontend/src/app.jsx", "false"),
            (None, "docs/page.mdx", "false"),
            (None, "fi-collector/pkg/server/server.go", "true"),
            (None, "deploy/standalone/bin/start", "true"),
            (None, "docker-compose.yml", "true"),
            (None, "futureagi/tracer/services/clickhouse/oss_cdc_install.py", "true"),
            # Read by go test and mounted by the benchmark's compose file.
            (None, "futureagi/tracer/utils/helper.py", "true"),
            (None, "futureagi/.ci/clickhouse-storage-policy.xml", "true"),
            (None, ".github/workflows/fi-collector-ci.yml", "true"),
            (None, ".github/workflows/e2e-ci.yml", "true"),
            (None, ".github/actions/setup-helm-tools/action.yml", "true"),
            (None, ".github/scripts/ci_scope.py", "true"),
            # The entry ahead lands with this group.
            ("fi-collector/main.go", "frontend/src/app.jsx", "true"),
        ):
            with self.subTest(ahead=ahead, own=own):
                landed, _, head = self.queue(ahead, own)
                self.assertEqual(
                    self.collector(landed, head), f"collector={expected}\n"
                )

    def test_collector_merge_group_without_a_landed_base_runs_everything(self):
        landed, entry, head = self.queue(
            "fi-collector/main.go", "frontend/src/app.jsx"
        )
        # Positive controls: the landed base sees the entry ahead, the event
        # base alone would not.
        self.assertEqual(self.collector(landed, head), "collector=true\n")
        self.assertEqual(self.collector(entry, head), "collector=false\n")
        for base, fetch, tested in (
            ("", 0, None),
            ("not-a-sha", 0, None),
            ("a" * 40, 0, None),
            (entry, 1, None),
            (entry, 0, landed),
        ):
            with self.subTest(base=base, fetch=fetch, tested=tested):
                self.assertEqual(
                    self.collector(base, head, fetch, tested), "collector=true\n"
                )

    def test_collector_jobs_wait_for_the_merge_group_selection(self):
        text = COLLECTOR_WORKFLOW.read_text()
        triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        pulled, pushed = (
            re.findall(r'^      - "([^"]+)"$', block, re.MULTILINE)
            for block in triggers.split("  push:\n", 1)
        )
        self.assertGreater(len(pushed), 15)
        self.assertEqual(pulled, pushed)
        listed = re.findall(r"^  '([^']+)'$", collector_filter(), re.MULTILINE)
        self.assertEqual(listed, [*pushed, ".github/**"])
        changes = workflow_job(text, "changes")
        self.assertIn(
            "    if: github.event_name == 'merge_group'"
            " && vars.MERGE_GROUP_SCOPE == 'on'\n",
            changes,
        )
        self.assertIn("        continue-on-error: true\n", changes)
        self.assertIn("basehead: `${branch}...${head_sha}`", changes)
        names = re.findall(
            r"^  ([a-z0-9-]+):$", text.split("\njobs:\n", 1)[1], re.MULTILINE
        )
        self.assertEqual(
            names,
            [
                "changes",
                "collector",
                "integration",
                "otlp-benchmark-smoke",
                "replicated",
                "compose",
            ],
        )
        scope = (
            "!cancelled() && (needs.changes.result != 'success'"
            " || needs.changes.outputs.collector != 'false')"
        )
        # A draft's run skips the heavy jobs (e2e/scripts/draft-skip.test.mjs);
        # compose runs on drafts too, so it carries no draft term.
        not_draft = (
            " && (github.event_name != 'pull_request'"
            " || !github.event.pull_request.draft)"
        )
        for job in names[1:]:
            head = workflow_job(text, job).split("    steps:", 1)[0]
            draft = "" if job == "compose" else not_draft
            self.assertIn("    needs: changes\n", head, job)
            self.assertIn(f"    if: ${{{{ {scope}{draft} }}}}\n", head, job)

    def pull_request(self, *paths, backend_to_queue=True, rollup=False):
        """plan() for a pull request off the base that writes these paths."""
        self.git("checkout", "-qB", "work", self.base)
        for path in paths:
            self.write(path)
        head = self.commit()
        self.git("checkout", "-qB", "candidate", self.base)
        self.git("merge", "-q", "--no-ff", "work", "-m", "event merge")
        tested = self.git("rev-parse", "HEAD")
        return plan(
            "pull_request",
            tested,
            self.base,
            head,
            "",
            backend_to_queue=backend_to_queue,
            rollup=rollup,
        )

    def test_a_pull_request_into_dev_leaves_untouched_backend_to_the_queue(self):
        for paths in (
            ("frontend/src/pages/home.jsx",),
            ("frontend/package.json", "frontend/yarn.lock"),
            ("docs/guide.md", "e2e/flows/login.spec.ts"),
            ("CONTRIBUTING.md", ".git-blame-ignore-revs"),
            ("frontend/src/sections/evals/other.jsx",),
        ):
            with self.subTest(paths=paths):
                result = self.pull_request(*paths)
                self.assertTrue(result["backend_left_to_queue"])
                self.assertFalse(result["flags"]["backend"])
                self.assertFalse(result["flags"]["metrics"])
                # Only the backend suite moves: every other suite keeps its plan.
                full = self.pull_request(*paths, backend_to_queue=False)
                self.assertTrue(full["flags"]["backend"])
                self.assertFalse(full["backend_left_to_queue"])
                for key, value in full["flags"].items():
                    if key not in ("backend", "metrics"):
                        self.assertEqual(result["flags"][key], value, key)
        for paths in (
            # What the backend suite reads from the frontend, e2e and docs trees.
            ("frontend/src/generated/api-contracts/api.zod.ts",),
            ("frontend/src/api/skills/client.js",),
            ("frontend/Dockerfile",),
            ("e2e/stack/e2e.env",),
            ("INSTALLATION.md",),
            ("README.md",),
            ("docs/readme/README.fr.md",),
            # Backend code, CI and Markdown outside the repository root.
            ("frontend/src/pages/home.jsx", "futureagi/tracer/views.py"),
            ("frontend/src/pages/home.jsx", ".github/workflows/backend-ci.yml"),
            ("deploy/README.md",),
            ("futureagi/model_hub/README.md",),
            ("api_contracts/new.json",),
        ):
            with self.subTest(paths=paths):
                result = self.pull_request(*paths)
                self.assertFalse(result["backend_left_to_queue"])
                self.assertTrue(result["flags"]["backend"])
                # Only a Metrics input keeps the Metrics legs (below).
                metrics = any(
                    scope["matches"](scope["METRICS_INPUTS"], path.encode())
                    for path in paths
                )
                self.assertIs(result["flags"]["metrics"], metrics)
                self.assertIs(result["metrics_left_to_queue"], not metrics)

    def test_a_pull_request_into_dev_leaves_the_metrics_suite_to_rollup_and_queue(self):
        for paths in (
            ("futureagi/simulate/views.py",),
            ("futureagi/model_hub/models/x.py", "frontend/src/pages/home.jsx"),
            ("futureagi/accounts/tests/test_x.py",),
            # Not the root conftest: another app's own.
            ("futureagi/simulate/tests/conftest.py",),
        ):
            with self.subTest(paths=paths):
                result = self.pull_request(*paths)
                self.assertTrue(result["flags"]["backend"])
                self.assertFalse(result["flags"]["metrics"])
                self.assertTrue(result["metrics_left_to_queue"])
                self.assertFalse(result["backend_left_to_queue"])
                # Only the Metrics legs move: every other suite keeps its plan.
                full = self.pull_request(*paths, backend_to_queue=False)
                self.assertTrue(full["flags"]["metrics"])
                self.assertFalse(full["metrics_left_to_queue"])
                for key, value in full["flags"].items():
                    if key != "metrics":
                        self.assertEqual(result["flags"][key], value, key)
                # A rollup keeps them: its members meet them before the queue.
                rollup = self.pull_request(*paths, rollup=True)
                self.assertTrue(rollup["flags"]["metrics"])
                self.assertFalse(rollup["metrics_left_to_queue"])
        for paths in (
            # The suite's own app.
            ("futureagi/tracer/views/feed/list.py",),
            ("futureagi/tracer/tests/test_metric_new.py",),
            ("futureagi/simulate/views.py", "futureagi/tracer/models/project.py"),
            # Frontend fixtures the suite compares against.
            ("frontend/src/sections/derived-metrics/__tests__/fixtures/builder-wire.json",),
            ("frontend/src/sections/dashboards/__tests__/fixtures/savedMetricResponse.json",),
            # Paths its requires_ee cases exercise: a person's solo gets no
            # other internal run.
            ("futureagi/ee/usage/services/x.py",),
            ("futureagi/tfc/capabilities/retention.py",),
            ("futureagi/tfc/licensing/types.py",),
            # Global inputs.
            ("futureagi/conftest.py",),
            ("futureagi/pytest.ini",),
            ("futureagi/tfc/settings/test.py",),
            ("futureagi/uv.lock",),
            ("futureagi/pyproject.toml",),
            ("futureagi/requirements-test.txt",),
            ("futureagi/docker-compose.test.yml",),
            ("futureagi/.ci/collected_ids.py",),
            ("deploy/clickhouse/users.d/x.xml",),
            (".github/workflows/backend-ci.yml",),
            (".github/scripts/ci_scope.py",),
            (".github/actions/backend-test-packages/database/action.yml",),
            (".github/actions/checkout-ee/action.yml",),
            (".github/actions/release-pointer/action.yml",),
        ):
            with self.subTest(paths=paths):
                result = self.pull_request(*paths)
                self.assertTrue(result["flags"]["backend"])
                self.assertTrue(result["flags"]["metrics"])
                self.assertFalse(result["metrics_left_to_queue"])

    def test_merge_groups_pushes_and_unknown_impact_keep_the_metrics_suite(self):
        self.write("futureagi/simulate/views.py")
        head = self.commit()
        for event, base in (("merge_group", self.base), ("push", head)):
            with self.subTest(event=event):
                result = plan(event, head, base, head, "", backend_to_queue=True)
                self.assertTrue(result["flags"]["metrics"])
                self.assertFalse(result["metrics_left_to_queue"])

        def unreadable(base, tip):
            raise ValueError("unavailable")

        with patch.dict(plan.__globals__, changes=unreadable):
            result = self.pull_request("futureagi/simulate/views.py")
        self.assertIsNone(result["path_count"])
        self.assertTrue(result["flags"]["metrics"])
        self.assertFalse(result["metrics_left_to_queue"])

    def test_every_metrics_input_names_tracked_files_and_covers_the_suite(self):
        tracked = subprocess.run(
            [GIT, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
        ).stdout.split(b"\0")[:-1]
        for pattern in scope["METRICS_INPUTS"]:
            with self.subTest(pattern=pattern):
                self.assertTrue(
                    any(scope["matches"]((pattern,), path) for path in tracked)
                )
        # The suite's modules, as futureagi/tracer/tests/conftest.py marks them
        # via the single source of truth in futureagi/.ci/suite_paths.py.
        conftest = (ROOT / "futureagi/tracer/tests/conftest.py").read_text()
        self.assertIn(
            "METRICS_SUITE_MODULES = _SUITE_PATHS.METRICS_SUITE_MODULES", conftest
        )
        suite_paths = runpy.run_path(str(ROOT / "futureagi/.ci/suite_paths.py"))
        modules = suite_paths["METRICS_SUITE_MODULES"]
        suite = [
            path.relative_to(ROOT).as_posix()
            for pattern in modules
            for path in (ROOT / "futureagi/tracer/tests").glob(pattern)
        ]
        self.assertTrue(suite)
        for path in suite + [
            "futureagi/tracer/tests/conftest.py",
            "futureagi/.ci/suite_paths.py",
        ]:
            self.assertTrue(scope["matches"](scope["METRICS_INPUTS"], path.encode()), path)
        # Every frontend file a suite module names (a quoted "frontend/..."
        # literal) keeps the Metrics legs when it changes.
        read = set()
        for path in suite:
            for literal in re.findall(r"[\"'](frontend/[^\"']+)[\"']", (ROOT / path).read_text()):
                if (ROOT / literal).exists():
                    read.add(literal)
        self.assertTrue(read)
        for literal in sorted(read):
            with self.subTest(reads=literal):
                self.assertTrue(scope["matches"](scope["METRICS_INPUTS"], literal.encode()))

    def test_a_rollup_is_its_head_branch_the_train_names(self):
        approval = runpy.run_path(str(SCRIPTS / "devflow_approval.py"))
        self.assertEqual(scope["ROLLUP_PREFIX"], approval["TRAIN_BRANCH_PREFIX"])
        seen = []

        def fake(*args, **kwargs):
            seen.append(kwargs["rollup"])
            return {"flags": {}}

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_SHA": "1" * 40,
            "BASE_SHA": "2" * 40,
            "HEAD_SHA": "3" * 40,
            "GITHUB_BASE_REF": "dev",
            "CI_FULL_LABEL": "false",
        }
        with tempfile.NamedTemporaryFile() as output:
            for head, expected in (
                ("chore/devflow-train-20261208-1", True),
                ("feat/TH-1-chore/devflow-train-x", False),
                ("chore/devflow-trainx", False),
                (None, False),
            ):
                case = {**env, "GITHUB_OUTPUT": output.name}
                if head is not None:
                    case["GITHUB_HEAD_REF"] = head
                with (
                    self.subTest(head=head),
                    patch.dict(os.environ, case, clear=True),
                    patch.dict(scope["main"].__globals__, plan=fake),
                    patch("builtins.print"),
                ):
                    scope["main"]()
                    self.assertIs(seen[-1], expected)

    def test_merge_groups_pushes_and_unknown_impact_run_the_backend_suite(self):
        self.write("frontend/src/pages/home.jsx")
        head = self.commit()
        for event, base in (("merge_group", self.base), ("push", head)):
            with self.subTest(event=event):
                result = plan(event, head, base, head, "", backend_to_queue=True)
                self.assertFalse(result["backend_left_to_queue"])
                self.assertTrue(result["flags"]["backend"])

        def unreadable(base, tip):
            raise ValueError("unavailable")

        with patch.dict(plan.__globals__, changes=unreadable):
            result = self.pull_request("frontend/src/pages/home.jsx")
        self.assertIsNone(result["path_count"])
        self.assertTrue(result["flags"]["backend"])

    def test_only_backend_ci_into_dev_without_label_or_switch_narrows(self):
        seen = []

        def fake(*args, **kwargs):
            # By keyword, so a new positional parameter cannot shift it.
            seen.append(kwargs["backend_to_queue"])
            return {"flags": {}}

        narrow = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_SHA": "1" * 40,
            "BASE_SHA": "2" * 40,
            "HEAD_SHA": "3" * 40,
            "GITHUB_BASE_REF": "dev",
            "CI_FULL_LABEL": "false",
        }
        cases = (
            ({}, True),
            ({"GITHUB_BASE_REF": "main"}, False),
            ({"CI_FULL_LABEL": "true"}, False),
            # E2E CI and Update CI run this policy without reading the label.
            ({"CI_FULL_LABEL": ""}, False),
            ({"CI_FULL_LABEL": None}, False),
            ({"BACKEND_FULL_ON_PULL_REQUESTS": "on"}, False),
        )
        with tempfile.NamedTemporaryFile() as output:
            for change, expected in cases:
                env = {**narrow, **change, "GITHUB_OUTPUT": output.name}
                env = {key: value for key, value in env.items() if value is not None}
                with (
                    self.subTest(change=change),
                    patch.dict(os.environ, env, clear=True),
                    patch.dict(scope["main"].__globals__, plan=fake),
                    patch("builtins.print"),
                ):
                    scope["main"]()
                    self.assertIs(seen[-1], expected)

    def test_backend_ci_reads_the_label_live_and_reports_what_ran(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        changes = workflow_job(workflow, "changes")
        self.assertIn(
            "    permissions:\n      contents: read\n      pull-requests: read", changes
        )
        label = changes.split("      - name: Read the ci:full label\n", 1)[1]
        label = label.split("      - name: ", 1)[0]
        self.assertIn("        if: github.event_name == 'pull_request'\n", label)
        script = textwrap.dedent(label.split("        run: |\n", 1)[1])
        for live, status, expected in (
            ("dev\nbackend", 0, "full=false\nxdist=false"),
            ("dev\nbackend\nci:full", 0, "full=true\nxdist=false"),
            # ci:xdist runs the shards with pytest workers (test_backend_pytest_workers.py).
            ("dev\nci:xdist", 0, "full=false\nxdist=true"),
            # Retargeted off dev: main has no merge queue.
            ("main\nbackend", 0, "full=true\nxdist=false"),
            # A failed read keeps the suite, in one process.
            ("", 1, "full=true\nxdist=false"),
        ):
            with self.subTest(live=live), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                gh = tmp / "gh"
                gh.write_text(
                    '#!/bin/sh\nprintf "%s\\n" "$FAKE_LIVE"\nexit $FAKE_EXIT\n'
                )
                gh.chmod(0o755)
                env = {
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "FAKE_LIVE": live,
                    "FAKE_EXIT": str(status),
                    "GITHUB_OUTPUT": str(tmp / "out"),
                    "GITHUB_REPOSITORY": "o/r",
                    "PR": "7",
                }
                subprocess.run(
                    ["bash", "-ec", script], env=env, capture_output=True, check=True
                )
                self.assertEqual((tmp / "out").read_text(), expected + "\n")
        self.assertIn("CI_FULL_LABEL: ${{ steps.label.outputs.full }}", changes)
        self.assertIn(
            "BACKEND_FULL_ON_PULL_REQUESTS: ${{ vars.BACKEND_FULL_ON_PULL_REQUESTS }}",
            changes,
        )
        # The aggregate's summary, the part of its script before the verdict.
        script = workflow_job(workflow, "backend-tests").split("        run: |\n")[1]
        summary = textwrap.dedent(script.split("          jq -e '\n", 1)[0])
        self.assertTrue(summary.endswith('} >> "$GITHUB_STEP_SUMMARY" || true\n'))
        for scope_json, backend, expected in (
            ('{"backend_left_to_queue": true}', "false", "no app ran"),
            ('{"backend_left_to_queue": false}', "true", "Every app ran"),
            (
                '{"backend_left_to_queue": false, "metrics_left_to_queue": true}',
                "true",
                "ran without the Metrics suite",
            ),
            # A base policy older than this field.
            ('{"reason": "full control"}', "true", "Every app ran"),
            ('{"reason": "empty diff"}', "false", "not selected: empty diff."),
        ):
            with self.subTest(scope=scope_json), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "summary.md"
                env = {
                    "PATH": os.environ["PATH"],
                    "SCOPE": scope_json,
                    "BACKEND": backend,
                }
                subprocess.run(
                    ["bash", "-ec", summary],
                    env={**env, "GITHUB_STEP_SUMMARY": str(out)},
                    check=True,
                )
                self.assertIn(expected, out.read_text())
        # An unwritable summary never fails the verdict step.
        subprocess.run(
            ["bash", "-ec", summary],
            env={"PATH": os.environ["PATH"], "GITHUB_STEP_SUMMARY": "/nonexistent/x"},
            capture_output=True,
            check=True,
        )

    def test_diverged_pr_selects_head_diff_but_records_actual_merge_tree(self):
        self.git("checkout", "-qb", "work")
        self.write(".git-blame-ignore-revs")
        head = self.commit()
        self.git("checkout", "-q", "dev")
        self.write("new-root/input")
        base = self.commit()
        self.git("merge", "-q", "--no-ff", "work", "-m", "event merge")
        tested = self.git("rev-parse", "HEAD")
        result = plan("pull_request", tested, base, head, "qualified")
        self.assertEqual(
            (self.base, head, base, tested),
            tuple(
                result[k]
                for k in ("diff_base", "diff_head", "policy_base", "tested_commit")
            ),
        )
        self.assertFalse(result["flags"]["backend"])
        with self.assertRaises(ValueError):
            plan("pull_request", tested, self.base, head, "qualified")

    def test_retarget_with_unchanged_head_includes_path_renamed_by_new_base(self):
        old = "BRANCH_NAMING_CONVENTION.md"
        self.git("checkout", "-qb", "work")
        self.write(old, "edited on head")
        head = self.commit()
        self.git("checkout", "-q", "dev")
        self.git("merge", "-q", "--no-ff", "work", "-m", "first base")
        tested = self.git("rev-parse", "HEAD")
        first = plan("pull_request", tested, self.base, head, "qualified")
        self.assertFalse(first["proposed"])

        self.git("checkout", "-qb", "retarget", self.base)
        Path(old).rename("Dockerfile")
        base = self.commit()
        self.git("merge", "-q", "--no-ff", "work", "-m", "new base")
        tested = self.git("rev-parse", "HEAD")
        self.assertEqual(scope["changes"](base, tested), {b"Dockerfile"})
        result = plan("pull_request", tested, base, head, "qualified")
        self.assertEqual(result["path_count"], 2)
        self.assertTrue(all(result["flags"][k] for k in (*scope["SUITES"], "built")))
        for missing in ((self.base, head), (base, tested)):

            def diff(a, b, missing=missing):
                if (a, b) == missing:
                    raise ValueError("unavailable")
                return {old.encode()}

            with patch.dict(plan.__globals__, changes=diff):
                flags = plan("pull_request", tested, base, head, "qualified")["flags"]
                self.assertTrue(all(flags.values()), missing)

    def test_required_workflows_start_only_on_code_events(self):
        # A run for any other activity type (a body or title edit, a label)
        # becomes its workflow's newest suite for the head commit, and GitHub
        # then ignores the older suite's required check, so the PR cannot be
        # enqueued (#4332, #4001). These workflows therefore never start on
        # one, and nothing in them depends on such an event. Backend CI and
        # E2E CI also start on ready_for_review: a draft's runs skip their
        # heavy jobs, and marking it ready starts the full run. Their gate is
        # never skipped: it runs, and its draft step fails it on a draft's run.
        draft_step = (
            "      - name: Fail while the pull request is a draft\n"
            "        if: ${{ !cancelled() && github.event_name == 'pull_request'"
            " && github.event.pull_request.draft }}\n"
        )
        for workflow, job, check, types, draft in (
            (
                "backend-ci",
                "backend-tests",
                "Backend Tests Pass",
                "opened, synchronize, reopened, ready_for_review",
                True,
            ),
            (
                "e2e-ci",
                "e2e-tests",
                "E2E Tests Pass",
                "opened, synchronize, reopened, ready_for_review",
                True,
            ),
            (
                "python-lint",
                "python-lint-pass",
                "Python Lint Pass",
                "opened, synchronize, reopened",
                False,
            ),
        ):
            text = (SCRIPTS.parent / "workflows" / (workflow + ".yml")).read_text()
            with self.subTest(workflow=workflow):
                self.assertRegex(
                    text,
                    r"(?m)^  pull_request:\n(?:    #.*\n)*"
                    rf"    types: \[{re.escape(types)}\]\n",
                )
                for expression in (
                    "github.event.action",
                    "github.event.changes",
                    "github.event.label",
                    "metadata edit",
                ):
                    self.assertNotIn(expression, text)
                block = re.search(
                    rf"(?ms)^  {job}:\n(.*?)(?=^  [a-z0-9_-]+:\n|\Z)", text
                )[1]
                self.assertRegex(block, rf"(?m)^    name: {check}( #.*)?$")
                self.assertIn("    if: ${{ always() }}\n", block)
                if draft:
                    self.assertIn(draft_step, block)
                suffix = (
                    "-candidate"
                    if workflow == "python-lint"
                    else "-${{ github.workflow == 'Retarget proof' && github.run_id || 'candidate' }}"
                )
                self.assertRegex(text, rf"(?m)^  group: .*{re.escape(suffix)}$")

    def test_only_retarget_proof_runs_leave_the_candidate_group(self):
        # Pull request and merge-group runs, direct or through the merge
        # queue's call, keep today's "candidate" group, so one run per PR is
        # active and a newer push cancels the older one. Only Retarget proof's
        # calls get a group of their own: they never cancel, and are never
        # cancelled by, a pull request's real runs.
        expression = (
            "github.workflow == 'Retarget proof' && github.run_id || 'candidate'"
        )

        def suffix(workflow_name, run_id):
            # GitHub's && and || return operand values, like Python's.
            return (workflow_name == "Retarget proof" and run_id) or "candidate"

        for name in ("Backend CI", "E2E CI", "Backend merge queue"):
            self.assertEqual(suffix(name, "45079002539"), "candidate", name)
        self.assertEqual(suffix("Retarget proof", "45079002539"), "45079002539")
        for workflow in ("backend-ci", "e2e-ci"):
            text = (SCRIPTS.parent / "workflows" / (workflow + ".yml")).read_text()
            with self.subTest(workflow=workflow):
                self.assertEqual(text.count(expression), 1)
                self.assertIn(
                    "    inputs:\n      job_prefix:\n",
                    text.split("  workflow_call:\n", 1)[1],
                )
                # Empty by default: today's job names hold.
                block = text.split("      job_prefix:\n", 1)[1].split(
                    "\n    outputs:", 1
                )[0]
                self.assertIn('        default: ""', block)
        proof = (SCRIPTS.parent / "workflows/retarget-proof.yml").read_text()
        self.assertIn("name: Retarget proof\n", proof)

    def test_update_ci_metadata_events_start_no_jobs(self):
        # Update CI is not required and still starts on edits and labels:
        # update-rehearsal starts the Real rehearsals. Any other label,
        # e2e-standalone included (it only sets the plan's E2E fields, which
        # no job here reads), and a title or body edit start a run with no jobs.
        edit = "github.event.action == 'edited' && !github.event.changes.base && (github.event.changes.body || github.event.changes.title)"
        metadata = (
            "(("
            + edit
            + ") || (github.event.action == 'labeled' && github.event.label.name != 'update-rehearsal'))"
        )
        text = (SCRIPTS.parent / "workflows/update-ci.yml").read_text()
        self.assertIn(
            "  pull_request:\n    types: [opened, synchronize, reopened, edited, labeled, ready_for_review]",
            text,
        )
        self.assertIn(metadata + " && github.run_id || 'candidate'", text)
        self.assertIn("  changes:\n    if: ${{ !" + metadata + " }}", text)
        # No job keeps a narrower guard, so a stray label starts none.
        self.assertNotIn("!(" + edit + ")", text)

    def test_backend_aggregate_ignores_optional_extended_overlay(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        aggregate = workflow_job(workflow, "backend-tests")
        verdict = aggregate.split("          jq -e '\n", 1)[1].split(
            '          \' <<<"$NEEDS"', 1
        )[0]
        shards = json.dumps(
            {"include": [{"suite": "main", "name": "pytest", "group": n} for n in (1, 2)]}
        )
        required = {
            "changes": {
                "result": "success",
                "outputs": {
                    "backend": "true",
                    # Only main legs are planned: the Metrics flag must agree.
                    "metrics": "false",
                    "update_safety": "false",
                    "executor_base": "false",
                    "internal": "true",
                    "shards": shards,
                },
            },
            "policy-self-test": {"result": "success"},
            "update-safety": {"result": "success"},
            "code-executor-base-pin": {"result": "skipped"},
            # Shards ran hosted (test); the GCE watchdog, its result reader
            # and the hosted rerun of preempted GCE shards were skipped
            # (routing off).
            "gce": {"result": "skipped"},
            "gce-result": {"result": "skipped"},
            "gce-rerun": {"result": "skipped"},
        }
        for job in (
            "plan",
            "test",
            "attachment-schema-isolated",
            "collection",
            "terminal-parity",
            "owned-session",
            "saml-multiworker",
            "migrated-database",
            "agentic-eval",
            "slim-smoke",
        ):
            required[job] = {"result": "success"}

        def accepts(needs):
            return (
                subprocess.run(
                    ["jq", "-e", verdict],
                    input=json.dumps(needs),
                    text=True,
                    capture_output=True,
                ).returncode
                == 0
            )

        span = aggregate.split("    needs:", 1)[1].split("    if:", 1)[0]
        # Job names only: drop YAML comments between the needs list and the condition.
        dependencies = "\n".join(line.split("#", 1)[0] for line in span.splitlines())
        with self.subTest(case="required dependencies"):
            # queue-pool only picks this job's runner; the verdict never reads it.
            self.assertEqual(
                set(re.findall(r"[a-z][a-z0-9-]*", dependencies)),
                set(required) | {"queue-pool"},
            )
            self.assertNotIn("queue-pool", verdict)
        for overlay in (None, "success", "skipped", "failure", "cancelled"):
            with self.subTest(extended_overlay=overlay):
                needs = dict(required)
                if overlay is not None:
                    needs["extended-overlay"] = {"result": overlay}
                self.assertTrue(accepts(needs))
        for job, expected in required.items():
            with self.subTest(wrong_result=job):
                wrong = "success" if expected["result"] == "skipped" else "skipped"
                self.assertFalse(
                    accepts({**required, job: {**expected, "result": wrong}})
                )
        # The same verdict when the shards ran on the GCE pool: the watchdog
        # chose gce and the GCE run reports every planned shard successful.
        watchdog = {"result": "success", "outputs": {"leg": "gce", "run_id": "200", "run_attempt": "1"}}
        every = json.dumps({"main/1": "success", "main/2": "success"})
        gce = {
            **required,
            "test": {"result": "skipped"},
            "gce": watchdog,
            "gce-result": {"result": "success", "outputs": {"shards": every}},
        }
        with self.subTest(case="shards on the GCE pool"):
            self.assertTrue(accepts(gce))
        for wrong in ("failure", "cancelled", "skipped"):
            with self.subTest(gce_result=wrong):
                self.assertFalse(accepts({**gce, "gce-result": {"result": wrong, "outputs": {}}}))
                self.assertFalse(accepts({**gce, "gce": {"result": wrong, "outputs": {}}}))
        for shard in ("failure", "running", "none"):
            with self.subTest(gce_shard=shard):
                one = json.dumps({"main/1": "success", "main/2": shard})
                self.assertFalse(accepts({**gce, "gce-result": {"result": "success", "outputs": {"shards": one}}}))
        with self.subTest(case="both shard legs ran"):
            self.assertFalse(accepts({**gce, "test": {"result": "success"}}))
        with self.subTest(case="neither leg ran"):
            self.assertFalse(accepts({**required, "test": {"result": "skipped"}}))
        # Fallback to hosted: the GCE run is read to the end and must show no
        # shard verdict of its own.
        fallback = {
            **required,
            "gce": {"result": "success", "outputs": {"leg": "hosted", "run_id": "200", "run_attempt": "1"}},
            "gce-result": {"result": "success", "outputs": {"shards": json.dumps({"main/1": "none", "main/2": "none"})}},
        }
        with self.subTest(case="fallback to hosted"):
            self.assertTrue(accepts(fallback))
        with self.subTest(case="fallback after a GCE shard concluded"):
            ran = json.dumps({"main/1": "none", "main/2": "success"})
            self.assertFalse(accepts({**fallback, "gce-result": {"result": "success", "outputs": {"shards": ran}}}))
        # Spot preemption: a GCE shard whose runner was proven lost passes
        # only through its hosted rerun (gce-rerun), which lists exactly the
        # preempted shards. test_gce_route.py VerdictTest runs the same
        # verdict on the result reader's own outputs.
        lost = json.dumps({"main/1": "success", "main/2": "preempted"})
        again = json.dumps({"include": [{"suite": "main", "name": "pytest", "group": 2}]})
        preempted = {
            **gce,
            "gce-result": {"result": "success", "outputs": {"shards": lost, "rerun": again}},
            "gce-rerun": {"result": "success"},
        }
        with self.subTest(case="preempted, then the hosted rerun passed"):
            self.assertTrue(accepts(preempted))
        for wrong in ("failure", "cancelled", "skipped"):
            with self.subTest(case="preempted, rerun", rerun=wrong):
                self.assertFalse(accepts({**preempted, "gce-rerun": {"result": wrong}}))
        other = json.dumps({"include": [{"suite": "main", "name": "pytest", "group": 1}]})
        for rerun in ("", other, "{", json.dumps({"include": "x"})):
            with self.subTest(case="rerun not exactly the preempted shards", rerun=rerun):
                self.assertFalse(accepts({**preempted, "gce-result": {
                    "result": "success", "outputs": {"shards": lost, "rerun": rerun}}}))
        with self.subTest(case="a rerun without a preempted shard"):
            self.assertFalse(accepts({**gce, "gce-rerun": {"result": "success"}}))
        with self.subTest(case="a preempted shard after a fallback counts as a second leg"):
            self.assertFalse(accepts({**fallback, "gce-result": {"result": "success", "outputs": {
                "shards": json.dumps({"main/1": "none", "main/2": "preempted"})}}}))
        changes = required["changes"]
        for flag in changes["outputs"]:
            with self.subTest(invalid_flag=flag):
                invalid = {**changes["outputs"], flag: ""}
                self.assertFalse(
                    accepts({**required, "changes": {**changes, "outputs": invalid}})
                )

    def test_backend_aggregate_passes_a_pull_request_that_left_backend_to_the_queue(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        aggregate = workflow_job(workflow, "backend-tests")
        verdict = aggregate.split("          jq -e '\n", 1)[1]
        verdict = verdict.split('          \' <<<"$NEEDS"', 1)[0]
        skipped = {
            "changes": {
                "result": "success",
                "outputs": {
                    "backend": "false",
                    "metrics": "false",
                    # Update safety still runs for any non-empty diff.
                    "update_safety": "true",
                    "executor_base": "false",
                    "internal": "true",
                    "shards": json.dumps({"include": []}),
                },
            },
            "policy-self-test": {"result": "success"},
            "update-safety": {"result": "success"},
        }
        for job in (
            "code-executor-base-pin",
            "plan",
            "gce",
            "test",
            "gce-result",
            "gce-rerun",
            "attachment-schema-isolated",
            "collection",
            "terminal-parity",
            "owned-session",
            "saml-multiworker",
            "migrated-database",
            "agentic-eval",
            "slim-smoke",
        ):
            skipped[job] = {"result": "skipped"}

        def accepts(needs):
            return (
                subprocess.run(
                    ["jq", "-e", verdict],
                    input=json.dumps(needs),
                    text=True,
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            )

        self.assertTrue(accepts(skipped))
        for job in ("test", "plan", "collection", "slim-smoke", "update-safety"):
            with self.subTest(job=job):
                wrong = "failure" if job == "update-safety" else "success"
                self.assertFalse(accepts({**skipped, job: {"result": wrong}}))
        planned = json.dumps(
            {"include": [{"suite": "main", "name": "pytest", "group": 1}]}
        )
        changes = skipped["changes"]
        outputs = {**changes["outputs"], "shards": planned}
        with self.subTest(case="legs planned for a skipped suite"):
            self.assertFalse(
                accepts({**skipped, "changes": {**changes, "outputs": outputs}})
            )

    def test_backend_aggregate_passes_a_run_that_left_the_metrics_legs_out(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        aggregate = workflow_job(workflow, "backend-tests")
        verdict = aggregate.split("          jq -e '\n", 1)[1]
        verdict = verdict.split('          \' <<<"$NEEDS"', 1)[0]
        main = [{"suite": "main", "name": "pytest", "group": n} for n in (1, 2)]
        needs = {
            "changes": {
                "result": "success",
                "outputs": {
                    "backend": "true",
                    "metrics": "false",
                    "update_safety": "true",
                    "executor_base": "false",
                    "internal": "true",
                    "shards": json.dumps({"include": main}),
                },
            },
            "policy-self-test": {"result": "success"},
            "update-safety": {"result": "success"},
            "code-executor-base-pin": {"result": "skipped"},
            "gce": {"result": "skipped"},
            "gce-result": {"result": "skipped"},
            "gce-rerun": {"result": "skipped"},
        }
        for job in ("plan", "test", "collection", "terminal-parity", "owned-session",
                    "saml-multiworker", "migrated-database", "agentic-eval", "slim-smoke"):
            needs[job] = {"result": "success"}
        # The isolated attachment schema leg runs with the backend suite,
        # Metrics or not, so the aggregate requires it too.
        needs["attachment-schema-isolated"] = {"result": "success"}

        def accepts(case):
            return subprocess.run(
                ["jq", "-e", verdict], input=json.dumps(case), text=True,
                capture_output=True, check=False,
            ).returncode == 0

        self.assertTrue(accepts(needs))
        # Any leg or job that ran and failed is still red.
        for job in ("test", "collection", "terminal-parity", "owned-session", "agentic-eval"):
            with self.subTest(failed=job):
                self.assertFalse(accepts({**needs, job: {"result": "failure"}}))
        self.assertFalse(accepts({**needs, "attachment-schema-isolated": {"result": "failure"}}))
        # Metrics without the backend suite is no plan Backend CI makes.
        outputs = {**needs["changes"]["outputs"], "backend": "false", "metrics": "true",
                   "shards": json.dumps({"include": []})}
        skipped = {**needs, "changes": {**needs["changes"], "outputs": outputs}}
        for job in ("plan", "test", "collection", "terminal-parity", "owned-session",
                    "saml-multiworker", "migrated-database", "agentic-eval", "slim-smoke"):
            skipped[job] = {"result": "skipped"}
        skipped["attachment-schema-isolated"] = {"result": "skipped"}
        self.assertFalse(accepts(skipped))
        # The Metrics flag and the planned matrix must agree, both ways.
        full = main + [{"suite": "metrics", "name": "metrics", "group": 1}]
        for metrics, legs, ok in (
            ("true", full, True),
            ("true", main, False),  # Metrics wanted, no Metrics leg planned
            ("false", full, False),  # Metrics leg planned, flag off
        ):
            with self.subTest(metrics=metrics, legs=len(legs)):
                outputs = {**needs["changes"]["outputs"], "metrics": metrics,
                           "shards": json.dumps({"include": legs})}
                self.assertIs(accepts({**needs, "changes": {**needs["changes"], "outputs": outputs}}), ok)

    def test_the_shard_matrix_has_metrics_legs_only_when_metrics_is_due(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        step = workflow.split("      - id: shards\n", 1)[1].split("\n      # Draft", 1)[0]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])
        env = {"PATH": os.environ["PATH"], "SPLITS": "3", "METRICS_SPLITS": "2",
               "AGENTIC_EVAL_SPLITS": "1"}
        for backend, metrics, suites in (
            ("true", "true", {"main": 3, "metrics": 2, "agentic_eval": 1}),
            ("true", "false", {"main": 3, "agentic_eval": 1}),
            ("false", "false", {}),
        ):
            with self.subTest(backend=backend, metrics=metrics), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                subprocess.run(
                    ["bash", "-ec", script],
                    env={**env, "BACKEND": backend, "METRICS": metrics,
                         "AGENTIC_EVAL": backend, "GITHUB_OUTPUT": str(out)},
                    check=True, capture_output=True,
                )
                outputs = dict(
                    line.split("=", 1) for line in out.read_text().splitlines()
                )
                legs = json.loads(outputs["matrix"])["include"]
                found = {}
                for leg in legs:
                    found[leg["suite"]] = found.get(leg["suite"], 0) + 1
                self.assertEqual(found, suites)
                # The suite term never changes: fewer legs, same -m expressions.
                for leg in legs:
                    self.assertEqual(leg["markers"], {
                        "main": "not metrics and not agentic_eval",
                        "metrics": "metrics", "agentic_eval": "agentic_eval"}[leg["suite"]])
        # Metrics without the backend suite fails the step. Bash 3.2 (macOS)
        # does not exit on a failed [[ ]] under set -e; the runners' bash does.
        major = subprocess.run(
            ["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
        ).stdout.strip()
        if int(major) < 4:
            return
        result = subprocess.run(
            ["bash", "-ec", script],
            env={**env, "BACKEND": "false", "METRICS": "true", "AGENTIC_EVAL": "false",
                 "GITHUB_OUTPUT": os.devnull},
            capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_overlay_requires_an_internal_event_in_the_upstream_repository(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        selector = workflow.split("      - id: overlay\n")[1].split(
            "      - id: shards"
        )[0]
        script = textwrap.dedent(selector.split("        run: |\n")[1])
        upstream = "future-agi/future-agi"
        fork = "fork/future-agi"
        queue = "Backend merge queue"
        for repo, event, head_repo, members, wanted, caller in (
            (upstream, "pull_request", upstream, [], "true", "Backend CI"),
            (upstream, "pull_request", fork, [], "false", "Backend CI"),
            (upstream, "pull_request", "", [], "false", "Backend CI"),
            # Retarget proof forwards no secrets: an OSS run, like the queue.
            (upstream, "pull_request", upstream, [], "false", "Retarget proof"),
            (upstream, "pull_request", fork, [], "false", "Retarget proof"),
            (upstream, "merge_group", "", [upstream, upstream], "false", queue),
            (upstream, "merge_group", "", [upstream, fork], "false", queue),
            (upstream, "push", "", [], "true", "Backend CI"),
            (upstream, "workflow_dispatch", "", [], "true", "Backend CI"),
            (upstream, "schedule", "", [], "true", "Backend CI"),
            (fork, "push", "", [], "false", "Backend CI"),
            (fork, "workflow_dispatch", "", [], "false", "Backend CI"),
            (fork, "schedule", "", [], "false", "Backend CI"),
            (fork, "pull_request", fork, [], "false", "Backend CI"),
        ):
            with self.subTest(
                repo=repo, event=event, members=members, head=head_repo, caller=caller
            ):
                # Both group compositions produce the same GitHub event shape:
                # the head is a synthetic ref, not the provenance of its members.
                payload = (
                    {
                        "merge_group": {
                            "head_ref": "refs/heads/gh-readonly-queue/dev/group"
                        }
                    }
                    if members
                    else {}
                )
                self.write("event", json.dumps(payload))
                output = Path("output").resolve()
                output.write_text("")
                subprocess.run(
                    ["bash", "-eu", "-c", script],
                    check=True,
                    env=dict(
                        os.environ,
                        GITHUB_EVENT_NAME=event,
                        GITHUB_WORKFLOW=caller,
                        GITHUB_REPOSITORY=repo,
                        PR_HEAD_REPO=head_repo,
                        GITHUB_EVENT_PATH=str(Path("event").resolve()),
                        GITHUB_OUTPUT=str(output),
                    ),
                )
                self.assertEqual(output.read_text().strip(), "internal=" + wanted)
        changes = workflow.split("  changes:\n")[1].split("\n  update-safety:")[0]
        self.assertNotIn("test_ci_scope.py", changes)
        self.assertIn('.["policy-self-test"].result == "success"', workflow)
        steps = workflow.split("\n      - ")
        # The off-pool shard guard reads only whether the token is set (a
        # boolean, never the value) and fails its job when it is.
        (off_pool_guard,) = [s for s in steps if "id: off-pool-guard\n" in s]
        self.assertEqual(
            [
                line.strip()
                for line in off_pool_guard.splitlines()
                if "secrets." in line
            ],
            ["HAS_EE_TOKEN: ${{ secrets.EE_REPO_READ_TOKEN != '' }}"],
        )
        token_steps = [
            s
            for s in steps
            if ("secrets.EE_REPO_READ_TOKEN" in s or "with: *ee_checkout" in s)
            and s is not off_pool_guard
        ]
        self.assertEqual(
            len(token_steps), 4
        )  # the run's one pick, shards, independent control, cloud suite
        guards = [
            next(
                line.strip()
                for line in s.splitlines()
                if line.startswith("        if:")
            )
            for s in token_steps
        ]
        self.assertEqual(guards, ["if: env.IS_INTERNAL_RUN == 'true'"] * 4)
        for step in token_steps:
            self.assertRegex(
                step,
                r"uses: future-agi/future-agi/\.github/actions/checkout-ee@[a-f0-9]{40}\n",
            )
        self.assertIn(
            "IS_INTERNAL_RUN: ${{ needs.changes.outputs.internal }}", workflow
        )
        # test, migrated-database, extended-overlay, and gce-rerun (which
        # runs the test job's own steps, by alias, for a preempted GCE shard:
        # its EE checkout step is that same guarded step).
        self.assertEqual(workflow.count("env: *backend_database_env"), 4)

    def test_loader_uses_base_policy_and_bootstraps_conservatively(self):
        driver = bootstrap("backend-ci.yml")
        for name in ("update-ci.yml", "e2e-ci.yml"):
            self.assertEqual(driver, bootstrap(name))

        def run_loader(base, head):
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "outputs"
                env = dict(
                    os.environ,
                    BASE_SHA=base,
                    HEAD_SHA=head,
                    CI_SCOPE_MODE="qualified",
                    GITHUB_SHA=head,
                    GITHUB_EVENT_NAME="merge_group",
                    GITHUB_OUTPUT=str(output),
                    RUNNER_TEMP=temp,
                )
                subprocess.run(
                    ["bash", "-ec", driver],
                    env=env,
                    check=True,
                    capture_output=True,
                )
                return dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )

        self.write(".github/scripts/ci_scope.py", (SCRIPTS / "ci_scope.py").read_text())
        published = self.commit()
        self.assertEqual(
            json.loads(run_loader(self.base, published)["scope"])["version"], 0
        )
        self.write(
            ".github/scripts/ci_scope.py",
            "raise RuntimeError('candidate cannot decide scope')",
        )
        candidate = self.commit()
        result = run_loader(published, candidate)
        self.assertEqual(result["backend"], "true")
        self.assertEqual(json.loads(result["scope"])["policy_base"], published)

    def test_pull_request_plans_from_the_merge_base_tip_not_a_stale_event_base(self):
        # GitHub keeps base.sha at the base tip of the PR's last base sync, while
        # refs/pull/N/merge is built on the current tip. Plan from that tip.
        driver = bootstrap("backend-ci.yml")
        self.write(".github/scripts/ci_scope.py", (SCRIPTS / "ci_scope.py").read_text())
        stale = self.commit()
        self.git("checkout", "-q", "-b", "feature")
        self.write("feature-file")
        head = self.commit()
        self.git("checkout", "-q", "dev")
        self.write("later-dev-file")
        tip = self.commit()
        self.git("merge", "-q", "--no-ff", "--no-edit", "feature")
        merge = self.git("rev-parse", "HEAD")

        def run(base, head_sha):
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "outputs"
                env = dict(
                    os.environ,
                    BASE_SHA=base,
                    HEAD_SHA=head_sha,
                    CI_SCOPE_MODE="qualified",
                    GITHUB_SHA=merge,
                    GITHUB_EVENT_NAME="pull_request",
                    GITHUB_OUTPUT=str(output),
                    RUNNER_TEMP=temp,
                )
                done = subprocess.run(
                    ["bash", "-ec", driver], env=env, capture_output=True, check=False
                )
                if done.returncode:
                    return None
                return dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )

        for base in (stale, tip):
            result = run(base, head)
            self.assertIsNotNone(result, base)
            planned = json.loads(result["scope"])
            self.assertEqual(planned["policy_base"], tip)
            # Only the PR's own change, not what dev gained since the stale base.
            self.assertEqual(planned["path_count"], 1)
        # The head must be the merge's second parent, and the event base an
        # ancestor of its first parent.
        self.assertIsNone(run(stale, tip))
        self.git("checkout", "-q", "--orphan", "unrelated")
        self.write("unrelated-file")
        unrelated = self.commit()
        self.git("checkout", "-q", "--detach", merge)
        self.assertIsNone(run(unrelated, head))

    def test_pr_workflows_cancel_superseded_runs_and_cap_fanout(self):
        workflows = SCRIPTS.parent / "workflows"
        for name in (
            "ci-scope-pilot.yml",
            "devflow-approval-selftest.yml",
            "reviewer-assigner-selftest.yml",
            "worker-release-checks.yml",
        ):
            text = (workflows / name).read_text(encoding="utf-8")
            self.assertIn("\nconcurrency:\n", text, name)
            self.assertIn("cancel-in-progress: true", text, name)
            self.assertIn("${{ github.ref }}", text, name)

        base_digest = (workflows / "base-digest-check.yml").read_text(encoding="utf-8")
        self.assertIn("\nconcurrency:\n", base_digest)
        self.assertIn(
            "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
            base_digest,
        )
        self.assertIn("github.run_id", base_digest)

        expected_cap = (
            "max-parallel: ${{ fromJSON(github.event_name == 'pull_request' "
            "&& github.base_ref != 'main' "
            "&& !startsWith(github.head_ref, 'release-please--') "
            "&& vars.PR_MATRIX_MAX_PARALLEL != '' "
            "&& vars.PR_MATRIX_MAX_PARALLEL != '0' "
            "&& vars.PR_MATRIX_MAX_PARALLEL || '256') }}"
        )
        for workflow_name, job_name, expected_fail_fast in (
            ("backend-ci.yml", "test", "fail-fast: ${{ github.event_name == 'merge_group' }}"),
            ("e2e-ci.yml", "e2e", "fail-fast: false"),
        ):
            job_block = workflow_job(
                (workflows / workflow_name).read_text(encoding="utf-8"), job_name
            )
            self.assertIn(expected_cap, job_block, f"{workflow_name}:{job_name}")
            self.assertIn("github.base_ref != 'main'", job_block, f"{workflow_name}:{job_name}")
            self.assertIn(expected_fail_fast, job_block, f"{workflow_name}:{job_name}")


def receipt_script():
    """The candidate-receipt step's script from backend-ci.yml."""
    workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
    job = workflow_job(workflow, "candidate-receipt")
    script = job.split("        run: |\n", 1)[1].split("\n      - uses:", 1)[0]
    return textwrap.dedent(script)


class ForcedFullScope(unittest.TestCase):
    """CI_FORCE_SCOPE=full (the release gate) never narrows the plan."""

    # The fixture repository only; CandidateScope's tests are not re-run here.
    setUp = CandidateScope.setUp
    git = CandidateScope.git
    write = CandidateScope.write
    commit = CandidateScope.commit

    def metadata_only_group(self, **kwargs):
        self.write("BRANCH_NAMING_CONVENTION.md", "changed")
        head = self.commit()
        return plan("merge_group", head, self.base, head, "qualified", **kwargs)

    def test_forced_full_selects_every_suite_on_a_metadata_only_diff(self):
        narrowed = self.metadata_only_group()
        self.assertEqual(narrowed["mode"], "qualified")
        self.assertFalse(narrowed["flags"]["backend"])
        self.base = self.git("rev-parse", "HEAD~1")
        forced = plan(
            "merge_group",
            self.git("rev-parse", "HEAD"),
            self.base,
            self.git("rev-parse", "HEAD"),
            "qualified",
            force_full=True,
        )
        self.assertEqual(forced["mode"], "full")
        self.assertTrue(forced["forced_full"])
        self.assertEqual(forced["reason"], "forced full scope")
        for key in (*scope["SUITES"], "update_safety", "error_feed_needed"):
            self.assertTrue(forced["flags"][key], key)
        self.assertFalse(forced["backend_left_to_queue"])
        self.assertFalse(forced["metrics_left_to_queue"])
        self.assertIsNone(forced["backend_carried_from"])

    def test_forced_full_on_a_tag_push_is_full(self):
        head = self.git("rev-parse", "HEAD")
        result = plan("push", head, head, head, "", force_full=True)
        self.assertEqual(result["mode"], "full")
        self.assertTrue(all(result["flags"][key] for key in scope["SUITES"]))

    def test_unforced_plans_say_so(self):
        head = self.git("rev-parse", "HEAD")
        self.assertFalse(plan("push", head, head, head, "")["forced_full"])

    def test_forced_scope_accepts_only_empty_or_full(self):
        forced_scope = scope["forced_scope"]
        self.assertFalse(forced_scope({}))
        self.assertFalse(forced_scope({"CI_FORCE_SCOPE": ""}))
        self.assertTrue(forced_scope({"CI_FORCE_SCOPE": "full"}))
        for bad in ("Full", "qualified", "none", "full "):
            with self.assertRaises(ValueError, msg=bad):
                forced_scope({"CI_FORCE_SCOPE": bad})

    def test_main_forwards_the_forced_scope_and_keeps_e2e(self):
        seen = []

        def fake_plan(*args, **kwargs):
            seen.append(kwargs["force_full"])
            return {"flags": {"any": True}}

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_SHA": "1" * 40,
            "BASE_SHA": "2" * 40,
            "HEAD_SHA": "3" * 40,
            "GITHUB_BASE_REF": "dev",
            "CI_FULL_LABEL": "false",
        }
        with (
            tempfile.NamedTemporaryFile() as output,
            patch.dict(os.environ, {**env, "GITHUB_OUTPUT": output.name}, clear=True),
            patch.dict(scope["main"].__globals__, plan=fake_plan),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            scope["main"]()
            os.environ["CI_FORCE_SCOPE"] = "full"
            scope["main"]()
            written = Path(output.name).read_text()
            os.environ["CI_FORCE_SCOPE"] = "narrow"
            with self.assertRaises(ValueError):
                scope["main"]()
        self.assertEqual(seen, [False, True])
        # The unforced pull request into dev leaves E2E to the queue; the
        # forced run keeps it.
        self.assertIn("any=false", written)
        self.assertIn("any=true", written)


class BackendCarry(unittest.TestCase):
    """A push that only merges dev keeps the previous head's green verdict."""

    setUp = CandidateScope.setUp
    git = CandidateScope.git
    write = CandidateScope.write
    commit = CandidateScope.commit
    LINES = "".join(f"line {n}\n" for n in range(20))
    # The pull request's own patch. A Metrics input (#7543), so both runs
    # select the Metrics legs and a receipt without them cannot excuse one.
    PATCH = "futureagi/tracer/views.py"

    def candidate(self, tip, head):
        """The event merge GitHub tests: head merged onto the base tip."""
        self.git("checkout", "-qB", "candidate", tip)
        self.git("merge", "-q", "--no-ff", head, "-m", "event merge")
        return self.git("rev-parse", "HEAD")

    def first_run(self, *paths):
        """The previous head, and its plan and receipt as Backend CI records them."""
        self.write(self.PATCH, self.LINES)
        self.git("checkout", "-q", "dev")
        self.base = self.commit()
        self.git("checkout", "-qB", "work", self.base)
        self.write(self.PATCH, "changed\n" + self.LINES[7:])
        for path in paths:
            self.write(path, "pr")
        before = self.commit()
        tested = self.candidate(self.base, before)
        first = plan("pull_request", tested, self.base, before, "", backend_to_queue=True)
        return before, self.record(first, tested, before)

    def record(self, first, tested, before, metrics="true"):
        """Run the workflow's receipt step against a fake gh; return the receipt."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            gh = tmp / "gh"
            gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_COMMIT"\n')
            gh.chmod(0o755)
            commit = {
                "parents": [{"sha": self.base}, {"sha": before}],
                "commit": {"tree": {"sha": "tree"}},
            }
            env = {
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FAKE_COMMIT": json.dumps(commit),
                "RUNNER_TEMP": str(tmp),
                "GITHUB_REPOSITORY": "o/r",
                "GITHUB_SHA": tested,
                "GITHUB_RUN_ID": "11",
                "GITHUB_RUN_ATTEMPT": "1",
                "KIND": "backend",
                "SCOPE": "internal",
                "PR": "7",
                "HEAD_SHA": before,
                "BASE_REF": "dev",
                "PLAN": json.dumps(first),
                "METRICS": metrics,
            }
            subprocess.run(
                ["bash", "-ec", receipt_script()], env=env, capture_output=True, check=True
            )
            return json.loads((tmp / "ci-candidate/receipt.json").read_text())

    def merge_dev(self, before, dev_file="futureagi/other/models.py", dev_data="dev"):
        """dev moves on; the author merges it. Returns (tip, new head, candidate)."""
        self.git("checkout", "-q", "dev")
        self.write(dev_file, dev_data)
        tip = self.commit()
        self.git("checkout", "-q", "work")
        self.git("merge", "-q", "--no-ff", "dev", "-m", "Merge dev")
        head = self.git("rev-parse", "HEAD")
        return tip, head, self.candidate(tip, head)

    @staticmethod
    def previous(before, receipt, **change):
        return {
            "before": before,
            "run_id": 11,
            "run_attempt": 1,
            "pr": 7,
            "receipt": receipt,
            **change,
        }

    def second_run(self, tip, head, tested, previous, **kwargs):
        kwargs.setdefault("backend_to_queue", True)
        return plan("pull_request", tested, tip, head, "", previous=previous, **kwargs)

    def assert_full(self, result):
        self.assertIsNone(result["backend_carried_from"])
        self.assertTrue(result["flags"]["backend"])
        self.assertTrue(result["flags"]["metrics"])

    def test_a_pure_dev_merge_keeps_the_verdict_and_only_the_backend_suite(self):
        before, receipt = self.first_run()
        self.assertEqual(receipt["metrics"], True)
        self.assertRegex(receipt["own_diff_sha256"], "^[0-9a-f]{64}$")
        tip, head, tested = self.merge_dev(before)
        carried = self.second_run(tip, head, tested, self.previous(before, receipt))
        self.assertEqual(carried["backend_carried_from"], 11)
        self.assertEqual(carried["own_diff_sha256"], receipt["own_diff_sha256"])
        self.assertFalse(carried["flags"]["backend"])
        self.assertFalse(carried["flags"]["metrics"])
        full = self.second_run(tip, head, tested, None)
        self.assert_full(full)
        for key, value in full["flags"].items():
            if key not in ("backend", "metrics"):
                self.assertEqual(carried["flags"][key], value, key)

    def test_a_run_without_a_metrics_input_carries_a_receipt_without_the_legs(self):
        # #7543 leaves the Metrics legs out of this pull request's runs, so
        # its green receipt says metrics: false and still excuses the push.
        self.PATCH = "futureagi/app/views.py"
        before, receipt = self.first_run()
        receipt = {**receipt, "metrics": False}
        tip, head, tested = self.merge_dev(before)
        carried = self.second_run(tip, head, tested, self.previous(before, receipt))
        self.assertEqual(carried["backend_carried_from"], 11)
        self.assertFalse(carried["flags"]["backend"])
        self.assertFalse(carried["flags"]["metrics"])
        self.assertTrue(carried["metrics_left_to_queue"])

    def test_any_doubt_about_the_receipt_runs_the_suite(self):
        before, receipt = self.first_run()
        tip, head, tested = self.merge_dev(before)
        for change in (
            {"own_diff_sha256": "0" * 64},
            {"own_diff_sha256": None},
            {"head_sha": tip},
            {"scope": "oss"},
            {"pr": 8},
            {"base_ref": "main"},
            {"run_id": 12},
            {"run_attempt": 2},
            {"kind": "e2e"},
            {"schema": 2},
            # A run that skipped the Metrics legs cannot excuse one that needs them.
            {"metrics": False},
            {"metrics": None},
        ):
            with self.subTest(change=change):
                previous = self.previous(before, {**receipt, **change})
                self.assert_full(self.second_run(tip, head, tested, previous))
        for previous in (None, self.previous(before, "not a receipt")):
            with self.subTest(previous=previous):
                self.assert_full(self.second_run(tip, head, tested, previous))
        with self.subTest(case="no backend_to_queue: ci:full, a switch or not dev"):
            result = self.second_run(
                tip, head, tested, self.previous(before, receipt), backend_to_queue=False
            )
            self.assert_full(result)

    def test_a_change_to_the_pull_requests_own_patch_runs_the_suite(self):
        before, receipt = self.first_run()
        with self.subTest(case="dev edits a file the pull request changes"):
            tip, head, tested = self.merge_dev(
                before, self.PATCH, self.LINES[:-7] + "dev line\n"
            )
            self.assertEqual(
                self.git("show", f"{head}:{self.PATCH}").splitlines()[0],
                "changed",
            )
            self.assert_full(
                self.second_run(tip, head, tested, self.previous(before, receipt))
            )

    def test_a_merge_that_also_edits_or_a_later_commit_runs_the_suite(self):
        before, receipt = self.first_run()
        tip, head, tested = self.merge_dev(before)
        previous = self.previous(before, receipt)
        # The cases below keep the own patch byte-identical except the
        # edited merge: only the shape of the push stops them.
        with self.subTest(case="an empty commit after the merge"):
            self.git("checkout", "-q", "work")
            self.git("commit", "-q", "--allow-empty", "-m", "later")
            later = self.git("rev-parse", "HEAD")
            self.assert_full(
                self.second_run(tip, later, self.candidate(tip, later), previous)
            )
        with self.subTest(case="a merge that also edits the patch"):
            self.git("checkout", "-qB", "work", before)
            self.git("merge", "-q", "--no-ff", "--no-commit", "dev")
            self.write(self.PATCH, "edited in the merge\n")
            evil = self.commit()
            self.assert_full(
                self.second_run(tip, evil, self.candidate(tip, evil), previous)
            )
        with self.subTest(case="a merge of a branch that is not dev"):
            self.git("checkout", "-qB", "side", self.base)
            self.git("commit", "-q", "--allow-empty", "-m", "not on dev")
            self.git("checkout", "-qB", "work", before)
            self.git("merge", "-q", "--no-ff", "side", "-m", "Merge side")
            other = self.git("rev-parse", "HEAD")
            self.assert_full(
                self.second_run(tip, other, self.candidate(tip, other), previous)
            )
        with self.subTest(case="dev merged with the previous head as second parent"):
            self.git("checkout", "-qB", "work", tip)
            self.git("merge", "-q", "--no-ff", before, "-m", "Merge work into dev")
            flipped = self.git("rev-parse", "HEAD")
            self.assert_full(
                self.second_run(tip, flipped, self.candidate(tip, flipped), previous)
            )
        with self.subTest(case="an amended head with dev merged in"):
            self.git("checkout", "-qB", "work", before)
            self.git("commit", "-q", "--amend", "-m", "amended")
            self.git("merge", "-q", "--no-ff", "dev", "-m", "Merge dev")
            amended = self.git("rev-parse", "HEAD")
            self.assert_full(
                self.second_run(tip, amended, self.candidate(tip, amended), previous)
            )
        with self.subTest(case="a rebase onto dev"):
            self.git("checkout", "-qB", "work", tip)
            self.write(self.PATCH, "changed\n" + self.LINES[7:])
            rebased = self.commit()
            self.assert_full(
                self.second_run(tip, rebased, self.candidate(tip, rebased), previous)
            )

    def test_a_pull_request_with_a_migration_runs_the_suite(self):
        before, receipt = self.first_run("futureagi/app/migrations/0002_x.py")
        tip, head, tested = self.merge_dev(before)
        self.assert_full(
            self.second_run(tip, head, tested, self.previous(before, receipt))
        )

    def test_merge_groups_and_pushes_never_carry(self):
        before, receipt = self.first_run()
        tip, head, tested = self.merge_dev(before)
        previous = self.previous(before, receipt)
        self.git("checkout", "-q", "--detach", tested)
        for event, base in (("merge_group", tip), ("push", tested)):
            with self.subTest(event=event):
                result = plan(
                    event, tested, base, tested, "", backend_to_queue=True, previous=previous
                )
                self.assertIsNone(result["backend_carried_from"])
                self.assertIsNone(result["own_diff_sha256"])
                self.assertTrue(result["flags"]["backend"])

    def test_the_workflow_wires_the_carry_and_reports_it(self):
        workflow = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        changes = workflow_job(workflow, "changes")
        self.assertIn("\n      actions: read #", changes)
        # A carried run records no receipt, so carries never chain.
        receipt = workflow_job(workflow, "candidate-receipt")
        self.assertIn(" && needs.changes.outputs.backend == 'true' }}\n", receipt)
        self.assertIn(
            "name: " + scope["BACKEND_RECEIPT"].format("${{ github.run_attempt }}"),
            receipt,
        )
        step = changes.split("      - name: Plan from the event base", 1)[1]
        step = step.split("\n      - ", 1)[0]
        for line in (
            "BACKEND_CARRY: ${{ vars.BACKEND_CARRY }}",
            "BEFORE_SHA: ${{ github.event.before }}",
            "PR_HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}",
            "PR_NUMBER: ${{ github.event.pull_request.number }}",
            "GH_TOKEN: ${{ github.token }}",
        ):
            self.assertIn(f"          {line}\n", step)
        script = workflow_job(workflow, "backend-tests").split("        run: |\n")[1]
        summary = textwrap.dedent(script.split("          jq -e '\n", 1)[0])
        for scope_json, expected in (
            ('{"backend_carried_from": 11}', "passed the full suite in run 11"),
            ('{"backend_carried_from": null}', "not selected"),
        ):
            with self.subTest(scope=scope_json), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "summary.md"
                env = {"PATH": os.environ["PATH"], "SCOPE": scope_json, "BACKEND": "false"}
                subprocess.run(
                    ["bash", "-ec", summary],
                    env={**env, "GITHUB_STEP_SUMMARY": str(out)},
                    check=True,
                )
                self.assertIn(expected, out.read_text())

    def test_an_unreadable_plan_records_a_receipt_no_push_can_match(self):
        before, _ = self.first_run()
        tested = self.git("rev-parse", "HEAD")
        for plan_json in ({"reason": "legacy policy base"}, ""):
            with self.subTest(plan=plan_json):
                receipt = self.record(plan_json, tested, before, metrics="")
                self.assertIsNone(receipt["own_diff_sha256"])
                self.assertIs(receipt["metrics"], False)


class CarryCandidate(unittest.TestCase):
    """main() reads a receipt only for Backend CI's push to an internal PR into dev."""

    ENV = {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKFLOW": "Backend CI",
        "GITHUB_REPOSITORY": "o/r",
        "PR_HEAD_REPO": "o/r",
        "GITHUB_HEAD_REF": "feat/TH-1-x",
        "PR_NUMBER": "7",
        "BEFORE_SHA": "a" * 40,
    }

    def run_candidate(self, change, backend_to_queue=True, found=None, fails=False):
        calls = []

        def fake(api, repo, before):
            calls.append((repo, before))
            if fails:
                raise RuntimeError("API down")
            return found

        env = {key: value for key, value in {**self.ENV, **change}.items() if value is not None}
        with (
            patch.dict(scope["carry_candidate"].__globals__, previous_receipt=fake),
            patch("sys.stderr"),
        ):
            return scope["carry_candidate"](env, backend_to_queue), calls

    def test_reads_only_for_an_internal_push_into_dev(self):
        found = {"before": "a" * 40, "run_id": 1, "run_attempt": 1, "receipt": {}}
        result, calls = self.run_candidate({}, found=found)
        self.assertEqual(calls, [("o/r", "a" * 40)])
        self.assertEqual(result, {**found, "pr": 7})
        for change, backend_to_queue in (
            ({}, False),
            ({"GITHUB_EVENT_NAME": "merge_group"}, True),
            ({"GITHUB_EVENT_NAME": "push"}, True),
            # opened, reopened and ready_for_review payloads name no before.
            ({"BEFORE_SHA": None}, True),
            ({"GITHUB_WORKFLOW": "Retarget proof"}, True),
            ({"GITHUB_WORKFLOW": "E2E CI"}, True),
            ({"PR_HEAD_REPO": "fork/r"}, True),
            ({"PR_HEAD_REPO": None}, True),
            ({"GITHUB_HEAD_REF": "chore/devflow-train-20261208-1"}, True),
            ({"GITHUB_HEAD_REF": None}, True),
            ({"BACKEND_CARRY": "off"}, True),
            ({"PR_NUMBER": ""}, True),
            ({"BEFORE_SHA": "0" * 40}, True),
            ({"BEFORE_SHA": ""}, True),
        ):
            with self.subTest(change=change, backend_to_queue=backend_to_queue):
                result, calls = self.run_candidate(change, backend_to_queue, found)
                self.assertIsNone(result)
                self.assertEqual(calls, [])

    def test_a_failed_or_empty_read_runs_the_suite(self):
        self.assertIsNone(self.run_candidate({}, fails=True)[0])
        self.assertIsNone(self.run_candidate({}, found=None)[0])

    def test_main_hands_the_receipt_to_the_plan(self):
        seen = []

        def fake_plan(*args, **kwargs):
            seen.append(kwargs["previous"])
            return {"flags": {}}

        env = {
            **self.ENV,
            "GITHUB_SHA": "1" * 40,
            "BASE_SHA": "2" * 40,
            "HEAD_SHA": "3" * 40,
            "GITHUB_BASE_REF": "dev",
            "CI_FULL_LABEL": "false",
        }
        with (
            tempfile.NamedTemporaryFile() as output,
            patch.dict(os.environ, {**env, "GITHUB_OUTPUT": output.name}, clear=True),
            patch.dict(scope["main"].__globals__, plan=fake_plan),
            patch.dict(
                scope["carry_candidate"].__globals__,
                previous_receipt=lambda *a: {"receipt": {}},
            ),
            patch("builtins.print"),
        ):
            scope["main"]()
            os.environ["CI_FULL_LABEL"] = "true"
            scope["main"]()
        self.assertEqual(seen, [{"receipt": {}, "pr": 7}, None])


class PreviousReceipt(unittest.TestCase):
    HEAD = "b" * 40

    def api(self, runs, artifacts=None, blob=None, digest=None):
        receipt = {"schema": 1, "head_sha": self.HEAD}
        if blob is None:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("receipt.json", json.dumps(receipt))
            blob = buffer.getvalue()
        if artifacts is None:
            artifacts = [
                {
                    "id": 5,
                    "name": "ci-candidate-backend-attempt-2",
                    "expired": False,
                    "digest": digest or "sha256:" + hashlib.sha256(blob).hexdigest(),
                }
            ]
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            if "/workflows/backend-ci.yml/runs?" in endpoint:
                return json.dumps({"workflow_runs": runs}).encode()
            if endpoint.endswith("/artifacts?name=ci-candidate-backend-attempt-2"):
                return json.dumps({"artifacts": artifacts}).encode()
            if endpoint.endswith("/artifacts/5/zip"):
                return blob
            raise AssertionError(endpoint)

        return api, calls, receipt

    def run_(self, created, conclusion="success", status="completed", head=None, event="pull_request"):
        return {
            "id": int(created),
            "head_sha": head or self.HEAD,
            "event": event,
            "created_at": f"2026-12-08T10:00:0{created}Z",
            "status": status,
            "conclusion": conclusion,
            "run_attempt": 2,
        }

    def read(self, api):
        return scope["previous_receipt"](api, "o/r", self.HEAD)

    def test_the_newest_green_run_with_one_verified_receipt(self):
        api, calls, receipt = self.api([self.run_(1, "failure"), self.run_(3)])
        self.assertEqual(
            self.read(api),
            {"before": self.HEAD, "run_id": 3, "run_attempt": 2, "receipt": receipt},
        )
        self.assertIn(f"head_sha={self.HEAD}", calls[0])
        self.assertIn("event=pull_request", calls[0])
        self.assertIn("/runs/3/artifacts?", calls[1])

    def test_anything_else_is_no_receipt(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("receipt.json", "{}")
            archive.writestr("extra", "x")
        two_files = buffer.getvalue()
        for name, args in (
            ("no run", ([],)),
            ("the newest run failed", ([self.run_(3), self.run_(4, "failure")],)),
            ("the newest run was cancelled", ([self.run_(4, "cancelled")],)),
            ("the newest run is going", ([self.run_(4, None, "in_progress")],)),
            ("another head", ([self.run_(4, head="c" * 40)],)),
            ("another event", ([self.run_(4, event="push")],)),
            ("no receipt", ([self.run_(4)], [])),
            (
                "an expired receipt",
                (
                    [self.run_(4)],
                    [{"id": 5, "name": "ci-candidate-backend-attempt-2", "expired": True, "digest": ""}],
                ),
            ),
            ("a digest mismatch", ([self.run_(4)], None, None, "sha256:" + "0" * 64)),
            ("two files", ([self.run_(4)], None, two_files)),
        ):
            with self.subTest(name):
                api, _, _ = self.api(*args)
                self.assertIsNone(self.read(api))


def e2e_step(name):
    """(env lines, dedented script) of one E2E CI step, by its name."""
    text = (SCRIPTS.parent / "workflows/e2e-ci.yml").read_text()
    step = text.split(f"      - name: {name}\n", 1)[1]
    step = re.split(r"\n      - (?:name|id|uses):", step, maxsplit=1)[0]
    return step, textwrap.dedent(step.split("        run: |\n", 1)[1])


class ErrorFeedToRollup(unittest.TestCase):
    """An ordinary pull request into dev runs the Error Feed legs only for its own paths."""

    setUp = CandidateScope.setUp
    git = CandidateScope.git
    write = CandidateScope.write
    commit = CandidateScope.commit

    SHARED = (
        "futureagi/accounts/models/user.py",
        "futureagi/tracer/models/project.py",
        "futureagi/tracer/services/clickhouse/v2/queries.py",
        "futureagi/tfc/middleware/workspace.py",
        "futureagi/tfc/temporal/drop_in/workflow.py",
        "frontend/src/routes/paths.js",
        "fi-collector/main.go",
        "agentcc-gateway/router.go",
    )
    OWN = (
        "futureagi/tracer/services/grouping/publish.py",
        "futureagi/tracer/views/feed/escalation_settings.py",
        "futureagi/tracer/services/feed_alerts/events.py",
        "frontend/src/pages/dashboard/error-feed/list.jsx",
        "e2e/flows/error-feed/triage.spec.ts",
        "e2e/error-feed-cases.json",
        # Global inputs: images, locks, settings, schema, harness, CI.
        "futureagi/uv.lock",
        "futureagi/tfc/settings/base.py",
        "futureagi/tracer/migrations/0200_x.py",
        "futureagi/accounts/migrations/0100_x.py",
        "futureagi/tracer/services/clickhouse/v2/schema/spans.sql",
        # Carved out of shared globs: what registers the feature or boots a stack.
        "futureagi/tracer/urls.py",
        "futureagi/tfc/capabilities/registry.py",
        "futureagi/tfc/capabilities/compat.py",
        "futureagi/tfc/temporal/schedules/tracer.py",
        "futureagi/tfc/temporal/common/activity_pools.py",
        "futureagi/tfc/temporal/common/registry.py",
        "futureagi/tfc/management/commands/bootstrap_install.py",
        "futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql",
        "futureagi/tracer/services/clickhouse/v2/apply_schema.py",
        "futureagi/tracer/services/clickhouse/v2/schema_topology.py",
        "futureagi/tracer/services/clickhouse/oss_native_bootstrap.py",
        "futureagi/tracer/services/clickhouse/oss_outbox_cdc.py",
        "e2e/lib/env.ts",
        "e2e/stack/e2e.env",
        ".github/workflows/e2e-ci.yml",
        ".github/scripts/ci_scope.py",
    )

    def plan_for(self, path, event="pull_request", to_rollup=True):
        self.git("checkout", "-qB", "work", self.base)
        self.write(path)
        head = self.commit()
        if event == "merge_group":
            return plan(event, head, self.base, head, "", error_feed_to_rollup=to_rollup)
        self.git("checkout", "-qB", "candidate", self.base)
        self.git("merge", "-q", "--no-ff", "work", "-m", "event merge")
        tested = self.git("rev-parse", "HEAD")
        return plan(event, tested, self.base, head, "", error_feed_to_rollup=to_rollup)

    def test_shared_code_is_left_to_the_rollup_and_the_queue(self):
        for path in self.SHARED:
            with self.subTest(path=path):
                left = self.plan_for(path)
                self.assertFalse(left["flags"]["error_feed_needed"])
                self.assertTrue(left["error_feed_left_to_rollup"])
                # Today's list still selects it everywhere else.
                for event, to_rollup in (("pull_request", False), ("merge_group", True)):
                    full = self.plan_for(path, event, to_rollup)
                    self.assertTrue(full["flags"]["error_feed_needed"], event)
                    self.assertFalse(full["error_feed_left_to_rollup"], event)

    def test_the_features_own_paths_and_global_inputs_keep_the_legs(self):
        for path in self.OWN:
            with self.subTest(path=path):
                result = self.plan_for(path)
                self.assertTrue(result["flags"]["error_feed_needed"])
                self.assertFalse(result["error_feed_left_to_rollup"])
        unrelated = self.plan_for("docs/guide.md")
        self.assertFalse(unrelated["flags"]["error_feed_needed"])
        self.assertFalse(unrelated["error_feed_left_to_rollup"])

    def test_unknown_impact_keeps_the_legs(self):
        def unreadable(base, tip):
            raise ValueError("unavailable")

        with patch.dict(plan.__globals__, changes=unreadable):
            result = self.plan_for(self.SHARED[0])
        self.assertTrue(result["flags"]["error_feed_needed"])
        self.assertFalse(result["error_feed_left_to_rollup"])

    def test_the_pull_request_list_is_todays_list_less_the_shared_code(self):
        broad = scope["ERROR_FEED_PATHS"]
        narrow = scope["ERROR_FEED_PR_PATHS"]
        shared = scope["ERROR_FEED_SHARED"]
        # Every shared entry is a current entry: a stale one would hide nothing.
        self.assertEqual([p for p in shared if p not in broad], [])
        # Every current entry is classified: shared or on the pull request list.
        self.assertEqual([p for p in broad if p not in shared and p not in narrow], [])
        # The pull request list never selects a tracked file today's list does not.
        tracked = subprocess.check_output(
            ["git", "-C", str(ROOT), "ls-files", "-z"], text=True
        ).split("\0")
        match = scope["glob_match"]
        wider = [
            path
            for path in tracked
            if path
            and any(match(p, path) for p in narrow)
            and not any(match(p, path) for p in broad)
        ]
        self.assertEqual(wider, [])

    def test_only_e2e_cis_ordinary_pull_request_into_dev_narrows(self):
        ordinary = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_WORKFLOW": "E2E CI",
            "GITHUB_BASE_REF": "dev",
            "ERROR_FEED_FULL_LABEL": "false",
            "GITHUB_REPOSITORY": "o/r",
            "PR_HEAD_REPO": "o/r",
            "GITHUB_HEAD_REF": "feat/TH-1-x",
        }
        decide = scope["error_feed_to_rollup"]
        self.assertTrue(decide(ordinary))
        for change in (
            {"GITHUB_EVENT_NAME": "merge_group"},
            {"GITHUB_EVENT_NAME": "push"},
            {"GITHUB_WORKFLOW": "Retarget proof"},
            {"GITHUB_WORKFLOW": "Backend CI"},
            {"GITHUB_BASE_REF": "main"},
            {"ERROR_FEED_FULL_LABEL": "true"},
            {"ERROR_FEED_FULL_LABEL": ""},
            {"ERROR_FEED_FULL_LABEL": None},
            # Backend CI's label variable does not count.
            {"ERROR_FEED_FULL_LABEL": None, "CI_FULL_LABEL": "false"},
            {"PR_HEAD_REPO": "fork/r"},
            {"PR_HEAD_REPO": None},
            {"GITHUB_REPOSITORY": None, "PR_HEAD_REPO": None},
            {"GITHUB_HEAD_REF": "chore/devflow-train-20261208-1"},
            {"GITHUB_HEAD_REF": None},
        ):
            with self.subTest(change=change):
                env = {**ordinary, **change}
                env = {key: value for key, value in env.items() if value is not None}
                self.assertFalse(decide(env))

        seen = []

        def fake(*args, **kwargs):
            seen.append(kwargs["error_feed_to_rollup"])
            return {"flags": {}}

        env = {**ordinary, "GITHUB_SHA": "1" * 40, "BASE_SHA": "2" * 40, "HEAD_SHA": "3" * 40}
        with (
            tempfile.NamedTemporaryFile() as output,
            patch.dict(os.environ, {**env, "GITHUB_OUTPUT": output.name}, clear=True),
            patch.dict(scope["main"].__globals__, plan=fake),
            patch("builtins.print"),
        ):
            scope["main"]()
            os.environ["PR_HEAD_REPO"] = "fork/r"
            scope["main"]()
        self.assertEqual(seen, [True, False])

    def test_e2e_tests_pass_requires_exactly_the_planned_error_feed_result(self):
        _, gate = e2e_step("Require the Error Feed result selected by the plan")

        def passes(needed, result):
            env = {
                "PATH": os.environ["PATH"],
                "NEEDED": str(needed).lower(),
                "ERROR_FEED": result,
                "RESTORED": "false",
                "CONTROL": "skipped",
            }
            run = subprocess.run(["bash", "-ec", gate], env=env, capture_output=True)
            return run.returncode == 0

        left = self.plan_for(self.SHARED[0])["flags"]["error_feed_needed"]
        needed = self.plan_for(self.OWN[0])["flags"]["error_feed_needed"]
        self.assertTrue(passes(left, "skipped"))
        for result in ("success", "failure", "cancelled"):
            self.assertFalse(passes(left, result), result)
        self.assertTrue(passes(needed, "success"))
        for result in ("skipped", "failure", "cancelled"):
            self.assertFalse(passes(needed, result), result)

    def test_the_legs_and_their_control_follow_the_planned_flag(self):
        text = (SCRIPTS.parent / "workflows/e2e-ci.yml").read_text()
        for job in ("error-feed", "error-feed-db-control"):
            with self.subTest(job=job):
                block = workflow_job(text, job)
                condition = re.search(r"(?m)^    if: (.*)$", block)[1]
                self.assertIn("needs.changes.outputs.error_feed_needed == 'true'", condition)
        self.assertIn(
            "error_feed_needed: ${{ steps.filter.outputs.error_feed_needed || 'true' }}",
            workflow_job(text, "changes"),
        )

    def test_the_changes_job_reads_ci_full_live_and_fails_closed(self):
        step, script = e2e_step("The ci:full label, from the event or the pull request now")
        self.assertIn("        if: github.event_name == 'pull_request'\n", step)
        self.assertIn(
            "EVENT_FULL: ${{ contains(github.event.pull_request.labels.*.name, 'ci:full') }}",
            step,
        )
        plan_step, _ = e2e_step("Plan from the event base and complete candidate diff")
        self.assertIn("ERROR_FEED_FULL_LABEL: ${{ steps.full.outputs.full }}\n", plan_step)
        # E2E CI never sets CI_FULL_LABEL: its backend flags keep their plan.
        self.assertNotIn("CI_FULL_LABEL:", plan_step.replace("ERROR_FEED_FULL_LABEL:", ""))
        self.assertIn(
            "PR_HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}\n",
            plan_step,
        )
        for event, event_full, live, status, expected in (
            ("pull_request", "false", "backend", 0, "full=false"),
            ("pull_request", "false", "backend\nci:full", 0, "full=true"),
            ("pull_request", "true", "backend", 1, "full=true"),
            # A failed read keeps today's list.
            ("pull_request", "false", "", 1, "full=true"),
        ):
            with self.subTest(event=event, live=live, status=status), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                gh = tmp / "gh"
                gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_LIVE"\nexit $FAKE_EXIT\n')
                gh.chmod(0o755)
                env = {
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "FAKE_LIVE": live,
                    "FAKE_EXIT": str(status),
                    "GITHUB_OUTPUT": str(tmp / "out"),
                    "GITHUB_EVENT_NAME": event,
                    "GITHUB_REPOSITORY": "o/r",
                    "EVENT_FULL": event_full,
                    "PR": "7",
                }
                subprocess.run(["bash", "-ec", script], env=env, capture_output=True, check=True)
                self.assertIn(expected + "\n", (tmp / "out").read_text())


# Paths outside the backend that its sources name without reading them.
NAMED_NOT_READ = {
    # .ci/test_e2e_db.py writes it into a temporary repository.
    "frontend/package.json",
    # tracer/tests/test_simulation_managers.py joins the generated contract
    # files to it; BACKEND_READS lists those files.
    "frontend/src",
}
LITERAL = re.compile(r"""(["'])((?:frontend|e2e|docs)/[^"'\s]+)\1""")
# ROOT / "frontend" / "src" / "x.js" and parents[3] / "INSTALLATION.md".
CHAIN = re.compile(
    r"""[\w)\]]\s*/\s*((?:(["'])[^"'\n]+\2\s*/\s*)*(["'])[^"'\n]+\3)"""
)
SEGMENT = re.compile(r"""(["'])([^"'\n]+)\1""")


class BackendReads(unittest.TestCase):
    def test_every_path_the_backend_names_outside_it_starts_the_suite(self):
        sources = subprocess.check_output(
            ["git", "-C", str(ROOT), "ls-files", "-z", "futureagi/*.py"]
        ).split(b"\0")[:-1]
        self.assertGreater(len(sources), 1000)
        named = set()
        for source in sources:
            text = (ROOT / source.decode()).read_text(errors="replace")
            named |= {match[2] for match in LITERAL.finditer(text)}
            for chain in CHAIN.finditer(text):
                named.add("/".join(m[2] for m in SEGMENT.finditer(chain[1])))
        seen = set()
        for path in sorted(named):
            path = path.rstrip("/")
            if not path or ".." in path or not (ROOT / path).exists():
                continue
            # A folder: whatever the source reads in it.
            probe = path if (ROOT / path).is_file() else path + "/any"
            if not scope["backend_untouched"]({probe.encode()}):
                continue
            seen.add(path)
            with self.subTest(path=path):
                self.assertIn(
                    path,
                    NAMED_NOT_READ,
                    "A backend source names this path. If a backend test reads"
                    " it, add it to BACKEND_READS in ci_scope.py; if not (a"
                    " temporary file, say), add it to NAMED_NOT_READ here.",
                )
        # Each exception is still named; drop it when its source goes.
        self.assertEqual(
            seen, NAMED_NOT_READ, "Remove the entries no source names any more."
        )

    def test_files_linking_into_the_checked_reference_start_the_suite(self):
        # tests/test_env_reference.py checks the anchor of every link into the
        # configuration reference page, in every tracked file.
        site = runpy.run_path(str(ROOT / "scripts/docs_site.py"))
        page = (site["SITE"] + site["REFERENCE_PATH"] + "#").encode()
        tracked = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"])
        linking = [
            name
            for name in tracked.split(b"\0")[:-1]
            if (ROOT / name.decode()).is_file()
            and page in (ROOT / name.decode()).read_bytes()
        ]
        self.assertIn(b"INSTALLATION.md", linking)
        for name in linking:
            with self.subTest(path=name):
                self.assertFalse(
                    scope["backend_untouched"]({name}),
                    "This file links into the configuration reference: add it"
                    " to BACKEND_READS in ci_scope.py.",
                )
        for pattern in scope["BACKEND_READS"]:
            with self.subTest(pattern=pattern):
                self.assertTrue(
                    any(
                        scope["glob_match"](free, pattern.replace("*", "x"))
                        for free in scope["BACKEND_FREE"]
                    )
                )


# A gh stand-in for the label workflow's script: canned API answers from a
# JSON state file, --jq through the real jq, and every call logged. A list
# value answers one item per read and then repeats its last item.
FAKE_GH = r"""
import json, os, subprocess, sys

args = sys.argv[2:]
method, expr, path = "GET", ".", None
while args:
    arg = args.pop(0)
    if arg == "-X":
        method = args.pop(0)
    elif arg == "--jq":
        expr = args.pop(0)
    elif arg != "--paginate":
        path = arg
state_file = os.environ["FAKE_STATE"]
state = json.load(open(state_file))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(f"{method} {path}\n")


def step(key):
    value = state[key]
    if not isinstance(value, list):
        return value
    item = value.pop(0) if len(value) > 1 else value[0]
    json.dump(state, open(state_file, "w"))
    return item


if method == "POST":
    sys.exit(1 if path.endswith("/rerun") and state.get("rerun_fails") else 0)
if state.get("reads_fail"):
    sys.exit(1)
if "/pulls/" in path:
    body = {"head": {"sha": step("head")}}
elif "/workflows/backend-ci.yml/runs" in path:
    runs = state["runs"]
    if runs and "statuses" in state:
        runs[-1]["status"] = step("statuses")
    body = {"workflow_runs": runs}
else:
    plan = step("plan")
    jobs = [{"name": "changes", "status": "completed", "conclusion": "success"}]
    if plan:
        status, conclusion = plan.split("/")
        jobs.append({"name": "plan", "status": status, "conclusion": conclusion or None})
    # The shard jobs listed so far: one list of names per read.
    for name in step("shards") if "shards" in state else []:
        jobs.append({"name": name, "status": "in_progress", "conclusion": None})
    body = {"jobs": jobs}
out = subprocess.run(["jq", "-r", expr], input=json.dumps(body), text=True,
                     capture_output=True, check=True)
sys.stdout.write(out.stdout)
"""


class FullLabelRerun(unittest.TestCase):
    WORKFLOW = SCRIPTS.parent / "workflows/backend-ci-full-label.yml"
    HEAD = "a" * 40

    def label_script(self, state):
        """Run the workflow's script against a fake API; return calls, summary."""
        script = textwrap.dedent(
            self.WORKFLOW.read_text().split("        run: |\n", 1)[1]
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "fake_gh.py").write_text(FAKE_GH)
            (tmp / "gh").write_text(
                f'#!/bin/sh\nexec python3 -I {tmp}/fake_gh.py "$@"\n'
            )
            (tmp / "sleep").write_text("#!/bin/sh\n")
            for name in ("gh", "sleep"):
                (tmp / name).chmod(0o755)
            (tmp / "state.json").write_text(json.dumps(state))
            env = {
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FAKE_STATE": str(tmp / "state.json"),
                "FAKE_LOG": str(tmp / "calls"),
                "GITHUB_STEP_SUMMARY": str(tmp / "summary"),
                "GITHUB_REPOSITORY": "o/r",
                "PR": "7",
            }
            result = subprocess.run(
                ["bash", "-ec", script],
                check=False,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [
                line
                for line in (tmp / "calls").read_text().splitlines()
                if line.startswith("POST")
            ]
            summary = (
                (tmp / "summary").read_text() if (tmp / "summary").exists() else ""
            )
            return calls, summary + result.stdout

    def runs(self, status="completed", **extra):
        own = {"full_name": "o/r"}
        old = {
            "id": 1,
            "head_sha": "b" * 40,
            "created_at": "2026-12-07T09:00:00Z",
            "head_repository": own,
        }
        new = {
            "id": 2,
            "head_sha": self.HEAD,
            "created_at": "2026-12-07T08:00:00Z",
            "head_repository": own,
        }
        return [
            {**old, "status": status},
            {**new, "status": status, "run_attempt": 1, **extra},
        ]

    def test_only_ci_full_on_an_internal_pull_request_runs_it(self):
        workflow = self.WORKFLOW.read_text()
        self.assertIn("  pull_request:\n    types: [labeled]\n", workflow)
        self.assertIn("\npermissions: {}\n", workflow)
        self.assertIn(
            "    if: github.event.label.name == 'ci:full' &&"
            " github.event.pull_request.head.repo.full_name == github.repository\n",
            workflow,
        )
        # No action and no checkout: nothing from the pull request runs.
        self.assertNotIn("uses:", workflow)
        # The group sits on the ci:full job, so other labels never join it.
        self.assertNotIn("\nconcurrency:", workflow)
        self.assertIn(
            "    concurrency:\n"
            "      group: backend-ci-full-label-"
            "${{ github.event.pull_request.number }}\n"
            "      cancel-in-progress: false\n",
            workflow_job(workflow, "rerun"),
        )
        # Never cancel: a cancelled run fails the required check.
        self.assertNotIn("/runs/$id/cancel", workflow)
        # Backend CI itself never starts on a label (its required check).
        backend = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        self.assertIn(
            "    types: [opened, synchronize, reopened, ready_for_review]\n", backend
        )
        # The script finds the job named "plan", which runs only when the
        # changes job selected the backend suite.
        job = workflow_job(backend, "plan")
        self.assertNotIn("\n    name:", job)
        gate = job.split("\n    if: ", 1)[1].split("\n", 1)[0]
        self.assertIn("needs.changes.outputs.backend == 'true'", gate)

    def test_a_narrowed_run_on_the_current_head_is_re_run(self):
        calls, summary = self.label_script(
            {"head": self.HEAD, "runs": self.runs(), "plan": ["completed/skipped"]}
        )
        # Run 1 is an older head's: re-running it would cancel the current run.
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])
        self.assertIn("Re-ran Backend CI run 2", summary)

    def test_a_fork_run_on_the_same_head_is_never_re_run(self):
        fork = {
            "id": 3,
            "head_sha": self.HEAD,
            "created_at": "2026-12-07T10:00:00Z",
            "status": "completed",
            "run_attempt": 1,
            "head_repository": {"full_name": "fork/r"},
        }
        calls, summary = self.label_script(
            {
                "head": self.HEAD,
                "runs": [*self.runs(), fork],
                "plan": ["completed/skipped"],
            }
        )
        # The fork's run is newer, but only this repository's run is re-run.
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])
        self.assertIn("Re-ran Backend CI run 2", summary)

    def test_a_run_that_selected_the_suite_is_left_alone(self):
        # Full means its Metrics legs: a "metrics shard N" job exists.
        for status in ("in_progress", "completed"):
            with self.subTest(status=status):
                calls, summary = self.label_script(
                    {
                        "head": self.HEAD,
                        "runs": self.runs(status),
                        "plan": ["completed/success"],
                        "shards": [["pytest shard 1", "metrics shard 1"]],
                    }
                )
                self.assertEqual(calls, [])
                self.assertIn("already selected the full backend suite", summary)

    def test_the_newest_start_on_the_head_is_the_run_it_judges(self):
        # Run 3 was created first but re-run last: it holds the newest checks,
        # as the batch train reads them (devflow_train.metrics_gap).
        runs = [
            {"id": 2, "head_sha": self.HEAD, "created_at": "2026-12-07T09:00:00Z",
             "run_started_at": "2026-12-07T09:00:00Z", "status": "completed", "run_attempt": 1,
             "head_repository": {"full_name": "o/r"}},
            {"id": 3, "head_sha": self.HEAD, "created_at": "2026-12-07T08:00:00Z",
             "run_started_at": "2026-12-07T10:00:00Z", "status": "completed", "run_attempt": 2,
             "head_repository": {"full_name": "o/r"}},
        ]
        calls, _ = self.label_script(
            {"head": self.HEAD, "runs": runs, "plan": ["completed/skipped"]}
        )
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/3/rerun"])

    def test_a_run_without_the_metrics_legs_is_re_run_once_it_ends(self):
        # The plan ran, so the old "plan job" test called this run full.
        for plan in ("completed/success", "completed/failure"):
            with self.subTest(plan=plan):
                calls, summary = self.label_script(
                    {
                        "head": self.HEAD,
                        "runs": self.runs("in_progress"),
                        "statuses": ["in_progress", "in_progress", "completed"],
                        "plan": [plan],
                        "shards": [["pytest shard 1", "agentic eval shard 1"]],
                    }
                )
                self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])
                self.assertIn("Re-ran Backend CI run 2", summary)
        # A name that only mentions Metrics is not its leg.
        calls, _ = self.label_script(
            {
                "head": self.HEAD,
                "runs": self.runs(),
                "plan": ["completed/success"],
                "shards": [["backend / metrics shard 1", "metrics shard"]],
            }
        )
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])

    def test_a_running_narrowed_run_is_re_run_once_it_ends_never_cancelled(self):
        calls, _ = self.label_script(
            {
                "head": self.HEAD,
                "runs": self.runs("in_progress"),
                "statuses": ["in_progress", "in_progress", "completed"],
                "plan": ["completed/skipped"],
            }
        )
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])

    def test_a_run_whose_plan_was_cancelled_is_re_run(self):
        calls, _ = self.label_script(
            {"head": self.HEAD, "runs": self.runs(), "plan": ["completed/cancelled"]}
        )
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])

    def test_a_moved_head_stops_the_script_before_any_write(self):
        moved = "c" * 40
        for heads, status in (
            # Moves while the narrowed run is still running.
            ([self.HEAD, self.HEAD, moved], "in_progress"),
            # Moves between the last poll and the re-run.
            ([self.HEAD, self.HEAD, moved], "completed"),
        ):
            with self.subTest(status=status):
                calls, summary = self.label_script(
                    {
                        "head": heads,
                        "runs": self.runs(status),
                        "plan": ["completed/skipped"],
                    }
                )
                self.assertEqual(calls, [])
                self.assertIn("The head moved to cccccccccccc", summary)

    def test_a_run_still_planning_reads_the_label_itself(self):
        # A run that started with the label (or the workflow's own re-run):
        # while it plans no shard job is listed, so it waits for them and
        # never re-runs a run that is about to run the Metrics legs.
        calls, summary = self.label_script(
            {
                "head": self.HEAD,
                "runs": self.runs("in_progress"),
                "plan": ["", "", "queued/", "in_progress/", "completed/success"],
                "shards": [[], [], [], [], ["pytest shard 1", "metrics shard 1"]],
            }
        )
        self.assertEqual(calls, [])
        self.assertIn("already selected", summary)

    def test_no_run_and_a_refused_re_run_stay_green(self):
        calls, summary = self.label_script(
            {"head": self.HEAD, "runs": [], "plan": [""]}
        )
        self.assertEqual(calls, [])
        self.assertIn("No Backend CI run", summary)
        calls, summary = self.label_script(
            {
                "head": self.HEAD,
                "runs": self.runs(),
                "plan": ["completed/skipped"],
                "rerun_fails": True,
            }
        )
        self.assertEqual(calls, ["POST repos/o/r/actions/runs/2/rerun"])
        self.assertIn("Could not re-run Backend CI run 2", summary)
        # A run that never plans: a warning after the last poll, no write.
        calls, summary = self.label_script(
            {"head": self.HEAD, "runs": self.runs("in_progress"), "plan": [""]}
        )
        self.assertEqual(calls, [])
        self.assertIn("did not end in 60 minutes", summary)
        # A failed read is a warning, never a red check on the head.
        calls, summary = self.label_script(
            {"head": self.HEAD, "runs": [], "plan": [""], "reads_fail": True}
        )
        self.assertEqual(calls, [])
        self.assertIn("Could not read the pull request", summary)


class E2eConcurrency(unittest.TestCase):
    """E2E CI cancels a stale queue run, and never a dev push run in progress."""

    @staticmethod
    def expressions():
        text = (ROOT / ".github/workflows/e2e-ci.yml").read_text()
        block = re.search(r"^concurrency:\n((?:  .*\n|\n)+)", text, re.M).group(1)
        found = {}
        for key in ("group", "cancel-in-progress"):
            raw = re.search(rf"^  {key}: (.*)$", block, re.M).group(1)
            found[key] = raw
        return found

    def run_of(self, event, ref, sha="abc", run_attempt="1"):
        github = type(
            "Github",
            (),
            dict(
                event_name=event,
                ref=ref,
                sha=sha,
                workflow="E2E CI",
                run_id=1,
                run_attempt=run_attempt,
            ),
        )
        # Workflow expressions spell Python's and/or as && and ||.
        def render(match):
            python = match.group(1).replace("&&", " and ").replace("||", " or ")
            return str(eval(python, {"github": github}))  # noqa: S307 - repo text

        found = self.expressions()
        group = re.sub(r"\$\{\{(.*?)\}\}", render, found["group"])
        cancel = re.fullmatch(r"\$\{\{(.*)\}\}", found["cancel-in-progress"])
        return group, render(cancel) == "True"

    def test_dev_push_shares_one_group_and_never_cancels(self):
        # One group with no commit or run in it: the running dev push run
        # finishes, and GitHub keeps only the newest push waiting behind it.
        first = self.run_of("push", "refs/heads/dev", sha="a")
        second = self.run_of("push", "refs/heads/dev", sha="b")
        self.assertEqual(first[0], "e2e-ci-dev-push-candidate")
        self.assertEqual(second[0], first[0])
        self.assertIs(first[1], False)
        self.assertIs(self.run_of("push", "refs/heads/dev", run_attempt="2")[1], False)

    def test_the_database_dumps_are_saved_inside_that_dev_push_run(self):
        # The dump is saved by a step of the e2e job in the dev push run (the
        # stack's shard 3, after its control passed), so the uncancelled run
        # above is what protects it. fetch_migrated_db.py trusts only that job.
        text = (ROOT / ".github/workflows/e2e-ci.yml").read_text()
        step = re.search(
            r"^      - name: Save the database dump for later dev runs\n        if: (.*)$", text, re.M
        )
        self.assertIsNotNone(step)
        condition = step.group(1)
        for term in (
            "steps.db-control.outcome == 'success'",
            "github.event_name == 'push' && github.ref == 'refs/heads/dev'",
            "matrix.shard == 3",
        ):
            self.assertIn(term, condition)
        self.assertEqual(len(re.findall(r"^      - name: Save the database dump", text, re.M)), 1)

    def test_merge_group_first_attempt_supersedes_on_its_queue_ref(self):
        ref = "refs/heads/gh-readonly-queue/dev/pr-1-" + "0" * 40
        # A rebuilt group keeps its queue ref but gets a new commit: same group,
        # and its first attempt cancels the stale commit's run.
        first = self.run_of("merge_group", ref, sha="a")
        rebuilt = self.run_of("merge_group", ref, sha="b")
        self.assertEqual(first[0], rebuilt[0])
        self.assertIs(rebuilt[1], True)
        # A manual re-run never cancels.
        rerun = self.run_of("merge_group", ref, sha="b", run_attempt="2")
        self.assertIs(rerun[1], False)
        # Two different queue refs never share a group.
        other = self.run_of("merge_group", ref + "x", sha="b")
        self.assertNotEqual(first[0], other[0])

    def test_main_push_keeps_a_run_per_commit(self):
        first = self.run_of("push", "refs/heads/main", sha="a")
        second = self.run_of("push", "refs/heads/main", sha="b")
        self.assertNotEqual(first[0], second[0])
        self.assertIs(first[1], False)

    def test_pull_request_cancels_per_pr(self):
        first = self.run_of("pull_request", "refs/pull/7/merge")
        self.assertIs(first[1], True)
        self.assertNotEqual(first[0], self.run_of("pull_request", "refs/pull/8/merge")[0])
        self.assertNotEqual(first[0], self.run_of("push", "refs/heads/dev")[0])


if __name__ == "__main__":
    unittest.main()
