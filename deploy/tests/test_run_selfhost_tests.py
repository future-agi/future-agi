"""Which files run_selfhost_tests.py runs, and when it fails."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from deploy.tests import run_selfhost_tests as runner

ROOT = Path(__file__).resolve().parents[2]
UNITTEST = (
    "import unittest\n\n\nclass Case(unittest.TestCase):\n"
    "    def test_it(self):\n        pass\n"
)
PLAIN = "def test_it():\n    pass\n"
SKIPPED = "import pytest\n\npytestmark = pytest.mark.skip\n\n\n" + PLAIN


def test_it_runs_what_the_other_workflows_leave_out(tmp_path: Path) -> None:
    (tmp_path / "update_e2e").mkdir()
    for name, text in {
        "test_standalone_boot.py": UNITTEST,  # run by the pattern test_standalone_*.py
        "test_standalone_plain.py": PLAIN,  # the same pattern, but unittest passes over it
        "test_something_new.py": UNITTEST,
        "test_bruno_credentials.py": UNITTEST,  # NOT_RUN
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
    ],
)
def test_a_file_without_a_test_that_ran_fails(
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
    names = {path.name for path in (ROOT / "deploy/tests").rglob("test_*.py")}
    assert set(runner.NOT_RUN) <= names
    for workflow, patterns in runner.ELSEWHERE.items():
        text = (ROOT / workflow).read_text(encoding="utf-8")
        for pattern in patterns:
            name = pattern.removeprefix("update_e2e/")
            assert name in text or f"deploy.tests.{name[:-3]}" in text, (
                f"{workflow} no longer runs {pattern}: take it out of ELSEWHERE"
            )
