"""The Standalone app container runs every program as uid 10001 (OME-1910).

deploy/standalone/bin/start starts as root only to hand /data over to that
uid, then drops to it with setpriv; the baked supervisord.conf sets no user=
and has no in-container sandbox (the legacy root mode adds both). The
compose file starts the app with CapDrop ALL, a short CapAdd list and
no-new-privileges, and the three images default to non-root users.

Files are parsed and bin/start's helpers run in bash with stubbed commands:
no Docker, no root.
"""

from __future__ import annotations

import configparser
import importlib.util
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STANDALONE = ROOT / "deploy" / "standalone"
START = STANDALONE / "bin" / "start"
CONF = STANDALONE / "supervisord.conf"
HAVE_YAML = importlib.util.find_spec("yaml") is not None  # CI installs PyYAML

APP_CAPABILITIES = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID", "SETPCAP"}


def run_bash(script: str, *args: str, env: dict[str, str] | None = None, path: str | None = None):
    full_env = {"PATH": path or os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
    if env:
        full_env.update(env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script, "test", str(START), *args],
        env=full_env,
        text=True,
        capture_output=True,
        check=False,
    )


def stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def final_users(dockerfile: Path) -> list[str]:
    stages = dockerfile.read_text(encoding="utf-8").split("\nFROM ")
    return re.findall(r"^USER\s+(\S+)\s*$", stages[-1], re.MULTILINE)


