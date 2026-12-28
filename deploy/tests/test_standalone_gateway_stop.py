"""The gateway gets the time to stop that it needs, and everybody above it waits as long.

At a stop it lets open requests and the running items of a batch end
(server.shutdown_timeout), and then settles and sends what it has. Whoever kills
it before that loses answers that were paid for. In Standalone three times have to
fit: supervisord's for the gateway, Docker's for the container, and the one that the
updater gives before its backup. An update brings a new image to an old Compose
file, so the image alone must not ask for more than that file gives.
"""

from __future__ import annotations

import configparser
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.contracts import AutomationPolicy  # noqa: E402
from deploy.update.processes import ProcessSupervisor  # noqa: E402
from deploy.update.standalone_backup import stop_seconds  # noqa: E402

# docs/gateway/release-notes.md, "A gateway that stops answers and logs the
# requests that it cuts": server.shutdown_timeout (30 s), plus 45 s.
GATEWAY_STOP_SECONDS = 75
# What supervisord gives a program that has no stopwaitsecs.
SUPERVISORD_DEFAULT = 10
START = ROOT / "deploy" / "standalone" / "bin" / "start"
SETTING = "STANDALONE_GATEWAY_STOP_SECONDS"


def service(compose: str, name: str) -> str:
    text = (ROOT / compose).read_text(encoding="utf-8")
    block = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\s*\n)+)", text, re.M)
    assert block, f"no {name} in {compose}"
    return block[1]


def the_one(pattern: str, text: str) -> int:
    found = re.findall(pattern, text, re.M)
    assert len(found) == 1, f"{pattern}: {found}"
    return int(found[0])


def stop_grace_seconds(compose: str, name: str) -> int:
    return the_one(r"^    stop_grace_period: (\d+)s$", service(compose, name))


def start_function(name: str, print_: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Runs one function of bin/start, as test_standalone_first_run.py does."""
    source = START.read_text(encoding="utf-8")
    fail = re.search(r"^fail\(\) \{\n.*?^\}\n", source, re.M | re.S)
    function = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.M | re.S)
    assert fail and function
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{fail[0]}{function[0]}{name}\n{print_}"],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=False,
    )


class GatewayStopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.programs = configparser.RawConfigParser()
        self.programs.read(ROOT / "deploy" / "standalone" / "supervisord.conf")
        self.compose_gives = the_one(
            rf'^      {SETTING}: "(\d+)"$', service("docker-compose.yml", "app")
        )

    def all_programs(self, gateway: int) -> int:
        """How long the programs can take, one after the other, with a worker of its own."""
        total = the_one(r"^stopwaitsecs=(\d+)$", START.read_text(encoding="utf-8"))
        for section in self.programs.sections():
            if section == "program:gateway":
                total += gateway
            elif section.startswith("program:"):
                total += self.programs.getint(
                    section, "stopwaitsecs", fallback=SUPERVISORD_DEFAULT
                )
        return total

    def test_the_compose_file_sets_the_gateways_time(self) -> None:
        self.assertEqual(
            self.programs["program:gateway"]["stopwaitsecs"], f"%(ENV_{SETTING})s"
        )
        self.assertGreaterEqual(self.compose_gives, GATEWAY_STOP_SECONDS)

    def test_docker_waits_for_all_programs_of_the_app_container(self) -> None:
        self.assertGreater(
            stop_grace_seconds("docker-compose.yml", "app"),
            self.all_programs(self.compose_gives),
        )

    def test_a_new_image_with_an_older_compose_file_keeps_ten_seconds(self) -> None:
        show = f'printf %s "${SETTING}"'
        for env, want in (
            ({}, "10"),
            ({SETTING: ""}, "10"),
            ({SETTING: "75"}, "75"),
        ):
            with self.subTest(env=env):
                done = start_function("resolve_standalone_gateway_stop", show, **env)
                self.assertEqual((done.returncode, done.stdout), (0, want), done.stderr)
        for value in ("0", "-1", "75s", "1.5", "10000"):
            with self.subTest(value=value):
                done = start_function(
                    "resolve_standalone_gateway_stop", show, **{SETTING: value}
                )
                self.assertEqual(done.returncode, 1)
                self.assertIn(SETTING, done.stderr)

    def test_the_updater_waits_as_long_as_the_container_may_take(self) -> None:
        grace = stop_grace_seconds("docker-compose.yml", "app")
        for container, want in (
            ({"Config": {"StopTimeout": grace}}, grace),
            ({"Config": {"StopTimeout": 60}}, 60),
            ({"Config": {"StopTimeout": 10}}, 60),
            ({"Config": {"StopTimeout": None}}, 60),
            ({"Config": {}}, 60),
            ({}, 60),
        ):
            with self.subTest(container=container):
                self.assertEqual(stop_seconds(container), str(want))

    def test_the_updaters_client_does_not_run_out_before_docker(self) -> None:
        supervisor = ProcessSupervisor(
            AutomationPolicy(probe_timeout_seconds=90),
            docker_context="one",
            environment={"PATH": os.defpath},
        )
        docker = ["docker", "--context", "one"]

        def budget(*args: str, timeout: float | None = None) -> float:
            return supervisor._budget([*docker, *args], timeout)

        self.assertEqual(budget("stop", "--time", "60", "a"), 90)
        self.assertEqual(budget("stop", "--time", "240", "a"), 270)
        self.assertEqual(budget("stop", "--time", "240", "a", timeout=100), 100)
        self.assertEqual(budget("inspect", "a"), 90)

    def test_docker_waits_for_the_distributed_gateway(self) -> None:
        self.assertGreaterEqual(
            stop_grace_seconds("docker-compose.distributed.yml", "agentcc-gateway"),
            GATEWAY_STOP_SECONDS,
        )


if __name__ == "__main__":
    unittest.main()
