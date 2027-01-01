"""An upgrade keeps the UI and LLM gateway on every interface when they are there.

Releases up to v1.68.0 published both on every interface, and so do the compose
files while FI_UI_BIND and FI_GATEWAY_BIND are unset. keep_wide_binds in
bin/lib/ports.sh (for bin/install) records the wide bind of an install whose
container publishes the port on every interface today and whose variable is
unset in .env and the shell; deploy/update/host_binds.py (for ./bin/update
apply) does so only when the resolved compose files would narrow it.
bind_new_install_to_loopback writes 127.0.0.1 for a new install.
The shell tests run the library under /bin/bash with a fake `docker` first on
PATH; nothing here starts Docker.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy.tests.test_update_apply import BACKUP, UpdaterCase
from deploy.update import host_binds
from deploy.update.envfile import read_env

ROOT = Path(__file__).resolve().parents[2]

EVERY = [{"HostIp": "", "HostPort": "3000"}]
LOOPBACK = [{"HostIp": "127.0.0.1", "HostPort": "3000"}]
UI, GATEWAY = "FI_UI_BIND", "FI_GATEWAY_BIND"


def port(target, host_ip="127.0.0.1"):
    """One `docker compose config --format json` ports entry."""

    item = {"mode": "ingress", "target": target, "published": "1", "protocol": "tcp"}
    if host_ip is not None:
        item["host_ip"] = host_ip
    return item


# The resolved Compose models: one that narrows an unset bind to loopback, as an
# override file can, and this release's (every interface).
NEW = {
    "services": {
        "app": {"ports": [port(3000), port(8000, None), port(8080)]},
        "frontend": {"ports": [port(8080)]},
        "agentcc-gateway": {"ports": [port(8080)]},
    }
}
OLD = {
    "services": {
        "app": {"ports": [port(3000, None), port(8000, None), port(8080, None)]},
        "frontend": {"ports": [port(8080, None)]},
    }
}


def app(ui, gateway):
    """A Standalone app container row: UI on 3000/tcp, gateway on 8080/tcp."""

    published = {"8000/tcp": EVERY, "3000/tcp": ui, "8080/tcp": gateway}
    return {"service": "app", "published": published}


def changes(env, environ, rows, model=NEW):
    return host_binds.changes(env, environ, rows, lambda: model)


class HostBindsPolicyTests(unittest.TestCase):
    def test_every_interface_today_and_unset_writes_both(self):
        self.assertEqual(
            changes({}, {}, [app(EVERY, EVERY)]),
            {UI: "", GATEWAY: ""},
        )

    def test_explicit_every_interface_addresses_preserve_stack(self):
        for rows, expected in (
            ([{"HostIp": "0.0.0.0", "HostPort": "3000"}], "0.0.0.0"),
            ([{"HostIp": "::", "HostPort": "3000"}], "::"),
            (
                [
                    {"HostIp": "0.0.0.0", "HostPort": "3000"},
                    {"HostIp": "::", "HostPort": "3000"},
                ],
                "",
            ),
            ([{"HostIp": "", "HostPort": "3000"}], ""),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(changes({}, {}, [app(rows, LOOPBACK)]), {UI: expected})

    def test_loopback_today_changes_nothing_and_reads_no_config(self):
        def config():
            raise AssertionError("config read")

        rows = [app(LOOPBACK, LOOPBACK)]
        self.assertEqual(host_binds.changes({}, {}, rows, config), {})

    def test_compose_files_that_do_not_narrow_it_change_nothing(self):
        for model in (OLD, {}, {"services": None}, {"services": {}}):
            with self.subTest(model=model):
                self.assertEqual(changes({}, {}, [app(EVERY, EVERY)], model), {})

    def test_a_value_in_the_env_file_is_kept(self):
        for value in ("", "127.0.0.1", "0.0.0.0", "10.0.0.5", "::"):
            with self.subTest(value=value):
                self.assertEqual(
                    changes({UI: value}, {}, [app(EVERY, EVERY)]),
                    {GATEWAY: ""},
                )

    def test_a_shell_export_even_empty_is_left_to_compose(self):
        for exported in ("", "127.0.0.1"):
            with self.subTest(exported=exported):
                self.assertEqual(
                    changes({}, {UI: exported}, [app(EVERY, EVERY)]),
                    {GATEWAY: ""},
                )

    def test_distributed_services(self):
        rows = [
            {"service": "frontend", "published": {"8080/tcp": EVERY}},
            {"service": "agentcc-gateway", "published": {"8080/tcp": LOOPBACK}},
            {"service": "backend", "published": {"8000/tcp": EVERY}},
        ]
        self.assertEqual(changes({}, {}, rows), {UI: ""})
        rows[1]["published"] = {"8080/tcp": EVERY}
        self.assertEqual(changes({}, {}, rows), {UI: "", GATEWAY: ""})

    def test_distributed_frontend_of_v1_68_listened_on_80(self):
        rows = [{"service": "frontend", "published": {"80/tcp": EVERY}}]
        self.assertEqual(changes({}, {}, rows), {UI: ""})
        rows = [{"service": "frontend", "published": {"80/tcp": LOOPBACK}}]
        self.assertEqual(changes({}, {}, rows), {})

    def test_no_bindings_one_off_and_other_services_change_nothing(self):
        for rows in (
            [],
            [{"service": "app"}],
            [{"service": "app", "published": None}],
            [{"service": "app", "published": {"3000/tcp": None}}],
            [dict(app(EVERY, EVERY), oneoff=True)],
            [{"service": "backend", "published": {"8080/tcp": EVERY}}],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(changes({}, {}, rows), {})

    def test_text_names_only_the_variables(self):
        text = host_binds.kept_text(".env", {UI: "0.0.0.0"})
        self.assertIn("FI_UI_BIND=0.0.0.0", text)
        self.assertIn(".env", text)
        self.assertNotIn(GATEWAY, text)
        dual_text = host_binds.kept_text(".env", {UI: ""})
        self.assertIn("FI_UI_BIND= (all IPv4/IPv6 interfaces)", dual_text)
        self.assertNotIn(GATEWAY, dual_text)


class HostBindsUpdaterTests(UpdaterCase):
    def bind(self, published, model=NEW):
        """Give this world's containers their `docker inspect` port bindings, and
        its resolved Compose model the release's ports."""

        listing, resolve = self.inst.containers, self.inst.config

        def containers():
            rows = listing()
            for row in rows:
                if row["service"] in published:
                    row["published"] = published[row["service"]]
            return rows

        def config(refresh=False):
            resolved = resolve(refresh)
            services = resolved["services"]
            for name, definition in model["services"].items():
                if name in services:
                    services[name] = dict(services[name], ports=definition["ports"])
            return resolved

        self.inst.containers = containers
        self.inst.config = config

    def test_standalone_on_every_interface_keeps_it_after_the_backup(self):
        self.bind({"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}})
        self.apply()
        env = read_env(self.env_path)
        self.assertEqual((env[UI], env[GATEWAY]), ("", ""))
        self.assertIn(
            "FI_GATEWAY_BIND= (all IPv4/IPv6 interfaces) and FI_UI_BIND= (all IPv4/IPv6 interfaces)",
            self.out.getvalue(),
        )
        events = self.events()
        write = ("env_write", {GATEWAY: "", UI: ""})
        self.assertLess(events.index(("backup",)), events.index(write))
        self.assertLess(events.index(write), events.index(("journal", "prepare")))

        # The next update finds the values and writes nothing more.
        self.out.seek(0)
        self.out.truncate(0)
        del self.log[:]
        self.apply(self.plan(target="v1.2.0"))
        self.assertNotIn(write, self.events())
        self.assertNotIn(UI, self.out.getvalue())

    def test_loopback_a_chosen_value_or_old_compose_files_are_kept(self):
        every = {"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}}
        for extra, published, model in (
            ("", {"app": {"3000/tcp": LOOPBACK, "8080/tcp": LOOPBACK}}, NEW),
            ("FI_UI_BIND=127.0.0.1\nFI_GATEWAY_BIND=127.0.0.1\n", every, NEW),
            ("", every, OLD),
        ):
            with self.subTest(extra=extra, model=model is NEW):
                self.build()
                self.build(env_text=self.render_env(self.values) + extra)
                self.bind(published, model)
                before = read_env(self.env_path)
                self.apply()
                after = read_env(self.env_path)
                self.assertEqual(after.get(UI), before.get(UI))
                self.assertEqual(after.get(GATEWAY), before.get(GATEWAY))
                self.assertNotIn("0.0.0.0", self.out.getvalue())

    def test_a_shell_export_is_left_to_compose(self):
        self.bind({"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}})
        self.inst.environ[UI] = "127.0.0.1"
        self.apply()
        env = read_env(self.env_path)
        self.assertNotIn(UI, env)
        self.assertEqual(env[GATEWAY], "")

    def run_apply(self, **kwargs):
        plan = self.plan()
        return self.updater().apply(
            lambda _history: plan,
            {"version": plan["target_version"]},
            allow_no_backup=False,
            backup_command=BACKUP,
            **kwargs,
        )

    def test_a_dry_run_writes_nothing(self):
        self.bind({"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}})
        before = self.env_bytes()
        self.run_apply(dry_run=True)
        self.assertEqual(self.env_bytes(), before)

    def test_a_stage_writes_them_before_its_binding_is_recorded(self):
        # The stage writes them (as it fills AGENTCC_MCP_STATE_KEYS), so the
        # run that finishes it finds them and the stage binding still matches.
        self.bind({"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}})
        self.run_apply(stage=True)
        env = read_env(self.env_path)
        self.assertEqual((env[UI], env[GATEWAY]), ("", ""))

    def test_finishing_a_staged_update_never_writes_them(self):
        # Its env file must stay what the stage fingerprinted.
        self.run_apply(stage=True)
        self.bind({"app": {"3000/tcp": EVERY, "8080/tcp": EVERY}})
        del self.log[:]
        plan = self.plan(env_changes={}, resume=True, current=["v1.1.0"], action="keep")
        for item in plan["components"]:
            item["current_tags"] = [item["target_tag"]]
        self.apply(plan)
        env = read_env(self.env_path)
        self.assertNotIn(UI, env)
        self.assertNotIn(GATEWAY, env)
        self.assertEqual([e[1] for e in self.log if e[0] == "env_write"], [{}])

    def test_distributed_frontend_on_every_interface(self):
        self.build(mode="distributed")
        # v1.68.0's frontend: container port 80; the release's listens on 8080.
        self.bind({"frontend": {"80/tcp": EVERY}, "backend": {"8000/tcp": EVERY}})
        self.apply()
        env = read_env(self.env_path)
        self.assertEqual(env[UI], "")
        self.assertNotIn(GATEWAY, env)

    def test_containers_without_bindings_change_nothing(self):
        self.apply()
        env = read_env(self.env_path)
        self.assertNotIn(UI, env)
        self.assertNotIn(GATEWAY, env)


# The fake docker: `ps -aq --filter ...project=P --filter ...service=S` lists the
# ids of S; `inspect --format <template> ID` prints the template's rendering of
# the ID's PortBindings as docker would (" 3000/tcp=[] 8000/tcp=[0.0.0.0] ").
FAKE_DOCKER = """\
import json, os, sys
world = json.loads(os.environ["FAKE_DOCKER_WORLD"])
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if world.get("fail"):
    sys.exit(1)
args = sys.argv[1:]
if args[:2] == ["ps", "-aq"]:
    labels = dict(
        a.split("=", 1)[1].split("=", 1) for a in args if a.startswith("label=")
    )
    for cid, row in sorted(world["containers"].items()):
        project = row.get("project", world["project"])
        if (labels.get("com.docker.compose.project") == project
                and labels.get("com.docker.compose.service") == row["service"]):
            print(cid)
elif args[:2] == ["inspect", "--format"] and "HostConfig.PortBindings" in args[2]:
    ports = world["containers"][args[3]]["ports"]
    print("".join(
        p + "=" + "".join("[" + ip + "]" for ip in ips) + " "
        for p, ips in sorted(ports.items())))
else:
    sys.exit(2)
"""


class KeepWideBindsShellTests(unittest.TestCase):
    PROJECT = "bind-test"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="keep-wide-binds-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.work = base / "repo"
        self.work.mkdir()
        self.env_file = self.work / ".env"
        self.log = base / "docker.jsonl"
        self.log.touch()
        shims = base / "shims"
        shims.mkdir()
        docker = shims / "docker"
        docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}")
        docker.chmod(0o700)
        self.path = f"{shims}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"

    def run_install(
        self, env_text, containers, *, exported=None, fail=False, new_install=False
    ):
        self.env_file.write_text(env_text)
        self.env_file.chmod(0o600)
        world = {"project": self.PROJECT, "containers": containers, "fail": fail}
        environ = {
            "PATH": self.path,
            "LC_ALL": "C",
            "FAKE_DOCKER_WORLD": json.dumps(world),
            "FAKE_DOCKER_LOG": str(self.log),
        }
        environ.update(exported or {})
        script = (
            "set -eEuo pipefail\n"
            "trap 'echo ERR-TRAP >&2; exit 9' ERR\n"
            'cd "$1"\n'
            'source "$2/bin/lib/env.sh"\n'
            'source "$2/bin/lib/ports.sh"\n'
            'warn() { printf "WARN %s\\n" "$*"; }\n'
            'keep_wide_binds "$3"\n'
        )
        if new_install:
            script += "bind_new_install_to_loopback\n"
        result = subprocess.run(
            ["/bin/bash", "-c", script, "-", str(self.work), str(ROOT), self.PROJECT],
            env=environ,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ERR-TRAP", result.stderr)
        return result

    def values(self):
        return read_env(self.env_file)

    def test_standalone_on_every_interface_writes_both(self):
        ports = {"3000/tcp": [""], "8000/tcp": [""], "8080/tcp": ["0.0.0.0", "::"]}
        result = self.run_install(
            "SECRET_KEY=kept\n", {"c1": {"service": "app", "ports": ports}}
        )
        values = self.values()
        self.assertEqual(values["SECRET_KEY"], "kept")
        self.assertEqual((values[UI], values[GATEWAY]), ("", ""))
        self.assertIn(
            "WARN FI_UI_BIND= (all IPv4/IPv6 interfaces) written to .env: this "
            "install publishes it on every interface, as before. Set "
            "FI_UI_BIND=127.0.0.1 in .env to keep it to this machine.",
            result.stdout,
        )
        self.assertIn(
            "WARN FI_GATEWAY_BIND= (all IPv4/IPv6 interfaces) written to .env",
            result.stdout,
        )
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)

    def test_ipv6_only_wildcard_writes_ipv6_bind(self):
        ports = {"3000/tcp": ["::"], "8080/tcp": ["127.0.0.1"]}
        result = self.run_install(
            "SECRET_KEY=kept\n", {"c1": {"service": "app", "ports": ports}}
        )
        values = self.values()
        self.assertEqual(values[UI], "::")
        self.assertNotIn(GATEWAY, values)
        self.assertIn("WARN FI_UI_BIND=:: written to .env", result.stdout)

    def test_loopback_today_leaves_env_unchanged(self):
        ports = {"3000/tcp": ["127.0.0.1"], "8080/tcp": ["127.0.0.1"]}
        self.run_install(
            "SECRET_KEY=kept\n", {"c1": {"service": "app", "ports": ports}}
        )
        self.assertEqual(self.env_file.read_text(), "SECRET_KEY=kept\n")

    def test_values_in_env_and_shell_exports_are_kept(self):
        ports = {"3000/tcp": [""], "8080/tcp": [""]}
        self.run_install(
            "FI_UI_BIND=127.0.0.1\n",
            {"c1": {"service": "app", "ports": ports}},
            exported={GATEWAY: "127.0.0.1"},
        )
        self.assertEqual(self.env_file.read_text(), "FI_UI_BIND=127.0.0.1\n")

    def test_an_explicit_empty_value_for_dual_stack_is_kept(self):
        ports = {"3000/tcp": [""], "8080/tcp": ["127.0.0.1"]}
        self.run_install("FI_UI_BIND=\n", {"c1": {"service": "app", "ports": ports}})
        self.assertEqual(self.values()[UI], "")
        self.assertNotIn(GATEWAY, self.values())

    def test_distributed_frontend_and_gateway(self):
        for frontend in ("80/tcp", "8080/tcp"):
            with self.subTest(frontend=frontend):
                self.distributed(frontend)

    def distributed(self, frontend):
        containers = {
            "c1": {"service": "frontend", "ports": {frontend: ["0.0.0.0"]}},
            "c2": {"service": "agentcc-gateway", "ports": {"8080/tcp": ["127.0.0.1"]}},
            "c3": {"service": "backend", "ports": {"8000/tcp": [""]}},
        }
        self.run_install("", containers)
        self.assertEqual(self.values()[UI], "0.0.0.0")
        self.assertNotIn(GATEWAY, self.values())

    def test_another_projects_container_or_none_changes_nothing(self):
        ports = {"3000/tcp": [""], "8080/tcp": [""]}
        other = {"project": "other", "service": "app", "ports": ports}
        for containers in ({}, {"c1": other}):
            with self.subTest(containers=containers):
                self.run_install("SECRET_KEY=kept\n", containers)
                self.assertEqual(self.env_file.read_text(), "SECRET_KEY=kept\n")

    def test_a_new_install_is_bound_to_this_machine(self):
        self.run_install("SECRET_KEY=kept\n", {}, new_install=True)
        self.assertEqual(
            self.values(),
            {"SECRET_KEY": "kept", UI: "127.0.0.1", GATEWAY: "127.0.0.1"},
        )

    def test_a_new_install_keeps_values_that_say_where(self):
        ports = {"3000/tcp": [""], "8080/tcp": [""]}
        for env_text, containers, exported, expected in (
            ("FI_UI_BIND=0.0.0.0\n", {}, {GATEWAY: "::1"}, {UI: "0.0.0.0"}),
            ("FI_UI_BIND=\n", {}, {}, {UI: "", GATEWAY: "127.0.0.1"}),
            # No volume is left, but its container still says where.
            ("", {"c1": {"service": "app", "ports": ports}}, {}, {UI: "", GATEWAY: ""}),
        ):
            with self.subTest(env_text=env_text, exported=exported):
                self.run_install(
                    env_text, containers, exported=exported, new_install=True
                )
                self.assertEqual(self.values(), expected)

    def test_docker_failing_changes_nothing_and_never_trips_errexit(self):
        self.run_install("SECRET_KEY=kept\n", {}, fail=True)
        self.assertEqual(self.env_file.read_text(), "SECRET_KEY=kept\n")


if __name__ == "__main__":
    unittest.main()
