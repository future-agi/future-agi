"""Static and config-level tests for standalone object storage hardening and
gateway OTLP export configuration, and the object store's start wrapper
(deploy/standalone/bin/objects-store) run against temp directories with stub
binaries."""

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
    " store (MinIO). Uploads stay unavailable until it is migrated: run"
    " deploy/standalone/migrate-object-store (INSTALLATION.md › Upgrading)."
    " Nothing under {root} was changed."
)
# Stand-ins for VersityGW and sleep: each records its argv (VersityGW its
# pid first) to the file named by an environment variable.
STUB_VERSITYGW = '#!/bin/sh\nprintf "%s\\n" "$$" "$@" > "$OBJECTS_STORE_TEST_EXEC"\n'
STUB_SLEEP = '#!/bin/sh\nprintf "%s\\n" "$@" > "$OBJECTS_STORE_TEST_SLEEP"\n'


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
            "find /data/objects \\( ! -user objects -o ! -group objects \\) -exec chown objects:objects {} +",
            start_script,
        )

    def test_standalone_nginx_proxies_9005_and_blocks_cve_2026_40344_headers(self):
        main_nginx = (ROOT / "deploy" / "standalone" / "nginx.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("include /etc/nginx/nginx-objects.conf;", main_nginx)
        nginx = (ROOT / "deploy" / "standalone" / "nginx-objects.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("listen 127.0.0.1:9005;", nginx)
        self.assertNotIn("listen 9005;", nginx)
        self.assertIn("allow 127.0.0.1;", nginx)
        self.assertIn("deny all;", nginx)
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


def tree_state(root: Path) -> list[tuple[str, int, int, bytes | None]]:
    """Every path under root (root included) with its mode, mtime and bytes."""
    state = []
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        content = None
        if path.is_file() and not path.is_symlink():
            content = path.read_bytes()
        state.append(
            (str(path.relative_to(root)), info.st_mode, info.st_mtime_ns, content)
        )
    return state


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class StandaloneObjectsStoreWrapperTests(unittest.TestCase):
    """deploy/standalone/bin/objects-store: VersityGW starts with supervisord's
    command line unchanged, except on a root that still holds MinIO data."""

    def run_wrapper(self, root: Path) -> tuple[subprocess.Popen, str, str, Path, Path]:
        """Runs the wrapper with supervisord's arguments, root last. Returns the
        process, its stdout and stderr, and the files the stubs record to."""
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
        for case in ("empty", "versitygw objects"):
            with self.subTest(case=case):
                root = self.make_root()
                if case != "empty":
                    (root / "bucket" / "a").mkdir(parents=True)
                    (root / "bucket" / "a" / "b.txt").write_bytes(b"object")
                before = tree_state(root)
                proc, stdout, stderr, exec_record, sleep_record = self.run_wrapper(root)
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

    def test_a_missing_command_line_is_a_usage_error(self):
        proc = subprocess.run(
            ["bash", str(OBJECTS_STORE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage: objects-store", proc.stderr)


if __name__ == "__main__":
    unittest.main()
