"""GATEWAY_POOL_MASTER_KEY through Updater.apply: an install that never had one gets one that stays (OME-4193)."""
from __future__ import annotations

import base64
from types import SimpleNamespace

from deploy.tests.test_update_apply import BACKUP, TARGET, UpdaterCase
from deploy.update.apply import Updater
from deploy.update.envfile import read_env
from deploy.update.receipt import secret_values
from deploy.update.settings import load_settings

KEY = "GATEWAY_POOL_MASTER_KEY"


class UpdateGatewayPoolKeyTests(UpdaterCase):
    def render_env(self, values):
        return "".join(line for line in super().render_env(values).splitlines(True)
                       if not line.startswith(KEY + "="))

    def with_lines(self, extra, mode="standalone"):
        self.build(mode)
        self.env_path.write_bytes(self.env_bytes() + extra.encode("utf-8"))
        self.original = self.env_bytes()
        self.inst.reload_env()
        self.state.secrets = secret_values(read_env(self.env_path))

    def writes(self):
        return [sorted(row[1]) for row in self.log if row[0] == "env_write"]

    def test_a_missing_or_empty_key_is_filled_after_the_backup_and_before_the_restart(self):
        for mode in ("standalone", "distributed"):
            for extra in ("", f"{KEY}=\n", f"{KEY}=''\n"):
                with self.subTest(mode=mode, extra=extra):
                    self.with_lines(extra, mode)
                    self.apply()
                    value = read_env(self.env_path).get(KEY) or ""
                    self.assertEqual(len(base64.urlsafe_b64decode(value)), 32)
                    self.assertEqual([write for write in self.writes() if KEY in write], [[KEY]])
                    kinds = [row[0] for row in self.log]
                    ups = [at for at, row in enumerate(self.log) if row[0] == "compose" and row[1][0] == "up"]
                    self.assertTrue(kinds.index("backup") < kinds.index("env_write") < ups[0])
                    self.assertNotIn(value, self.out.getvalue() + self.state_text())
                    self.log.clear()
                    self.apply(self.plan(target="v1.2.0"))
                    self.assertEqual(read_env(self.env_path).get(KEY), value, "the next update changed the key")

    def test_a_key_that_is_there_stays_byte_for_byte(self):
        for value in ("operator-pool-key", "CHANGEME-pool-key", "short"):
            self.with_lines(f"{KEY}='{value}' # preserve\n")
            self.apply()
            self.assertEqual(self.env_bytes(), self.with_versions({"FUTURE_AGI_VERSION": TARGET}))
            self.assertEqual(self.writes(), [["FUTURE_AGI_VERSION"]])

    def test_a_key_from_the_shell_and_a_dry_run_write_nothing(self):
        self.with_lines("")
        self.inst.environ = {KEY: "from-the-shell"}
        self.apply()
        self.assertEqual(self.writes(), [["FUTURE_AGI_VERSION"]])
        self.with_lines("")
        self.apply(dry_run=True)
        self.assertEqual((self.env_bytes(), self.writes()), (self.original, []))

    def test_an_unattended_update_leaves_it_alone(self):
        self.with_lines("")
        guard = SimpleNamespace(validate=lambda boundary, context: None, automatic=SimpleNamespace())
        settings = load_settings(self.root, {"FUTURE_AGI_UPDATE_BACKUP_COMMAND": BACKUP}, environ={})
        updater = Updater(self.inst, settings, self.state, out=self.out, readiness=self.ready,
                          hook_runner=self.hook, automation_guard=guard, guard_context=lambda engine: "locked")
        self.assertFalse(updater._set_gateway_pool_key())
        self.assertEqual((self.env_bytes(), self.writes()), (self.original, []))
