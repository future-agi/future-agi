"""An upgrade stops before it takes the dashboard of an old Compose override down.

Up to v1.68 the UI image ran as root on ports 80 and 443; it now runs as uid
101 on 8080 and 8443. deploy/update/frontend_listener.py compares the rendered
frontend service with that, for ./bin/update (the plan) and ./bin/install.
Nothing here starts Docker: the installer's check runs with a fake `docker`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.tests.test_update_plan import PREVIOUS, TARGET, PlanTestCase
from deploy.update import frontend_listener
from deploy.update.frontend_listener import frontend_listener_problems
from deploy.update.plan import UP_TO_DATE, UPDATE_AVAILABLE

ROOT = Path(__file__).resolve().parents[2]
KEY = "/run/futureagi-tls/tls.key"


def port(target, published):
    return {
        "mode": "ingress",
        "target": target,
        "published": str(published),
        "protocol": "tcp",
    }


def frontend(certs="/srv/certs", ports=(8080, 443), **env):
    """The rendered service of docker-compose.native-tls.yml as v1.68.0 documented it."""
    environment = {
        "FRONTEND_HTTP_ENABLED": "true",
        "FRONTEND_HTTP_PORT": "80",
        "FRONTEND_TLS_ENABLED": "true",
        "FRONTEND_TLS_PORT": "443",
        "FRONTEND_TLS_CERT_FILE": "/run/futureagi-tls/tls.crt",
        "FRONTEND_TLS_KEY_FILE": KEY,
        **env,
    }
    return {
        "image": "futureagi/frontend:v1.51.0",
        "command": None,
        "entrypoint": None,
        "environment": {k: v for k, v in environment.items() if v is not None},
        "ports": [port(target, 3000 + index) for index, target in enumerate(ports)],
        "volumes": [
            {
                "type": "bind",
                "source": str(certs),
                "target": "/run/futureagi-tls",
                "read_only": True,
            }
        ],
    }


NEW_PORTS = {"FRONTEND_HTTP_PORT": "8080", "FRONTEND_TLS_PORT": "8443"}


class FrontendListenerTests(unittest.TestCase):
    def problems(self, service):
        return frontend_listener_problems({"frontend": service})

    def key(self, uid, gid, mode, platform="linux"):
        found = os.stat_result((0o100000 | mode, 0, 0, 1, uid, gid, 1, 0, 0, 0))
        with (
            mock.patch.object(frontend_listener.sys, "platform", platform),
            mock.patch.object(
                frontend_listener.os, "stat", return_value=found
            ) as stated,
        ):
            problems = self.problems(frontend(ports=(8080, 8443), **NEW_PORTS))
        return problems, stated

    def test_the_v168_override_is_named_with_the_ports_to_set(self):
        (problem,) = self.problems(frontend())
        self.assertIn("publishes container port 8080, but", problem)
        self.assertIn("listens on 80 and 443", problem)
        self.assertIn('FRONTEND_HTTP_PORT to "8080"', problem)
        self.assertIn("publish 443:8443", problem)

    def test_an_override_that_left_the_tls_port_at_its_default_is_named(self):
        (problem,) = self.problems(
            frontend(FRONTEND_HTTP_PORT=None, FRONTEND_TLS_PORT=None)
        )
        self.assertIn("publishes container port 443, but", problem)

    def test_a_plain_mapping_to_port_80_is_named(self):
        service = {"image": "futureagi/frontend:v1.51.0", "ports": [port(80, 80)]}
        (problem,) = self.problems(service)
        self.assertIn("publishes container port 80, but", problem)

    def test_a_service_whose_ports_all_answer_is_fine(self):
        for service in (
            {"image": "futureagi/frontend:v1.51.0", "ports": [port(8080, 3000)]},
            frontend(ports=(8080, 8443), **NEW_PORTS),
            # HTTP off: the shipped 3000:8080 mapping may stay.
            frontend(ports=(8080, 8443), **NEW_PORTS, FRONTEND_HTTP_ENABLED="false"),
            {"image": "futureagi/frontend:v1.51.0"},
        ):
            with self.subTest(service=service):
                self.assertEqual(self.problems(service), [])

    def test_another_command_or_a_local_build_is_left_alone(self):
        for extra in ({"build": {"context": "."}}, {"command": ["yarn", "dev"]}):
            with self.subTest(extra=extra):
                self.assertEqual(self.problems({**frontend(), **extra}), [])

    def test_no_frontend_service_is_fine(self):
        self.assertEqual(frontend_listener_problems({"app": {}}), [])

    def test_a_key_only_root_or_the_operator_can_read_is_named(self):
        for uid, mode in ((0, 0o400), (0, 0o600), (1000, 0o640)):
            with self.subTest(uid=uid, mode=mode):
                (problem,), stated = self.key(uid, uid, mode)
                stated.assert_called_once_with("/srv/certs/tls.key")
                self.assertIn("`sudo chown 101:101 /srv/certs/tls.key`", problem)

    def test_a_key_uid_101_can_read_is_fine(self):
        for uid, gid, mode in ((101, 101, 0o400), (0, 101, 0o440), (0, 0, 0o644)):
            with self.subTest(uid=uid, gid=gid, mode=mode):
                self.assertEqual(self.key(uid, gid, mode)[0], [])

    def test_a_host_whose_ids_say_nothing_is_not_stopped(self):
        # Docker Desktop, and a rootless or remapped Docker.
        self.assertEqual(self.key(0, 0, 0o400, platform="darwin")[0], [])
        self.assertEqual(self.key(100100, 100100, 0o400)[0], [])

    def test_a_key_that_cannot_be_seen_is_not_reported(self):
        with mock.patch.object(frontend_listener.sys, "platform", "linux"):
            service = frontend(
                certs="/nonexistent/certs", ports=(8080, 8443), **NEW_PORTS
            )
            self.assertEqual(self.problems(service), [])


class PlanTests(PlanTestCase):
    def installed(self, version, service):
        installation = self.distributed(version)
        definition = installation._config["services"]["frontend"]
        definition.update({k: v for k, v in service.items() if k != "image"})
        return installation

    def test_an_old_override_blocks_the_update(self):
        plan = self.plan(self.installed(PREVIOUS, frontend(certs=self.root)))
        self.assertBlocked(plan)
        reason = self.assertReasonContaining(plan, "container port 8080")
        self.assertTrue(reason.endswith(", then check again"), reason)

    def test_the_documented_override_updates(self):
        service = frontend(certs=self.root, ports=(8080, 8443), **NEW_PORTS)
        plan = self.plan(self.installed(PREVIOUS, service))
        self.assertEqual((plan["decision"], plan["reasons"]), (UPDATE_AVAILABLE, []))

    def test_an_install_already_on_the_release_is_not_blocked(self):
        plan = self.plan(self.installed(TARGET, frontend(certs=self.root)))
        self.assertEqual((plan["decision"], plan["reasons"]), (UP_TO_DATE, []))

    def test_the_removed_code_eval_fallback_is_a_note(self):
        for value, noted in (("true", True), ("Yes", True), ("false", False)):
            with self.subTest(value=value):
                plan = self.plan(
                    self.distributed(
                        PREVIOUS, extra_env={"CODE_EXECUTOR_LOCAL_FALLBACK": value}
                    )
                )
                self.assertEqual(plan["decision"], UPDATE_AVAILABLE, plan["reasons"])
                self.assertEqual(
                    any("CODE_EXECUTOR_LOCAL_FALLBACK" in n for n in plan["notes"]),
                    noted,
                    plan["notes"],
                )


class InstallerTests(unittest.TestCase):
    """bin/install's check, as written there, under its shell options."""

    def run_check(self, config, distributed=1):
        text = (ROOT / "bin/install").read_text(encoding="utf-8")
        found = re.findall(
            r"^# A Compose override written for the UI image.*?^fi\n(?=\nsandbox_conditions=)",
            text,
            re.M | re.S,
        )
        self.assertEqual(len(found), 1)
        with tempfile.TemporaryDirectory() as directory:
            rendered = Path(directory, "config.json")
            rendered.write_text(config, encoding="utf-8")
            script = (
                "set -Eeuo pipefail\n"
                f'fake() {{ [ "$*" = "config --format json" ] && cat "{rendered}"; }}\n'
                'preflight_fail() { echo "STOP $*"; exit 1; }\n'
                f'DC=fake ROOT="{ROOT}" DISTRIBUTED={distributed} COMPOSE_RENDERS=1\n'
                f"{found[0]}echo GO\n"
            )
            path = Path(directory, "bin")
            path.mkdir()
            (path / "python3").symlink_to(sys.executable)
            return subprocess.run(
                ["/bin/bash", "-c", script],
                capture_output=True,
                text=True,
                env={**os.environ, "PATH": f"{path}:{os.environ['PATH']}"},
                check=False,
            )

    def test_it_stops_for_an_old_override(self):
        run = self.run_check(json.dumps({"services": {"frontend": frontend()}}))
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("STOP Nothing was restarted: the frontend service", run.stdout)

    def test_it_goes_on_otherwise(self):
        fine = copy.deepcopy(frontend(ports=(8080, 8443), **NEW_PORTS))
        for config, distributed in (
            (json.dumps({"services": {"frontend": fine}}), 1),
            ("not json", 1),
            ("", 1),
            (json.dumps({"services": {"frontend": frontend()}}), 0),
        ):
            with self.subTest(config=config[:20], distributed=distributed):
                run = self.run_check(config, distributed)
                self.assertEqual((run.returncode, run.stdout), (0, "GO\n"), run.stderr)


if __name__ == "__main__":
    unittest.main()
