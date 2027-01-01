"""Static contract checks for the Omega Hub dedicated runner host assets."""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER_DIR = ROOT / "deploy" / "hub-runner"
PROD_HUB_COMPOSE = ROOT / "deploy" / "docker-compose.production.hub.yml"


def _service_block(compose_text: str, service_name: str) -> str:
    marker = f"  {service_name}:\n"
    start = compose_text.index(marker)
    lines = compose_text[start:].splitlines()
    block = [lines[0]]
    for line in lines[1:]:
        if line and not line.startswith("    ") and not line.startswith("#"):
            break
        block.append(line)
    return "\n".join(block)


class HubRunnerAssetsTests(unittest.TestCase):
    def test_helm_hub_runner_links_resolve(self):
        examples_hub = (ROOT / "deploy/helm/futureagi/examples/hub.yaml").read_text(
            encoding="utf-8"
        )
        hub_tpl = (ROOT / "deploy/helm/futureagi/templates/hub/_hub.tpl").read_text(
            encoding="utf-8"
        )
        self.assertIn("deploy/hub-runner/README.md", examples_hub)
        self.assertIn("deploy/hub-runner", hub_tpl)
        self.assertTrue(RUNNER_DIR.is_dir())
        for name in (
            "Dockerfile",
            "daemon.json",
            "docker-compose.yml",
            "README.md",
            ".dockerignore",
        ):
            self.assertTrue((RUNNER_DIR / name).is_file(), f"missing {name}")

    def test_daemon_json_enforces_runsc_default_runtime(self):
        config = json.loads((RUNNER_DIR / "daemon.json").read_text(encoding="utf-8"))
        self.assertEqual(config["default-runtime"], "runsc")
        self.assertEqual(config["runtimes"]["runsc"]["path"], "/usr/local/bin/runsc")

    def test_dockerfile_pins_dind_digest_and_verifies_gvisor(self):
        dockerfile = (RUNNER_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG DIND_IMAGE=docker:27.5.1-dind@sha256:", dockerfile)
        self.assertIn("sha512sum -c -", dockerfile)
        self.assertIn("COPY daemon.json /etc/docker/daemon.json", dockerfile)
        self.assertIn("ENV DOCKER_TLS_CERTDIR=/certs", dockerfile)
        self.assertIn("EXPOSE 2376", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)

    def test_compose_requires_host_name_and_mutual_tls_volumes(self):
        compose = (RUNNER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("${OMEGA_HUB_RUNNER_HOST_NAME:?", compose)
        self.assertIn("privileged: true", compose)
        self.assertIn("userns_mode: host", compose)
        self.assertIn(":2376:2376", compose)
        for mount in (
            "/certs/ca",
            "/certs/server",
            "/certs/client",
            "/var/lib/docker",
        ):
            self.assertIn(mount, compose)

    def test_production_hub_compose_requires_prod_env_vars_and_tls_certs(self):
        self.assertTrue(PROD_HUB_COMPOSE.is_file())
        compose = PROD_HUB_COMPOSE.read_text(encoding="utf-8")

        backend = _service_block(compose, "backend")
        for var in (
            "${OMEGA_HUB_PUBLIC_API_URL:?",
            "${OMEGA_HUB_APP_URL:?",
            "${OMEGA_HUB_CHECKER_TOKEN:?",
        ):
            self.assertIn(var, backend)

        checker = _service_block(compose, "hub-checker")
        for needle in (
            "image: futureagi/omega-hub-checker:${OMEGA_HUB_CHECKER_VERSION:?",
            "profiles: !reset []",
            "build: !reset null",
            "OMEGA_HUB_CHECKER_TOKEN: ${OMEGA_HUB_CHECKER_TOKEN:?",
            "OMEGA_HUB_RUNNER_IMAGE: ${OMEGA_HUB_RUNNER_IMAGE:?",
            'OMEGA_HUB_RUNNER_WAIT: "0"',
            "DOCKER_HOST: ${OMEGA_HUB_RUNNER_DOCKER_HOST:?",
            "${OMEGA_HUB_RUNNER_TLS_DIR:?",
            ":/certs/client:ro",
            "depends_on: !override",
            "restart: always",
        ):
            self.assertIn(needle, checker)

    def test_production_hub_compose_disables_hub_runner_in_production(self):
        compose = PROD_HUB_COMPOSE.read_text(encoding="utf-8")
        runner = _service_block(compose, "hub-runner")
        self.assertIn('profiles: !override ["not-in-production"]', runner)
        self.assertIn("build: !reset null", runner)


if __name__ == "__main__":
    unittest.main()
