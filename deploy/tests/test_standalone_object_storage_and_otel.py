"""Static and config-level tests for standalone object storage hardening and
gateway OTLP export configuration, and the object store's start wrapper
(deploy/standalone/bin/objects-store) and bin/start's preparation of its
directories, run against temp directories with stub binaries."""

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
    "--versioning-dir",
    "/data/objects-versions",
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
# bin/start sourced (it returns before its main section), then the functions,
# then FI_OBJECTS_LEGACY_MINIO as a child process sees it.
START_PROBE = (
    'source "$1"; detect_legacy_minio "$2"; prepare_object_store_dirs "$2"; '
    'sh -c \'printf "%s\\n" "${FI_OBJECTS_LEGACY_MINIO-unset}"\''
)
HAND_OVER_PROBE = (
    'source "$1"; hand_over_data "$2" 10001 10001; '
    'sh -c \'printf "%s\\n" "${FI_OBJECTS_LEGACY_MINIO-unset}"\''
)




class StandaloneObjectStorageHardeningTests(unittest.TestCase):
    def test_object_storage_runs_unprivileged_and_loopback_only_in_standalone(self):
        # Bundled VersityGW runs under its own unprivileged `objects` uid (18061),
        # separate from the container's service user (uid 10001), with no
        # capabilities, while the baked non-root supervisord sets no user=.
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("groupadd --system --gid 18061 objects", dockerfile)
        self.assertIn("--uid 18061", dockerfile)
        self.assertIn(" objects", dockerfile)
        self.assertEqual(
            re.findall(r"^USER\s+(\S+)\s*$", dockerfile, re.MULTILINE)[-1], "root"
        )

        supervisord = (ROOT / "deploy" / "standalone" / "supervisord.conf").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"\[program:objects\](.*?)(?:\n\[|\Z)", supervisord, flags=re.DOTALL
        )
        self.assertIsNotNone(match, "[program:objects] section missing")
        section = match.group(1)
        self.assertNotIn("user=", section)
        self.assertIn("versitygw --port 127.0.0.1:9007", section)
        self.assertIn("--health /minio/health/live", section)
        self.assertNotIn("minio server", section)
        self.assertNotIn("MINIO_", section)

        start_script = (ROOT / "deploy" / "standalone" / "bin" / "start").read_text(
            encoding="utf-8"
        )
        self.assertIn("OBJECTS_UID=18061", start_script)
        self.assertIn(
            '--reuid="$OBJECTS_UID" --regid="$OBJECTS_GID" --clear-groups',
            start_script,
        )
        self.assertIn("env -i", start_script)
        self.assertIn(
            'find "$path" \\( ! -user objects -o ! -group objects \\) -exec chown -h objects:objects {} +',
            start_script,
        )
        # The isolated store runs the command line supervisord.conf names.
        command = section.split("command=", 1)[1].split("\n", 1)[0]
        self.assertIn(f"OBJECTS_COMMAND='{command}'", start_script)
        self.assertIn('"ROOT_ACCESS_KEY_ID=$OBJECTS_ACCESS_KEY"', start_script)
        self.assertNotIn("minio server", start_script)
        # The CORS origin reaches the store through env -i too, and neither
        # command line carries its value (supervisord.conf cannot expand it).
        self.assertIn('"VGW_CORS_ALLOW_ORIGIN=${VGW_CORS_ALLOW_ORIGIN:-}"', start_script)
        self.assertNotIn("cors", command.lower())
        self.assertIn(" --versioning-dir /data/objects-versions /data/objects", command)
        main = start_script.split('if [ "${BASH_SOURCE[0]}" != "$0" ]; then', 1)[1]
        self.assertLess(
            main.index("VGW_CORS_ALLOW_ORIGIN=$(object_store_cors_origin)"),
            main.index("\n        start_isolated_objects\n"),
        )
        self.assertIn("export VGW_CORS_ALLOW_ORIGIN\n", main)

    def test_standalone_nginx_proxies_9005_and_blocks_cve_2026_40344_headers(self):
        main_nginx = (ROOT / "deploy" / "standalone" / "nginx.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("include /etc/nginx/nginx-objects.conf;", main_nginx)
        nginx = (ROOT / "deploy" / "standalone" / "nginx-objects.conf").read_text(
            encoding="utf-8"
        )
        # The host port docker-compose.yml publishes reaches the container's
        # network address, not its loopback: a loopback-only listener breaks
        # every browser file link (DATA-E2E-003). Other containers are kept
        # out by the access list bin/start writes, included by exact path so
        # a missing list stops nginx instead of opening the port.
        self.assertIn("listen 9005;", nginx)
        self.assertNotIn("listen 127.0.0.1:9005;", nginx)
        location = nginx[nginx.index("location / {") :]
        self.assertLess(
            location.index("include /run/futureagi/objects-access.conf;"),
            location.index("proxy_pass"),
        )
        self.assertNotIn("objects-access*", nginx)
        self.assertIn("proxy_pass http://127.0.0.1:9007;", nginx)
        self.assertIn("STREAMING-UNSIGNED-PAYLOAD-TRAILER", nginx)
        self.assertIn("$http_x_amz_meta_snowball_auto_extract", nginx)
        self.assertIn("$arg_AWSAccessKeyId", nginx)
        self.assertIn("return 403;", nginx)

    def _objects_access(self, routes: str) -> list[str]:
        start = (ROOT / "deploy" / "standalone" / "bin" / "start").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "write_objects_access_conf /run/futureagi/objects-access.conf", start
        )
        match = re.search(
            r"^write_objects_access_conf\(\) \{\n.*?^\}\n",
            start,
            flags=re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(match, "write_objects_access_conf missing")
        with tempfile.TemporaryDirectory() as tmp:
            route_file = Path(tmp) / "route"
            route_file.write_text(routes, encoding="utf-8")
            out = Path(tmp) / "objects-access.conf"
            subprocess.run(
                [
                    "bash",
                    "-c",
                    match.group(0) + 'write_objects_access_conf "$1" "$2"',
                    "write",
                    str(out),
                    str(route_file),
                ],
                check=True,
            )
            return [
                line
                for line in out.read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#")
            ]

    def test_objects_access_denies_attached_networks_but_not_the_gateway(self):
        # A compose network 172.18.0.0/16 (gateway 172.18.0.1) plus a second
        # attached network 10.89.0.0/24, as /proc/net/route shows them.
        routes = (
            "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
            "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
            "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
            "eth1\t0000590A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
        )
        rules = self._objects_access(routes)
        self.assertEqual(rules[:3], ["allow 127.0.0.1;", "allow ::1;", "allow 172.18.0.1;"])
        self.assertEqual(
            sorted(rules[3:-1]), ["deny 10.89.0.0/24;", "deny 172.18.0.0/16;"]
        )
        self.assertEqual(rules[-1], "allow all;")

    def test_objects_access_is_loopback_only_without_an_attached_network(self):
        routes = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        self.assertEqual(
            self._objects_access(routes),
            ["allow 127.0.0.1;", "allow ::1;", "deny all;"],
        )

    def test_standalone_dockerfile_hardens_object_storage_binary_boundary(self):
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("ARG OBJECT_STORAGE_IMAGE=versity/versitygw:v1.12.0@sha256:", dockerfile)
        self.assertNotIn("ghcr.io/coollabsio/minio", dockerfile)
        self.assertNotIn("RELEASE.2025-10-15", dockerfile)
        self.assertNotIn("/usr/local/bin/minio", dockerfile)
        self.assertNotIn("MINIO_IMAGE", dockerfile)
        self.assertIn("chmod 0755 /usr/local/bin/versitygw", dockerfile)
        self.assertIn("chmod u-s,g-s /usr/local/bin/versitygw", dockerfile)
        self.assertIn(
            "install -d -m 0700 -o objects -g objects /data/objects /data/objects-meta"
            " /data/objects-versions",
            dockerfile,
        )
        self.assertIn("STORAGE_BACKEND=s3", dockerfile)

    def test_standalone_image_names_its_bundled_object_storage(self):
        # tfc/utils/storage_client.py writes the bucket policy in the form
        # VersityGW accepts only when the image says that is what it bundles.
        dockerfile = (ROOT / "deploy" / "standalone" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertRegex(dockerfile, r"(?m)^ENV STORAGE_BUNDLED_SERVER=versitygw$")
        self.assertIn(
            'ai.futureagi.object-storage.image="${OBJECT_STORAGE_IMAGE}"', dockerfile
        )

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
        # No user=: bin/start adds it in the legacy root mode, and runs this
        # command line itself as `objects` in the default non-root mode.
        self.assertNotIn("user", conf["program:objects"])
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
        # user cannot see inside a root-owned 0700 /data/objects (v1.67 and earlier).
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
    """deploy/standalone/bin/start: a fresh or VersityGW /data/objects gets the
    ownership and modes object storage needs, while one with MinIO's marker is
    left as it is and FI_OBJECTS_LEGACY_MINIO tells bin/objects-store."""

    def run_probe(
        self, probe: str, data: Path, objects_user: bool, real_find: bool, **env: str
    ) -> tuple[list[str], str]:
        """Runs probe on data with id, chown and chmod (and find unless
        real_find) replaced by stubs, env added to its environment. Returns the
        stubs' calls, one line each, and the FI_OBJECTS_LEGACY_MINIO value a
        child process sees."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stubs = work / "bin"
        stubs.mkdir()
        names = [("id", STUB_ID), ("chown", STUB_RECORD), ("chmod", STUB_RECORD)]
        if not real_find:
            names.append(("find", STUB_RECORD))
        for name, script in names:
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
        argv = ["bash", "-euo", "pipefail", "-c", probe, "test", str(START)]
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
            " -exec chown -h objects:objects {} +"
        )

    @staticmethod
    def names_objects(call: str, data: Path) -> bool:
        objects = str(data / "objects")
        return any(
            word == objects or word.startswith(objects + "/") for word in call.split()
        )

    def test_a_fresh_or_versitygw_tree_gets_objects_ownership_and_0700(self):
        for marker in (None, "versitygw"):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                calls, flag = self.run_probe(
                    START_PROBE, data, objects_user=True, real_find=False
                )
                self.assertEqual(
                    calls,
                    [
                        self.chown_tree(data / "objects"),
                        self.chown_tree(data / "objects-meta"),
                        self.chown_tree(data / "objects-versions"),
                        f"chmod 700 {data / 'objects'} {data / 'objects-meta'}"
                        f" {data / 'objects-versions'}",
                    ],
                )
                self.assertEqual(flag, "false\n")

    def test_a_stale_legacy_flag_is_overwritten_on_a_fresh_or_versitygw_tree(self):
        # A value left in the environment (set by hand, say) never keeps the
        # object store off for a tree without MinIO's marker.
        for marker in (None, "versitygw"):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                calls, flag = self.run_probe(
                    START_PROBE,
                    data,
                    objects_user=True,
                    real_find=False,
                    FI_OBJECTS_LEGACY_MINIO="true",
                )
                self.assertEqual(flag, "false\n")
                self.assertIn(self.chown_tree(data / "objects"), calls)

    def test_a_minio_tree_keeps_its_ownership_and_modes(self):
        for marker in ("dir", "file", "dangling"):
            with self.subTest(marker=marker):
                data = self.make_data(marker)
                before = tree_state(data / "objects")
                calls, flag = self.run_probe(
                    START_PROBE, data, objects_user=True, real_find=False
                )
                # /data/objects-meta and /data/objects-versions only:
                # nothing names /data/objects.
                self.assertEqual(
                    calls,
                    [
                        self.chown_tree(data / "objects-meta"),
                        self.chown_tree(data / "objects-versions"),
                        f"chmod 700 {data / 'objects-meta'} {data / 'objects-versions'}",
                    ],
                )
                self.assertEqual(flag, "true\n")
                self.assertEqual(tree_state(data / "objects"), before)

    def test_the_root_hand_over_leaves_a_minio_tree_alone(self):
        # hand_over_data: /data, the service dirs and /data/objects-meta are
        # handed over, /data/objects and everything under it are not named at
        # all. Without an `objects` user it walks /data with the real find.
        for objects_user in (True, False):
            with self.subTest(objects_user=objects_user):
                data = self.make_data("dir")
                before = tree_state(data / "objects")
                calls, flag = self.run_probe(
                    HAND_OVER_PROBE,
                    data,
                    objects_user=objects_user,
                    real_find=not objects_user,
                )
                self.assertEqual(flag, "true\n")
                self.assertEqual(
                    [c for c in calls if self.names_objects(c, data)], []
                )
                self.assertEqual(tree_state(data / "objects"), before)
                self.assertTrue((data / "objects-meta").is_dir())
                if objects_user:
                    self.assertIn(self.chown_tree(data / "objects-meta"), calls)

    def test_the_root_hand_over_gives_a_versitygw_tree_to_objects(self):
        data = self.make_data("versitygw")
        calls, flag = self.run_probe(
            HAND_OVER_PROBE, data, objects_user=True, real_find=False
        )
        self.assertEqual(flag, "false\n")
        self.assertIn(self.chown_tree(data / "objects"), calls)
        self.assertIn(self.chown_tree(data / "objects-meta"), calls)
        self.assertIn(self.chown_tree(data / "objects-versions"), calls)
        self.assertTrue((data / "objects-versions").is_dir())
        self.assertIn(
            f"chmod 700 {data / 'objects'} {data / 'objects-meta'}"
            f" {data / 'objects-versions'}",
            calls,
        )
        # Entries named objects* (the store's directories, and what the
        # migration keeps next to them) are never the service user's.
        (top,) = [c for c in calls if c.startswith(f"find {data} -maxdepth 1")]
        self.assertIn("! -name objects* ", top)

    def test_the_entrypoint_prepares_the_directories_only_through_the_functions(self):
        start = START.read_text(encoding="utf-8")
        main = start.split('if [ "${BASH_SOURCE[0]}" != "$0" ]; then', 1)[1]
        main = main[: main.index("exec supervisord")]
        self.assertEqual(main.count("prepare_object_store_dirs /data\n"), 1)
        self.assertEqual(main.count("detect_legacy_minio /data\n"), 2)
        # A one-off command (`docker compose run --rm app ...`) execs first.
        self.assertLess(
            main.index('exec "$@"'), main.index("prepare_object_store_dirs /data\n")
        )
        self.assertIsNone(
            re.search(r"^\s*(chown|find)\b.*/data/objects", main, re.MULTILINE)
        )


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class StandaloneObjectStoreCorsOriginTests(unittest.TestCase):
    """deploy/standalone/bin/start's object_store_cors_origin: the one origin
    the bundled object store allows (VGW_CORS_ALLOW_ORIGIN), the UI's."""

    def origin(self, **env: str) -> str:
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", 'source "$1"; object_store_cors_origin', "test", str(START)],
            env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", **env},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_the_ui_port_on_localhost_by_default(self):
        self.assertEqual(self.origin(), "http://localhost:3000\n")
        self.assertEqual(self.origin(FRONTEND_PORT="3100"), "http://localhost:3100\n")

    def test_frontend_url_then_app_url_cut_to_an_origin(self):
        cases = (
            ({"FRONTEND_URL": "https://ui.example.com/", "APP_URL": "http://other:1"}, "https://ui.example.com"),
            ({"APP_URL": "http://localhost:3100"}, "http://localhost:3100"),
            ({"FRONTEND_URL": "", "APP_URL": "https://App.Example.com:8443/path?q=1"}, "https://app.example.com:8443"),
            ({"APP_URL": "http://ui.example.com:80/"}, "http://ui.example.com"),
            ({"APP_URL": "https://ui.example.com:443"}, "https://ui.example.com"),
            # docker-compose.yml's default: no scheme.
            ({"APP_URL": "localhost:3100"}, "http://localhost:3100"),
            ({"APP_URL": "ui.example.com/app"}, "http://ui.example.com"),
        )
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(self.origin(FRONTEND_PORT="3100", **env), expected + "\n")

    def test_never_a_wildcard_or_a_value_that_is_not_an_origin(self):
        for value in ("*", "ftp://ui.example.com", "http://*", "javascript:alert(1)", "http://"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.origin(FRONTEND_URL=value, APP_URL=value, FRONTEND_PORT="3100"),
                    "http://localhost:3100\n",
                )


if __name__ == "__main__":
    unittest.main()