class BakedSupervisorConfig(unittest.TestCase):
    def setUp(self):
        self.parser = configparser.RawConfigParser()
        self.parser.read(CONF, encoding="utf-8")

    def test_no_section_switches_users(self):
        # A non-root supervisord exits on user=root ("Can't drop privilege as
        # nonroot user") and cannot start a program as another uid.
        for section in self.parser.sections():
            with self.subTest(section=section):
                self.assertNotIn("user", self.parser[section])
        self.assertNotIn("program:sandbox", self.parser.sections())

    def test_runtime_files_are_in_the_service_users_run_dir(self):
        self.assertEqual(self.parser["supervisord"]["pidfile"], "/run/futureagi/supervisord.pid")
        socket = self.parser["unix_http_server"]["file"]
        self.assertEqual(socket, "/run/futureagi/supervisor.sock")
        self.assertEqual(self.parser["supervisorctl"]["serverurl"], "unix://" + socket)
        nginx = (STANDALONE / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("\npid /run/futureagi/nginx.pid;\n", nginx)


class RootSupervisorConfig(unittest.TestCase):
    """FI_STANDALONE_RUN_AS_ROOT=true: the legacy config, written by bin/start."""

    def write(self, src: Path, dst: Path):
        return run_bash('source "$1"; write_root_supervisor_conf "$2" "$3"', str(src), str(dst))

    def test_root_mode_runs_supervisord_as_root_and_the_sandbox_as_its_own_uid(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "run" / "supervisord-root.conf"
            result = self.write(CONF, dst)
            self.assertEqual(result.returncode, 0, result.stderr)
            parser = configparser.RawConfigParser()
            parser.read(dst, encoding="utf-8")
            self.assertEqual(parser["supervisord"]["user"], "root")
            sandbox = parser["program:sandbox"]
            # Started as root: `env -i` clears the environment, then setpriv
            # drops to the sandbox uid.
            self.assertNotIn("user", sandbox)
            self.assertTrue(sandbox["command"].startswith("/usr/bin/env -i "))
            self.assertIn(
                "/usr/bin/setpriv --reuid=sandbox --regid=sandbox --clear-groups -- ",
                sandbox["command"],
            )
            self.assertIn(
                "CODE_EXECUTOR_API_TOKEN_FILE=/run/futureagi/code-executor-token",
                sandbox["command"],
            )
            self.assertIn("--workers 1 ", sandbox["command"])
            self.assertIn(
                'CODE_EXECUTOR_EGRESS_PORTS="%(ENV_CODE_EXECUTOR_EGRESS_PORTS)s"', sandbox["command"]
            )
            stock = configparser.RawConfigParser()
            stock.read(CONF, encoding="utf-8")
            self.assertEqual(set(parser.sections()), set(stock.sections()) | {"program:sandbox"})
            # Split-worker mode on top keeps the sandbox's single worker.
            split = Path(tmp) / "run" / "supervisord.conf"
            result = run_bash(
                'source "$1"; write_split_worker_supervisor_conf "$2" "$3" 3', str(dst), str(split)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            generated = configparser.RawConfigParser()
            generated.read(split, encoding="utf-8")
            self.assertIn("--workers 3 ", generated["program:api"]["command"])
            self.assertIn("--workers 1 ", generated["program:sandbox"]["command"])
            self.assertIn("program:worker", generated.sections())

    def test_root_mode_refuses_a_config_without_a_supervisord_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "bad.conf"
            src.write_text("[program:api]\ncommand=granian\n", encoding="utf-8")
            result = self.write(src, Path(tmp) / "out.conf")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("[start]", result.stderr)


class StartAsRoot(unittest.TestCase):
    """bin/start started as root drops to 10001 before anything else runs."""

    def run_start(self, uid: str, *args: str, env: dict[str, str] | None = None, stderr=subprocess.PIPE):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            stub(bin_dir, "id", f'if [ "${{1:-}}" = "-u" ]; then echo {uid}; else exec /usr/bin/id "$@"; fi\n')
            stub(bin_dir, "setpriv", 'printf "setpriv %s\\n" "$*"; printf "HOME=%s\\n" "$HOME"\n')
            stub(bin_dir, "chown", 'printf "chown %s\\n" "$*"\n')
            path = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            return subprocess.run(
                ["bash", str(START), *args],
                env={"PATH": path, "LC_ALL": "C", **(env or {})},
                text=True,
                stdout=subprocess.PIPE,
                stderr=stderr,
                check=False,
            )

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "the image is Linux: bin/start reads /proc")
    def test_root_drops_to_the_service_user_with_nothing_left(self):
        result = self.run_start("0", "echo", "one-off")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        # Docker's stdout/stderr pipes go to 10001 first: supervisord re-opens
        # /dev/stdout and /dev/stderr. The shell's own fds, never chown's
        # (whose stderr is redirected).
        chowned = [line for line in lines if line.startswith("chown ")]
        self.assertEqual(len(chowned), 2, lines)
        self.assertRegex(chowned[0], r"^chown 10001:10001 /proc/(\d+)/fd/1$")
        self.assertRegex(chowned[1], r"^chown 10001:10001 /proc/(\d+)/fd/2$")
        self.assertIn(
            f"setpriv --reuid=10001 --regid=10001 --init-groups --inh-caps=-all "
            f"--bounding-set=-all -- {START} echo one-off",
            lines,
        )
        self.assertIn("HOME=/home/futureagi", lines)
        self.assertNotIn("one-off", lines)

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "the image is Linux: bin/start reads /proc")
    def test_only_pipes_and_ttys_change_owner(self):
        # stderr on /dev/null (a device): left alone, stdout (a pipe) handed over.
        result = self.run_start("0", "echo", "one-off", stderr=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        chowned = [line for line in result.stdout.splitlines() if line.startswith("chown ")]
        self.assertEqual(len(chowned), 1, result.stdout)
        self.assertTrue(chowned[0].endswith("/fd/1"), chowned)

    def test_the_image_healthcheck_runs_as_the_service_user(self):
        # docker exec (and so the HEALTHCHECK) runs as the compose user, root.
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn(
            'CMD ["/usr/bin/setpriv", "--reuid=10001", "--regid=10001", "--keep-groups", '
            '"--inh-caps=-all", "--", "python", "-I", "-S", "-c",',
            dockerfile,
        )

    def test_legacy_root_mode_and_the_service_user_run_the_command_directly(self):
        for uid, env in (("0", {"FI_STANDALONE_RUN_AS_ROOT": "true"}), ("10001", {})):
            with self.subTest(uid=uid):
                result = self.run_start(uid, "echo", "one-off", env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["one-off"])


class StartHelpers(unittest.TestCase):
    def test_hand_over_changes_only_what_is_not_the_users_yet(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            (data / "objects").mkdir(parents=True)
            (data / "objects" / "blob").write_text("x", encoding="utf-8")
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            stub(bin_dir, "chown", 'for a in "$@"; do printf "%s\\n" "$a"; done\n')
            path = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            result = run_bash(
                'source "$1"; hand_over_data "$2" 10001 10001', str(data), path=path
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for sub in ("temporal", "objects", "collector", "telemetry"):
                self.assertTrue((data / sub).is_dir(), sub)
            changed = set(result.stdout.splitlines())
            self.assertIn("10001:10001", changed)
            self.assertIn(str(data), changed)
            self.assertIn(str(data / "objects" / "blob"), changed)
            self.assertIn(str(data / "temporal"), changed)
            # Already the user's: a restart walks the tree and changes nothing.
            result = run_bash(
                'source "$1"; hand_over_data "$2" "$(id -u)" "$(id -g)"', str(data), path=path
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can write anywhere")
    def test_an_unwritable_path_stops_the_start_with_its_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            locked = Path(tmp) / "data"
            locked.mkdir()
            locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
            try:
                result = run_bash('source "$1"; require_writable "$2"', str(locked))
            finally:
                locked.chmod(0o700)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"[start] {locked} is not writable by uid", result.stderr)
            self.assertIn("--user 0", result.stderr)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read anything")
    def test_an_unreadable_mount_stops_the_start_with_its_variable(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "vertex.json"
            key.write_text("{}", encoding="utf-8")
            key.chmod(0)
            try:
                result = run_bash(
                    'source "$1"; require_readable_mount "$2" GOOGLE_APPLICATION_CREDENTIALS',
                    str(key),
                )
                missing = run_bash(
                    'source "$1"; require_readable_mount "$2" X', str(Path(tmp) / "absent")
                )
            finally:
                key.chmod(0o600)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("GOOGLE_APPLICATION_CREDENTIALS in .env", result.stderr)
            self.assertEqual(missing.returncode, 0, missing.stderr)

    def test_code_evals_never_default_to_the_service_uid(self):
        start = START.read_text(encoding="utf-8")
        begin = start.index('case ",${COMPOSE_PROFILES')
        section = start[begin : start.index("# Omega gateway routes:", begin)]
        cases = [
            # (legacy root, profiles, configured or None for unset, expected)
            ("false", "", "http://code-executor:8060", ""),
            ("false", "", None, ""),
            ("false", "ml,sandbox", "http://code-executor:8060", "http://code-executor-nsjail:8060"),
            ("false", "", "http://other:8060", "http://other:8060"),
            ("false", "", "", ""),
            ("true", "", "http://code-executor:8060", "http://code-executor:8060"),
        ]
        for root_mode, profiles, configured, expected in cases:
            with self.subTest(root=root_mode, profiles=profiles, configured=configured):
                env = {"COMPOSE_PROFILES": profiles}
                if configured is not None:
                    env["CODE_EXECUTOR_URL"] = configured
                script = f'RUN_AS_ROOT={root_mode}\n{section}\nprintf "<%s>" "${{CODE_EXECUTOR_URL-}}"\n'
                result = run_bash(script, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.endswith(f"<{expected}>"), result.stdout)


class ImageUsers(unittest.TestCase):
    def test_the_three_images_default_to_numeric_non_root_users(self):
        for dockerfile, user in (
            (STANDALONE / "Dockerfile", "10001:10001"),
            (ROOT / "futureagi" / "Dockerfile.oss", "1000:1000"),
            (ROOT / "frontend" / "Dockerfile", "101:101"),
        ):
            with self.subTest(dockerfile=dockerfile.name):
                self.assertEqual(final_users(dockerfile)[-1:], [user])

    def test_the_standalone_user_matches_bin_start(self):
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        # The group too: useradd --system --user-group would pick a system gid.
        self.assertIn("groupadd --system --gid 10001 futureagi", dockerfile)
        self.assertIn("useradd --system --uid 10001 --gid futureagi --create-home", dockerfile)
        start = START.read_text(encoding="utf-8")
        self.assertIn("\nSTANDALONE_UID=10001\n", start)
        self.assertIn("\nSTANDALONE_GID=10001\n", start)

    def test_the_standalone_build_runs_as_root_and_owns_data_before_the_volume(self):
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        final = dockerfile.split("\nFROM ${BACKEND_IMAGE}\n", 1)[1]
        self.assertRegex(final, r"^ARG BACKEND_IMAGE\n(#.*\n)*USER root\n")
        # A fresh named volume copies the image's /data, ownership included;
        # changes after VOLUME would be discarded.
        owned = final.index("install -d -m 0700 -o futureagi -g futureagi \\\n        /data ")
        self.assertLess(owned, final.index('VOLUME ["/data"]'))

    def test_builds_from_the_backend_image_start_as_root(self):
        # EE, cloud and the simulation runner install packages in RUN steps.
        dockerfile = (ROOT / "futureagi" / "Dockerfile.oss").read_text(encoding="utf-8")
        self.assertIn("\nONBUILD USER root\n", dockerfile)
        self.assertIn("install -d -m 0700 -o appuser -g appuser /data/telemetry", dockerfile)

    def test_the_frontend_listens_where_uid_101_can_bind(self):
        dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("\nEXPOSE 8080\nEXPOSE 8443\n", dockerfile)
        self.assertIn("pid /tmp/nginx.pid;", dockerfile)
        entrypoint = (ROOT / "frontend" / "docker-entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("http_port=${FRONTEND_HTTP_PORT:-8080}", entrypoint)
        self.assertIn("tls_port=${FRONTEND_TLS_PORT:-8443}", entrypoint)
        probe = (ROOT / "frontend" / "frontend-healthcheck.sh").read_text(encoding="utf-8")
        self.assertIn("${FRONTEND_HTTP_PORT:-8080}", probe)
        self.assertIn("${FRONTEND_TLS_PORT:-8443}", probe)


@unittest.skipUnless(HAVE_YAML, "PyYAML is not installed")
class ComposePosture(unittest.TestCase):
    @staticmethod
    def load(name: str) -> dict:
        import yaml

        class Loader(yaml.SafeLoader):
            pass

        def tagged(loader, suffix, node):
            value = (
                loader.construct_sequence(node)
                if isinstance(node, yaml.SequenceNode)
                else loader.construct_mapping(node)
                if isinstance(node, yaml.MappingNode)
                else loader.construct_scalar(node)
            )
            return {"tag": suffix, "value": value}

        Loader.add_multi_constructor("!", tagged)
        return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=Loader)

    def test_the_app_drops_every_capability_but_the_hand_over_ones(self):
        services = self.load("docker-compose.yml")["services"]
        app = services["app"]
        self.assertEqual(app["user"], "0")
        self.assertEqual(app["cap_drop"], ["ALL"])
        self.assertEqual(set(app["cap_add"]), APP_CAPABILITIES)
        self.assertEqual(app["security_opt"], ["no-new-privileges:true"])
        # bin/update pins the Standalone service set and the app's mounts
        # (deploy/update/automatic-layout.json): nothing new there.
        self.assertEqual(set(services), {"app", "postgres", "clickhouse", "serving", "code-executor"})
        self.assertNotIn("tmpfs", app)
        self.assertEqual(len(app["volumes"]), 3)

    def test_the_dev_stack_keeps_the_legacy_root_mode(self):
        app = self.load("docker-compose.dev.yml")["services"]["app"]
        self.assertEqual(app["environment"]["FI_STANDALONE_RUN_AS_ROOT"], "true")
        self.assertEqual(app["cap_drop"], {"tag": "reset", "value": []})
        self.assertEqual(app["cap_add"], {"tag": "reset", "value": []})

    def test_the_frontend_port_mappings_follow_the_image(self):
        for name in ("docker-compose.distributed.yml", "docker-compose.frontend.yml"):
            with self.subTest(file=name):
                services = self.load(name)["services"]
                self.assertIn("${FRONTEND_PORT:-3000}:8080", services["frontend"]["ports"])


if __name__ == "__main__":
    unittest.main()
