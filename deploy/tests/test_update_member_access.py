"""member_access.py says what the membership command did, or why it could not run."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "update_e2e"))
import member_access  # noqa: E402

NAMES = (*member_access.CAN_WRITE, *member_access.REFUSED)
# manage.py as an operator job sees it: the startup guard refuses every command
# that is not listed, `help` included, before Django looks for it.
MANAGE = """
import json, pathlib, sys
here = pathlib.Path(__file__).parent
listed, fails, seats = json.loads((here / "release.json").read_text())
name = sys.argv[1]
if name not in listed:
    sys.exit(f"RuntimeError: {name} is disabled during mutation-free startup. Only {listed} may run")
if fails:
    sys.exit("CommandError: Batch 1 failed (OperationalError) and was rolled back")
assert sys.argv[2:4] == ["--apply", "--backup-file"], sys.argv
(here / "release.json").write_text(json.dumps([listed, fails, 0]))
(here / "ran").touch()
print("Applying. The rows to write were saved to the backup file first.")
print(f"memberships written: {seats}")
"""


class MemberAccessVerifyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "manage.py").write_text(MANAGE)
        self.state = self.folder / "state.json"
        self.state.write_text(json.dumps({"people": {name: name for name in NAMES}, "password": "x"}))

    def verify(self, *, listed=(), fails=False, seats=2, needs_seat=True):
        """Exit code and result lines against a release that lists these commands."""
        (self.folder / "release.json").write_text(json.dumps([list(listed), fails, seats]))

        def first_writes(_api, name, _password):
            seated = name != "quiet-member" or not needs_seat or (self.folder / "ran").exists()
            return [200, 200] if name in member_access.CAN_WRITE and seated else [403, 403]

        out = io.StringIO()
        with mock.patch.multiple(
            member_access, failed=False, first_writes=first_writes, owner=lambda api: "token", access=lambda *a: {}
        ), contextlib.redirect_stdout(out):
            code = member_access.main(
                ["verify", str(self.state), "http://127.0.0.1:9", sys.executable, str(self.folder / "manage.py")]
            )
        return code, out.getvalue().splitlines()

    def test_a_release_that_lists_the_command_runs_it_twice(self):
        code, lines = self.verify(listed=[member_access.COMMAND])
        self.assertEqual(code, 0, lines)
        self.assertIn(f"PASS\t{member_access.COMMAND} adds the members with no seat: 2", lines)
        self.assertIn(f"PASS\ta second {member_access.COMMAND} adds nothing: 0", lines)

    def test_a_refused_command_is_named_when_a_member_needs_it(self):
        code, lines = self.verify()
        self.assertEqual(code, 1)
        failures = [line for line in lines if line.startswith("FAIL")]
        self.assertEqual(
            failures,
            [
                "FAIL\tquiet-member writes after the update: [403, 403]; "
                f"{member_access.COMMAND} cannot run in this release"
            ],
        )

    def test_a_release_that_seats_members_itself_needs_no_command(self):
        code, lines = self.verify(needs_seat=False)
        self.assertEqual(code, 0, lines)
        self.assertIn(f"INFO\t{member_access.COMMAND} cannot run in this release", lines)

    def test_a_command_that_fails_is_a_failure_with_its_reason(self):
        code, lines = self.verify(listed=[member_access.COMMAND], fails=True)
        self.assertEqual(code, 1)
        self.assertIn(
            f"FAIL\t{member_access.COMMAND} adds the members with no seat: failed with exit 1: "
            "CommandError: Batch 1 failed (OperationalError) and was rolled back",
            lines,
        )


if __name__ == "__main__":
    unittest.main()
