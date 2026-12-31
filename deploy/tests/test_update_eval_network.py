"""An upgraded Standalone install's Python code evals keep their network.

Up to v1.68 Standalone ran them in the app container, which mapped
`code-executor` to itself; code-executor now runs them without a network unless
CODE_EXECUTOR_ALLOW_NETWORK is true. deploy/update/eval_network.py (for
./bin/update apply) and keep_eval_network in bin/lib/ports.sh (for bin/install)
write true for such an install when nothing says otherwise. The shell tests run
the library under /bin/bash with a fake `docker` first on PATH; nothing here
starts Docker.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy.tests.test_update_apply import BACKUP, UpdaterCase
from deploy.update import eval_network
from deploy.update.envfile import read_env

ROOT = Path(__file__).resolve().parents[2]
NAME = "CODE_EXECUTOR_ALLOW_NETWORK"
IN_APP = ["code-executor:127.0.0.1"]

# (case, .env, shell exports, the app container's extra hosts, value written)
CASES = [
    ("an upgraded install", "", {}, IN_APP, "true"),
    ("another profile", "COMPOSE_PROFILES=ml\n", {}, IN_APP, "true"),
    ("the default executor", "CODE_EXECUTOR_URL=\n", {}, IN_APP, "true"),
    (
        "the default executor by name",
        "CODE_EXECUTOR_URL=http://code-executor:8060/\n",
        {},
        IN_APP,
        "true",
    ),
    ("an install of this release", "", {}, [], None),
    ("other extra hosts", "", {}, ["db:10.0.0.5"], None),
    ("the sandbox profile", "COMPOSE_PROFILES=ml, sandbox\n", {}, IN_APP, None),
    ("the profile exported", "", {"COMPOSE_PROFILES": "sandbox"}, IN_APP, None),
    ("an own executor", "CODE_EXECUTOR_URL=http://mine:8060\n", {}, IN_APP, None),
    (
        "an own executor exported",
        "",
        {"CODE_EXECUTOR_URL": "http://mine:8060"},
        IN_APP,
        None,
    ),
    ("false in .env", f"{NAME}=false\n", {}, IN_APP, "false"),
    ("true in .env", f"{NAME}=true\n", {}, IN_APP, "true"),
    ("empty in .env", f"{NAME}=\n", {}, IN_APP, ""),
    ("exported", "", {NAME: "false"}, IN_APP, None),
]


def env_of(text):
    return dict(line.split("=", 1) for line in text.splitlines())


class EvalNetworkPolicyTests(unittest.TestCase):
    def test_the_network_is_kept_only_where_evals_had_one(self):
        for case, text, exported, hosts, expected in CASES:
            with self.subTest(case=case):
                env = env_of(text)
                rows = [
                    {"service": "postgres", "extra_hosts": []},
                    {"service": "app", "extra_hosts": hosts},
                ]
                env.update(eval_network.changes(env, exported, rows))
                self.assertEqual(env.get(NAME), expected)

    def test_rows_that_are_not_the_running_app_change_nothing(self):
        for rows in (
            [],
            [{"service": "app"}],
            [{"service": "app", "extra_hosts": None}],
            [{"service": "app", "extra_hosts": IN_APP, "oneoff": True}],
            [{"service": "backend", "extra_hosts": IN_APP}],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(eval_network.changes({}, {}, rows), {})


class EvalNetworkUpdaterTests(UpdaterCase):
    def app_maps(self, hosts):
        """Give this world's app container its `docker inspect` extra hosts."""

        listing = self.inst.containers

        def containers():
            rows = listing()
            for row in rows:
                if row["service"] == "app":
                    row["extra_hosts"] = hosts
            return rows

        self.inst.containers = containers

    def run_apply(self, **kwargs):
        plan = self.plan()
        return self.updater().apply(
            lambda _history: plan,
            {"version": plan["target_version"]},
            allow_no_backup=False,
            backup_command=BACKUP,
            **kwargs,
        )

    def test_apply_writes_it_after_the_backup_and_before_the_rollout(self):
        self.app_maps(IN_APP)
        self.apply()
        self.assertEqual(read_env(self.env_path)[NAME], "true")
        self.assertIn(f"Wrote {NAME}=true", self.out.getvalue())
        events = self.events()
        write = ("env_write", {NAME: "true"})
        self.assertLess(events.index(("backup",)), events.index(write))
        self.assertLess(events.index(write), events.index(("journal", "prepare")))

    def test_an_install_of_this_release_and_a_chosen_value_are_kept(self):
        self.app_maps([])
        self.apply()
        self.assertNotIn(NAME, read_env(self.env_path))

        self.build(env_text=self.render_env(self.values) + f"{NAME}=false\n")
        self.app_maps(IN_APP)
        self.apply()
        self.assertEqual(read_env(self.env_path)[NAME], "false")

    def test_a_dry_run_writes_nothing_and_a_stage_writes_it(self):
        self.app_maps(IN_APP)
        before = self.env_bytes()
        self.run_apply(dry_run=True)
        self.assertEqual(self.env_bytes(), before)
        self.run_apply(stage=True)
        self.assertEqual(read_env(self.env_path)[NAME], "true")

    def test_finishing_a_staged_update_never_writes_it(self):
        # Its env file must stay what the stage fingerprinted.
        self.run_apply(stage=True)
        self.app_maps(IN_APP)
        plan = self.plan(env_changes={}, resume=True, current=["v1.1.0"], action="keep")
        for item in plan["components"]:
            item["current_tags"] = [item["target_tag"]]
        self.apply(plan)
        self.assertNotIn(NAME, read_env(self.env_path))


