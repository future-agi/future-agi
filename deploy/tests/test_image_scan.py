"""scripts/image_scan.py: release image reports, statements and fail-closed mode."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "image_scan.py"
FIXTURES = ROOT / "deploy" / "tests" / "fixtures" / "image-scan"
REPORT = FIXTURES / "trivy-report.json"
STATEMENTS = FIXTURES / "release-statements.json"


def load():
    spec = importlib.util.spec_from_file_location("image_scan", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


scan = load()


class ImageScan(unittest.TestCase):
    def run_check(
        self,
        mode: str,
        *,
        image: str = "futureagi/future-agi",
        statements: Path | None = STATEMENTS,
        lock: Path | None = None,
        today: date = date(2026, 11, 29),
    ) -> tuple[int, dict, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report"
            summary = Path(tmp) / "step-summary.md"
            args = [
                "check",
                "--json",
                str(REPORT),
                "--mode",
                mode,
                "--image",
                image,
                "--label",
                image,
                "--out",
                str(out),
                "--today",
                today.isoformat(),
            ]
            if lock is not None:
                args += ["--statements-lock", str(lock)]
            elif statements is not None:
                args += ["--vex", str(statements)]
            stdout = io.StringIO()
            with mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary)}):
                with contextlib.redirect_stdout(stdout):
                    code = scan.main(args)
            return (
                code,
                json.loads((out / "summary.json").read_text(encoding="utf-8")),
                summary.read_text(encoding="utf-8"),
                stdout.getvalue(),
            )

    def make_lock(
        self,
        directory: Path,
        *,
        ref: str = (
            "ghcr.io/future-agi/release-statements:2026.11.29.1@sha256:"
            + "a" * 64
        ),
    ) -> Path:
        path = directory / "release-statements.lock"
        path.write_text(
            f'ref = "{ref}"\n'
            'identity = "https://github.com/future-agi/ee/.github/workflows/'
            'publish-statements.yml@refs/heads/main"\n'
            'issuer = "https://token.actions.githubusercontent.com"\n',
            encoding="utf-8",
        )
        return path

    def test_parses_scanner_fixture_and_summarises_per_image(self):
        report = json.loads(REPORT.read_text(encoding="utf-8"))
        parsed = scan.findings(report)
        self.assertEqual(len(parsed), 4)  # Medium findings are out of scope.
        self.assertEqual(parsed[0].severity, "CRITICAL")
        self.assertTrue(parsed[0].fixable)
        self.assertFalse(parsed[1].fixable)

        code, backend, summary, _ = self.run_check("report")
        self.assertEqual(code, 0)
        self.assertEqual(backend["counts"]["CRITICAL"], {
            "fixable": 0,
            "not_fixable": 1,
            "suppressed": 1,
        })
        self.assertEqual(backend["counts"]["HIGH"], {
            "fixable": 1,
            "not_fixable": 0,
            "suppressed": 1,
        })
        self.assertIn("TEST-HIGH-ANYIO", summary)
        self.assertNotIn("TEST-MEDIUM-OUT-OF-SCOPE", summary)

        other_code, standalone, _, _ = self.run_check(
            "report", image="futureagi/standalone"
        )
        self.assertEqual(other_code, 0)
        self.assertEqual(standalone["counts"]["CRITICAL"]["fixable"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            backend_dir = Path(tmp) / "backend"
            standalone_dir = Path(tmp) / "standalone"
            backend_dir.mkdir()
            standalone_dir.mkdir()
            (backend_dir / "summary.json").write_text(
                json.dumps(backend), encoding="utf-8"
            )
            (standalone_dir / "summary.json").write_text(
                json.dumps(standalone), encoding="utf-8"
            )
            aggregate = Path(tmp) / "release-summary.md"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                scan.main(["summarize", tmp, "--out", str(aggregate)])
            release = aggregate.read_text(encoding="utf-8")
        self.assertIn("futureagi/future-agi", release)
        self.assertIn("futureagi/standalone", release)
        self.assertIn("| futureagi/future-agi | report | 0 | 1 | 1 | 2 |", release)
        self.assertIn("| futureagi/standalone | report | 1 | 1 | 1 | 1 |", release)

    def test_report_mode_does_not_fail_on_fixable_critical(self):
        code, result, _, _ = self.run_check(
            "report", image="futureagi/standalone"
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "report")
        self.assertEqual(result["counts"]["CRITICAL"]["fixable"], 1)

    def test_enforce_mode_fails_on_unsuppressed_fixable_critical(self):
        code, result, _, _ = self.run_check("enforce", image="futureagi/standalone")
        self.assertEqual(code, 1)
        self.assertEqual(result["counts"]["CRITICAL"]["fixable"], 1)

    def test_missing_pin_warns_in_report_and_fails_closed_in_enforce(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "release-statements.lock"
            lock.write_text(
                '# no statements are published yet\nref = ""\n', encoding="utf-8"
            )
            report_code, report_result, report_summary, report_output = self.run_check(
                "report", lock=lock
            )
            enforce_code, enforce_result, _, enforce_output = self.run_check(
                "enforce", lock=lock
            )
        self.assertEqual(report_code, 0)
        self.assertTrue(report_result["scanned"])
        self.assertTrue(
            any("no release statements pinned" in p for p in report_result["problems"])
        )
        self.assertIn("no release statements pinned", report_summary)
        self.assertIn("::warning title=Image scan::", report_output)
        self.assertEqual(enforce_code, 2)
        self.assertTrue(
            any("no release statements pinned" in p for p in enforce_result["problems"])
        )
        self.assertIn("::error title=Image scan::", enforce_output)

    def test_expired_or_overlong_review_dates_do_not_suppress(self):
        document = json.loads(STATEMENTS.read_text(encoding="utf-8"))
        document["statements"][0]["review_by"] = "2027-03-01"
        document["statements"][1]["review_by"] = "2026-11-28"
        rules, expired, invalid = scan.suppressions(document, date(2026, 11, 29))
        self.assertEqual(expired, 1)
        self.assertEqual(invalid, 1)
        report = json.loads(REPORT.read_text(encoding="utf-8"))
        kept, dropped = scan.split_suppressed(
            scan.findings(report), rules, "futureagi/future-agi"
        )
        self.assertEqual(len(dropped), 0)
        self.assertEqual(len(kept), 4)

    def test_signature_verify_failure_warns_in_report_and_fails_closed_in_enforce(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = self.make_lock(Path(tmp))
            real_result = SimpleNamespace(
                returncode=1, stdout="", stderr="identity mismatch"
            )
            with (
                mock.patch.object(scan.shutil, "which", return_value="/fake/cosign"),
                mock.patch.object(
                    scan.subprocess, "run", return_value=real_result
                ) as run,
            ):
                report_code, report_result, report_summary, report_output = (
                    self.run_check("report", lock=lock)
                )
                self.assertEqual(run.call_args.args[0][0], "cosign")
                self.assertIn("--certificate-identity", run.call_args.args[0])
                self.assertIn("--certificate-oidc-issuer", run.call_args.args[0])
                enforce_code, enforce_result, _, enforce_output = self.run_check(
                    "enforce", lock=lock
                )
        self.assertEqual(report_code, 0)
        self.assertTrue(
            any("cosign verify failed" in p for p in report_result["problems"])
        )
        self.assertEqual(report_result["counts"]["CRITICAL"]["fixable"], 1)
        self.assertIn("cosign verify failed", report_summary)
        self.assertIn("::warning title=Image scan::", report_output)
        self.assertEqual(enforce_code, 2)
        self.assertTrue(
            any("cosign verify failed" in p for p in enforce_result["problems"])
        )
        self.assertIn("::error title=Image scan::", enforce_output)

    def test_statements_fetch_failure_warns_in_report_and_fails_closed_in_enforce(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = self.make_lock(Path(tmp))
            with mock.patch.object(
                scan,
                "fetch_statements",
                side_effect=scan.StatementsError(
                    "oras pull failed: registry unavailable"
                ),
            ):
                report_code, report_result, report_summary, report_output = (
                    self.run_check("report", lock=lock)
                )
                enforce_code, enforce_result, _, enforce_output = self.run_check(
                    "enforce", lock=lock
                )
        self.assertEqual(report_code, 0)
        self.assertTrue(any("oras pull failed" in p for p in report_result["problems"]))
        self.assertEqual(report_result["counts"]["CRITICAL"]["fixable"], 1)
        self.assertIn("oras pull failed", report_summary)
        self.assertIn("::warning title=Image scan::", report_output)
        self.assertEqual(enforce_code, 2)
        self.assertTrue(
            any("oras pull failed" in p for p in enforce_result["problems"])
        )
        self.assertIn("::error title=Image scan::", enforce_output)

    def test_scanner_timeout_warns_in_report_and_fails_closed_in_enforce(self):
        ref = "docker.io/futureagi/future-agi@sha256:" + "b" * 64
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if argv[:2] == ["docker", "run"]:
                raise scan.subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        results = {}
        with tempfile.TemporaryDirectory() as tmp:
            for mode in ("report", "enforce"):
                out = Path(tmp) / mode
                stdout = io.StringIO()
                with (
                    mock.patch.dict(
                        "os.environ",
                        {
                            "TRIVY_CACHE_DIR": str(Path(tmp) / "cache"),
                            "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md"),
                        },
                    ),
                    mock.patch.object(scan.subprocess, "run", side_effect=fake_run),
                    mock.patch.object(scan.time, "sleep"),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = scan.main(
                        ["check", "--ref", ref, "--mode", mode, "--out", str(out)]
                    )
                summary = json.loads((out / "summary.json").read_text("utf-8"))
                results[mode] = (code, summary, stdout.getvalue())
        report_code, report_summary, report_output = results["report"]
        self.assertEqual(report_code, 0)
        self.assertFalse(report_summary["scanned"])
        self.assertTrue(
            any("timed out" in p for p in report_summary["problems"])
        )
        self.assertIn("::warning title=Image scan::", report_output)
        enforce_code, enforce_summary, enforce_output = results["enforce"]
        self.assertEqual(enforce_code, 2)
        self.assertFalse(enforce_summary["scanned"])
        self.assertIn("::error title=Image scan::", enforce_output)
        scanner_calls = [c for c in calls if c[:2] == ["docker", "run"]]
        # One attempt per mode: a timeout spends the whole budget.
        self.assertEqual(len(scanner_calls), 2)
        self.assertIn(scan.SCANNER_IMAGE, scanner_calls[0])
        self.assertIn(["docker", "rm", "--force"], [c[:3] for c in calls])

    def test_statements_match_the_repository_not_the_tag_suffix(self):
        self.assertEqual(
            scan.repository_name(
                "docker.io/futureagi/future-agi:v1.60.0-slim@sha256:" + "c" * 64
            ),
            "futureagi/future-agi",
        )
        self.assertEqual(scan.repository_name("nginx"), "library/nginx")

    def test_scanner_image_is_pinned_by_digest(self):
        self.assertRegex(
            scan.SCANNER_IMAGE,
            r"^ghcr\.io/aquasecurity/trivy:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$",
        )

    def test_public_lock_is_empty_until_statements_are_published(self):
        self.assertIsNone(scan.read_lock(ROOT / "deploy" / "release-statements.lock"))


if __name__ == "__main__":
    unittest.main()
