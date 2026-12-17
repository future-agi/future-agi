"""The standalone bootstrap hands its log directory to appuser without
following a symbolic link: it runs as root, so nothing outside the log
directory may change owner.

bootstrap.py is loaded from its file; nothing here imports Django. Ownership
changes are recorded rather than made, so the tests run without root."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
STANDALONE = ROOT / "deploy" / "standalone"

_spec = importlib.util.spec_from_file_location(
    "standalone_bootstrap_logs_handoff", STANDALONE / "bin" / "bootstrap.py"
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

APPUSER = types.SimpleNamespace(pw_uid=4242, pw_gid=4243)


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "needs O_NOFOLLOW")
class LogsHandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "secret").write_text("x", encoding="utf-8")

    def _handoff(self, logs_dir: Path, stat=None):
        """Run the handoff; return (inodes given to appuser, chown calls).

        Every change goes through fchown on an opened handle, recorded by the
        inode it names; a path-based chown would be recorded separately."""
        fchowns, chowns = [], []

        def record_fchown(fd, uid, gid):
            self.assertEqual((uid, gid), (4242, 4243))
            fchowns.append(os.fstat(fd).st_ino)

        def record_chown(path, *args, **kwargs):
            chowns.append(os.fspath(path))

        patches = [
            mock.patch("pwd.getpwnam", return_value=APPUSER),
            mock.patch.object(bootstrap.os, "fchown", side_effect=record_fchown),
            mock.patch.object(bootstrap.os, "chown", side_effect=record_chown),
        ]
        if stat is not None:
            patches.append(mock.patch.object(bootstrap.os, "stat", side_effect=stat))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            bootstrap._handoff_logs_to_appuser(logs_dir)
        return sorted(fchowns), chowns

    def test_only_its_own_files_and_directories_change_owner(self):
        """Links to a file or directory outside it, symbolic or hard, keep
        their owner."""
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "wsgi.log").write_text("", encoding="utf-8")
        (logs / "sub").mkdir()
        (logs / "to-a-file").symlink_to(self.outside / "secret")
        (logs / "to-a-dir").symlink_to(self.outside)
        os.link(self.outside / "secret", logs / "hard-link")

        fchowns, chowns = self._handoff(logs)

        own = sorted(
            os.lstat(p).st_ino for p in (logs, logs / "wsgi.log", logs / "sub")
        )
        self.assertEqual(fchowns, own)
        self.assertEqual(chowns, [])

    def test_a_name_swapped_after_its_check_is_judged_as_opened(self):
        """The first look at "swapped" sees a single-link file, but what is
        opened is a hard link to a file outside the directory: left as is."""
        logs = self.root / "logs"
        logs.mkdir()
        os.link(self.outside / "secret", logs / "swapped")
        single = logs / "single"
        single.write_text("", encoding="utf-8")
        real_stat = os.stat

        def stat_before_swap(path, *args, **kwargs):
            if path == "swapped":
                return real_stat(single)
            return real_stat(path, *args, **kwargs)

        fchowns, chowns = self._handoff(logs, stat=stat_before_swap)

        own = sorted(os.lstat(p).st_ino for p in (logs, single))
        self.assertEqual(fchowns, own)
        self.assertEqual(chowns, [])

    def test_a_link_in_place_of_the_directory_changes_nothing(self):
        logs = self.root / "logs"
        logs.symlink_to(self.outside)

        fchowns, chowns = self._handoff(logs)

        self.assertEqual(fchowns, [])
        self.assertEqual(chowns, [])

    def test_a_missing_directory_changes_nothing(self):
        fchowns, chowns = self._handoff(self.root / "absent")

        self.assertEqual((fchowns, chowns), ([], []))


class StartScriptLogsTests(unittest.TestCase):
    def test_links_are_removed_before_root_creates_the_log_files(self):
        start = (STANDALONE / "bin" / "start").read_text(encoding="utf-8")
        logs = "/app/backend/tfc/logs"
        unlink_dir = f"if [ -L {logs} ]; then rm -f {logs}; fi"
        unlink_log = f"if [ -L {logs}/wsgi.log ]; then rm -f {logs}/wsgi.log; fi"

        create_dir = start.index(f"install -d -m 0755 {logs}")
        create_log = start.index(f"touch {logs}/wsgi.log")

        self.assertLess(start.index(unlink_dir), create_dir)
        self.assertLess(start.index(unlink_log), create_log)


if __name__ == "__main__":
    unittest.main()
