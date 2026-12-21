"""Render and upgrade tests for Distributed Compose shared-volume SECRET_KEY."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DISTRIBUTED_COMPOSE = REPO_ROOT / "docker-compose.distributed.yml"
PRODUCTION_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.production.yml"

SECRET_MOUNT_RO = "secrets-data:/run/futureagi-secrets:ro"
SECRET_KEY_FILE_PATH = "/run/futureagi-secrets/secret_key"

DJANGO_SERVICES = (
    "postgres-schema-bootstrap",
    "metrics-schema-bootstrap",
    "post-rollout-reconcile",
    "backend",
    "worker",
    "worker-default",
    "worker-tasks-s",
    "worker-tasks-l",
    "worker-tasks-xl",
    "worker-sql-workbench",
    "worker-exact-aggregation",
    "worker-trace-ingestion",
    "worker-agent-compass",
    "worker-simulation-runner",
)


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_distributed_compose_defines_secrets_init_and_shared_volume():
    raw = DISTRIBUTED_COMPOSE.read_text(encoding="utf-8")
    assert "local-dev-only-not-for-production-replace-me" not in raw

    compose = _load_yaml(DISTRIBUTED_COMPOSE)
    assert "secrets-data" in compose["volumes"]

    init_svc = compose["services"]["secrets-init"]
    assert init_svc["image"] == "alpine:3.21"
    assert init_svc["user"] == "0:0"
    assert init_svc["entrypoint"] == ["/bin/sh", "-ec"]
    assert SECRET_KEY_FILE_PATH in init_svc["command"][0]
    assert "secrets-data:/run/futureagi-secrets" in init_svc["volumes"]
    assert init_svc["restart"] == "no"


def test_distributed_django_services_mount_secrets_volume_and_wait_for_init():
    compose = _load_yaml(DISTRIBUTED_COMPOSE)
    services = compose["services"]

    for name in DJANGO_SERVICES:
        svc = services[name]
        env = svc["environment"]
        assert env["SECRET_KEY"] == "${SECRET_KEY:-}", name
        assert env["SECRET_KEY_FILE"] == SECRET_KEY_FILE_PATH, name
        assert SECRET_MOUNT_RO in (svc.get("volumes") or []), name
        depends = svc.get("depends_on") or {}
        assert depends.get("secrets-init") == {
            "condition": "service_completed_successfully"
        }, name

    # Serving must not inherit SECRET_KEY_FILE.
    assert services["serving"]["environment"]["SECRET_KEY_FILE"] == ""


def test_production_overlay_still_requires_explicit_secret_key():
    prod = _load_yaml(PRODUCTION_COMPOSE)
    assert (
        prod["x-prod-backend-env"]["SECRET_KEY"]
        == "${SECRET_KEY:?must be set for production}"
    )
    assert (
        prod["services"]["worker-simulation-runner"]["environment"]["SECRET_KEY"]
        == "${SECRET_KEY:?must be set for production}"
    )
