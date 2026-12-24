"""Verification tests for OME-2644 Omega self-host overlays and runtime config."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[2]

# What the overlays refuse to start without: the gateway reads its keys and
# policy from files on a read-only root.
REQUIRED_OVERLAY_ENV = {
    "OMEGA_ASSERTION_JWKS_FILE": "/srv/omega/jwks.json",
    "OMEGA_HOST_EVENTS_SECRETS_FILE": "/srv/omega/host-events-secrets.json",
    "OMEGA_GATEWAY_ROUTE_POLICY_FILE": "/srv/omega/route-policy.json",
}
# No image is published, so OMEGA_GATEWAY_IMAGE is optional: unset, Compose
# builds the gateway from services/omega-gateway.
OVERLAY_ENV = {
    "OMEGA_GATEWAY_IMAGE": "registry.example/omega-gateway:test",
    "OMEGA_CONSOLE_STATIC_DIR": "/srv/omega/console",
    **REQUIRED_OVERLAY_ENV,
}
LOCAL_GATEWAY_IMAGE = "futureagi/omega-gateway:local"
LOCAL_CONSOLE_BUNDLE_IMAGE = "futureagi/omega-console-static:local"
LOCAL_OMEGA_EE_IMAGE = "futureagi/omega-ee:local"
OVERLAY_FILES = (
    ["docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"],
    ["docker-compose.distributed.yml", "deploy/docker-compose.omega.distributed.yml"],
)


def _compose_run(
    files: list[str], *extra_args: str, env: dict | None = None
) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose"]
    for f in files:
        cmd.extend(["-f", str(ROOT / f)])
    cmd.extend(extra_args)
    cmd.extend(["config", "--format", "json"])
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in OVERLAY_ENV
        and k
        not in {
            "COMPOSE_PROFILES",
            "OMEGA_CONSOLE_STATIC_IMAGE",
            "OMEGA_EE_IMAGE",
            "OMEGA_REMOTE_BASE_URL",
            "OMEGA_EE_INTERNAL_URL",
        }
    }
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**base_env, "COMPOSE_PROFILES": "", **(env or {})},
    )


def _compose_config(
    files: list[str], *extra_args: str, env: dict | None = None
) -> dict:
    proc = _compose_run(files, *extra_args, env=env)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


def _nginx_image() -> str:
    dockerfile = (ROOT / "frontend/Dockerfile").read_text(encoding="utf-8")
    return re.search(r"^ARG NGINX_IMAGE=(\S+)$", dockerfile, re.MULTILINE).group(1)


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(["docker", "info"], capture_output=True, check=False).returncode
        == 0
    )


def _start_fn_source() -> str:
    """bin/start's Omega helpers, from validate_omega_upstream to write_omega_nginx_conf."""
    lines = (
        (ROOT / "deploy/standalone/bin/start").read_text(encoding="utf-8").splitlines()
    )
    start_idx = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("validate_omega_upstream()")
    )
    end_idx = (
        next(
            i
            for i in range(start_idx, len(lines))
            if lines[i].strip().startswith("chmod 0644")
        )
        + 2
    )
    return "\n".join(lines[start_idx:end_idx]) + "\n"


