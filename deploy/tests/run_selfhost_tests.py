"""Run the deploy/tests files that no other workflow runs, with pytest.

The other workflows start deploy/tests with `python -m unittest`, which passes
over plain test functions without a word: a file made of them ends with "Ran 0
tests". So this runs every file that holds such functions, and every file
ELSEWHERE does not name: a new test file runs here until another workflow does.

  python -m pip install -r deploy/tests/selfhost-requirements.txt
  python deploy/tests/run_selfhost_tests.py          # needs bash, helm, docker compose, pwsh
  python deploy/tests/run_selfhost_tests.py --list   # only the file names

It fails when a test fails, when a file ends without a test that ran (every one
skipped, or none found) and when a file skipped more tests than it ran: then
the machine lacks something these tests need, PowerShell or Docker for example.
"""

from __future__ import annotations

import ast
import sys
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# What the other workflows run. Their patterns do not reach into update_e2e/.
ELSEWHERE = {
    ".github/workflows/code-executor-image-ci.yml": (
        "test_code_executor_hardened_image.py",
        "test_code_executor_image_live.py",
    ),
    ".github/workflows/fi-collector-ci.yml": (
        "test_install_startup_wait.py",
        "test_observed_catalog_*.py",
    ),
    ".github/workflows/helm-ci.yml": ("test_helm_*.py",),
    ".github/workflows/images-ci.yml": (
        "test_image_pins.py",
        "test_image_release_backend_gate.py",
        "test_image_release_dispatch.py",
        "test_image_scan.py",
        "test_image_size_budget.py",
        "test_image_standards.py",
    ),
    ".github/workflows/secret-scan.yml": ("test_bruno_credentials.py",),
    ".github/workflows/standalone-ci.yml": (
        "test_e2e_telemetry_env.py",
        "test_production_setup.py",
        "test_readme_telemetry.py",
        "test_standalone_*.py",
        "test_temporal_registration_witness.py",
    ),
    ".github/workflows/update-ci.yml": (
        "test_update_*.py",
        "update_e2e/test_acceptance_ci.py",
        "update_e2e/test_acceptance_guards.py",
        "update_e2e/test_admission_diagnostics.py",
        "update_e2e/test_automatic_publisher.py",
        "update_e2e/test_real_automatic_harness.py",
        "update_e2e/test_release_metadata.py",
    ),
}


def passed_over_by_unittest(path: Path) -> bool:
    """Whether the file has tests only pytest finds: functions outside a TestCase."""
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test")
        for node in ast.parse(path.read_text(encoding="utf-8")).body
    )


def selected(tests: Path) -> list[Path]:
    patterns = [pattern for names in ELSEWHERE.values() for pattern in names]
    return [
        path
        for path in sorted(tests.rglob("test_*.py"))
        if passed_over_by_unittest(path)
        or not any(
            fnmatch(path.relative_to(tests).as_posix(), pattern) for pattern in patterns
        )
    ]


class Ran:
    """Which tests of each file ran (neither skipped nor stopped in setup) and which
    were skipped. By name: a test with subtests reports more than once."""

    def __init__(self) -> None:
        self.ran: defaultdict[str, set[str]] = defaultdict(set)
        self.skipped: defaultdict[str, set[str]] = defaultdict(set)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        file = report.nodeid.split("::")[0]
        if report.skipped:
            self.skipped[file].add(report.nodeid)
        elif report.when == "call":
            self.ran[file].add(report.nodeid)

    def complaint(self, file: str) -> str:
        ran, skipped = self.ran[file], self.skipped[file] - self.ran[file]
        if not ran:
            return "no test of this file ran"
        if len(skipped) > len(ran):
            return f"{len(skipped)} tests of this file were skipped, only {len(ran)} ran"
        return ""


def run(root: Path, files: list[Path]) -> int:
    ran = Ran()
    names = [path.relative_to(root).as_posix() for path in files]
    status = pytest.main(
        [f"--rootdir={root}", "-ra", "-p", "no:cacheprovider", *map(str, files)],
        plugins=[ran],
    )
    complaints = {name: said for name in names if (said := ran.complaint(name))}
    for name, said in complaints.items():
        print(f"::error file={name}::{said}")
    return int(status) or int(bool(complaints) or not files)


if __name__ == "__main__":
    # The tests import deploy.*, and one the backend's SQL Workbench code.
    sys.path[:0] = [str(ROOT), str(ROOT / "futureagi")]
    chosen = selected(ROOT / "deploy/tests")
    if sys.argv[1:] == ["--list"]:
        print(*(path.relative_to(ROOT) for path in chosen), sep="\n")
    else:
        sys.exit(run(ROOT, chosen))
