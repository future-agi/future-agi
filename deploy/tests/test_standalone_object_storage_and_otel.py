"""Static and config-level tests for standalone object storage hardening and
gateway OTLP export configuration, and the object store's start wrapper
(deploy/standalone/bin/objects-store) and bin/start's preparation of its
directories run against temp directories with stub binaries."""

from __future__ import annotations

import configparser
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STANDALONE = ROOT / "deploy" / "standalone"
OBJECTS_STORE = STANDALONE / "bin" / "objects-store"
START = STANDALONE / "bin" / "start"
# The VersityGW command line supervisord runs; its last argument is the root.
VERSITYGW_ARGS = [
    "versitygw",
    "--port",
    "127.0.0.1:9007",
    "--allow-any-region",
    "--health",
    "/minio/health/live",
    "--quiet",
    "posix",
    "--sidecar",
    "/data/objects-meta",
    "/data/objects",
]
LEGACY_TREE_MESSAGE = (
    "object storage: {root} holds data written by the previous bundled object"
    " store (MinIO). Uploads stay unavailable, and the container's health check"
    " (it probes :9005) fails, until it is migrated: run"
    " deploy/standalone/migrate-object-store (INSTALLATION.md › Upgrading);"
    " ./bin/update does not run it. Nothing under {root} was changed."
)
# Stand-ins for VersityGW and sleep: each records its argv (VersityGW its
# pid first) to the file named by an environment variable.
STUB_VERSITYGW = (
    '#!/bin/sh\nprintf "%s\\n" "$$" "${0##*/}" "$@" > "$OBJECTS_STORE_TEST_EXEC"\n'
)
STUB_SLEEP = '#!/bin/sh\nprintf "%s\\n" "$@" > "$OBJECTS_STORE_TEST_SLEEP"\n'
# Stand-ins for id, chown, chmod and find in bin/start's preparation of the
# object store's directories. id answers as the image's users do (`objects`
# exists when START_TEST_OBJECTS_USER=yes; appuser is in group objects); the
# others only append their name and argv, one line per call, to
# $START_TEST_RECORD.
STUB_ID = """#!/bin/sh
case "$1 $2" in
  "-u objects") [ "$START_TEST_OBJECTS_USER" = yes ] && echo 18061 && exit 0 ;;
  "-Gn appuser") echo "appuser objects"; exit 0 ;;
esac
exit 1
"""
STUB_RECORD = """#!/bin/sh
{ printf '%s' "${0##*/}"; printf ' %s' "$@"; printf '\\n'; } >> "$START_TEST_RECORD"
"""
# bin/start sourced (it returns before its main section), then the function,
# then FI_OBJECTS_LEGACY_MINIO as a child process sees it.
START_PROBE = (
    'source "$1"; prepare_object_store_dirs "$2"; '
    'sh -c \'printf "%s\\n" "${FI_OBJECTS_LEGACY_MINIO-unset}"\''
)


