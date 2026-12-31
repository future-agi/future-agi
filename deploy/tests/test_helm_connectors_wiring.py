"""Helm tests for the conditional Connectors and MCP one-click wiring."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "futureagi"
PEPPER = "render-only-test-pepper-never-applied-00"


def _render(*args: str) -> list[dict]:
    if not shutil.which("helm"):
        pytest.skip("helm binary not installed")
    proc = subprocess.run(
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
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _deployment(docs: list[dict], name: str) -> dict:
    return next(
        doc for doc in docs
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == name
    )


def _env(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def test_connectors_disabled_is_absent_and_keeps_runtime_security_defaults():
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


def test_connectors_enabled_wires_gateway_backend_and_runtime():
    docs = _render("--set", "agentccConnectors.enabled=true")
    gateway = _deployment(docs, "futureagi-agentcc-gateway")
    backend = _deployment(docs, "futureagi-backend")
    genv = _env(gateway["spec"]["template"]["spec"]["containers"][0])
    benv = _env(backend["spec"]["template"]["spec"]["containers"][0])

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


def test_connector_extra_env_and_oauth_secret_override_wiring():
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
    assert {
        "name": "connector-oauth-clients",
        "mountPath": "/run/futureagi-connectors",
        "readOnly": True,
    } in pod["containers"][0]["volumeMounts"]
    volume = next(
        item for item in pod["volumes"] if item["name"] == "connector-oauth-clients"
    )
    assert volume["secret"]["secretName"] == "connector-oauth"
    assert volume["secret"]["items"] == [{"key": "clients.json", "path": "oauth-clients.json"}]
