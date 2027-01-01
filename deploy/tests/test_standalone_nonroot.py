"""The Standalone app container runs every program as uid 10001.

deploy/standalone/bin/start starts as root only to hand /data over to that
uid, then drops to it with setpriv; the baked supervisord.conf sets no user=
and has no in-container sandbox (code evals run in the dedicated code-executor container). The
compose file starts the app with CapDrop ALL, a short CapAdd list and
no-new-privileges. The backend and frontend images default to non-root users;
the Standalone image starts as root so bin/start can always hand /data over.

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

    def test_root_mode_runs_supervisord_as_root_without_in_container_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "run" / "supervisord-root.conf"
            result = self.write(CONF, dst)
            self.assertEqual(result.returncode, 0, result.stderr)
            parser = configparser.RawConfigParser()
            parser.read(dst, encoding="utf-8")
            self.assertEqual(parser["supervisord"]["user"], "root")
            self.assertEqual(parser["program:objects"]["user"], "objects")
            stock = configparser.RawConfigParser()
            stock.read(CONF, encoding="utf-8")
            self.assertEqual(set(parser.sections()), set(stock.sections()))
            self.assertNotIn("program:sandbox", parser.sections())
            # Split-worker mode on top rewrites only [program:api] and adds [program:worker].
            split = Path(tmp) / "run" / "supervisord.conf"
            result = run_bash(
                'source "$1"; write_split_worker_supervisor_conf "$2" "$3" 3', str(dst), str(split)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            generated = configparser.RawConfigParser()
            generated.read(split, encoding="utf-8")
            self.assertEqual(generated["supervisord"]["user"], "root")
            self.assertIn("--workers 3 ", generated["program:api"]["command"])
            self.assertNotIn("program:sandbox", generated.sections())
            self.assertIn("program:worker", generated.sections())

    def test_isolated_objects_mode_omits_duplicate_supervisor_program(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "run" / "supervisord-isolated.conf"
            result = run_bash(
                'source "$1"; write_without_objects_supervisor_conf "$2" "$3"',
                str(CONF),
                str(dst),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            parser = configparser.RawConfigParser()
            parser.read(dst, encoding="utf-8")
            self.assertNotIn("program:objects", parser.sections())
            self.assertIn("program:api", parser.sections())
            self.assertIn("program:gateway", parser.sections())

    def test_root_mode_refuses_a_config_without_a_supervisord_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "bad.conf"
            src.write_text("[program:api]\ncommand=granian\n", encoding="utf-8")
            result = self.write(src, Path(tmp) / "out.conf")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("[start]", result.stderr)


class StartAsRoot(unittest.TestCase):
    """bin/start started as root drops to 10001 before anything else runs."""

    def run_start(
        self, uid: str, *args: str, env: dict[str, str] | None = None, stderr=subprocess.PIPE, setpcap: bool = True
    ):
        # Without CAP_SETPCAP setpriv cannot change the bounding set and exits.
        refuse = "" if setpcap else 'case "$*" in *--bounding-set*) exit 127 ;; esac\n'
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            stub(bin_dir, "id", f'if [ "${{1:-}}" = "-u" ]; then echo {uid}; else exec /usr/bin/id "$@"; fi\n')
            stub(bin_dir, "setpriv", refuse + 'printf "setpriv %s\\n" "$*"; printf "HOME=%s\\n" "$HOME"\n')
            stub(bin_dir, "chown", 'printf "chown %s\\n" "$*"\n')
            path = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            # /app exists only in the image, so the log folder is one here.
            self.logs = bin_dir / "tfc" / "logs"
            result = subprocess.run(
                ["bash", str(START), *args],
                env={
                    "PATH": path,
                    "LC_ALL": "C",
                    "FI_STANDALONE_LOG_DIR": str(self.logs),
                    **(env or {}),
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=stderr,
                check=False,
            )
            self.log_created = (self.logs / "wsgi.log").is_file()
            return result

    def stdio_chowns(self, result) -> list[str]:
        """The chown calls after those for the log folder, which are exactly
        two: the folder and the log file created in it, never followed (-h)."""
        chowned = [
            line for line in result.stdout.splitlines() if line.startswith("chown ")
        ]
        self.assertTrue(self.log_created)
        self.assertEqual(
            chowned[:2],
            [
                f"chown -h 10001:10001 {self.logs}",
                f"chown -h 10001:10001 {self.logs}/wsgi.log",
            ],
        )
        return chowned[2:]

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "the image is Linux: bin/start reads /proc")
    def test_root_drops_to_the_service_user_with_nothing_left(self):
        result = self.run_start("0", "echo", "one-off")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        # Docker's stdout/stderr pipes go to 10001 first: supervisord re-opens
        # /dev/stdout and /dev/stderr. The shell's own fds, never chown's
        # (whose stderr is redirected).
        chowned = self.stdio_chowns(result)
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
        self.assertNotIn("SETPCAP", result.stderr)

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "the image is Linux: bin/start reads /proc")
    def test_a_compose_file_without_setpcap_still_starts_the_app_without_root(self):
        # The capabilities docker-compose.yml granted before SETPCAP was added.
        result = self.run_start("0", "echo", "one-off", setpcap=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"setpriv --reuid=10001 --regid=10001 --init-groups --inh-caps=-all -- {START} echo one-off",
            result.stdout.splitlines(),
        )
        self.assertIn("docker-compose.yml is older than this image", result.stderr)
        self.assertEqual(len(self.stdio_chowns(result)), 2, result.stdout)

    def test_the_log_folder_is_the_backends_unless_a_test_sets_another(self):
        start = START.read_text(encoding="utf-8")
        self.assertIn(
            "\n    prepare_backend_logs "
            '"${FI_STANDALONE_LOG_DIR:-/app/backend/tfc/logs}"\n',
            start,
        )
        self.assertEqual(start.count("FI_STANDALONE_LOG_DIR"), 1)

    def test_blank_or_whitespace_log_dir_defaults_to_backend_logs(self):
        for raw in ("", "   ", "\t \n "):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                bin_dir = Path(tmp) / "bin"
                work_dir = Path(tmp) / "work"
                bin_dir.mkdir()
                work_dir.mkdir()
                stub(
                    bin_dir,
                    "id",
                    'if [ "${1:-}" = "-u" ]; then echo 0; '
                    'else exec /usr/bin/id "$@"; fi\n',
                )
                stub(bin_dir, "setpriv", "exit 0\n")
                stub(bin_dir, "mkdir", 'printf "mkdir %s\\n" "$*"\nexit 42\n')
                path = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
                result = subprocess.run(
                    ["bash", str(START), "echo", "one-off"],
                    cwd=work_dir,
                    env={
                        "PATH": path,
                        "LC_ALL": "C",
                        "FI_STANDALONE_LOG_DIR": raw,
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    result.stdout.splitlines(),
                    ["mkdir -p /app/backend/tfc/logs"],
                )
                self.assertIn("cannot create /app/backend/tfc/logs", result.stderr)
                self.assertEqual(list(work_dir.iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            logs_dir = Path(tmp) / "tfc" / "logs"
            bin_dir.mkdir()
            stub(bin_dir, "chown", 'printf "chown %s\\n" "$*"\n')
            path = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            result = run_bash(
                'source "$1"; prepare_backend_logs "$2"',
                f"  {logs_dir}  ",
                path=path,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((logs_dir / "wsgi.log").is_file())
            self.assertEqual(
                result.stdout.splitlines(),
                [
                    f"chown -h 10001:10001 {logs_dir}",
                    f"chown -h 10001:10001 {logs_dir}/wsgi.log",
                ],
            )

    def test_every_drop_from_root_uses_the_resolved_flags(self):
        start = START.read_text(encoding="utf-8")
        self.assertEqual(start.count('"${DROP_CAPS[@]}" -- '), 2)
        main = start.split('if [ "${BASH_SOURCE[0]}" != "$0" ]; then', 1)[1]
        self.assertLess(
            main.index("\n    resolve_drop_caps\n"), main.index("\n        start_isolated_objects\n")
        )

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "the image is Linux: bin/start reads /proc")
    def test_only_pipes_and_ttys_change_owner(self):
        # stderr on /dev/null (a device): left alone, stdout (a pipe) handed over.
        result = self.run_start("0", "echo", "one-off", stderr=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        chowned = self.stdio_chowns(result)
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
                self.assertFalse(self.log_created)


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
            for sub in ("temporal", "objects", "collector", "telemetry", "gateway"):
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

    def test_the_gateway_keeps_its_state_on_the_data_volume(self):
        setting = re.findall(r"^export AGENTCC_STATE_DIR=.*$", START.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertEqual(len(setting), 1)
        show = setting[0] + '; printf %s "$AGENTCC_STATE_DIR"'
        self.assertEqual(run_bash(show).stdout, "/data/gateway")
        self.assertEqual(run_bash(show, env={"AGENTCC_STATE_DIR": ""}).stdout, "", "empty turns it off")
        self.assertEqual(run_bash(show, env={"AGENTCC_STATE_DIR": "/data/x"}).stdout, "/data/x")

    def test_the_gateway_keeps_connected_accounts_on_the_data_volume_when_its_key_stays(self):
        show = 'source "$1"; resolve_standalone_account_pools; printf %s "${GATEWAY_POOL_STORE_PATH-unset}"'
        key = {"GATEWAY_POOL_MASTER_KEY": "k" * 44}
        self.assertEqual(run_bash(show, env=key).stdout, "/data/account-pools.json")
        self.assertEqual(run_bash(show, env={**key, "GATEWAY_POOL_STORE_PATH": "/data/x.json"}).stdout, "/data/x.json")
        # With a key made at each start nobody could read the file, and the accounts would not be fetched again.
        self.assertEqual(run_bash(show, env={"GATEWAY_POOL_MASTER_KEY": ""}).stdout, "unset")
        self.assertEqual(run_bash(show, env={}).stdout, "unset")
        lines = START.read_text(encoding="utf-8").splitlines()
        self.assertLess(lines.index("resolve_standalone_account_pools"), next(at for at, line in enumerate(lines) if line.startswith("exec supervisord")))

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



class ImageUsers(unittest.TestCase):
    def test_the_backend_and_frontend_images_default_to_numeric_non_root_users(self):
        for dockerfile, user in (
            (ROOT / "futureagi" / "Dockerfile.oss", "1000:1000"),
            (ROOT / "frontend" / "Dockerfile", "101:101"),
        ):
            with self.subTest(dockerfile=dockerfile.name):
                self.assertEqual(final_users(dockerfile)[-1:], [user])

    def test_the_standalone_image_starts_as_root_for_the_hand_over(self):
        # An automatic update runs the new image with the installed release's
        # compose file. Before docker-compose.yml set `user: "0"` it set no
        # user, so the image's USER decides: as 10001, bin/start could not take
        # over a root-owned /data and the app would exit on every start.
        self.assertEqual(final_users(STANDALONE / "Dockerfile")[-1:], ["root"])
        start = START.read_text(encoding="utf-8")
        self.assertIn('if [ "$(id -u)" = 0 ]; then', start)
        self.assertIn("hand_over_data /data", start)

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
        owned = final.index("install -d -m 0710 -o futureagi -g objects /data")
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
                self.assertIn(
                    "${FI_UI_BIND-}:${FRONTEND_PORT:-3000}:8080",
                    services["frontend"]["ports"],
                )


if __name__ == "__main__":
    unittest.main()
