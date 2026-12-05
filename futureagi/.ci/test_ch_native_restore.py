"""Exercise the manual restore workflow without a dump, Docker or GitHub."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).with_name("check-ch-native-restore.sh")


class ManualRestoreTest(unittest.TestCase):
    def check(self, receipt, measure_rc, summary_rc, *, fail_tee=False, stale=False):
        with tempfile.TemporaryDirectory() as tmp:
            ci = Path(tmp) / "backend" / ".ci"
            ci.mkdir(parents=True)
            helper = ci / CHECK.name
            shutil.copyfile(CHECK, helper)
            (ci / "measure-ch-native.sh").write_text(
                'set -eu\nmkdir "$1"\n'
                'if [[ -e ../receipt ]]; then cp ../receipt "$1/db-preparation.json"; fi\n'
                f"exit {measure_rc}\n"
            )
            # Human-readable summary text must never qualify a fallback run.
            summary_text = "restored dump (ready)"
            (ci / "ch_native_suites.py").write_text(
                f"print({summary_text!r})\nraise SystemExit({summary_rc})\n"
            )
            run = Path(tmp) / "run"
            out = run / "out"
            run.mkdir()
            if receipt is not None:
                (Path(tmp) / "receipt").write_text(receipt)
            if stale:
                out.mkdir()
                (out / "db-preparation.json").write_text(receipt)
            summary_file = run / "summary.txt"
            if fail_tee:
                summary_file.mkdir()
            proc = subprocess.run(
                ["bash", helper, run],
                env={"PATH": os.environ["PATH"]},
                capture_output=True,
                text=True,
                check=False,
            )
            if stale:
                self.assertFalse(summary_file.exists())
                self.assertNotIn("Measurement exit:", proc.stderr)
                return proc
            if not fail_tee:
                self.assertEqual(summary_file.read_text(), summary_text + "\n")
            self.assertIn(
                f"Measurement exit: {measure_rc}; summary exit: {summary_rc};",
                proc.stderr,
            )
            return proc

    def test_restore_and_fallback_on_green_and_red_baselines(self):
        for path in ("restored dump", "migrated from zero"):
            receipt = json.dumps({"path": path, "status": "ready", "seconds": 3})
            for measure, summary in ((0, 0), (17, 23), (17, 0), (0, 23)):
                with self.subTest(path=path, measurement=measure, summary=summary):
                    proc = self.check(receipt, measure, summary)
                    if path == "restored dump":
                        self.assertIn(
                            "Restore verified: restored dump (ready)", proc.stdout
                        )
                        self.assertEqual(proc.returncode, measure or summary)
                    else:
                        self.assertIn(
                            "Restore not verified: path='migrated from zero'",
                            proc.stderr,
                        )
                        self.assertEqual(proc.returncode, 1)

    def test_missing_malformed_and_nonready_receipts_fail_even_on_red(self):
        for receipt in (
            None,
            "{",
            "[]",
            "{}",
            '{"path":"restored dump","status":"failed"}',
            '{"path":"restored dump","status":"ready","seconds":NaN}',
        ):
            with self.subTest(receipt=receipt):
                proc = self.check(receipt, 17, 23)
                self.assertIn("Restore not verified:", proc.stderr)
                self.assertEqual(proc.returncode, 1)

    def test_reused_directory_cannot_qualify_a_stale_restore(self):
        proc = self.check('{"path":"restored dump","status":"ready"}', 0, 0, stale=True)
        self.assertIn("no previous out", proc.stderr)
        self.assertNotIn("Restore verified:", proc.stdout)
        self.assertEqual(proc.returncode, 1)

    def test_summary_failure_is_not_replaced_by_a_tee_failure(self):
        receipt = '{"path":"restored dump","status":"ready"}'
        proc = self.check(receipt, 0, 23, fail_tee=True)
        self.assertRegex(proc.stderr, r"tee exit: [1-9]\d*")
        self.assertIn("Restore verified:", proc.stdout)
        self.assertEqual(proc.returncode, 23)


if __name__ == "__main__":
    unittest.main()
