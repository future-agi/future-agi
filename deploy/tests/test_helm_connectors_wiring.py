"""Helm tests for conditional Connectors and MCP one-click wiring."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "futureagi"
PEPPER = "render-only-test-pepper-never-applied-00"


def _helm(*args: str) -> subprocess.CompletedProcess[str]:
    if not shutil.which("helm"):
        raise unittest.SkipTest("helm binary not installed")
    return subprocess.run(
        [
            "helm",
            "template",
            "futureagi",
            str(CHART),
            "-n",
            "futureagi",
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set-string",
            f"secrets.apiSecretPepper={PEPPER}",
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _render(*args: str) -> list[dict]:
    proc = _helm(*args)
    assert proc.returncode == 0, proc.stderr
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _deployment(docs: list[dict], name: str) -> dict:
    return next(
        doc
        for doc in docs
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == name
    )


def _env(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


class HelmConnectorsWiringTests(unittest.TestCase):
    def test_connectors_disabled_is_absent_and_keeps_runtime_security_defaults(self):
        docs = _render()
        assert not any(
            doc["metadata"]["name"] == "futureagi-agentcc-connectors"
            for doc in docs
            if doc.get("kind") in {"Deployment", "Service", "NetworkPolicy"}
        )
        rendered = yaml.safe_dump_all(docs)
        assert "AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL" not in rendered
        assert "AGENTCC_CONNECTORS_RUNTIME_URL" not in rendered
        assert "AGENTCC_MCP_K2_RUNTIME_URL" not in rendered
        assert "AGENTCC_MCP_STATE_KEYS" not in rendered

    def test_connectors_enabled_wires_gateway_mcp_and_backend_runtime(self):
        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.appRegistrationEnabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.dcrOneClickEnabled=true",
        )
        gateway = _deployment(docs, "futureagi-agentcc-gateway")
        backend = _deployment(docs, "futureagi-backend")
        runtime = _deployment(docs, "futureagi-agentcc-connectors")
        genv = _env(gateway["spec"]["template"]["spec"]["containers"][0])
        benv = _env(backend["spec"]["template"]["spec"]["containers"][0])

        assert genv["AGENTCC_MCP_STATE_KEYS"]["valueFrom"]["secretKeyRef"] == {
            "name": "futureagi-secrets",
            "key": "AGENTCC_MCP_STATE_KEYS",
        }
        assert genv["AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED"]["value"] == "true"
        assert genv["AGENTCC_MCP_CLIENT_OAUTH_ENABLED"]["value"] == "true"
        assert genv["AGENTCC_MCP_K2_APPS_ENABLED"]["value"] == "true"
        assert genv["AGENTCC_CONNECTORS_RUNTIME_ADDR"]["value"] == (
            "futureagi-agentcc-connectors.futureagi.svc:8090"
        )
        assert genv["AGENTCC_MCP_K2_RUNTIME_URL"]["value"] == (
            "http://futureagi-agentcc-connectors.futureagi.svc:8090"
        )
        assert genv["AGENTCC_MCP_DJANGO_BASE_URL"]["value"] == (
            "http://futureagi-backend:8000"
        )
        assert benv["AGENTCC_CONNECTORS_RUNTIME_URL"]["value"] == (
            "http://futureagi-agentcc-connectors.futureagi.svc:8090"
        )
        assert benv["AGENTCC_REST_CONNECTORS_RUNTIME_URL"]["value"] == (
            "http://futureagi-agentcc-connectors.futureagi.svc:8090"
        )
        assert benv["AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL"]["value"] == "true"
        assert benv["AGENTCC_MCP_DJANGO_BASE_URL"]["value"] == (
            "http://futureagi-backend:8000"
        )
        assert benv["AGENTCC_MCP_APP_REGISTRATION_ENABLED"]["value"] == "true"
        assert benv["AGENTCC_MCP_DCR_ONE_CLICK_ENABLED"]["value"] == "true"
        assert benv["AGENTCC_MANAGED_VENDOR_ENABLED"]["value"] == "false"
        assert benv["AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS"]["value"] == "false"
        assert (
            runtime["spec"]["template"]["spec"]["containers"][0]["startupProbe"][
                "failureThreshold"
            ]
            == 24
        )

    def test_dcr_is_gated_by_app_registration(self):
        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.dcrOneClickEnabled=true",
        )
        backend = _deployment(docs, "futureagi-backend")
        benv = _env(backend["spec"]["template"]["spec"]["containers"][0])
        assert benv["AGENTCC_MCP_APP_REGISTRATION_ENABLED"]["value"] == "false"
        assert "AGENTCC_MCP_DCR_ONE_CLICK_ENABLED" not in benv

        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.appRegistrationEnabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.dcrOneClickEnabled=false",
        )
        benv = _env(
            _deployment(docs, "futureagi-backend")["spec"]["template"]["spec"][
                "containers"
            ][0]
        )
        assert benv["AGENTCC_MCP_DCR_ONE_CLICK_ENABLED"]["value"] == "false"

        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.appRegistrationEnabled=true",
            "--set",
            "agentccConnectors.mcpFeatures.dcrOneClickEnabled=true",
        )
        benv = _env(
            _deployment(docs, "futureagi-backend")["spec"]["template"]["spec"][
                "containers"
            ][0]
        )
        assert benv["AGENTCC_MCP_DCR_ONE_CLICK_ENABLED"]["value"] == "true"

    def test_connector_extra_env_and_oauth_secret_use_private_init_copy(self):
        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set",
            "agentccConnectors.allowInsecureRuntimeURL=false",
            "--set-string",
            "agentccConnectors.runtime.url=https://connectors.internal.example",
            "--set-string",
            "agentccConnectors.oauthClients.existingSecret=connector-oauth",
            "--set-string",
            "agentccConnectors.oauthClients.key=clients.json",
            "--set-string",
            "backend.extraEnv.AGENTCC_MCP_DJANGO_BASE_URL=https://backend.override.example",
            "--set-string",
            "agentccGateway.extraEnv.AGENTCC_CONNECTORS_RUNTIME_ADDR=override:9443",
        )
        gateway = _deployment(docs, "futureagi-agentcc-gateway")
        backend = _deployment(docs, "futureagi-backend")
        genv = _env(gateway["spec"]["template"]["spec"]["containers"][0])
        benv = _env(backend["spec"]["template"]["spec"]["containers"][0])

        assert genv["AGENTCC_CONNECTORS_RUNTIME_ADDR"]["value"] == "override:9443"
        assert benv["AGENTCC_MCP_DJANGO_BASE_URL"]["value"] == (
            "https://backend.override.example"
        )
        assert "AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL" not in benv
        assert benv["AGENTCC_CONNECTOR_CLIENTS_FILE"]["value"] == (
            "/run/futureagi-connectors/oauth-clients.json"
        )
        pod = backend["spec"]["template"]["spec"]
        init = next(
            c for c in pod["initContainers"] if c["name"] == "connector-oauth-clients"
        )
        assert init["command"] == ["/bin/sh", "-ec"]
        assert "cp -L" in init["args"][0]
        assert "chmod 0600" in init["args"][0]
        assert {
            "name": "connector-oauth-source",
            "mountPath": "/var/run/futureagi-connector-oauth-source",
            "readOnly": True,
        } in init["volumeMounts"]
        assert {
            "name": "connector-oauth-clients",
            "mountPath": "/run/futureagi-connectors",
        } in init["volumeMounts"]
        assert {
            "name": "connector-oauth-clients",
            "mountPath": "/run/futureagi-connectors",
            "readOnly": True,
        } in pod["containers"][0]["volumeMounts"]
        source = next(
            item for item in pod["volumes"] if item["name"] == "connector-oauth-source"
        )
        assert source["secret"]["secretName"] == "connector-oauth"
        assert source["secret"]["items"] == [
            {"key": "clients.json", "path": "oauth-clients.json"}
        ]
        output = next(
            item for item in pod["volumes"] if item["name"] == "connector-oauth-clients"
        )
        assert output["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Mi"}

    def test_oauth_secret_wires_backend_and_default_worker_secure_copy(self):
        docs = _render(
            "--set",
            "agentccConnectors.enabled=true",
            "--set-string",
            "agentccConnectors.oauthClients.existingSecret=connector-oauth",
        )
        for name, container_name in (
            ("futureagi-backend", "backend"),
            ("futureagi-worker", "worker"),
        ):
            pod = _deployment(docs, name)["spec"]["template"]["spec"]
            container = next(
                c for c in pod["containers"] if c["name"] == container_name
            )
            env = _env(container)
            assert (
                env["AGENTCC_CONNECTOR_CLIENTS_FILE"]["value"]
                == "/run/futureagi-connectors/oauth-clients.json"
            )
            init = next(
                c
                for c in pod["initContainers"]
                if c["name"] == "connector-oauth-clients"
            )
            assert "cp -L" in init["args"][0]
            assert "chmod 0600" in init["args"][0]
            assert {
                "name": "connector-oauth-clients",
                "mountPath": "/run/futureagi-connectors",
                "readOnly": True,
            } in container["volumeMounts"]
            assert (
                next(
                    v for v in pod["volumes"] if v["name"] == "connector-oauth-clients"
                )["emptyDir"]["medium"]
                == "Memory"
            )

    def test_oauth_secret_is_ignored_when_connectors_are_disabled(self):
        docs = _render(
            "--set-string",
            "agentccConnectors.oauthClients.existingSecret=connector-oauth",
        )
        backend = _deployment(docs, "futureagi-backend")
        pod = backend["spec"]["template"]["spec"]
        assert "initContainers" in pod
        assert not any(
            c["name"] == "connector-oauth-clients" for c in pod["initContainers"]
        )
        assert not any("connector-oauth" in str(v) for v in pod.get("volumes", []))
        assert "AGENTCC_CONNECTOR_CLIENTS_FILE" not in yaml.safe_dump_all(docs)
        worker = _deployment(docs, "futureagi-worker")
        worker_pod = worker["spec"]["template"]["spec"]
        assert not any(
            c["name"] == "connector-oauth-clients"
            for c in worker_pod.get("initContainers", [])
        )
        assert not any(
            "connector-oauth" in str(v) for v in worker_pod.get("volumes", [])
        )

    def test_invalid_runtime_configuration_fails_closed(self):
        cases = [
            (
                (
                    "--set",
                    "agentccConnectors.enabled=true",
                    "--set-string",
                    "agentccConnectors.runtime.url=http://bad.example",
                ),
                "runtime.url must be an absolute https:// URL",
            ),
            (
                (
                    "--set",
                    "agentccConnectors.enabled=true",
                    "--set",
                    "agentccConnectors.allowInsecureRuntimeURL=false",
                ),
                "allowInsecureRuntimeURL must be true",
            ),
            (
                (
                    "--set",
                    "agentccConnectors.enabled=true",
                    "--set-string",
                    "agentccConnectors.runtime.url=HTTP://x.example",
                ),
                "runtime.url must be an absolute https:// URL",
            ),
            (
                (
                    "--set",
                    "agentccConnectors.enabled=true",
                    "--set-string",
                    "agentccConnectors.runtime.url=ftp://x.example",
                ),
                "runtime.url must be an absolute https:// URL",
            ),
            (
                (
                    "--set",
                    "agentccConnectors.enabled=true",
                    "--set-string",
                    "agentccConnectors.runtime.url=https://:8090",
                ),
                "runtime.url must be an absolute https:// URL",
            ),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                proc = _helm(*args)
                assert proc.returncode != 0
                assert message in proc.stderr


if __name__ == "__main__":
    unittest.main()
