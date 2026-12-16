"""Regression tests for Standalone non-root permissions and supervisor runtime paths."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class StandalonePermissionsTests(unittest.TestCase):
    def test_dockerfile_adds_appuser_to_objects_group(self):
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("usermod -aG objects appuser", dockerfile)

    def test_start_script_preserves_data_traverse_and_incremental_objects_chown(self):
        start_script = (ROOT / "deploy" / "standalone" / "bin" / "start").read_text(
            encoding="utf-8"
        )
        self.assertIn("chmod 710 /data", start_script)
        self.assertIn("chmod 711 /data", start_script)
        self.assertIn(
            "find /data/objects \\( ! -user objects -o ! -group objects \\) -exec chown objects:objects {} +",
            start_script,
        )
        self.assertIn("cannot set ownership of /data to root:objects", start_script)
        self.assertIn("touch /app/backend/tfc/logs/wsgi.log", start_script)
        self.assertIn(
            "find /app/backend/tfc/logs -xdev \\( -type d -o \\( -type f -links 1 \\) \\)",
            start_script,
        )
        self.assertIn("-exec chown -h appuser:appuser {} +", start_script)
        self.assertNotIn("chown -R appuser:appuser /app/backend/tfc/logs", start_script)
        # The log directory is handed over only by the find above: no recursive
        # chown, which would also change hard links to files outside it, names it.
        for line in start_script.splitlines():
            if "chown -R" in line:
                self.assertNotIn("tfc/logs", line)
        self.assertIn("AGENTCC_CONFIG_FILE", start_script)
        self.assertIn("STANDALONE_VERTEX_CREDENTIALS", start_script)

    def test_supervisord_appuser_programs_never_inherit_root_home(self):
        conf = (ROOT / "deploy" / "standalone" / "supervisord.conf").read_text(
            encoding="utf-8"
        )
        for program, expected_home in (
            ("temporal", 'HOME="/nonexistent"'),
            ("redis", 'HOME="/nonexistent"'),
            ("collector", 'HOME="/nonexistent"'),
            ("gateway", 'HOME="/nonexistent"'),
            ("api", 'HOME="/home/appuser"'),
            ("billing_consumer", 'HOME="/home/appuser"'),
        ):
            match = re.search(
                rf"\[program:{program}\](.*?)(?:\n\[|\Z)", conf, flags=re.DOTALL
            )
            self.assertIsNotNone(match, f"[program:{program}] section missing")
            section = match.group(1)
            self.assertIn("user=appuser", section, program)
            self.assertIn(expected_home, section, program)

    def test_bootstrap_hands_off_wsgi_log_to_appuser_before_ready_marker(self):
        bootstrap = (ROOT / "deploy" / "standalone" / "bin" / "bootstrap.py").read_text(
            encoding="utf-8"
        )
        main_body = bootstrap.split("def main() -> None:", 1)[1]
        handoff_idx = main_body.index("_handoff_logs_to_appuser()")
        ready_idx = main_body.index("READY.touch()")
        self.assertLess(handoff_idx, ready_idx)
        self.assertIn("os.chmod(READY, 0o644)", bootstrap)
