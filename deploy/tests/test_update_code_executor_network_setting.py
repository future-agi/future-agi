"""CODE_EXECUTOR_NETWORK reaches the code executor on every setup that runs it.

The executor reads it (futureagi/code-executor/server.py). Standalone runs the
executor under supervisord with a cleared environment, so the setting has to be
passed explicitly; Compose has to declare it on the executor service.
"""

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

from compose_test_tools import compose_command

ROOT = Path(__file__).resolve().parents[2]


def executor_env(compose_file: str, **env_overrides: str) -> dict:
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["COMPOSE_PROFILES"] = "all,sandbox"
    env.update(env_overrides)
    result = subprocess.run(
        [*compose_command(), "--env-file", os.devnull, "-f", compose_file]
        + ["config", "--format", "json"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return (
        json.loads(result.stdout)["services"]["code-executor"].get("environment") or {}
    )


class CodeExecutorNetworkSettingTest(unittest.TestCase):
    def test_compose_passes_the_setting_with_network_on_by_default(self):
        for compose_file in ("docker-compose.distributed.yml", "docker-compose.yml"):
            with self.subTest(compose_file=compose_file):
                self.assertEqual(
                    executor_env(compose_file).get("CODE_EXECUTOR_NETWORK"), "true"
                )
                self.assertEqual(
                    executor_env(compose_file, CODE_EXECUTOR_NETWORK="false").get(
                        "CODE_EXECUTOR_NETWORK"
                    ),
                    "false",
                )

    def test_the_backend_dev_compose_declares_it(self):
        text = (ROOT / "futureagi/docker-compose.yml").read_text()
        block = text.split("\n  code-executor:\n", 1)[1].split("\n  # ====", 1)[0]
        self.assertIn("CODE_EXECUTOR_NETWORK: ${CODE_EXECUTOR_NETWORK:-true}", block)

    def test_standalone_passes_it_through_the_cleared_environment(self):
        conf = (ROOT / "deploy/standalone/supervisord.conf").read_text()
        [command] = [
            line
            for line in conf.splitlines()
            if line.startswith("command=/usr/bin/env -i") and "server:app" in line
        ]
        self.assertIn('CODE_EXECUTOR_NETWORK="%(ENV_CODE_EXECUTOR_NETWORK)s"', command)
        start = (ROOT / "deploy/standalone/bin/start").read_text()
        self.assertRegex(
            start,
            re.compile(
                r'^export CODE_EXECUTOR_NETWORK="\$\{CODE_EXECUTOR_NETWORK:-true\}"$',
                re.MULTILINE,
            ),
        )
