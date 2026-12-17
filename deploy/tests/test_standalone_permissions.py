"""Regression tests for Standalone non-root permissions and supervisor runtime paths."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class StandalonePermissionsTests(unittest.TestCase):
    def test_dockerfile_defines_service_user_and_isolated_objects_user(self):
        # Non-root supervisord runs as uid 10001 while bundled object storage
        # stays confined to its own unprivileged uid 18061 (`objects`).
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("groupadd --system --gid 10001 futureagi", dockerfile)
        self.assertIn("useradd --system --uid 10001 --gid futureagi", dockerfile)
        self.assertIn("groupadd --system --gid 18061 objects", dockerfile)
        self.assertIn("useradd --system --uid 18061 --gid objects", dockerfile)
        self.assertIn("install -d -m 0710 -o futureagi -g objects /data", dockerfile)
        self.assertIn("install -d -m 0700 -o objects -g objects /data/objects", dockerfile)
        self.assertEqual(
            re.findall(r"^USER\s+(\S+)\s*$", dockerfile, re.MULTILINE)[-1], "10001:10001"
        )

    def test_start_script_hands_data_over_incrementally_and_drops_root(self):
        start_script = (ROOT / "deploy" / "standalone" / "bin" / "start").read_text(
            encoding="utf-8"
        )
        # Only what is not owned yet: a restart only walks /data.
        self.assertIn(
            'find "$dir/objects" \\( ! -user objects -o ! -group objects \\) -exec chown -h objects:objects {} +',
            start_script,
        )
        self.assertIn('chmod 710 "$dir"', start_script)
        self.assertIn("start_isolated_objects", start_script)
        self.assertIn('hand_over_data /data "$STANDALONE_UID" "$STANDALONE_GID"', start_script)
        self.assertIn("exec setpriv --reuid=", start_script)
        self.assertNotIn("appuser", start_script)
        self.assertIn("AGENTCC_CONFIG_FILE", start_script)
        self.assertIn("STANDALONE_VERTEX_CREDENTIALS", start_script)

    def test_supervisord_programs_never_inherit_root_home(self):
        conf = (ROOT / "deploy" / "standalone" / "supervisord.conf").read_text(
            encoding="utf-8"
        )
        self.assertIsNone(re.search(r"^user=", conf, flags=re.MULTILINE))
        for program, expected_home in (
            ("temporal", 'HOME="/nonexistent"'),
            ("redis", 'HOME="/nonexistent"'),
            ("collector", 'HOME="/nonexistent"'),
            ("gateway", 'HOME="/nonexistent"'),
            ("api", 'HOME="/home/futureagi"'),
            ("billing_consumer", 'HOME="/home/futureagi"'),
        ):
            match = re.search(
                rf"\[program:{program}\](.*?)(?:\n\[|\Z)", conf, flags=re.DOTALL
            )
            self.assertIsNotNone(match, f"[program:{program}] section missing")
            self.assertIn(expected_home, match.group(1), program)

    def test_bootstrap_hands_off_wsgi_log_to_appuser_before_ready_marker(self):
        bootstrap = (ROOT / "deploy" / "standalone" / "bin" / "bootstrap.py").read_text(
            encoding="utf-8"
        )
        main_body = bootstrap.split("def main() -> None:", 1)[1]
        handoff_idx = main_body.index("_handoff_logs_to_appuser()")
        ready_idx = main_body.index("READY.touch()")
        self.assertLess(handoff_idx, ready_idx)
        self.assertIn("os.chmod(READY, 0o644)", bootstrap)
