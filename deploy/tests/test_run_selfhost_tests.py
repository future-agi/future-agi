"""Which files run_selfhost_tests.py runs, and when it fails."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from deploy.tests import run_selfhost_tests as runner

ROOT = Path(__file__).resolve().parents[2]
UNITTEST = (
    "import unittest\n\n\nclass Case(unittest.TestCase):\n"
    "    def test_it(self):\n        pass\n"
)
PLAIN = "def test_it():\n    pass\n"
SKIPPED = "import pytest\n\npytestmark = pytest.mark.skip\n\n\n" + PLAIN
ONE_SKIPPED = "import pytest\n\n\n@pytest.mark.skip\ndef test_{}():\n    pass\n\n\n"
# Skipped while it runs, as unittest's skipTest does it.
SKIPPED_CASE = (
    "import unittest\n\n\nclass Case(unittest.TestCase):\n"
    "    def test_a(self):\n        self.skipTest('no pwsh')\n\n"
    "    def test_b(self):\n        self.skipTest('no pwsh')\n\n"
    "    def test_c(self):\n"
    "        for name in 'xyz':\n"
    "            with self.subTest(name=name):\n                pass\n"
)


def test_it_runs_what_the_other_workflows_leave_out(tmp_path: Path) -> None:
    (tmp_path / "update_e2e").mkdir()
    for name, text in {
        "test_standalone_boot.py": UNITTEST,  # run by the pattern test_standalone_*.py
        "test_standalone_plain.py": PLAIN,  # the same pattern, but unittest passes over it
        "test_something_new.py": UNITTEST,
        "test_bruno_credentials.py": UNITTEST,  # run by name
        "update_e2e/test_report.py": PLAIN,
        "update_e2e/test_standalone_digest.py": UNITTEST,  # not reached by that pattern
        "update_e2e/test_acceptance_ci.py": UNITTEST,
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert [path.name for path in runner.selected(tmp_path)] == [
        "test_something_new.py",
        "test_standalone_plain.py",
        "test_report.py",
        "test_standalone_digest.py",
    ]


@pytest.mark.parametrize(
    ("text", "status", "message"),
    [
        (PLAIN, 0, "2 passed"),
        ("def test_it():\n    assert False\n", 1, "1 failed"),
        (SKIPPED, 1, "no test of this file ran"),
        ("", 1, "no test of this file ran"),
        (ONE_SKIPPED.format("a") + PLAIN, 0, "1 skipped"),
        (
            ONE_SKIPPED.format("a") + ONE_SKIPPED.format("b") + PLAIN,
            1,
            "2 tests of this file were skipped, only 1 ran",
        ),
        (SKIPPED_CASE, 1, "2 tests of this file were skipped, only 1 ran"),
    ],
)
def test_a_file_whose_tests_did_not_run_fails(
    tmp_path: Path, text: str, status: int, message: str
) -> None:
    script = (
        "import sys; from pathlib import Path; "
        "from deploy.tests.run_selfhost_tests import run; "
        "root = Path(sys.argv[1]); "
        "sys.exit(run(root, [root / 'test_good.py', root / 'test_case.py']))"
    )
    (tmp_path / "test_good.py").write_text(UNITTEST, encoding="utf-8")
    (tmp_path / "test_case.py").write_text(text, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert bool(result.returncode) is bool(status), result.stdout + result.stderr
    assert message in result.stdout


def test_the_lists_name_what_is_there() -> None:
    for workflow, patterns in runner.ELSEWHERE.items():
        text = (ROOT / workflow).read_text(encoding="utf-8")
        for pattern in patterns:
            name = pattern.removeprefix("update_e2e/")
            assert name in text or f"deploy.tests.{name[:-3]}" in text, (
                f"{workflow} no longer runs {pattern}: take it out of ELSEWHERE"
            )


def test_the_secret_scan_tests_its_rules_in_the_merge_result() -> None:
    """The job checks out the head for its scan, but the workflow comes from the merge
    result: a head without the present test and examples would fail on them."""
    text = (ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8")
    refs, tested = {}, []
    for step in yaml.safe_load(text)["jobs"]["gitleaks"]["steps"]:
        if step.get("uses", "").startswith("actions/checkout@"):
            refs[step["with"].get("path", ".")] = step["with"].get("ref")
        if "deploy.tests.test_bruno_credentials" in step.get("run", ""):
            tested.append(refs.get(step.get("working-directory", ".")))
    assert tested == ["${{ github.sha }}"]
