"""Helm render tests for proxy existingSecret and separate collector admin Service."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/futureagi"

RENDER_ONLY_PEPPER = [
    "--set-string",
    "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00",
]


def _helm_template(*extra_args: str, command: tuple[str, ...] = ("template",)) -> str:
    assert shutil.which("helm"), "helm required for chart render tests"
    result = subprocess.run(
        [
            "helm",
            *command,
            "futureagi",
            str(CHART),
            "--namespace",
            "futureagi",
            *RENDER_ONLY_PEPPER,
            "-f",
            str(CHART / "examples/bundled.yaml"),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _render_docs(*extra_args: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(_helm_template(*extra_args)) if doc]


def _container_env(doc: dict) -> dict[str, dict]:
    containers = doc["spec"]["template"]["spec"]["containers"]
    return {entry["name"]: entry for entry in containers[0].get("env", [])}


def test_proxy_existing_secret_uses_secret_key_ref_on_outbound_pods_only():
    docs = _render_docs(
        "--set",
        "serving.enabled=true",
        "--set-string",
        "global.proxy.existingSecret=corp-proxy",
        "--set-string",
        "global.proxy.noProxy=.corp.example",
    )
    deployments = {
        doc["metadata"]["labels"]["app.kubernetes.io/component"]: doc
        for doc in docs
        if doc["kind"] == "Deployment"
    }

    for component in ("backend", "fi-collector", "agentcc-gateway", "serving"):
        env = _container_env(deployments[component])
        for var, key in (
            ("HTTP_PROXY", "httpProxy"),
            ("http_proxy", "httpProxy"),
            ("HTTPS_PROXY", "httpsProxy"),
            ("https_proxy", "httpsProxy"),
        ):
            assert "value" not in env[var], f"{component} {var} must not be plaintext"
            assert env[var]["valueFrom"] == {
                "secretKeyRef": {
                    "name": "corp-proxy",
                    "key": key,
                    "optional": True,
                }
            }
        assert ".corp.example" in env["NO_PROXY"]["value"]

    frontend_env = _container_env(deployments["frontend"])
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        assert var not in frontend_env


def test_plaintext_proxy_with_credentials_warns_in_notes():
    # `helm template` leaves the notes out; this one needs no cluster either.
    notes = _helm_template(
        "--set-string",
        "global.proxy.httpsProxy=http://user:pass@proxy.corp.example:3128",
        command=("install", "--dry-run=client"),
    ).partition("\nNOTES:\n")[2]
    assert "global.proxy.existingSecret" in notes


def test_collector_separate_admin_service_splits_port_9464_from_external_service():
    default_services = {
        doc["metadata"]["name"]: doc
        for doc in _render_docs()
        if doc["kind"] == "Service"
    }
    default_ports = {
        p["name"] for p in default_services["futureagi-fi-collector"]["spec"]["ports"]
    }
    assert "admin" in default_ports
    assert "futureagi-fi-collector-admin" not in default_services

    split_services = {
        doc["metadata"]["name"]: doc
        for doc in _render_docs(
            "--set",
            "fiCollector.service.type=LoadBalancer",
            "--set",
            "fiCollector.service.separateAdminService=true",
        )
        if doc["kind"] == "Service"
    }
    ext_svc = split_services["futureagi-fi-collector"]
    assert ext_svc["spec"]["type"] == "LoadBalancer"
    ext_ports = {p["name"] for p in ext_svc["spec"]["ports"]}
    assert ext_ports == {"otlp-grpc", "otlp-http"}

    admin_svc = split_services["futureagi-fi-collector-admin"]
    assert admin_svc["spec"]["type"] == "ClusterIP"
    assert [(p["name"], p["port"]) for p in admin_svc["spec"]["ports"]] == [
        ("admin", 9464)
    ]