class OmegaSelfhostComposeTests(unittest.TestCase):
    def test_standalone_base_passes_runtime_env_and_overlay_adds_omega_gateway(
        self,
    ) -> None:
        base_cfg = _compose_config(["docker-compose.yml"])
        self.assertNotIn("omega-gateway", base_cfg["services"])
        app_env = base_cfg["services"]["app"]["environment"]
        for key in (
            "VITE_OMEGA_CONSOLE",
            "VITE_OMEGA_CONSOLE_URL",
            "OMEGA_GATEWAY_UPSTREAM",
            "OMEGA_CONSOLE_UPSTREAM",
        ):
            self.assertIn(key, app_env)

        omega_cfg = _compose_config(
            ["docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"],
            "--profile",
            "omega",
            env=OVERLAY_ENV,
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        gw = omega_cfg["services"]["omega-gateway"]
        self.assertEqual(gw["profiles"], ["omega"])
        self.assertEqual(gw["image"], OVERLAY_ENV["OMEGA_GATEWAY_IMAGE"])
        self._assert_gateway_files_mounted(gw)
        self.assertEqual(
            omega_cfg["services"]["app"]["environment"]["OMEGA_GATEWAY_UPSTREAM"],
            "http://omega-gateway:8088",
        )
        self.assertEqual(
            omega_cfg["services"]["app"]["environment"]["OMEGA_CONSOLE_UPSTREAM"],
            "http://omega-gateway:8089",
        )
        self.assertEqual(gw["environment"]["OMEGA_GATEWAY_BASE_PATH"], "/omega/api")

    def test_distributed_base_passes_runtime_env_and_overlay_adds_omega_gateway(
        self,
    ) -> None:
        base_cfg = _compose_config(["docker-compose.distributed.yml"])
        self.assertNotIn("omega-gateway", base_cfg["services"])
        fe_env = base_cfg["services"]["frontend"]["environment"]
        for key in (
            "VITE_OMEGA_CONSOLE",
            "VITE_OMEGA_CONSOLE_URL",
            "OMEGA_GATEWAY_UPSTREAM",
            "OMEGA_CONSOLE_UPSTREAM",
        ):
            self.assertIn(key, fe_env)

        omega_cfg = _compose_config(
            [
                "docker-compose.distributed.yml",
                "deploy/docker-compose.omega.distributed.yml",
            ],
            "--profile",
            "omega",
            env=OVERLAY_ENV,
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        self._assert_gateway_files_mounted(omega_cfg["services"]["omega-gateway"])
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_GATEWAY_UPSTREAM"],
            "http://omega-gateway:8088",
        )
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_CONSOLE_UPSTREAM"],
            "http://omega-gateway:8089",
        )

    def _assert_gateway_files_mounted(
        self, gw: dict, *, console_source: str = OVERLAY_ENV["OMEGA_CONSOLE_STATIC_DIR"]
    ) -> None:
        self.assertTrue(gw["read_only"])
        mounts = {v["target"]: v for v in gw["volumes"]}
        for target, env_name in (
            ("/etc/omega-gateway/jwks.json", "OMEGA_ASSERTION_JWKS_FILE"),
            (
                "/etc/omega-gateway/host-events-secrets.json",
                "OMEGA_HOST_EVENTS_SECRETS_FILE",
            ),
            ("/etc/omega-gateway/route-policy.json", "OMEGA_GATEWAY_ROUTE_POLICY_FILE"),
        ):
            self.assertIn(target, mounts)
            self.assertEqual(mounts[target]["source"], OVERLAY_ENV[env_name])
            self.assertTrue(mounts[target]["read_only"])
            self.assertEqual(gw["environment"][env_name], target)
        self.assertIn("/srv/omega-console", mounts)
        self.assertEqual(mounts["/srv/omega-console"]["source"], console_source)
        self.assertTrue(mounts["/srv/omega-console"]["read_only"])
        self.assertEqual(
            gw["environment"]["OMEGA_CONSOLE_STATIC_DIR"], "/srv/omega-console"
        )

    def test_overlays_refuse_to_start_without_key_files(self) -> None:
        for files in OVERLAY_FILES:
            for missing in REQUIRED_OVERLAY_ENV:
                env = {k: v for k, v in OVERLAY_ENV.items() if k != missing}
                proc = _compose_run(files, "--profile", "omega", env=env)
                self.assertNotEqual(proc.returncode, 0, (files, missing))
                self.assertIn(missing, proc.stderr)
                # No unpublished image is pulled by default.
                self.assertNotIn("futureagi/omega-gateway:latest", proc.stdout)

    def test_overlays_build_the_gateway_from_source_without_an_image_and_define_healthcheck(
        self,
    ) -> None:
        context = ROOT / "services/omega-gateway"
        self.assertTrue((context / "Dockerfile").is_file())
        for files in OVERLAY_FILES:
            cfg = _compose_config(files, "--profile", "omega", env=REQUIRED_OVERLAY_ENV)
            gw = cfg["services"]["omega-gateway"]
            self.assertEqual(gw["image"], LOCAL_GATEWAY_IMAGE, files)
            self.assertEqual(Path(gw["build"]["context"]), context, files)
            self.assertEqual(gw["build"].get("dockerfile", "Dockerfile"), "Dockerfile")
            self.assertIn("healthcheck", gw, files)
            hc_cmd = " ".join(str(x) for x in gw["healthcheck"].get("test", []))
            self.assertIn("http://127.0.0.1:8088/healthz", hc_cmd, files)
            self.assertNotIn("futureagi/omega-gateway:latest", json.dumps(cfg))
            self._assert_gateway_files_mounted(
                gw, console_source="omega_console_static"
            )

            # A set OMEGA_GATEWAY_IMAGE still wins over the local tag.
            cfg = _compose_config(files, "--profile", "omega", env=OVERLAY_ENV)
            self.assertEqual(
                cfg["services"]["omega-gateway"]["image"],
                OVERLAY_ENV["OMEGA_GATEWAY_IMAGE"],
            )

    def test_overlays_default_console_to_bundle_volume_without_host_dir(self) -> None:
        bundle_image = "registry.example/omega-console-static:1.2.3"
        for files in OVERLAY_FILES:
            # Without the opt-in bundle profile, neither bundle service renders.
            omega_only = _compose_config(
                files,
                "--profile",
                "omega",
                env=REQUIRED_OVERLAY_ENV,
            )
            self.assertNotIn("omega-console-bundle", omega_only["services"], files)
            self.assertNotIn("omega-console-volume-init", omega_only["services"], files)

            default_cfg = _compose_config(
                files,
                "--profile",
                "omega",
                "--profile",
                "omega-console-bundle",
                env=REQUIRED_OVERLAY_ENV,
            )
            self.assertEqual(
                default_cfg["services"]["omega-console-bundle"]["image"],
                LOCAL_CONSOLE_BUNDLE_IMAGE,
            )
            self.assertNotIn(
                "us-central1-docker.pkg.dev/futureagiprimary/omega-ee/omega-console-static:1.0.0",
                json.dumps(default_cfg),
            )
            self.assertNotIn(
                "futureagi/omega-console-static:latest", json.dumps(default_cfg)
            )

            cfg = _compose_config(
                files,
                "--profile",
                "omega",
                "--profile",
                "omega-console-bundle",
                env={
                    **REQUIRED_OVERLAY_ENV,
                    "OMEGA_CONSOLE_STATIC_IMAGE": bundle_image,
                },
            )
            self.assertIn("omega-console-volume-init", cfg["services"], files)
            vol_init = cfg["services"]["omega-console-volume-init"]
            self.assertEqual(vol_init["image"], "alpine:3.21")
            self.assertEqual(vol_init["profiles"], ["omega-console-bundle"])
            self.assertEqual(vol_init["user"], "0:0")
            self.assertTrue(vol_init["read_only"])
            self.assertEqual(vol_init["cap_drop"], ["ALL"])
            self.assertEqual(
                set(vol_init["cap_add"]), {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
            )
            self.assertIn("no-new-privileges:true", vol_init["security_opt"])
            self.assertEqual(vol_init["restart"], "no")
            vol_init_mounts = {v["target"]: v for v in vol_init["volumes"]}
            self.assertEqual(vol_init_mounts["/out"]["source"], "omega_console_static")

            self.assertIn("omega-console-bundle", cfg["services"], files)
            bundle = cfg["services"]["omega-console-bundle"]
            self.assertEqual(bundle["image"], bundle_image)
            self.assertEqual(bundle["profiles"], ["omega-console-bundle"])
            self.assertTrue(bundle["read_only"])
            self.assertEqual(bundle["cap_drop"], ["ALL"])
            self.assertEqual(bundle["restart"], "no")
            self.assertEqual(
                bundle["depends_on"]["omega-console-volume-init"]["condition"],
                "service_completed_successfully",
            )
            bundle_mounts = {v["target"]: v for v in bundle["volumes"]}
            self.assertEqual(bundle_mounts["/out"]["source"], "omega_console_static")

            gw = cfg["services"]["omega-gateway"]
            self._assert_gateway_files_mounted(
                gw, console_source="omega_console_static"
            )
            self.assertEqual(
                gw["depends_on"]["omega-console-bundle"]["condition"],
                "service_completed_successfully",
            )
            self.assertFalse(gw["depends_on"]["omega-console-bundle"]["required"])

    def test_frontend_entrypoint_injects_vite_omega_console_and_valid_nginx_omega_conf(
        self,
    ) -> None:
        entrypoint = ROOT / "frontend/docker-entrypoint.sh"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.js"
            env_off = {
                "PATH": os.environ["PATH"],
                "CONFIG_PATH": str(cfg_path),
                "VITE_OMEGA_CONSOLE": "true",
                "VITE_OMEGA_CONSOLE_URL": "https://console.example.com",
            }
            subprocess.run(["sh", str(entrypoint), "true"], env=env_off, check=True)
            js_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn('VITE_OMEGA_CONSOLE: "true"', js_text)
            self.assertIn(
                'VITE_OMEGA_CONSOLE_URL: "https://console.example.com"', js_text
            )
            omega_conf = Path("/tmp/futureagi-nginx/omega.conf").read_text(
                encoding="utf-8"
            )
            self.assertEqual(omega_conf.count("{"), omega_conf.count("}"))
            self.assertIn("location = /omega/api/healthz", omega_conf)
            self.assertIn("return 200 '{\"live\":false}';", omega_conf)
            # No Console upstream: /omega/console/ is an honest 404, never the
            # UI's own index.html (the frame's probe then shows its setup panel).
            self.assertIn(
                'return 404 \'{"error":"omega_console_not_configured"}\';',
                omega_conf,
            )

            env_on = {
                **env_off,
                "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
            }
            subprocess.run(["sh", str(entrypoint), "true"], env=env_on, check=True)
            omega_conf_on = Path("/tmp/futureagi-nginx/omega.conf").read_text(
                encoding="utf-8"
            )
            self.assertEqual(omega_conf_on.count("{"), omega_conf_on.count("}"))
            # A service name is resolved per request, never at nginx start.
            self.assertIn(
                "set $omega_api_upstream http://omega-gateway:8088;", omega_conf_on
            )
            self.assertIn("proxy_pass $omega_api_upstream;", omega_conf_on)
            self.assertIn(
                "set $omega_console_upstream http://omega-gateway:8089;", omega_conf_on
            )
            # The gateway's Console listener serves only /omega/console/...:
            # the prefix is passed through, never rewritten away.
            self.assertNotRegex(omega_conf_on, r"(?m)^\s*rewrite\s")
            self.assertIn("proxy_hide_header X-Content-Type-Options;", omega_conf_on)
            self.assertIn(
                'add_header X-Content-Type-Options "nosniff" always;', omega_conf_on
            )
            self.assertIn("proxy_pass $omega_console_upstream;", omega_conf_on)
            self.assertNotIn("omega_console_not_configured", omega_conf_on)
            self.assertNotIn("proxy_pass http://omega-gateway", omega_conf_on)

            # A path in the upstream is refused: a variable proxy_pass would
            # send every request to that one path.
            bad = subprocess.run(
                ["sh", str(entrypoint), "true"],
                check=False,
                env={
                    **env_off,
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088/api",
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("with no path", bad.stderr)

    def test_frontend_entrypoint_toggles_vite_omega_console_at_runtime(self) -> None:
        entrypoint = ROOT / "frontend/docker-entrypoint.sh"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.js"
            for mode in ("", "true", "false"):
                for config_only in ("false", "true"):
                    env = {
                        "PATH": os.environ["PATH"],
                        "CONFIG_PATH": str(cfg_path),
                        "FRONTEND_CONFIG_ONLY": config_only,
                        "VITE_OMEGA_CONSOLE": mode,
                    }
                    subprocess.run(["sh", str(entrypoint), "true"], env=env, check=True)
                    js_text = cfg_path.read_text(encoding="utf-8")
                    self.assertIn(f'VITE_OMEGA_CONSOLE: "{mode}"', js_text)

    def test_standalone_start_writes_balanced_omega_nginx_conf(self) -> None:
        fn_src = _start_fn_source()
        with tempfile.TemporaryDirectory() as tmp:
            fn_file = Path(tmp) / "fn.sh"
            fn_file.write_text(fn_src, encoding="utf-8")
            out_off = Path(tmp) / "off.conf"
            subprocess.run(
                [
                    "bash",
                    "-c",
                    f"set -euo pipefail; fail() {{ exit 1; }}; source '{fn_file}'; write_omega_nginx_conf '{out_off}'",
                ],
                check=True,
                env={"PATH": os.environ["PATH"]},
            )
            off_txt = out_off.read_text(encoding="utf-8")
            self.assertEqual(off_txt.count("{"), off_txt.count("}"))
            self.assertIn("return 200 '{\"live\":false}';", off_txt)
            self.assertIn(
                'return 404 \'{"error":"omega_console_not_configured"}\';', off_txt
            )

            out_on = Path(tmp) / "on.conf"
            subprocess.run(
                [
                    "bash",
                    "-c",
                    f"set -euo pipefail; fail() {{ exit 1; }}; source '{fn_file}'; write_omega_nginx_conf '{out_on}'",
                ],
                check=True,
                env={
                    "PATH": os.environ["PATH"],
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                    "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
                },
            )
            on_txt = out_on.read_text(encoding="utf-8")
            self.assertEqual(on_txt.count("{"), on_txt.count("}"))
            self.assertIn("set $omega_api_upstream http://omega-gateway:8088;", on_txt)
            self.assertIn("proxy_pass $omega_api_upstream;", on_txt)
            self.assertNotRegex(on_txt, r"(?m)^\s*rewrite\s")
            self.assertIn("proxy_hide_header X-Content-Type-Options;", on_txt)
            self.assertIn('add_header X-Content-Type-Options "nosniff" always;', on_txt)
            self.assertIn("proxy_pass $omega_console_upstream;", on_txt)
            self.assertNotIn("omega_console_not_configured", on_txt)
            self.assertNotIn("proxy_pass http://omega-gateway", on_txt)


@unittest.skipUnless(_docker_ready(), "needs Docker")
class OmegaUpstreamUnresolvableTests(unittest.TestCase):
    """nginx must start when the Omega upstream host does not resolve.

    COMPOSE_PROFILES=omega without the overlay (or the overlay without
    --profile omega) points nginx at a host that does not exist. A static
    proxy_pass then fails with "host not found in upstream" and takes the
    whole UI down; the routes must answer 502 on /omega/* instead.
    """

    UPSTREAMS: ClassVar[dict[str, str]] = {
        "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway.invalid:8088",
        "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway.invalid:8089",
    }
    PROBE = (
        "nginx -t\n"
        "mkdir -p /usr/share/nginx/html && echo ok > /usr/share/nginx/html/index.html\n"
        "nginx\n"
        "sleep 1\n"
        # The frontend entrypoint's default listener (nginx runs as uid 101).
        "wget -qO- http://127.0.0.1:8080/ | grep -qx ok\n"
        "echo ROOT_OK\n"
        "if wget -qO- http://127.0.0.1:8080/omega/api/healthz; then exit 3; fi\n"
        "echo OMEGA_FAILS_OPEN\n"
    )

    def _run(
        self, script: str, mounts: list[str], env: dict
    ) -> subprocess.CompletedProcess:
        cmd = ["docker", "run", "--rm", "--entrypoint", "sh"]
        for m in mounts:
            cmd += ["-v", m]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [_nginx_image(), "-ec", script]
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, check=False
        )

    def test_frontend_nginx_starts_and_serves_the_ui(self) -> None:
        script = (
            "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
            "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
            "sh /src/docker-entrypoint.sh true\n"
            "grep -q 'proxy_pass $omega_api_upstream;' /tmp/futureagi-nginx/omega.conf\n"
            + self.PROBE
        )
        proc = self._run(
            script,
            [f"{ROOT / 'frontend'}:/src:ro"],
            {**self.UPSTREAMS, "CONFIG_PATH": "/tmp/config.js"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROOT_OK", proc.stdout)
        self.assertIn("OMEGA_FAILS_OPEN", proc.stdout)

    def test_frontend_nginx_proxies_to_a_running_gateway(self) -> None:
        """Service name resolved per request; the Console prefix is kept."""
        suffix = uuid.uuid4().hex[:10]
        network, gateway = f"qa-omega-net-{suffix}", f"qa-omega-gw-{suffix}"
        echo = (
            "server { listen 8088; listen 8089; location / { default_type text/plain; "
            'return 200 "port=$server_port uri=$request_uri\\n"; } }'
        )
        subprocess.run(
            ["docker", "network", "create", network], check=True, capture_output=True
        )
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    gateway,
                    "--network",
                    network,
                    "--network-alias",
                    "omega-gateway",
                    "--entrypoint",
                    "sh",
                    _nginx_image(),
                    "-c",
                    f"echo '{echo}' > /etc/nginx/conf.d/default.conf && exec nginx -g 'daemon off;'",
                ],
                check=True,
                capture_output=True,
            )
            script = (
                "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
                "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
                "sh /src/docker-entrypoint.sh true\n"
                "nginx\n"
                "for i in 1 2 3 4 5 6 7 8 9 10; do "
                "wget -qO- 'http://127.0.0.1:8080/omega/api/healthz?a=1' && break; sleep 1; done\n"
                "wget -qO- 'http://127.0.0.1:8080/omega/console/assets/x.js?v=2'\n"
            )
            cmd = [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "sh",
                "-v",
                f"{ROOT / 'frontend'}:/src:ro",
                "-e",
                "OMEGA_GATEWAY_UPSTREAM=http://omega-gateway:8088",
                "-e",
                "OMEGA_CONSOLE_UPSTREAM=http://omega-gateway:8089/",
                "-e",
                "CONFIG_PATH=/tmp/config.js",
                _nginx_image(),
                "-ec",
                script,
            ]
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180, check=False
            )
        finally:
            subprocess.run(
                ["docker", "rm", "-f", gateway], capture_output=True, check=False
            )
            subprocess.run(
                ["docker", "network", "rm", network], capture_output=True, check=False
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("port=8088 uri=/omega/api/healthz?a=1", proc.stdout)
        self.assertIn("port=8089 uri=/omega/console/assets/x.js?v=2", proc.stdout)

    def test_standalone_omega_routes_pass_nginx_t(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "fn.sh").write_text(_start_fn_source(), encoding="utf-8")
            Path(tmp, "server.conf").write_text(
                "server {\n"
                "    listen 8080;\n"
                "    include /etc/nginx/security-headers.conf;\n"
                "    include /run/futureagi/omega-routes*.conf;\n"
                "    location / { root /usr/share/nginx/html; }\n"
                "}\n",
                encoding="utf-8",
            )
            script = (
                "apk add --no-cache bash >/dev/null 2>&1 || true\n"
                "command -v bash >/dev/null || { echo NO_BASH; exit 0; }\n"
                "cp /t/server.conf /etc/nginx/conf.d/default.conf\n"
                "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
                "mkdir -p /run/futureagi\n"
                'bash -c \'set -euo pipefail; fail() { echo "$*" >&2; exit 1; }; '
                "source /t/fn.sh; write_omega_nginx_conf /run/futureagi/omega-routes.conf'\n"
                "grep -q 'proxy_pass $omega_api_upstream;' /run/futureagi/omega-routes.conf\n"
                + self.PROBE
            )
            proc = self._run(
                script,
                [f"{tmp}:/t:ro", f"{ROOT / 'frontend'}:/src:ro"],
                self.UPSTREAMS,
            )
        if "NO_BASH" in proc.stdout:
            self.skipTest("bash is not installable in the nginx image here")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROOT_OK", proc.stdout)
        self.assertIn("OMEGA_FAILS_OPEN", proc.stdout)


def _gateway_image() -> str:
    dockerfile = (ROOT / "services/omega-gateway/Dockerfile").read_text(
        encoding="utf-8"
    )
    return re.search(r"^FROM (\S+)$", dockerfile, re.MULTILINE).group(1)


# A flat Vite dist-embed build of the Console (OMEGA_CONSOLE_BASE=/omega/console/):
# console.html is the entry, the hashed assets sit under assets/.
CONSOLE_ENTRY = (
    "<!doctype html><title>Embedded Console</title>"
    "<script type=module src=/omega/console/assets/entry-Ab12Cd34.js></script>"
)
CONSOLE_ASSET = "console.log('embed')"
JWKS_SCRIPT = (
    "const c = require('crypto');"
    "const { publicKey } = c.generateKeyPairSync('rsa', { modulusLength: 2048 });"
    "require('fs').writeFileSync('/tmp/jwks.json', JSON.stringify({ keys: [{"
    " ...publicKey.export({ format: 'jwk' }), kid: 'smoke', alg: 'RS256', use: 'sig' }] }));"
)


@unittest.skipUnless(_docker_ready(), "needs Docker")
class OmegaConsoleThroughUiNginxTests(unittest.TestCase):
    """The embedded Console loads through the UI's nginx on the documented overlay.

    FA frames /omega/console/?embed=1 by default. With the standalone overlay the
    UI's nginx proxies that path to the gateway's real Console listener, which
    serves files only under /omega/console/ and sends a CSP whose frame-ancestors
    names the UI origin. The document and one hashed asset must answer 200, and
    the UI's own X-Frame-Options DENY / frame-ancestors 'none' must not be added
    to them (the browser would refuse to frame the Console).
    """

    def _docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=check, timeout=300
        )

    def test_unconfigured_console_path_is_a_404_not_the_ui(self) -> None:
        script = (
            "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
            "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
            "sh /src/docker-entrypoint.sh true\n"
            "mkdir -p /usr/share/nginx/html && echo ok > /usr/share/nginx/html/index.html\n"
            "nginx\n"
            "sleep 1\n"
            "wget -qO- http://127.0.0.1:8080/ | grep -qx ok\n"
            "echo ROOT_OK\n"
            "wget -S -O /tmp/body 'http://127.0.0.1:8080/omega/console/?embed=1' 2>&1 || true\n"
            "cat /tmp/body 2>/dev/null || true\n"
        )
        proc = self._docker(
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            "-v",
            f"{ROOT / 'frontend'}:/src:ro",
            "-e",
            "CONFIG_PATH=/tmp/config.js",
            _nginx_image(),
            "-ec",
            script,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROOT_OK", proc.stdout)
        self.assertIn("404 Not Found", proc.stdout)
        self.assertNotIn("HTTP/1.1 200", proc.stdout)

    def test_console_document_and_asset_load_from_the_gateway_listener(self) -> None:
        overlay = _compose_config(
            ["docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"],
            "--profile",
            "omega",
            env=OVERLAY_ENV,
        )
        app_env = overlay["services"]["app"]["environment"]
        gw_env = dict(overlay["services"]["omega-gateway"]["environment"])
        # The overlay's own values, with the mounted files pointed at this test's.
        gw_env.pop("OMEGA_HOST_EVENTS_SECRETS_FILE", None)
        gw_env["OMEGA_ASSERTION_JWKS_FILE"] = "/tmp/jwks.json"
        gw_env["OMEGA_GATEWAY_ROUTE_POLICY_FILE"] = "/policy/route-policy.json"
        frame_ancestor = (
            gw_env.get("OMEGA_CONSOLE_FRAME_ANCESTORS")
            or gw_env["OMEGA_ALLOWED_ORIGINS"]
        )
        suffix = uuid.uuid4().hex[:10]
        network, gateway = f"omega-console-net-{suffix}", f"omega-console-gw-{suffix}"
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp, "console")
            (build / "assets").mkdir(parents=True)
            (build / "console.html").write_text(CONSOLE_ENTRY, encoding="utf-8")
            (build / "assets" / "entry-Ab12Cd34.js").write_text(
                CONSOLE_ASSET, encoding="utf-8"
            )
            os.chmod(tmp, 0o755)
            self._docker("network", "create", network)
            try:
                run = ["run", "-d", "--rm", "--name", gateway, "--network", network]
                run += ["--network-alias", "omega-gateway", "-w", "/gw"]
                run += ["-v", f"{ROOT / 'services/omega-gateway'}:/gw:ro"]
                run += ["-v", f"{build}:{gw_env['OMEGA_CONSOLE_STATIC_DIR']}:ro"]
                run += [
                    "-v",
                    f"{ROOT / 'services/omega-gateway/config'}:/policy-src:ro",
                ]
                for k, v in gw_env.items():
                    run += ["-e", f"{k}={v}"]
                run += [
                    "--entrypoint",
                    "sh",
                    _gateway_image(),
                    "-ec",
                    (
                        "mkdir -p /policy && cp /policy-src/selfhost-route-policy.json"
                        " /policy/route-policy.json\n"
                        f'node -e "{JWKS_SCRIPT}"\n'
                        "exec node src/server.mjs\n"
                    ),
                ]
                self._docker(*run)
                script = (
                    "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
                    "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
                    "sh /src/docker-entrypoint.sh true\n"
                    "nginx\n"
                    "for i in $(seq 1 30); do "
                    "wget -q -O /dev/null 'http://127.0.0.1:8080/omega/console/assets/entry-Ab12Cd34.js'"
                    " && break; sleep 1; done\n"
                    "echo '== document'\n"
                    "wget -S -O /tmp/doc --header 'Accept: text/html'"
                    " 'http://127.0.0.1:8080/omega/console/?embed=1' 2>&1 || true\n"
                    "cat /tmp/doc 2>/dev/null || true; echo\n"
                    "echo '== asset'\n"
                    "wget -S -O /tmp/asset"
                    " 'http://127.0.0.1:8080/omega/console/assets/entry-Ab12Cd34.js' 2>&1 || true\n"
                    "cat /tmp/asset 2>/dev/null || true; echo\n"
                )
                cmd = ["run", "--rm", "--network", network, "--entrypoint", "sh"]
                cmd += ["-v", f"{ROOT / 'frontend'}:/src:ro"]
                cmd += ["-e", "CONFIG_PATH=/tmp/config.js"]
                for k in ("OMEGA_GATEWAY_UPSTREAM", "OMEGA_CONSOLE_UPSTREAM"):
                    cmd += ["-e", f"{k}={app_env[k]}"]
                cmd += [_nginx_image(), "-ec", script]
                proc = self._docker(*cmd, check=False)
                logs = self._docker("logs", gateway, check=False)
            finally:
                self._docker("rm", "-f", gateway, check=False)
                self._docker("network", "rm", network, check=False)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out + logs.stdout + logs.stderr)
        document, _, asset = out.partition("== asset")
        self.assertIn("HTTP/1.1 200", document, out + logs.stdout + logs.stderr)
        self.assertIn("<title>Embedded Console</title>", document)
        self.assertIn(f"frame-ancestors {frame_ancestor}", document)
        self.assertNotIn("frame-ancestors 'none'", document)
        self.assertNotIn("x-frame-options", document.lower())
        self.assertIn("HTTP/1.1 200", asset, out)
        self.assertIn(CONSOLE_ASSET, asset)

    def _build_mock_console_bundle_image(
        self, tag: str, *, html: str, asset_name: str, asset_body: str
    ) -> None:
        """Build a non-root console-static bundle image matching omega-ee."""
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            (dist / "assets").mkdir(parents=True)
            (dist / "console.html").write_text(html, encoding="utf-8")
            (dist / "assets" / asset_name).write_text(asset_body, encoding="utf-8")
            entrypoint_cmd = (
                'src="${OMEGA_CONSOLE_SOURCE_DIR:-/srv/omega-console}"; '
                'target="${OMEGA_CONSOLE_TARGET_DIR:-/out}"; '
                'mkdir -p "$target"; '
                'find "$target" -mindepth 1 -maxdepth 1 -exec rm -rf {} +; '
                'cp -R "$src/." "$target/"'
            )
            entrypoint_json = json.dumps(["sh", "-eu", "-c", entrypoint_cmd])
            (Path(tmp) / "Dockerfile").write_text(
                f"FROM {_gateway_image()}\n"
                "RUN mkdir -p /srv/omega-console\n"
                "COPY --chown=root:root dist/ /srv/omega-console/\n"
                "RUN cp /srv/omega-console/console.html /srv/omega-console/index.html"
                " && chmod -R a+rX,go-w /srv/omega-console\n"
                "USER node\n"
                f"ENTRYPOINT {entrypoint_json}\n",
                encoding="utf-8",
            )
            self._docker("build", "-q", "-t", tag, tmp)

    def test_console_bundle_populates_fresh_named_volume_and_gateway_serves_it(
        self,
    ) -> None:
        """Fresh named omega_console_static volumes unpack cleanly and serve from gateway."""
        suffix = uuid.uuid4().hex[:10]
        img_v1 = f"omega-console-bundle-smoke-v1:{suffix}"
        img_v2 = f"omega-console-bundle-smoke-v2:{suffix}"
        v2_asset = "entry-Vv22Ww33.js"
        v2_body = "console.log('embed-v2')"
        v2_entry = (
            "<!doctype html><title>Embedded Console v2</title>"
            f"<script type=module src=/omega/console/assets/{v2_asset}></script>"
        )
        projects: list[tuple[str, list[str]]] = [
            (f"omega-bundle-sa-{suffix}", OVERLAY_FILES[0]),
            (f"omega-bundle-dist-{suffix}", OVERLAY_FILES[1]),
        ]
        network = f"omega-bundle-net-{suffix}"
        gateway = f"omega-bundle-gw-{suffix}"
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in OVERLAY_ENV
            and k not in {"COMPOSE_PROFILES", "OMEGA_CONSOLE_STATIC_IMAGE"}
        }

        def compose_up(project: str, files: list[str], image: str) -> None:
            cmd = ["docker", "compose", "-p", project]
            for f in files:
                cmd.extend(["-f", str(ROOT / f)])
            cmd.extend(
                [
                    "--profile",
                    "omega-console-bundle",
                    "up",
                    "--exit-code-from",
                    "omega-console-bundle",
                    "omega-console-bundle",
                ]
            )
            proc = subprocess.run(
                cmd,
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
                env={
                    **base_env,
                    **REQUIRED_OVERLAY_ENV,
                    "COMPOSE_PROFILES": "",
                    "OMEGA_CONSOLE_STATIC_IMAGE": image,
                },
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"{files} ({image}) failed:\n{proc.stdout}\n{proc.stderr}",
            )

        try:
            self._build_mock_console_bundle_image(
                img_v1,
                html=CONSOLE_ENTRY,
                asset_name="entry-Ab12Cd34.js",
                asset_body=CONSOLE_ASSET,
            )
            self._build_mock_console_bundle_image(
                img_v2,
                html=v2_entry,
                asset_name=v2_asset,
                asset_body=v2_body,
            )

            # Both standalone and distributed overlays must populate a brand-new
            # Docker named volume with non-root omega-console-bundle (exit 0).
            for project, files in projects:
                compose_up(project, files, img_v1)
                vol_name = f"{project}_omega_console_static"
                self._docker("volume", "inspect", vol_name)

            # Re-running the bundle profile with an updated image against the
            # populated named volume must succeed idempotently and replace files.
            sa_project, sa_files = projects[0]
            compose_up(sa_project, sa_files, img_v2)
            sa_volume = f"{sa_project}_omega_console_static"

            overlay = _compose_config(
                sa_files,
                "--profile",
                "omega",
                env=REQUIRED_OVERLAY_ENV,
            )
            gw_env = dict(overlay["services"]["omega-gateway"]["environment"])
            gw_env.pop("OMEGA_HOST_EVENTS_SECRETS_FILE", None)
            gw_env["OMEGA_ASSERTION_JWKS_FILE"] = "/tmp/jwks.json"
            gw_env["OMEGA_GATEWAY_ROUTE_POLICY_FILE"] = "/tmp/route-policy.json"

            self._docker("network", "create", network)
            run = [
                "run",
                "-d",
                "--rm",
                "--name",
                gateway,
                "--network",
                network,
                "--network-alias",
                "omega-gateway",
                "--user",
                "1000:1000",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--tmpfs",
                "/tmp:size=64m,noexec,nosuid",
                "-w",
                "/gw",
                "-v",
                f"{ROOT / 'services/omega-gateway'}:/gw:ro",
                "-v",
                f"{sa_volume}:{gw_env['OMEGA_CONSOLE_STATIC_DIR']}:ro",
                "-v",
                f"{ROOT / 'services/omega-gateway/config'}:/policy-src:ro",
            ]
            for k, v in gw_env.items():
                run += ["-e", f"{k}={v}"]
            run += [
                "--entrypoint",
                "sh",
                _gateway_image(),
                "-ec",
                (
                    "cp /policy-src/selfhost-route-policy.json"
                    " /tmp/route-policy.json\n"
                    f'node -e "{JWKS_SCRIPT}"\n'
                    "exec node src/server.mjs\n"
                ),
            ]
            self._docker(*run)

            probe = (
                "for i in $(seq 1 30); do "
                f"wget -q -O /dev/null 'http://omega-gateway:8089/omega/console/assets/{v2_asset}'"
                " && break; sleep 1; done\n"
                "echo '== document'\n"
                "wget -S -O /tmp/doc --header 'Accept: text/html'"
                " 'http://omega-gateway:8089/omega/console/?embed=1' 2>&1 || true\n"
                "cat /tmp/doc 2>/dev/null || true; echo\n"
                "echo '== asset'\n"
                "wget -S -O /tmp/asset"
                f" 'http://omega-gateway:8089/omega/console/assets/{v2_asset}' 2>&1 || true\n"
                "cat /tmp/asset 2>/dev/null || true; echo\n"
                "echo '== stale'\n"
                "wget -S -O /tmp/stale"
                " 'http://omega-gateway:8089/omega/console/assets/entry-Ab12Cd34.js' 2>&1 || true\n"
            )
            proc = self._docker(
                "run",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "sh",
                _nginx_image(),
                "-ec",
                probe,
                check=False,
            )
            logs = self._docker("logs", gateway, check=False)
            out = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, out + logs.stdout + logs.stderr)
            doc_part, _, rest = out.partition("== asset")
            asset_part, _, stale_part = rest.partition("== stale")
            self.assertIn("HTTP/1.1 200", doc_part, out + logs.stdout + logs.stderr)
            self.assertIn("<title>Embedded Console v2</title>", doc_part)
            self.assertIn("HTTP/1.1 200", asset_part, out)
            self.assertIn(v2_body, asset_part)
            self.assertIn("404", stale_part, out)
        finally:
            self._docker("rm", "-f", gateway, check=False)
            self._docker("network", "rm", network, check=False)
            for project, files in projects:
                down_cmd = ["docker", "compose", "-p", project]
                for f in files:
                    down_cmd.extend(["-f", str(ROOT / f)])
                down_cmd.extend(
                    [
                        "--profile",
                        "omega-console-bundle",
                        "down",
                        "-v",
                        "--remove-orphans",
                    ]
                )
                subprocess.run(
                    down_cmd,
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                    env={
                        **base_env,
                        **REQUIRED_OVERLAY_ENV,
                        "COMPOSE_PROFILES": "",
                        "OMEGA_CONSOLE_STATIC_IMAGE": img_v1,
                    },
                )
            self._docker("rmi", "-f", img_v1, img_v2, check=False)

    def test_auth_revocation_redis_url_defaults_and_explicit_override(self) -> None:
        dist_files = [
            "docker-compose.distributed.yml",
            "deploy/docker-compose.omega.distributed.yml",
        ]
        dist_default = _compose_config(
            dist_files, "--profile", "omega", env=OVERLAY_ENV
        )
        self.assertEqual(
            dist_default["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            "redis://redis:6379/0",
        )
        # Backend mounts the same host-events keyring and key id so Django publishes
        # the signed Redis revocation heartbeat and accepts gateway HMAC batch requests.
        backend_env = dist_default["services"]["backend"]["environment"]
        self.assertEqual(
            backend_env["OMEGA_HOST_EVENTS_SECRETS_FILE"],
            "/etc/futureagi/omega-host-events-secrets.json",
        )
        self.assertEqual(
            backend_env["OMEGA_HOST_EVENTS_KEY_ID"],
            dist_default["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"
            ],
        )
        backend_mounts = {
            v["target"]: v for v in dist_default["services"]["backend"]["volumes"]
        }
        self.assertIn("/etc/futureagi/omega-host-events-secrets.json", backend_mounts)
        self.assertEqual(
            backend_mounts["/etc/futureagi/omega-host-events-secrets.json"]["source"],
            OVERLAY_ENV["OMEGA_HOST_EVENTS_SECRETS_FILE"],
        )
        self.assertTrue(
            backend_mounts["/etc/futureagi/omega-host-events-secrets.json"]["read_only"]
        )

        custom_url = "rediss://django-redis.example.test:6380/0"
        dist_override = _compose_config(
            dist_files,
            "--profile",
            "omega",
            env={**OVERLAY_ENV, "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL": custom_url},
        )
        self.assertEqual(
            dist_override["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            custom_url,
        )

        dist_disabled = _compose_config(
            dist_files,
            "--profile",
            "omega",
            env={**OVERLAY_ENV, "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL": ""},
        )
        self.assertEqual(
            dist_disabled["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            "",
        )

        # Base Standalone install (without Omega overlay) keeps Redis loopback-only.
        standalone_base = _compose_config(["docker-compose.yml"])
        self.assertNotIn(
            "REDIS_BIND", standalone_base["services"]["app"]["environment"]
        )

        # Standalone Omega overlay auto-wires omega-gateway to app's password-protected
        # Redis DB 0 and mounts the shared host-events keyring into app so Django signs
        # the revocation heartbeat and accepts gateway HMAC batch requests by default.
        standalone_files = [
            "docker-compose.yml",
            "deploy/docker-compose.omega.standalone.yml",
        ]
        standalone_default = _compose_config(
            standalone_files, "--profile", "omega", env=OVERLAY_ENV
        )
        self.assertEqual(
            standalone_default["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            "redis://:local-dev-only-redis-password@app:6379/0",
        )
        app_env = standalone_default["services"]["app"]["environment"]
        self.assertEqual(app_env["REDIS_BIND"], "0.0.0.0")
        self.assertEqual(
            app_env["OMEGA_HOST_EVENTS_SECRETS_FILE"],
            "/etc/futureagi/secrets/omega-host-events-secrets.json",
        )
        self.assertEqual(
            app_env["OMEGA_HOST_EVENTS_KEY_ID"],
            standalone_default["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"
            ],
        )
        app_mounts = {
            v["target"]: v for v in standalone_default["services"]["app"]["volumes"]
        }
        self.assertIn(
            "/etc/futureagi/secrets/omega-host-events-secrets.json", app_mounts
        )
        self.assertEqual(
            app_mounts["/etc/futureagi/secrets/omega-host-events-secrets.json"][
                "source"
            ],
            OVERLAY_ENV["OMEGA_HOST_EVENTS_SECRETS_FILE"],
        )
        self.assertTrue(
            app_mounts["/etc/futureagi/secrets/omega-host-events-secrets.json"][
                "read_only"
            ]
        )

        # Custom REDIS_PASSWORD propagates into Standalone's default revocation Redis URL.
        standalone_custom_pw = _compose_config(
            standalone_files,
            "--profile",
            "omega",
            env={**OVERLAY_ENV, "REDIS_PASSWORD": "custom-standalone-pw"},
        )
        self.assertEqual(
            standalone_custom_pw["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            "redis://:custom-standalone-pw@app:6379/0",
        )

        # Explicit empty string disables assertion pooling instead of falling back to default.
        standalone_disabled = _compose_config(
            standalone_files,
            "--profile",
            "omega",
            env={**OVERLAY_ENV, "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL": ""},
        )
        self.assertEqual(
            standalone_disabled["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            "",
        )

        # Explicit TLS/external Redis URL overrides the Standalone default cleanly.
        standalone_override = _compose_config(
            standalone_files,
            "--profile",
            "omega",
            env={**OVERLAY_ENV, "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL": custom_url},
        )
        self.assertEqual(
            standalone_override["services"]["omega-gateway"]["environment"][
                "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"
            ],
            custom_url,
        )

    def test_standalone_bin_start_redis_bind_guards_and_keyring_staging(self) -> None:
        start_script = ROOT / "deploy/standalone/bin/start"
        # Default stays 127.0.0.1 even with empty password.
        default_proc = subprocess.run(
            [
                "bash",
                "-ec",
                (
                    f"source {str(start_script)!r}; unset REDIS_BIND REDIS_PASSWORD; "
                    'resolve_standalone_redis_bind; printf %s "$REDIS_BIND"'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(default_proc.returncode, 0, default_proc.stderr)
        self.assertEqual(default_proc.stdout, "127.0.0.1")

        # 0.0.0.0 succeeds when REDIS_PASSWORD is set.
        pw_proc = subprocess.run(
            [
                "bash",
                "-ec",
                (
                    f"source {str(start_script)!r}; REDIS_BIND=0.0.0.0 REDIS_PASSWORD=pw123; "
                    'resolve_standalone_redis_bind; printf %s "$REDIS_BIND"'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(pw_proc.returncode, 0, pw_proc.stderr)
        self.assertEqual(pw_proc.stdout, "0.0.0.0")

        # 0.0.0.0 fails closed when REDIS_PASSWORD is empty.
        nopw_proc = subprocess.run(
            [
                "bash",
                "-ec",
                (
                    f"source {str(start_script)!r}; REDIS_BIND=0.0.0.0 REDIS_PASSWORD=; "
                    "resolve_standalone_redis_bind"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(nopw_proc.returncode, 0)
        self.assertIn("requires a non-empty REDIS_PASSWORD", nopw_proc.stderr)

        # Invalid bind address fails closed.
        bad_proc = subprocess.run(
            [
                "bash",
                "-ec",
                (
                    f"source {str(start_script)!r}; REDIS_BIND=10.0.0.1 REDIS_PASSWORD=pw123; "
                    "resolve_standalone_redis_bind"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertIn("REDIS_BIND must be 127.0.0.1 or 0.0.0.0", bad_proc.stderr)

        # bin/start stages omega-host-events-secrets.json for uid 10001 and rewrites the env var.
        script_text = start_script.read_text(encoding="utf-8")
        self.assertIn(
            'stage_secret omega-host-events-secrets.json "$STANDALONE_UID" "$STANDALONE_GID"',
            script_text,
        )
        self.assertIn(
            "OMEGA_HOST_EVENTS_SECRETS_FILE=$(secret_path omega-host-events-secrets.json)",
            script_text,
        )

    def test_no_profile_overlay_render_keeps_dev_defaults_intact(self) -> None:
        for files in OVERLAY_FILES:
            backend_svc = "app" if files[0] == "docker-compose.yml" else "backend"
            no_profile = _compose_config(files, env=REQUIRED_OVERLAY_ENV)
            self.assertNotIn("omega-gateway", no_profile["services"], files)
            self.assertNotIn("omega-ee", no_profile["services"], files)
            self.assertEqual(
                no_profile["services"][backend_svc]["environment"][
                    "OMEGA_EE_INTERNAL_URL"
                ],
                "",
                files,
            )

    def test_opt_in_omega_ee_profile_defaults_sandbox_env_and_explicit_overrides(
        self,
    ) -> None:
        custom_ee_image = "registry.example/omega-ee:1.2.3"
        byo_remote = "https://external-ee.example.com"
        explicit_internal = "https://internal-ee.example.com"
        for files in OVERLAY_FILES:
            backend_svc = "app" if files[0] == "docker-compose.yml" else "backend"

            # Without --profile omega-ee, omega-ee does not render and dev defaults stay intact.
            omega_only = _compose_config(
                files, "--profile", "omega", env=REQUIRED_OVERLAY_ENV
            )
            self.assertNotIn("omega-ee", omega_only["services"], files)
            self.assertEqual(
                omega_only["services"]["omega-gateway"]["environment"][
                    "OMEGA_REMOTE_BASE_URL"
                ],
                "http://host.docker.internal:8787",
                files,
            )
            self.assertEqual(
                omega_only["services"][backend_svc]["environment"][
                    "OMEGA_EE_INTERNAL_URL"
                ],
                "",
                files,
            )

            # A BYO-EE .env setting only OMEGA_REMOTE_BASE_URL resolves both gateway and backend to it.
            byo_cfg = _compose_config(
                files,
                "--profile",
                "omega",
                env={**REQUIRED_OVERLAY_ENV, "OMEGA_REMOTE_BASE_URL": byo_remote},
            )
            self.assertEqual(
                byo_cfg["services"]["omega-gateway"]["environment"][
                    "OMEGA_REMOTE_BASE_URL"
                ],
                byo_remote,
                files,
            )
            self.assertEqual(
                byo_cfg["services"][backend_svc]["environment"][
                    "OMEGA_EE_INTERNAL_URL"
                ],
                byo_remote,
                files,
            )

            # With --profile omega-ee, omega-ee renders with local default image,
            # self-host sandbox env, valid Node healthcheck, and omega-ee allowed in local hosts.
            ee_cfg = _compose_config(
                files,
                "--profile",
                "omega",
                "--profile",
                "omega-ee",
                env={
                    **REQUIRED_OVERLAY_ENV,
                    "OMEGA_REMOTE_BASE_URL": "http://omega-ee:8787",
                },
            )
            self.assertIn("omega-ee", ee_cfg["services"], files)
            ee = ee_cfg["services"]["omega-ee"]
            self.assertEqual(ee["profiles"], ["omega-ee"], files)
            self.assertEqual(ee["image"], LOCAL_OMEGA_EE_IMAGE, files)
            self.assertTrue(ee["read_only"], files)
            self.assertEqual(ee["cap_drop"], ["ALL"], files)
            self.assertIn("no-new-privileges:true", ee["security_opt"], files)
            self.assertIn("healthcheck", ee, files)
            hc_test = ee["healthcheck"]["test"]
            self.assertEqual(hc_test[:3], ["CMD", "node", "-e"], files)
            hc_script = hc_test[3]
            self.assertNotIn("'''", hc_script, files)
            if shutil.which("node"):
                parse_proc = subprocess.run(
                    ["node", "-e", "new Function(process.argv[1])", hc_script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    parse_proc.returncode,
                    0,
                    f"healthcheck JS failed to parse for {files}: {parse_proc.stderr}",
                )
            ee_env = ee["environment"]
            self.assertEqual(ee_env["OMEGA_RELEASE_PROFILE"], "selfhost", files)
            self.assertEqual(str(ee_env["OMEGA_WORKSPACE_SANDBOXES"]), "1", files)
            self.assertEqual(str(ee_env["OMEGA_CONTAINER_SANDBOX"]), "1", files)
            self.assertEqual(
                str(ee_env["OMEGA_WORKSPACE_SANDBOX_ALLOW_LOCAL"]), "1", files
            )
            gw = ee_cfg["services"]["omega-gateway"]
            self.assertEqual(
                gw["environment"]["OMEGA_REMOTE_BASE_URL"],
                "http://omega-ee:8787",
                files,
            )
            self.assertIn(
                "omega-ee",
                gw["environment"]["OMEGA_GATEWAY_LOCAL_HOSTS"].split(","),
                files,
            )
            self.assertEqual(
                gw["depends_on"]["omega-ee"]["condition"], "service_healthy", files
            )
            self.assertFalse(gw["depends_on"]["omega-ee"]["required"], files)
            self.assertEqual(
                ee_cfg["services"][backend_svc]["environment"]["OMEGA_EE_INTERNAL_URL"],
                "http://omega-ee:8787",
                files,
            )

            # Explicit env wins for image, gateway remote URL, and backend internal URL.
            override_cfg = _compose_config(
                files,
                "--profile",
                "omega",
                "--profile",
                "omega-ee",
                env={
                    **REQUIRED_OVERLAY_ENV,
                    "OMEGA_EE_IMAGE": custom_ee_image,
                    "OMEGA_REMOTE_BASE_URL": byo_remote,
                    "OMEGA_EE_INTERNAL_URL": explicit_internal,
                },
            )
            self.assertEqual(
                override_cfg["services"]["omega-ee"]["image"], custom_ee_image, files
            )
            self.assertEqual(
                override_cfg["services"]["omega-gateway"]["environment"][
                    "OMEGA_REMOTE_BASE_URL"
                ],
                byo_remote,
                files,
            )
            self.assertEqual(
                override_cfg["services"][backend_svc]["environment"][
                    "OMEGA_EE_INTERNAL_URL"
                ],
                explicit_internal,
                files,
            )

    def test_bin_install_with_omega_flag_wires_all_three_profiles(self) -> None:
        install_script = (ROOT / "bin/install").read_text(encoding="utf-8")
        self.assertIn("--with-omega)", install_script)
        self.assertIn("deploy/docker-compose.omega.standalone.yml", install_script)
        self.assertIn("deploy/docker-compose.omega.distributed.yml", install_script)
        self.assertIn(
            "for omega_profile in omega omega-console-bundle omega-ee; do",
            install_script,
        )
        self.assertIn('new_omega_remote_setting="http://omega-ee:8787"', install_script)
        # Verify bin/install --help documents --with-omega and passes bash -n.
        syntax = subprocess.run(
            ["bash", "-n", str(ROOT / "bin/install")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        help_proc = subprocess.run(
            ["bash", str(ROOT / "bin/install"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--with-omega", help_proc.stdout)


# bin/install from the settings it records to the check of --with-omega, as
# written, then what an existing Distributed install does next: record them.
_WITH_OMEGA_HARNESS = r"""
set -eEuo pipefail
trap 'printf "err-trap: line %s\n" "$LINENO" >&2; exit 90' ERR
warn() { printf 'warn: %s\n' "$*" >&2; }
die() { printf 'die: %s\n' "$*" >&2; exit 4; }
preflight_fail() { if (( FORCE == 1 )); then warn "$*"; else die "$*"; fi; }
install_retry_command() { printf './bin/install --with-omega'; }
DC="docker compose" COMPOSE_RENDERS=1 WITH_OMEGA=1
. "$FI_ROOT/bin/lib/env.sh"
. "$FI_ROOT/bin/lib/compose_state.sh"
compose_file_setting=$(env_value COMPOSE_FILE "")
@FUNCTIONS@
distributed_setting="$compose_file_setting"
@BLOCK@
record_mode
"""

_STUB_DOCKER = r"""#!/usr/bin/env bash
if [[ "$1 $2" == "image inspect" ]]; then
  [[ " $IMAGES " == *" $3 "* ]]
  exit
fi
if [[ "$1 $2" == "compose config" ]]; then
  if [[ -n "$RENDER_FAILS" ]]; then
    echo "stub: cannot read $COMPOSE_FILE" >&2
    exit 15
  fi
  printf '{"name": "futureagi", "services": {}}\n'
  exit 0
fi
exit 99
"""


class InstallWithOmegaCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.env_file = self.work / ".env"
        stub = self.work / "stub"
        stub.mkdir()
        (stub / "docker").write_text(_STUB_DOCKER, encoding="utf-8")
        (stub / "docker").chmod(0o755)
        self.files = []
        for name in REQUIRED_OVERLAY_ENV:
            path = self.work / f"{name.lower()}.json"
            path.write_text("{}", encoding="utf-8")
            self.files.append(f"{name}={path}")

    @staticmethod
    def _harness() -> str:
        text = (ROOT / "bin/install").read_text(encoding="utf-8")
        script = _WITH_OMEGA_HARNESS
        for name, pattern in (
            ("FUNCTIONS", r'(?ms)^new_compose_setting=""$.*?(?=^distributed_setting="")'),
            ("BLOCK", r"(?ms)^if \(\( WITH_OMEGA == 1 \)\); then$.*?^fi$"),
        ):
            (piece,) = re.findall(pattern, text)
            script = script.replace(f"@{name}@", piece)
        return script

    def _run(
        self,
        lines: list[str],
        *,
        images: str = f"{LOCAL_OMEGA_EE_IMAGE} {LOCAL_CONSOLE_BUNDLE_IMAGE}",
        distributed: bool = False,
        force: bool = False,
        render_fails: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.before = "\n".join(["PG_PASSWORD=x", *lines]) + "\n"
        self.env_file.write_text(self.before, encoding="utf-8")
        return subprocess.run(
            ["bash", "-c", self._harness()],
            cwd=self.work,
            env={
                "PATH": f"{self.work / 'stub'}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(self.work),
                "FI_ROOT": str(ROOT),
                "IMAGES": images,
                "RENDER_FAILS": "1" if render_fails else "",
                "DISTRIBUTED": "1" if distributed else "0",
                "FORCE": "1" if force else "0",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def _assert_refused(self, result, *named: str) -> None:
        self.assertEqual(result.returncode, 4, result.stderr)
        for text in named:
            self.assertIn(text, result.stderr)
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), self.before)

    def test_a_clean_checkout_is_refused_and_env_stays_as_it_was(self) -> None:
        for distributed in (False, True):
            lines = (
                ["COMPOSE_FILE=docker-compose.distributed.yml"] if distributed else []
            )
            # --force does not help: Compose refuses the overlay all the same.
            for force in (False, True):
                with self.subTest(distributed=distributed, force=force):
                    result = self._run(
                        lines, images="", distributed=distributed, force=force
                    )
                    self._assert_refused(
                        result,
                        *(f"{name} is not set in .env" for name in REQUIRED_OVERLAY_ENV),
                        LOCAL_OMEGA_EE_IMAGE,
                        LOCAL_CONSOLE_BUNDLE_IMAGE,
                    )

    def test_a_missing_image_or_file_is_named(self) -> None:
        result = self._run(self.files, images=LOCAL_OMEGA_EE_IMAGE)
        self._assert_refused(result, f"Image {LOCAL_CONSOLE_BUNDLE_IMAGE} is not on")
        self.assertNotIn(f"Image {LOCAL_OMEGA_EE_IMAGE}", result.stderr)

        gone = "OMEGA_ASSERTION_JWKS_FILE=/nowhere/jwks.json"
        result = self._run([*self.files, gone])
        self._assert_refused(result, "names a file that is not there: /nowhere/jwks.json")

    def test_a_stack_compose_cannot_read_is_refused(self) -> None:
        self._assert_refused(
            self._run(self.files, render_fails=True),
            "Docker Compose cannot read the stack with Omega",
            # What Compose itself says, for the stack that was refused.
            "stub: cannot read docker-compose.yml:"
            "deploy/docker-compose.omega.standalone.yml",
        )

    def test_with_everything_in_place_the_overlay_is_recorded(self) -> None:
        for distributed, base in (
            (False, "docker-compose.yml"),
            (True, "docker-compose.distributed.yml"),
        ):
            with self.subTest(base=base):
                lines = [f"COMPOSE_FILE={base}"] if distributed else []
                result = self._run([*self.files, *lines], distributed=distributed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                overlay = "distributed" if distributed else "standalone"
                written = self.env_file.read_text(encoding="utf-8")
                self.assertRegex(
                    written,
                    rf"(?m)^COMPOSE_FILE=['\"]?{re.escape(base)}:"
                    rf"deploy/docker-compose\.omega\.{overlay}\.yml",
                )
                self.assertIn("omega,omega-console-bundle,omega-ee", written)

    def test_a_pulled_image_and_a_path_under_home_are_accepted(self) -> None:
        jwks = "OMEGA_ASSERTION_JWKS_FILE=~/omega_assertion_jwks_file.json"
        images = [
            "OMEGA_EE_IMAGE=registry.example/omega-ee:1.2.3",
            "OMEGA_CONSOLE_STATIC_IMAGE=registry.example/console:1.2.3",
        ]
        result = self._run([*self.files, jwks, *images], images="")
        self.assertEqual(result.returncode, 0, result.stderr)