class StandaloneObjectStorageHardeningTests(unittest.TestCase):
    def test_minio_runs_unprivileged_and_loopback_only_in_standalone(self):
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("--uid 18061", dockerfile)
        self.assertIn(" objects", dockerfile)

        supervisord = (ROOT / "deploy" / "standalone" / "supervisord.conf").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"\[program:objects\](.*?)(?:\n\[|\Z)", supervisord, flags=re.DOTALL
        )
        self.assertIsNotNone(match, "[program:objects] section missing")
        section = match.group(1)
        self.assertIn("user=objects", section)
        self.assertIn("command=/opt/futureagi/bin/objects-store versitygw ", section)
        self.assertIn("--port 127.0.0.1:9007", section)
        self.assertIn("versitygw", section)
        self.assertIn("--health /minio/health/live", section)
        self.assertNotIn("--address :9005", section)

        start_script = (ROOT / "deploy" / "standalone" / "bin" / "start").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            'find "$data/objects" \\( ! -user objects -o ! -group objects \\) -exec chown objects:objects {} +',
            start_script,
        )
        self.assertIn("prepare_object_store_dirs /data\n", start_script)

    def test_standalone_nginx_proxies_9005_and_blocks_cve_2026_40344_headers(self):
        main_nginx = (ROOT / "deploy" / "standalone" / "nginx.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("include /etc/nginx/nginx-objects.conf;", main_nginx)
        nginx = (ROOT / "deploy" / "standalone" / "nginx-objects.conf").read_text(
            encoding="utf-8"
        )
        # A published port reaches the container's own address, not its
        # loopback, and a request through it never comes from 127.0.0.1: the
        # listener takes every interface and admits every source. The host
        # side publishes the port on 127.0.0.1 only.
        self.assertRegex(nginx, r"(?m)^\s*listen 9005;$")
        self.assertNotIn("listen 127.0.0.1:9005;", nginx)
        self.assertNotIn("deny all;", nginx)
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"127.0.0.1:${MINIO_API_PORT:-9005}:9005"', compose)
        self.assertIn("proxy_pass http://127.0.0.1:9007;", nginx)
        self.assertIn("STREAMING-UNSIGNED-PAYLOAD-TRAILER", nginx)
        self.assertIn("$http_x_amz_meta_snowball_auto_extract", nginx)
        self.assertIn("$arg_AWSAccessKeyId", nginx)
        self.assertIn("return 403;", nginx)

    def test_standalone_dockerfile_hardens_object_storage_binary_boundary(self):
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("versity/versitygw:", dockerfile)
        self.assertNotIn("ghcr.io/coollabsio/minio", dockerfile)
        self.assertNotIn("RELEASE.2025-10-15", dockerfile)
        self.assertIn("chmod 0755 /usr/local/bin/versitygw", dockerfile)
        self.assertIn("chmod u-s,g-s /usr/local/bin/versitygw", dockerfile)
        self.assertIn("STORAGE_BACKEND=s3", dockerfile)

    def test_standalone_image_names_its_bundled_object_storage(self):
        # tfc/utils/storage_client.py writes the bucket policy in the form
        # VersityGW accepts only when the image says that is what it bundles.
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertRegex(dockerfile, r"(?m)^ENV STORAGE_BUNDLED_SERVER=versitygw$")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('STORAGE_BUNDLED: "true"', compose)
        self.assertNotIn("STORAGE_BUNDLED_SERVER", compose)

    def test_gateway_otel_example_and_compose_forward_project_and_fi_keys(self):
        example = (ROOT / "agentcc-gateway" / "config.example.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn('X-Project-Name: "${FI_PROJECT_NAME:-agentcc-gateway}"', example)
        self.assertIn('X-Api-Key: "${FI_API_KEY}"', example)
        self.assertIn('X-Secret-Key: "${FI_SECRET_KEY}"', example)

        for compose_name in ("docker-compose.yml", "docker-compose.distributed.yml"):
            compose = (ROOT / compose_name).read_text(encoding="utf-8")
            self.assertIn("FI_API_KEY: ${FI_API_KEY:-}", compose, compose_name)
            self.assertIn("FI_SECRET_KEY: ${FI_SECRET_KEY:-}", compose, compose_name)
            self.assertIn(
                "FI_PROJECT_NAME: ${FI_PROJECT_NAME:-agentcc-gateway}",
                compose,
                compose_name,
            )


def tree_state(root: Path) -> list[tuple[object, ...]]:
    """Every path under root (root included) with its mode, owner, mtime and
    bytes (for a symlink, its target)."""
    state: list[tuple[object, ...]] = []
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        content: bytes | str | None = None
        if path.is_symlink():
            content = os.readlink(path)
        elif path.is_file():
            content = path.read_bytes()
        state.append(
            (
                str(path.relative_to(root)),
                info.st_mode,
                info.st_uid,
                info.st_gid,
                info.st_mtime_ns,
                content,
            )
        )
    return state


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class StandaloneObjectsStoreWrapperTests(unittest.TestCase):
    """deploy/standalone/bin/objects-store: VersityGW starts with supervisord's
    command line unchanged, except on a root that still holds MinIO data."""

    def run_wrapper(
        self, root: Path, extra_env: dict[str, str] | None = None
    ) -> tuple[subprocess.Popen, str, str, Path, Path]:
        """Runs the wrapper with supervisord's arguments, root last, and
        extra_env on top of the stubs' environment. Returns the process, its
        stdout and stderr, and the files the stubs record to."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stubs = work / "bin"
        stubs.mkdir()
        for name, script in (("versitygw", STUB_VERSITYGW), ("sleep", STUB_SLEEP)):
            (stubs / name).write_text(script, encoding="utf-8")
            (stubs / name).chmod(0o755)
        exec_record = work / "exec-argv"
        sleep_record = work / "sleep-argv"
        env = {
            "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "OBJECTS_STORE_TEST_EXEC": str(exec_record),
            "OBJECTS_STORE_TEST_SLEEP": str(sleep_record),
            **(extra_env or {}),
        }
        proc = subprocess.Popen(
            ["bash", str(OBJECTS_STORE), *VERSITYGW_ARGS[:-1], str(root)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        stdout, stderr = proc.communicate(timeout=30)
        return proc, stdout, stderr, exec_record, sleep_record

    def make_root(self) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "objects"
        root.mkdir()
        return root

    def assert_refused(
        self, root: Path, extra_env: dict[str, str] | None = None
    ) -> None:
        """The wrapper logs the one migration line, never starts VersityGW,
        waits an hour, exits 1, and leaves everything under root as it was."""
        before = tree_state(root)
        proc, stdout, stderr, exec_record, sleep_record = self.run_wrapper(
            root, extra_env
        )
        self.assertEqual(proc.returncode, 1, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, LEGACY_TREE_MESSAGE.format(root=root) + "\n")
        self.assertFalse(exec_record.exists(), "VersityGW must not start")
        self.assertEqual(sleep_record.read_text(encoding="utf-8"), "3600\n")
        self.assertEqual(tree_state(root), before)

    def test_supervisord_runs_versitygw_through_the_wrapper_unchanged(self):
        conf = configparser.RawConfigParser()
        conf.read(STANDALONE / "supervisord.conf", encoding="utf-8")
        self.assertEqual(
            shlex.split(conf["program:objects"]["command"]),
            ["/opt/futureagi/bin/objects-store", *VERSITYGW_ARGS],
        )
        self.assertEqual(conf["program:objects"]["user"], "objects")
        self.assertTrue(os.access(OBJECTS_STORE, os.X_OK))
        shebang = OBJECTS_STORE.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(shebang, "#!/usr/bin/env bash")

    def test_the_image_ships_the_wrapper_executable_with_lf_line_endings(self):
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY bin/ /opt/futureagi/bin/", dockerfile)
        crlf = dockerfile.split("RUN sed -i 's/\\r$//'", 1)[1].split("&&", 1)[0]
        self.assertIn("/opt/futureagi/bin/objects-store", crlf.split())
        chmod = dockerfile.split("&& chmod 0755 /opt/futureagi/bin/start", 1)[1]
        chmod = chmod.split("\n\n", 1)[0]
        self.assertIn("/opt/futureagi/bin/objects-store", chmod.split())

    def test_a_root_without_minio_data_execs_versitygw_with_the_same_args(self):
        # bin/start sets FI_OBJECTS_LEGACY_MINIO=false for such a root.
        cases = [
            (case, flag)
            for case in ("empty", "versitygw objects")
            for flag in (None, "false")
        ]
        for case, flag in cases:
            with self.subTest(case=case, flag=flag):
                root = self.make_root()
                if case != "empty":
                    (root / "bucket" / "a").mkdir(parents=True)
                    (root / "bucket" / "a" / "b.txt").write_bytes(b"object")
                before = tree_state(root)
                extra = {} if flag is None else {"FI_OBJECTS_LEGACY_MINIO": flag}
                proc, stdout, stderr, exec_record, sleep_record = self.run_wrapper(
                    root, extra
                )
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertEqual((stdout, stderr), ("", ""))
                # Same pid: the wrapper replaced itself with VersityGW (exec).
                self.assertEqual(
                    exec_record.read_text(encoding="utf-8").splitlines(),
                    [str(proc.pid), *VERSITYGW_ARGS[:-1], str(root)],
                )
                self.assertFalse(sleep_record.exists())
                self.assertEqual(tree_state(root), before)

    def test_a_root_with_minio_data_is_refused_and_left_untouched(self):
        root = self.make_root()
        (root / ".minio.sys").mkdir()
        (root / ".minio.sys" / "format.json").write_bytes(b'{"version":"1"}')
        (root / "bucket" / "key").mkdir(parents=True)
        (root / "bucket" / "key" / "xl.meta").write_bytes(b"XL2 \x01\x00")
        before = tree_state(root)

        proc, stdout, stderr, exec_record, sleep_record = self.run_wrapper(root)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, LEGACY_TREE_MESSAGE.format(root=root) + "\n")
        self.assertFalse(exec_record.exists(), "VersityGW must not start")
        # It waits an hour before supervisord starts it (and logs) again.
        self.assertEqual(sleep_record.read_text(encoding="utf-8"), "3600\n")
        self.assertEqual(tree_state(root), before)

    def test_a_dangling_minio_marker_symlink_is_refused(self):
        root = self.make_root()
        (root / ".minio.sys").symlink_to(root.parent / "missing")
        (root / "bucket").mkdir()
        self.assertTrue((root / ".minio.sys").is_symlink())
        self.assertFalse((root / ".minio.sys").exists())
        self.assertFalse((root.parent / "missing").exists())
        self.assert_refused(root)
        self.assertFalse((root.parent / "missing").exists())

    def test_the_flag_from_bin_start_refuses_a_root_it_cannot_look_inside(self):
        # bin/start finds the marker as root and sets the flag: the `objects`
        # user cannot see inside v1.66.0's root-owned 0700 /data/objects.
        root = self.make_root()
        self.assert_refused(root, {"FI_OBJECTS_LEGACY_MINIO": "true"})

    def test_a_visible_marker_is_refused_whatever_the_flag_says(self):
        for flag in ("false", ""):
            with self.subTest(flag=flag):
                root = self.make_root()
                (root / ".minio.sys").mkdir()
                (root / ".minio.sys" / "format.json").write_bytes(b"{}")
                self.assert_refused(root, {"FI_OBJECTS_LEGACY_MINIO": flag})

    def test_a_missing_command_line_is_a_usage_error(self):
        proc = subprocess.run(
            ["bash", str(OBJECTS_STORE)],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage: objects-store", proc.stderr)


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class StandaloneStartObjectStoreDirsTests(unittest.TestCase):
    """deploy/standalone/bin/start (prepare_object_store_dirs), with id, chown,
    chmod and find replaced by stubs: a fresh or VersityGW /data/objects gets
    the ownership and modes object storage needs, while one with MinIO's
    marker is left as it is and FI_OBJECTS_LEGACY_MINIO tells
    bin/objects-store."""

    def run_prepare(
        self, data: Path, objects_user: bool, **env: str
    ) -> tuple[list[str], str]:
        """Runs the function on data, with env added to its environment.
        Returns the stubs' calls, one line each, and the
        FI_OBJECTS_LEGACY_MINIO value a child process sees."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stubs = work / "bin"
        stubs.mkdir()
        for name, script in (
            ("id", STUB_ID),
            ("chown", STUB_RECORD),
            ("chmod", STUB_RECORD),
            ("find", STUB_RECORD),
        ):
            (stubs / name).write_text(script, encoding="utf-8")
            (stubs / name).chmod(0o755)
        record = work / "calls"
        env = {
            "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "LC_ALL": "C",
            "START_TEST_RECORD": str(record),
            "START_TEST_OBJECTS_USER": "yes" if objects_user else "no",
            **env,
        }
        argv = ["bash", "-euo", "pipefail", "-c", START_PROBE, "test", str(START)]
        proc = subprocess.run(
            [*argv, str(data)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls: list[str] = []
        if record.exists():
            calls = record.read_text(encoding="utf-8").splitlines()
        return calls, proc.stdout

    def make_data(self, marker: str | None) -> Path:
        """A data directory as bin/start's mkdir leaves it; marker is None, a
        .minio.sys "dir", "file" or "dangling" symlink, or "versitygw" for a
        migrated tree."""
        data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        objects = data / "objects"
        objects.mkdir(parents=True)
        (data / "objects-meta").mkdir()
        if marker == "versitygw":
            (objects / "futureagi").mkdir()
            (objects / "futureagi" / "small.txt").write_bytes(b"object")
        elif marker == "dir":
            (objects / ".minio.sys").mkdir()
            (objects / ".minio.sys" / "format.json").write_bytes(b"{}")
            (objects / "futureagi" / "small.txt").mkdir(parents=True)
            (objects / "futureagi" / "small.txt" / "xl.meta").write_bytes(b"XL2 ")
        elif marker == "file":
            (objects / ".minio.sys").write_bytes(b"")
        elif marker == "dangling":
            (objects / ".minio.sys").symlink_to(data / "missing")
        return data

    @staticmethod
    def chown_tree(path: Path) -> str:
        return (
            f"find {path} ( ! -user objects -o ! -group objects )"
            " -exec chown objects:objects {} +"
        )

    def test_a_fresh_or_versitygw_tree_gets_objects_ownership_and_0700(self):
        for marker in (None, "versitygw"):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                calls, flag = self.run_prepare(data, objects_user=True)
                self.assertEqual(
                    calls,
                    [
                        f"chown root:objects {data}",
                        f"chmod 710 {data}",
                        self.chown_tree(data / "objects"),
                        self.chown_tree(data / "objects-meta"),
                        f"chmod 700 {data / 'objects'} {data / 'objects-meta'}",
                    ],
                )
                self.assertEqual(flag, "false\n")

    def test_a_stale_legacy_flag_is_overwritten_on_a_fresh_or_versitygw_tree(self):
        # A value left in the environment (an earlier start, or set by hand)
        # never keeps the object store off for a tree without MinIO's marker.
        for marker in (None, "versitygw"):
            for objects_user in (True, False):
                with self.subTest(marker=marker, objects_user=objects_user):
                    data = self.make_data(marker)
                    calls, flag = self.run_prepare(
                        data, objects_user=objects_user, FI_OBJECTS_LEGACY_MINIO="true"
                    )
                    self.assertEqual(flag, "false\n")
                    # /data/objects itself gets its ownership and mode.
                    objects = str(data / "objects")
                    self.assertTrue(
                        any(objects in call.split() for call in calls), calls
                    )

    def test_a_minio_tree_keeps_its_ownership_and_modes(self):
        for marker in ("dir", "file", "dangling"):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                before = tree_state(data / "objects")
                calls, flag = self.run_prepare(data, objects_user=True)
                # /data and /data/objects-meta only: nothing names /data/objects.
                self.assertEqual(
                    calls,
                    [
                        f"chown root:objects {data}",
                        f"chmod 710 {data}",
                        self.chown_tree(data / "objects-meta"),
                        f"chmod 700 {data / 'objects-meta'}",
                    ],
                )
                self.assertEqual(flag, "true\n")
                self.assertEqual(tree_state(data / "objects"), before)

    def test_without_an_objects_user_only_a_minio_tree_is_left_alone(self):
        for marker, expected_dirs, expected_flag in (
            (None, ("objects", "objects-meta"), "false\n"),
            ("dir", ("objects-meta",), "true\n"),
        ):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                before = tree_state(data / "objects")
                calls, flag = self.run_prepare(data, objects_user=False)
                dirs = " ".join(str(data / name) for name in expected_dirs)
                self.assertEqual(
                    calls,
                    [
                        f"chown appuser:appuser {data} {dirs}",
                        f"chmod 700 {data} {dirs}",
                    ],
                )
                self.assertEqual(flag, expected_flag)
                self.assertEqual(tree_state(data / "objects"), before)

    def test_the_entrypoint_prepares_the_directories_only_through_the_function(self):
        start = START.read_text(encoding="utf-8")
        main = start.split('if [ "${BASH_SOURCE[0]}" != "$0" ]; then', 1)[1]
        main = main[: main.index("exec supervisord")]
        self.assertEqual(main.count("prepare_object_store_dirs /data\n"), 1)
        # A one-off command (`docker compose run --rm app ...`) execs first.
        self.assertLess(
            main.index('exec "$@"'), main.index("prepare_object_store_dirs /data\n")
        )
        self.assertIsNone(
            re.search(r"^\s*(chown|chmod|find)\b.*/data/objects", main, re.MULTILINE)
        )


if __name__ == "__main__":
    unittest.main()