# The fake docker: `ps -aq --filter ...project=P --filter ...service=S` lists the
# ids of S; `inspect --format <template> ID` prints the ID's extra hosts.
FAKE_DOCKER = """\
import json, os, sys
world = json.loads(os.environ["FAKE_DOCKER_WORLD"])
args = sys.argv[1:]
if args[:2] == ["ps", "-aq"]:
    labels = dict(
        a.split("=", 1)[1].split("=", 1) for a in args if a.startswith("label=")
    )
    for cid, row in sorted(world.items()):
        if (labels.get("com.docker.compose.project") == row["project"]
                and labels.get("com.docker.compose.service") == row["service"]):
            print(cid)
elif args[:2] == ["inspect", "--format"] and "HostConfig.ExtraHosts" in args[2]:
    print("".join("[" + host + "]" for host in world[args[3]]["hosts"]))
else:
    sys.exit(2)
"""


class KeepEvalNetworkShellTests(unittest.TestCase):
    PROJECT = "eval-network-test"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="keep-eval-network-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.work = base / "repo"
        self.work.mkdir()
        self.env_file = self.work / ".env"
        shims = base / "shims"
        shims.mkdir()
        docker = shims / "docker"
        docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}")
        docker.chmod(0o700)
        self.path = f"{shims}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"

    def run_install(self, env_text, world, exported=None):
        self.env_file.write_text(env_text)
        self.env_file.chmod(0o600)
        script = (
            "set -eEuo pipefail\n"
            "trap 'echo ERR-TRAP >&2; exit 9' ERR\n"
            'cd "$1"\n'
            'source "$2/bin/lib/env.sh"\n'
            'source "$2/bin/lib/ports.sh"\n'
            'warn() { printf "WARN %s\\n" "$*"; }\n'
            'keep_eval_network "$3"\n'
        )
        result = subprocess.run(
            ["/bin/bash", "-c", script, "-", str(self.work), str(ROOT), self.PROJECT],
            env={
                "PATH": self.path,
                "LC_ALL": "C",
                "FAKE_DOCKER_WORLD": json.dumps(world),
                **(exported or {}),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ERR-TRAP", result.stderr)
        return result.stdout

    def app(self, hosts, project=PROJECT):
        return {"c1": {"project": project, "service": "app", "hosts": hosts}}

    def test_the_installer_decides_as_the_updater_does(self):
        for case, text, exported, hosts, expected in CASES:
            with self.subTest(case=case):
                out = self.run_install(text, self.app(hosts), exported)
                self.assertEqual(read_env(self.env_file).get(NAME), expected)
                wrote = expected == "true" and NAME not in text
                self.assertEqual(f"WARN {NAME}=true written to .env" in out, wrote, out)
                if not wrote:
                    self.assertEqual(self.env_file.read_text(), text)
                    self.assertEqual(out, "")

    def test_without_an_app_container_it_names_the_variable_and_writes_nothing(self):
        for world in ({}, self.app(IN_APP, project="other")):
            with self.subTest(world=world):
                out = self.run_install("SECRET_KEY=kept\n", world)
                self.assertEqual(self.env_file.read_text(), "SECRET_KEY=kept\n")
                self.assertIn(f"{NAME}=true in .env", out)


class ComposeFilesTests(unittest.TestCase):
    def test_both_setups_pass_the_setting_to_the_executor(self):
        for name in ("docker-compose.yml", "docker-compose.distributed.yml"):
            with self.subTest(file=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                service = re.search(
                    r"(?ms)^  code-executor:\n(.*?)(?=^  \S|^\S|\Z)", text
                )
                self.assertIsNotNone(service)
                self.assertIn(f"      {NAME}: ${{{NAME}:-}}\n", service.group(1))

    def test_only_earlier_releases_map_code_executor_to_the_app(self):
        # What tells an upgraded install from one made by this release.
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("code-executor:127.0.0.1", text)


if __name__ == "__main__":
    unittest.main()
