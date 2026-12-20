"""The unit-job chunk plan runs every test_update_*.py module exactly once."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import update_unit_chunks as chunks

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "update-ci.yml"


def run_script(
    *args: str, cwd: Path | None = None, umask: int | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(Path(chunks.__file__)), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        preexec_fn=None if umask is None else (lambda: os.umask(umask)),
    )


def log(*rows: tuple[str, str], prefix: str = "", ran: bool = True) -> str:
    """Log lines as GitHub writes them: seven fractional digits, colour codes.

    A finished unittest run ends with a "Ran N tests in" line; ran=False leaves
    it out, as a log cut short would.
    """
    if ran and rows:
        rows = (*rows, (rows[-1][0], "Ran 1 test in 1.000s"))
    return "\n".join(
        f"{prefix}2026-12-18T20:{stamp}Z \x1b[0m{text}" for stamp, text in rows
    )


# The shell empties a file before the command that writes it runs, so a
# redirect onto the times file wipes it when the command fails. Only files that
# Update CI's pull request paths already cover are read here: the workflows
# below, everything under deploy, and the update scripts (test_ci_scope.py
# fails a test_update_* module that opens any other repository file).
REDIRECT = re.compile(r">\s*\S*update_unit_durations\.json")
SCANNED_WORKFLOWS = (
    "update-ci.yml",
    "release-update-manifest.yml",
    "release-images.yml",
    "build-image-multiarch.yml",
    "helm-release.yml",
)


def redirecting_onto_the_times_file(root: Path) -> list[str]:
    candidates = [root / ".github" / "workflows" / name for name in SCANNED_WORKFLOWS]
    candidates += sorted((root / "deploy").rglob("*"))
    candidates += sorted((root / "scripts").glob("*update*"))
    found = []
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        if REDIRECT.search(data.decode("utf-8", errors="replace")):
            found.append(path.relative_to(root).as_posix())
    return found


class UnitChunkPlanTests(unittest.TestCase):
    def test_plan_is_a_partition_balanced_by_time(self) -> None:
        durations = {"a": 10.0, "b": 6.0, "c": 5.0, "d": 4.0}
        groups = chunks.plan(["a", "b", "c", "d", "e"], durations, 3)
        self.assertEqual(sorted(sum(groups, [])), ["a", "b", "c", "d", "e"])
        # "e" has no time and counts as the median module (6.0).
        self.assertEqual(groups, [["a"], ["b", "c"], ["d", "e"]])

    def test_every_real_module_runs_in_exactly_one_chunk(self) -> None:
        names = chunks.modules()
        self.assertIn("test_update_unit_chunks", names)
        durations = json.loads(chunks.DURATIONS.read_text(encoding="utf-8"))
        for total in (1, 2, 3, 4):
            groups = chunks.plan(names, durations, total)
            self.assertEqual(sorted(sum(groups, [])), names)
            self.assertTrue(all(groups))

    def test_cli_prints_one_chunk_and_refuses_a_bad_spec(self) -> None:
        for total in (3, 4):
            printed = [
                run_script(f"{i}/{total}").stdout.split() for i in range(1, total + 1)
            ]
            self.assertEqual(sorted(sum(printed, [])), chunks.modules(), total)
            self.assertTrue(all(printed), total)
        for spec in ("0/3", "4/3", "3", "a/b"):
            bad = run_script(spec)
            self.assertNotEqual(bad.returncode, 0, spec)
            self.assertEqual(bad.stdout, "", spec)
            # The usage line names both ways to call the script.
            self.assertIn("--measure", bad.stderr, spec)

    def test_cli_refuses_a_chunk_that_would_run_nothing(self) -> None:
        total = len(chunks.modules()) + 1
        empty = run_script(f"{total}/{total}")
        self.assertEqual(empty.returncode, 1)
        self.assertEqual(empty.stdout, "")
        self.assertIn("has no modules", empty.stderr)

    def test_plan_refuses_times_that_are_negative_or_not_numbers(self) -> None:
        for bad in (-1.0, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=str(bad)):
                chunks.plan(["a", "b"], {"a": 5.0, "b": bad}, 2)
        # Zero is a real time (a module that only skips).
        self.assertEqual(
            chunks.plan(["a", "b"], {"a": 5.0, "b": 0.0}, 2), [["a"], ["b"]]
        )

    def test_cli_names_a_bad_recorded_time_instead_of_a_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            (here / "test_update_x.py").write_text("")
            (here / "update_unit_durations.json").write_text('{"test_update_x": -3}')
            shutil.copy(chunks.__file__, here / "update_unit_chunks.py")
            run = subprocess.run(
                [sys.executable, str(here / "update_unit_chunks.py"), "1/1"],
                capture_output=True,
                text=True,
            )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, "")
        self.assertIn("test_update_x", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_workflow_legs_cover_every_chunk(self) -> None:
        # Stdlib only (the job installs no YAML parser): read the unit job's text.
        text = WORKFLOW.read_text(encoding="utf-8")
        unit = text[text.index("\n  unit:\n") : text.index("\n  compose:\n")]
        self.assertIn('      CHUNKS: "4"\n', unit)
        self.assertIn("        chunk: [1, 2, 3, 4]\n", unit)
        self.assertIn("{{ matrix.chunk }}/4)", unit)
        self.assertIn('update_unit_chunks.py "$CHUNK/$CHUNKS"', unit)
        self.assertIn('python -m unittest -v "${modules[@]}"', unit)
        self.assertNotIn("discover -s deploy/tests -p 'test_update_*.py'", unit)
        # The daemon-free step runs once per interpreter, on the last chunk.
        self.assertIn("        if: matrix.chunk == 4\n", unit)


class MeasureTests(unittest.TestCase):
    def test_reads_module_seconds_from_timestamped_logs(self) -> None:
        # A test with a docstring prints its header and its result on two lines.
        first = log(
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:10.5000000", "test_b (test_update_one.T.test_b)"),
            ("00:12.0000000", "Says what b does ... ok"),
            ("01:00.0000000", "test_c (test_update_two.T.test_c) ... skipped 'no docker'"),
            ("01:01.0000000", "Ran 3 tests in 61s"),
        )
        second = log(
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:04.0000000", "test_c (test_update_two.T.test_c) ... ok"),
        )
        # Run 1: one is charged 12.0 (test_b), two 48.0. Run 2: one 0.0, two 4.0.
        self.assertEqual(
            chunks.measure([first, second]),
            {"test_update_one": 6.0, "test_update_two": 26.0},
        )

    def test_reads_the_python_3_9_header_and_job_log_lines_with_a_prefix(self) -> None:
        # Python 3.9 prints "test (module.Class)"; 3.11 and later print
        # "test (module.Class.test)". The job-log command of the GitHub CLI puts
        # the job and step names and a tab before each stamp, after a byte order
        # mark on the first line.
        prefix = "unit (Python 3.9, 2/4)\tUNKNOWN STEP\t"
        text = "﻿" + log(
            ("00:00.0000000", "test_a (test_update_one.T) ... ok"),
            ("00:07.0000000", "test_b (test_update_one.T)"),
            ("00:09.0000000", "A docstring ... ok"),
            ("00:19.0000000", "test_c (test_update_two.T.test_c) ... ok"),
            prefix=prefix,
        )
        self.assertEqual(
            chunks.measure([text]), {"test_update_one": 9.0, "test_update_two": 10.0}
        )

    def test_the_first_test_is_charged_from_the_chunk_line(self) -> None:
        text = log(
            ("00:00.0000000", "Chunk 2/4: 2 modules"),
            ("00:30.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:32.0000000", "test_b (test_update_two.T.test_b) ... ok"),
        )
        self.assertEqual(
            chunks.measure([text]), {"test_update_one": 30.0, "test_update_two": 2.0}
        )

    def test_a_log_with_no_test_results_is_refused(self) -> None:
        for text in (
            "",
            "Run actions/checkout\nnothing here",
            log(("00:00.0000000", "Ran 0 tests")),
        ):
            with self.assertRaisesRegex(ValueError, "no test_update_"):
                chunks.measure([text])
        good = log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"))
        with self.assertRaisesRegex(ValueError, "log 2"):
            chunks.measure([good, ""])

    def test_a_timestamp_that_goes_backwards_is_refused(self) -> None:
        text = log(
            ("00:10.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:05.0000000", "test_b (test_update_one.T.test_b) ... ok"),
        )
        with self.assertRaisesRegex(ValueError, "backwards"):
            chunks.measure([text])

    def test_a_result_on_its_own_line_after_a_test_printed_is_charged_to_it(self) -> None:
        # A test that prints between its header and its result leaves a bare
        # "ok" (or a bare "skipped ...") line. Its seconds belong to its own
        # module, not to the next module's finished test.
        text = log(
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:10.0000000", "test_b (test_update_one.T.test_b) ... printed by the test"),
            ("00:12.0000000", "ok"),
            ("00:15.0000000", "test_c (test_update_two.T.test_c) ... noise"),
            ("00:16.0000000", "skipped 'no docker'"),
            ("00:20.0000000", "test_d (test_update_three.T.test_d) ... ok"),
        )
        self.assertEqual(
            chunks.measure([text]),
            {"test_update_one": 12.0, "test_update_two": 4.0, "test_update_three": 4.0},
        )

    def test_a_log_cut_short_is_refused(self) -> None:
        # A job still running, or a download that stopped, has results but no
        # "Ran N tests in" line; its last module would be counted as if done.
        rows = (
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:03.0000000", "test_b (test_update_two.T.test_b) ... ok"),
        )
        with self.assertRaisesRegex(ValueError, "cut short"):
            chunks.measure([log(*rows, ran=False)])
        with self.assertRaisesRegex(ValueError, "log 2.*cut short"):
            chunks.measure([log(*rows), log(*rows, ran=False)])

    def test_a_complete_job_does_not_hide_a_cut_short_one(self) -> None:
        # gh run view --log can hold several jobs; an earlier "Ran N tests in"
        # line must not stand in for the missing one of the job cut short.
        complete = log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"))
        cut = log(("00:05.0000000", "test_b (test_update_two.T.test_b) ... ok"), ran=False)
        with self.assertRaisesRegex(ValueError, "cut short"):
            chunks.measure([complete + "\n" + cut])

    def test_a_failure_report_before_the_ran_line_is_still_a_finished_log(self) -> None:
        # unittest prints the failure report, then "Ran N tests in": the report's
        # headers come first, so they must not make a finished log look cut short.
        text = log(
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... FAIL"),
            ("00:04.0000000", "FAIL: test_a (test_update_one.T.test_a)"),
            ("00:04.0000000", "Traceback (most recent call last):"),
            ("00:04.0000000", "AssertionError: 1 != 2"),
        )
        self.assertEqual(chunks.measure([text]), {"test_update_one": 0.0})

    def test_a_printed_line_that_starts_with_skipped_is_not_a_result(self) -> None:
        # unittest prints a skip as skipped 'reason' (a quoted string).
        text = log(
            ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
            ("00:10.0000000", "test_b (test_update_one.T.test_b) ... "),
            ("00:11.0000000", "skipped the slow part of the setup"),
            ("00:12.0000000", "ok"),
            ("00:15.0000000", "test_c (test_update_two.T.test_c) ... ok"),
        )
        self.assertEqual(
            chunks.measure([text]), {"test_update_one": 12.0, "test_update_two": 3.0}
        )

    def test_reading_the_umask_never_opens_it_up_and_puts_it_back(self) -> None:
        real = os.umask
        current = real(0o027)
        calls: list[int] = []

        def spy(mask: int) -> int:
            calls.append(mask)
            return real(mask)

        try:
            with mock.patch.object(chunks.os, "umask", spy):
                mode = chunks._new_file_mode()
            self.assertEqual(mode, 0o640)
            # The probe is never 0 (a window where files would be world-writable),
            # and the last call puts the caller's umask back.
            self.assertNotEqual(calls[0], 0)
            self.assertEqual(calls[-1], 0o027)
            self.assertEqual(real(0o027), 0o027)
        finally:
            real(current)

    def test_cli_prints_the_times_and_nothing_else(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "leg.log"
            path.write_text(
                log(
                    ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
                    ("00:03.0000000", "test_b (test_update_two.T.test_b) ... ok"),
                ),
                encoding="utf-8",
            )
            run = run_script("--measure", str(path))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout), {"test_update_one": 0.0, "test_update_two": 3.0}
        )
        self.assertEqual(run.stderr, "")

    def test_cli_fails_loud_with_nothing_on_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            empty = here / "empty.log"
            empty.write_text("no tests in here\n", encoding="utf-8")
            backwards = here / "backwards.log"
            backwards.write_text(
                log(
                    ("00:10.0000000", "test_a (test_update_one.T.test_a) ... ok"),
                    ("00:05.0000000", "test_b (test_update_one.T.test_b) ... ok"),
                ),
                encoding="utf-8",
            )
            cut = here / "cut.log"
            cut.write_text(
                log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"), ran=False),
                encoding="utf-8",
            )
            cases = {
                "no paths": (),
                "a missing file": (str(here / "missing.log"),),
                "a directory": (str(here),),
                "a log with no modules": (str(empty),),
                "a timestamp going backwards": (str(backwards),),
                "a log cut short": (str(cut),),
            }
            for label, paths in cases.items():
                run = run_script("--measure", *paths)
                self.assertNotEqual(run.returncode, 0, label)
                self.assertEqual(run.stdout, "", label)
                self.assertNotEqual(run.stderr.strip(), "", label)
                self.assertNotIn("Traceback", run.stderr, label)

    def test_output_replaces_the_file_only_when_the_log_is_good(self) -> None:
        old = b'{"test_update_old": 1.5}\n'
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            target = here / "times.json"
            target.write_bytes(old)
            target.chmod(0o640)
            good = here / "good.log"
            good.write_text(
                log(
                    ("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"),
                    ("00:03.0000000", "test_b (test_update_two.T.test_b) ... ok"),
                ),
                encoding="utf-8",
            )
            empty = here / "empty.log"
            empty.write_text("no tests in here\n", encoding="utf-8")
            backwards = here / "backwards.log"
            backwards.write_text(
                log(
                    ("00:10.0000000", "test_a (test_update_one.T.test_a) ... ok"),
                    ("00:05.0000000", "test_b (test_update_one.T.test_b) ... ok"),
                ),
                encoding="utf-8",
            )
            cut = here / "cut.log"
            cut.write_text(
                log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok"), ran=False),
                encoding="utf-8",
            )
            before = sorted(path.name for path in here.iterdir())
            bad_runs = {
                "a log cut short": ("--measure", "--output", str(target), str(cut)),
                "no logs": ("--measure", "--output", str(target)),
                "a missing log": ("--measure", "--output", str(target), str(here / "x.log")),
                "a log with no modules": ("--measure", "--output", str(target), str(empty)),
                "a timestamp going backwards": (
                    "--measure", "--output", str(target), str(backwards)
                ),
                "one bad log among good ones": (
                    "--measure", "--output", str(target), str(good), str(empty)
                ),
                "a target in a folder that is not there": (
                    "--measure", "--output", str(here / "gone" / "times.json"), str(good)
                ),
                "no path after --output": ("--measure", "--output"),
            }
            for label, args in bad_runs.items():
                run = run_script(*args)
                self.assertNotEqual(run.returncode, 0, label)
                self.assertEqual(run.stdout, "", label)
                self.assertNotEqual(run.stderr.strip(), "", label)
                self.assertNotIn("Traceback", run.stderr, label)
                self.assertEqual(target.read_bytes(), old, label)
                self.assertEqual(sorted(p.name for p in here.iterdir()), before, label)

            run = run_script("--measure", "--output", str(target), str(good))
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, "")
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8")),
                {"test_update_one": 0.0, "test_update_two": 3.0},
            )
            self.assertTrue(target.read_text(encoding="utf-8").endswith("\n"))
            # The new file keeps the old file's permissions.
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            # No temporary file is left beside it.
            self.assertEqual(sorted(p.name for p in here.iterdir()), before)

    def test_a_new_output_file_gets_the_mode_the_umask_allows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            good = here / "good.log"
            good.write_text(
                log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok")),
                encoding="utf-8",
            )
            for umask, mode in ((0o022, 0o644), (0o027, 0o640), (0o077, 0o600)):
                target = here / f"times-{umask:o}.json"
                run = run_script(
                    "--measure", "--output", str(target), str(good), umask=umask
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(target.stat().st_mode & 0o777, mode, f"umask {umask:o}")

    def test_output_given_twice_or_without_a_path_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            good = here / "good.log"
            good.write_text(
                log(("00:00.0000000", "test_a (test_update_one.T.test_a) ... ok")),
                encoding="utf-8",
            )
            before = sorted(path.name for path in here.iterdir())
            bad_runs = {
                "--output twice": (
                    "--measure", "--output", "a.json", "--output", "b.json", "good.log"
                ),
                "a flag where the path should be": (
                    "--measure", "--output", "--output", "good.log"
                ),
                "a flag that does not exist": (
                    "--measure", "--outptu", "a.json", "good.log"
                ),
                "a single-dash path": ("--measure", "--output", "-", "good.log"),
                "a single-dash flag as the path": ("--measure", "--output", "-h", "good.log"),
                "an empty path": ("--measure", "--output", "", "good.log"),
                "a single-dash option": ("--measure", "-o", "a.json", "good.log"),
            }
            for label, args in bad_runs.items():
                # cwd is the temporary folder: a run that wrongly treats a flag
                # as a path would create that file here, not in the checkout.
                run = run_script(*args, cwd=here)
                self.assertEqual(run.returncode, 2, label)
                self.assertEqual(run.stdout, "", label)
                self.assertIn("usage:", run.stderr, label)
                self.assertNotIn("Traceback", run.stderr, label)
                self.assertEqual(sorted(p.name for p in here.iterdir()), before, label)

    def test_the_docs_point_to_output_and_call_a_plain_redirect_unsafe(self) -> None:
        self.assertIn("--output", chunks.__doc__)
        self.assertIn("redirect", chunks.__doc__)
        self.assertIn("empties", chunks.__doc__)
        usage = run_script("0/0").stderr
        self.assertIn("--output PATH", usage)

    def test_the_scan_finds_a_seeded_redirect_and_skips_what_it_should(self) -> None:
        times = "update_unit_durations" + ".json"
        seeded = f"python update_unit_chunks.py --measure leg.log > deploy/tests/{times}\n"
        clean = f"python update_unit_chunks.py --measure --output deploy/tests/{times} leg.log\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (root / "deploy" / "tests").mkdir(parents=True)
            (root / "scripts").mkdir()
            (workflows / "update-ci.yml").write_text(clean, encoding="utf-8")
            self.assertEqual(redirecting_onto_the_times_file(root), [])
            # Each place the scan reads, with a redirect seeded in it.
            places = {
                ".github/workflows/update-ci.yml": workflows / "update-ci.yml",
                "deploy/tests/refresh.sh": root / "deploy" / "tests" / "refresh.sh",
                "scripts/refresh_update_times.sh": root / "scripts" / "refresh_update_times.sh",
            }
            for name, path in places.items():
                path.write_text(seeded, encoding="utf-8")
                self.assertEqual(redirecting_onto_the_times_file(root), [name], name)
                path.write_text(clean, encoding="utf-8")
            # A binary file is not read, however it looks.
            (root / "deploy" / "blob.bin").write_bytes(b"\0" + seeded.encode())
            self.assertEqual(redirecting_onto_the_times_file(root), [])
            # Nor is a symlink, even to plain text the scan would flag: the file
            # it points to lies outside the places the scan reads.
            (root / "notes.txt").write_text(seeded, encoding="utf-8")
            (root / "deploy" / "link.sh").symlink_to(root / "notes.txt")
            self.assertEqual(redirecting_onto_the_times_file(root), [])

    def test_no_pull_request_path_redirects_onto_the_times_file(self) -> None:
        self.assertEqual(redirecting_onto_the_times_file(ROOT), [])


if __name__ == "__main__":
    unittest.main()
