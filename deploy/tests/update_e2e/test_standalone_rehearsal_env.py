"""The rehearsal expects exactly the .env keys bin/update writes, and no others.

The updater's own rules (deploy/update) write each "after" file, so a key they
start or stop writing fails here and not only in the scheduled rehearsal.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update import (  # noqa: E402
    envfile,
    executor_token,
    gateway_pool_key,
    host_binds,
    mcp_state_keys,
    pepper,
)

HELPERS = Path(__file__).with_name("standalone_rehearsal_env.sh")
FROM, TO = "v1.51.0", "v1.52.0"
OLD_INSTALL = (
    f"# Release\nFUTURE_AGI_VERSION={FROM}\n\n# Mail\nMAIL_FROM=me@example.com\n"
)
FILLED = (
    OLD_INSTALL
    + f"FI_API_SECRET_PEPPER={'a' * 64}\nFI_API_SECRET_PEPPERS_RETIRED=\n"
    + f"CODE_EXECUTOR_API_TOKEN={'b' * 64}\nAGENTCC_MCP_STATE_KEYS={'c' * 64}\n"
    + f"GATEWAY_POOL_MASTER_KEY={'e' * 43}=\n"
)
ALL_SECRETS = (
    "AGENTCC_MCP_STATE_KEYS, CODE_EXECUTOR_API_TOKEN, FI_API_SECRET_PEPPER, "
    "FI_API_SECRET_PEPPERS_RETIRED, FUTURE_AGI_VERSION, GATEWAY_POOL_MASTER_KEY"
)


def helper(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", 'source "$1"; shift; "$@"', "rehearsal", str(HELPERS), *args],
        env={"PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
    )


class CheckUpdateEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.before = Path(tmp.name) / "before"
        self.after = Path(tmp.name) / "after"

    def updated(self, text: str, kind: str, binds: dict[str, str] | None = None) -> str:
        """`text` as apply.Updater.apply leaves it, in the order it writes."""
        self.before.write_text(text)
        steps: list[dict[str, str]] = []
        if not mcp_state_keys.read_value(self.before, {}):
            key = envfile.Literal(mcp_state_keys.new_key())
            steps.append({mcp_state_keys.NAME: key})
        if kind == "apply":
            rotated = pepper.rotation(*pepper.read_values(self.before)) or {}
            steps.append({k: envfile.Literal(v) for k, v in rotated.items()})
            decision = executor_token.decide(envfile.read_env(self.before), {})
            if decision == executor_token.GENERATE:
                token = envfile.Literal(executor_token.new_token())
                steps.append({executor_token.NAME: token})
            if gateway_pool_key.missing(envfile.read_env(self.before), {}):
                pool_key = envfile.Literal(gateway_pool_key.new_key())
                steps.append({gateway_pool_key.NAME: pool_key})
        steps += [binds or {}, {"FUTURE_AGI_VERSION": TO}]
        for changes in steps:
            text = envfile.render_changes(text, changes)
        return text

    def check(self, before: str, after: str, kind: str, binds: str = "") -> tuple:
        self.before.write_text(before)
        self.after.write_text(after)
        paths = (str(self.before), str(self.after))
        result = helper("check_update_env", *paths, FROM, TO, kind, binds)
        self.assertEqual(result.stderr, "")
        return result.returncode, result.stdout

    def test_accepts_exactly_what_the_updater_writes(self) -> None:
        blank = OLD_INSTALL + "FI_API_SECRET_PEPPER=\nCODE_EXECUTOR_API_TOKEN=\n"
        placeholder = OLD_INSTALL + (
            "FI_API_SECRET_PEPPER=CHANGEME-pepper\n"
            "FI_API_SECRET_PEPPERS_RETIRED=older, older\n"
        )
        state_keys = "AGENTCC_MCP_STATE_KEYS, FUTURE_AGI_VERSION"
        for name, text, kind, changed in (
            ("no key yet", OLD_INSTALL, "apply", ALL_SECRETS),
            ("blank keys", blank, "apply", ALL_SECRETS),
            ("placeholder pepper", placeholder, "apply", ALL_SECRETS),
            ("every key set", FILLED, "apply", "FUTURE_AGI_VERSION"),
            ("stage, no key yet", OLD_INSTALL, "stage", state_keys),
            ("stage, every key set", FILLED, "stage", "FUTURE_AGI_VERSION"),
        ):
            with self.subTest(name):
                after = self.updated(text, kind)
                self.assertEqual(
                    self.check(text, after, kind), (0, f"changed {changed}\n")
                )

    def test_binds_must_be_the_ones_named_with_their_values(self) -> None:
        written = {"FI_UI_BIND": "", "FI_GATEWAY_BIND": "0.0.0.0"}
        after = self.updated(FILLED, "apply", written)
        all_changed = "changed FI_GATEWAY_BIND, FI_UI_BIND, FUTURE_AGI_VERSION\n"
        for binds, expected in (
            ("FI_UI_BIND=\nFI_GATEWAY_BIND=0.0.0.0", (0, all_changed)),
            ("", (1, "FI_GATEWAY_BIND changed; FI_UI_BIND changed\n")),
            (
                "FI_UI_BIND=\nFI_GATEWAY_BIND=",
                (1, "FI_GATEWAY_BIND has an unexpected value\n"),
            ),
        ):
            with self.subTest(binds):
                self.assertEqual(self.check(FILLED, after, "apply", binds), expected)

    def test_refuses_any_other_change_and_prints_no_value(self) -> None:
        good = self.updated(OLD_INSTALL, "apply")
        self.after.write_text(good)
        token = envfile.read_env(self.after)["CODE_EXECUTOR_API_TOKEN"]
        for old, new, problem in (
            ("me@example.com", "you@example.com", "MAIL_FROM changed"),
            ("# Mail", "# Post", "another line changed"),
            (
                "AGENTCC_MCP_STATE_KEYS",
                "# AGENTCC_MCP_STATE_KEYS",
                "AGENTCC_MCP_STATE_KEYS was not written",
            ),
            (token, "weak-token", "CODE_EXECUTOR_API_TOKEN has an unexpected value"),
            (TO, "v9.9.9", "FUTURE_AGI_VERSION has an unexpected value"),
        ):
            with self.subTest(problem):
                self.assertIn(old, good)
                status, said = self.check(OLD_INSTALL, good.replace(old, new), "apply")
                self.assertEqual(status, 1)
                self.assertIn(problem, said)
                self.assertNotIn("example.com", said)
                self.assertNotIn("weak-token", said)

        # A pepper the operator chose never changes.
        rotated = self.updated(FILLED, "apply").replace("a" * 64, "d" * 64)
        self.assertEqual(
            self.check(FILLED, rotated, "apply"),
            (1, "FI_API_SECRET_PEPPER changed\n"),
        )


class WideBindsToKeepTests(unittest.TestCase):
    def test_names_the_binds_the_updater_writes(self) -> None:
        ports = {"3000/tcp": 3000, "8080/tcp": 8080}
        wide = {port: [{"HostIp": "", "HostPort": "1"}] for port in ports}
        local = {port: [{"HostIp": "127.0.0.1", "HostPort": "1"}] for port in ports}
        addresses = {
            "3000/tcp": [{"HostIp": "0.0.0.0"}, {"HostIp": "::"}],
            "8080/tcp": [{"HostIp": "0.0.0.0"}],
        }
        everywhere = [
            {"target": port, "published": "1", "protocol": "tcp"}
            for port in ports.values()
        ]
        loopback = [{**port, "host_ip": "127.0.0.1"} for port in everywhere]
        both = {"FI_UI_BIND": "", "FI_GATEWAY_BIND": ""}
        ipv4_gateway = {"FI_UI_BIND": "", "FI_GATEWAY_BIND": "0.0.0.0"}
        one_set = "# FI_GATEWAY_BIND=1\nFI_UI_BIND=\n"
        for name, env, published, model_ports, expected in (
            ("narrowed", "", wide, loopback, both),
            ("addresses", "", addresses, loopback, ipv4_gateway),
            ("already local", "", local, loopback, {}),
            ("release stays wide", "", wide, everywhere, {}),
            ("one is set", one_set, wide, loopback, {"FI_GATEWAY_BIND": ""}),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".env").write_text(env)
                model = {"services": {"app": {"ports": model_ports}}}
                (root / "model.json").write_text(json.dumps(model))
                compose = root / "compose"
                compose.write_text(
                    "#!/bin/sh\n"
                    '[ "$*" = "config --format json" ] && cat model.json\n'
                )
                compose.chmod(0o755)

                result = helper(
                    "wide_binds_to_keep", tmp, TO, json.dumps(published), str(compose)
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(dict(line.split("=", 1) for line in lines), expected)
                written = host_binds.changes(
                    envfile.read_env(root / ".env"),
                    {},
                    [{"service": "app", "published": published}],
                    lambda model=model: model,
                )
                self.assertEqual(written, expected)


if __name__ == "__main__":
    unittest.main()
