"""Helm render tests verifying collector usage-stream Redis DB matches backend REDIS_URL."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART_DIR = REPO_ROOT / "deploy" / "helm" / "futureagi"


def _helm_render(*extra_args: str) -> list[dict]:
    if shutil.which("helm") is None:
        pytest.skip("helm binary not installed")
    cmd = [
        "helm",
        "template",
        "futureagi",
        str(CHART_DIR),
        "-f",
        str(CHART_DIR / "examples" / "bundled.yaml"),
        *extra_args,
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


def _env_map(docs: list[dict], component_name: str) -> dict[str, str]:
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = doc.get("metadata", {}).get("labels", {})
        if labels.get("app.kubernetes.io/component") != component_name:
            continue
        containers = doc["spec"]["template"]["spec"]["containers"]
        return {
            item["name"]: str(item["value"])
            for item in containers[0].get("env", [])
            if "value" in item
        }
    raise AssertionError(f"Deployment for component {component_name!r} not found")


def _redis_db(url: str) -> str:
    path = (urlparse(url).path or "").lstrip("/")
    return path if path.isdigit() else "0"


def test_helm_collector_redis_db_matches_backend_default():
    docs = _helm_render()
    backend_env = _env_map(docs, "backend")
    collector_env = _env_map(docs, "fi-collector")

    assert _redis_db(backend_env["REDIS_URL"]) == "0"
    assert collector_env["FI_AUTH_REDIS_DB"] == "0"


def test_helm_collector_redis_db_follows_redis_url_override():
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
        yaml.safe_dump(
            {
                "config": {
                    "extraEnv": {
                        "REDIS_URL": "redis://:secret@redis.internal:6379/4",
                    }
                }
            },
            tmp,
        )
        values_path = tmp.name

    try:
        docs = _helm_render("-f", values_path)
    finally:
        Path(values_path).unlink(missing_ok=True)

    backend_env = _env_map(docs, "backend")
    collector_env = _env_map(docs, "fi-collector")

    assert _redis_db(backend_env["REDIS_URL"]) == "4"
    assert collector_env["FI_AUTH_REDIS_DB"] == "4"
