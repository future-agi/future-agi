"""Check the cloud suite's private import boundary without importing Django or EE."""

import ast
import importlib.machinery
import os
import re
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "futureagi"
CI = APP / ".ci"
MODULES = ("cloud_test_settings", "cloud_test_urls")
PRIVATE = re.compile(r"\b(?:cloud_test_settings|cloud_test_urls)\b")
WORKFLOW = ROOT / ".github/workflows/backend-ci.yml"


def public_files():
    # The internal job may already have materialized a separate, private tree.
    # Never walk the checkout or follow tracked links/submodules into that tree.
    listing = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z", "--", ".", ":!futureagi/ee/cloud/**"],
        cwd=ROOT,
    )
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        if metadata.split()[0] not in (b"100644", b"100755"):
            continue
        path = ROOT / os.fsdecode(name)
        if path.resolve() == path and path.is_file():
            yield path


def is_test_support(path):
    return (
        "tests" in path.parts
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
    )


class CloudIsolationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = tuple(public_files())

    def test_only_ci_directory_exposes_either_module(self):
        # unittest discovery adds its own start directory to sys.path. Probe a
        # fresh interpreter from the manage.py directory without that addition
        # or an inherited CI PYTHONPATH. find_spec never executes either module.
        subprocess.run(
            [
                sys.executable,
                "-E",
                "-s",
                "-B",
                "-c",
                (
                    "import importlib.util, sys; sys.exit(any(importlib.util.find_spec(n) "
                    "is not None for n in sys.argv[1:]))"
                ),
                *MODULES,
            ],
            cwd=APP,
            check=True,
        )
        finder = importlib.machinery.PathFinder.find_spec
        for name in MODULES:
            with self.subTest(module=name):
                expected = CI / f"{name}.py"
                self.assertEqual(expected.resolve(), expected)
                self.assertTrue(expected.is_file())
                self.assertFalse((CI / "__init__.py").exists())
                self.assertIsNone(finder(name, [str(APP), str(ROOT)]))
                self.assertEqual(Path(finder(name, [str(CI)]).origin), expected)
                for path in self.public:
                    if path.stem == name or path.parent.name == name:
                        self.assertEqual(path, expected, f"duplicate CI module: {path}")

    def test_settings_only_specialize_the_test_urlconf(self):
        # AST equality allows normal comments, formatting and a module docstring,
        # but not a second override (e.g. INSTALLED_APPS) or any startup hook.
        module = ast.parse((CI / "cloud_test_settings.py").read_text())
        if ast.get_docstring(module) is not None:
            module.body.pop(0)
        expected = ast.parse(
            'from tfc.settings.test import *\nROOT_URLCONF = "cloud_test_urls"'
        )
        self.assertEqual(ast.dump(module), ast.dump(expected))

    def test_runtime_code_and_configuration_do_not_select_private_modules(self):
        # Include selectors outside the main application (e.g. Helm templates,
        # compose, entrypoint scripts) and all Python packaging entry points.
        for path in self.public:
            rel = path.relative_to(ROOT)
            if CI in path.parents or path == WORKFLOW or is_test_support(rel):
                continue
            image = "dockerfile" in path.name.lower()
            if not (
                image
                or path.suffix
                in {
                    ".py",
                    ".sh",
                    ".toml",
                    ".cfg",
                    ".ini",
                    ".tpl",
                    ".yml",
                    ".yaml",
                    ".pth",
                    ".env",
                }
                or "bin" in rel.parts
                or path.name.startswith(".env.")
            ):
                continue
            content = path.read_bytes()
            if b"\x00" in content:
                continue
            text = content.decode("utf-8", errors="replace")
            if PRIVATE.search(text):
                executable_lines = "\n".join(
                    line
                    for line in text.splitlines()
                    if not line.lstrip().startswith("#")
                )
                self.assertIsNone(
                    PRIVATE.search(executable_lines),
                    f"private CI module referenced by {rel}",
                )
            if image:
                instructions = text.replace("\\\n", " ")
                for env in re.findall(r"(?im)^\s*ENV[ \t]+(.+)$", instructions):
                    self.assertNotRegex(
                        env,
                        r"""\bPYTHONPATH(?:=|\s+)["']?(?:[^\s]*[/:])?\.ci(?:[/:\s"']|$)""",
                        str(rel),
                    )

            if path.suffix != ".py" or "ROOT_URLCONF" not in text:
                continue
            # Discover Django settings by assignment, not directory/name. An
            # env lookup (even via a helper) or conditional second assignment
            # must not turn the production resolver into a runtime selector.
            module = ast.parse(text, filename=str(rel))
            for node in ast.walk(module):
                if (
                    not isinstance(node, ast.Name)
                    or node.id != "ROOT_URLCONF"
                    or not isinstance(node.ctx, ast.Store)
                ):
                    continue
                unconditional = any(
                    isinstance(stmt, (ast.Assign, ast.AnnAssign))
                    and node
                    in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                    for stmt in module.body
                )
                self.assertTrue(
                    unconditional,
                    f"nonliteral or conditional ROOT_URLCONF at {rel}:{node.lineno}",
                )

    def test_only_internal_cloud_pytest_step_selects_the_ci_settings(self):
        workflow = WORKFLOW.read_text()
        match = re.search(
            r"(?ms)^  extended-overlay:\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow
        )
        self.assertIsNotNone(match)
        steps = re.split(r"(?m)^      - ", match[1])
        cloud = [
            step for step in steps if re.search(r"(?m)^        id: cloud-suite$", step)
        ]
        self.assertEqual(len(cloud), 1)
        step = cloud[0]
        self.assertRegex(step, r"(?m)^          PYTHONPATH: \.ci$")
        command = step.replace("\\\n", " ")
        self.assertRegex(
            command,
            r"(?m)^\s*uv run [^\n]*\bpytest\s+[^\n]*--ds=cloud_test_settings\s+[^\n]*ee/cloud/tests\s*>",
        )
        # The sibling positive reachability probe also needs private settings.
        # Neither selector belongs in workflow/job env or an unrelated step.
        remaining = workflow[: match.start()] + workflow[match.end() :]
        self.assertIsNone(PRIVATE.search(remaining))
        probes = [
            other
            for other in steps
            if other.startswith("name: Cloud routes reachable\n")
        ]
        self.assertEqual(len(probes), 1)
        probe = probes[0]
        self.assertLess(steps.index(probe), steps.index(step))
        self.assertNotRegex(probe, r"(?m)^        (?:if|continue-on-error):")
        self.assertRegex(probe, r"(?m)^          CLOUD_DEPLOYMENT: DEV$")
        self.assertRegex(probe, r"(?m)^          PYTHONPATH: \.ci$")
        self.assertRegex(
            probe, r"(?m)^          DJANGO_SETTINGS_MODULE: cloud_test_settings$"
        )
        self.assertRegex(
            probe,
            r"(?m)^          if ! uv run --no-sync pytest -c pytest\.ini --ds=cloud_test_settings"
            r" --create-db -q \.ci/cloud_route_probe\.py 2>&1 \\$",
        )
        self.assertEqual(
            [other for other in steps if PRIVATE.search(other)], [probe, step]
        )
        self.assertRegex(probe, r"(?m)^        shell: bash$")
        script = textwrap.dedent(probe.split("        run: |\n", 1)[1])
        for pytest_exit, status, step_exit in ((0, 403, 0), (1, 404, 1), (5, None, 1)):
            with self.subTest(pytest_exit=pytest_exit, status=status):
                receipt = (
                    f"Cloud route /usage/admin/pricing/: HTTP {status}"
                    if status
                    else ""
                )
                result = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-eo",
                        "pipefail",
                        "-c",
                        'uv() { printf "%s\\n" "$OUTPUT" >&2; return "$PYTEST_EXIT"; }\n'
                        + script,
                    ],
                    env={
                        **os.environ,
                        "OUTPUT": f"prefix {receipt}\nprivate trace",
                        "PYTEST_EXIT": str(pytest_exit),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                expected = [receipt] if receipt else []
                if step_exit:
                    expected.append("::error::Cloud route probe failed.")
                self.assertEqual(result.returncode, step_exit)
                self.assertEqual(result.stdout.splitlines(), expected)
                self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
