"""Static and config-level tests for standalone object storage hardening and
gateway OTLP export configuration."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class StandaloneObjectStorageHardeningTests(unittest.TestCase):
    def test_minio_runs_unprivileged_and_loopback_only_in_standalone(self):
        # Bundled MinIO runs under its own unprivileged `objects` uid (18061),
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
        self.assertIn("--address 127.0.0.1:9007", section)
        self.assertNotIn("--address :9005", section)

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
            'find "$dir/objects" \\( ! -user objects -o ! -group objects \\) -exec chown -h objects:objects {} +',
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
        self.assertIn("chmod 0755 /usr/local/bin/minio", dockerfile)
        self.assertIn("chmod u-s,g-s /usr/local/bin/minio", dockerfile)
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


if __name__ == "__main__":
    unittest.main()
