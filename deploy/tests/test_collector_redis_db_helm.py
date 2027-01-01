"""Helm & compose tests verifying collector usage-stream Redis DB matches backend/worker REDIS_URL (OME-1816)."""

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


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


def _helm_render(*extra_args: str, base_values: str = "bundled.yaml") -> list[dict]:
    if shutil.which("helm") is None:
        pytest.skip("helm binary not installed")
    cmd = [
        "helm",
        "template",
        "futureagi",
        str(CHART_DIR),
        "-f",
        str(CHART_DIR / "examples" / base_values),
        *RENDER_ONLY_PEPPER,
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


def _env_names(docs: list[dict], component_name: str) -> list[str]:
    return [
        item["name"]
        for doc in docs
        if doc.get("kind") == "Deployment"
        and doc["metadata"]["labels"].get("app.kubernetes.io/component")
        == component_name
        for item in doc["spec"]["template"]["spec"]["containers"][0]["env"]
    ]


def _all_worker_redis_dbs(docs: list[dict]) -> dict[str, str]:
    dbs: dict[str, str] = {}
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        comp = doc.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/component", "")
        if comp in ("", "backend", "fi-collector", "agentcc-gateway"):
            continue
        containers = doc["spec"]["template"]["spec"]["containers"]
        env = {
            item["name"]: str(item["value"])
            for item in containers[0].get("env", [])
            if "value" in item
        }
        if "REDIS_URL" in env:
            dbs[comp] = _redis_db(env["REDIS_URL"])
    return dbs


def _redis_db(url: str) -> str:
    path = (urlparse(url).path or "").lstrip("/")
    return path if path.isdigit() else "0"


def _compose_env_dict(env_spec) -> dict[str, str]:
    if isinstance(env_spec, dict):
        return {str(k): str(v) for k, v in env_spec.items() if v is not None}
    out: dict[str, str] = {}
    for entry in env_spec or []:
        if isinstance(entry, str) and "=" in entry:
            k, v = entry.split("=", 1)
            out[k] = v
    return out


def test_helm_collector_redis_db_matches_backend_and_workers_default():
    docs = _helm_render()
    backend_env = _env_map(docs, "backend")
    collector_env = _env_map(docs, "fi-collector")
    worker_dbs = _all_worker_redis_dbs(docs)

    assert _redis_db(backend_env["REDIS_URL"]) == "0"
    assert collector_env["FI_AUTH_REDIS_DB"] == "0"
    assert worker_dbs, "Expected at least one worker Deployment with REDIS_URL"
    assert all(db == "0" for db in worker_dbs.values()), worker_dbs


def test_helm_collector_redis_db_ignores_agentcc_gateway_redis_db_7():
    """Setting agentccGateway.redis.db=7 must set AGENTCC_REDIS_DB=7 on the gateway
    while keeping fi-collector, backend, and workers aligned on REDIS_URL DB 0."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
        yaml.safe_dump(
            {
                "agentccGateway": {
                    "redis": {
                        "enabled": True,
                        "db": 7,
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
    gateway_env = _env_map(docs, "agentcc-gateway")
    worker_dbs = _all_worker_redis_dbs(docs)

    assert gateway_env["AGENTCC_REDIS_DB"] == "7"
    assert _redis_db(backend_env["REDIS_URL"]) == "0"
    assert collector_env["FI_AUTH_REDIS_DB"] == "0"
    assert worker_dbs
    assert all(db == "0" for db in worker_dbs.values()), worker_dbs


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
    worker_dbs = _all_worker_redis_dbs(docs)

    assert _redis_db(backend_env["REDIS_URL"]) == "4"
    assert collector_env["FI_AUTH_REDIS_DB"] == "4"
    assert worker_dbs
    assert all(db == "4" for db in worker_dbs.values()), worker_dbs


def test_helm_collector_redis_db_emitted_under_external_redis_tls():
    """Under external Redis TLS ($redisTls=true), FI_AUTH_REDIS_DB must still be
    emitted and match backend/worker REDIS_URL DB."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
        yaml.safe_dump(
            {
                "redis": {
                    "mode": "external",
                    "external": {
                        "host": "redis-tls.internal",
                        "port": 6380,
                        "tls": True,
                    },
                },
                "config": {
                    "extraEnv": {
                        "REDIS_URL": "rediss://redis-tls.internal:6380/5",
                    }
                },
            },
            tmp,
        )
        values_path = tmp.name

    try:
        docs = _helm_render("-f", values_path, base_values="external.yaml")
    finally:
        Path(values_path).unlink(missing_ok=True)

    backend_env = _env_map(docs, "backend")
    collector_env = _env_map(docs, "fi-collector")
    worker_dbs = _all_worker_redis_dbs(docs)

    assert _redis_db(backend_env["REDIS_URL"]) == "5"
    assert collector_env["FI_AUTH_REDIS_DB"] == "5"
    assert worker_dbs
    assert all(db == "5" for db in worker_dbs.values()), worker_dbs


def _render_with_values(values: dict, base_values: str) -> list[dict]:
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as tmp:
        yaml.safe_dump(values, tmp)
        tmp.flush()
        return _helm_render("-f", tmp.name, base_values=base_values)


@pytest.mark.parametrize(
    ("base_values", "values"),
    [
        ("bundled.yaml", {}),
        (
            "bundled.yaml",
            {"config": {"extraEnv": {"REDIS_URL": "redis://redis.internal:6379/6"}}},
        ),
        (
            "external.yaml",
            {
                "redis": {
                    "mode": "external",
                    "external": {"host": "redis-tls.internal", "tls": True},
                }
            },
        ),
    ],
    ids=["bundled", "own-redis-url", "external-tls"],
)
def test_helm_gateway_reads_usage_pauses_from_the_backends_redis(base_values, values):
    """The backend writes usage pauses to its REDIS_URL; the gateway's own state
    is in another database (4)."""
    config = {**values.get("config", {}), "usageEvents": True}
    docs = _render_with_values({**values, "config": config}, base_values)
    backend_env = _env_map(docs, "backend")
    gateway_env = _env_map(docs, "agentcc-gateway")

    assert gateway_env["AGENTCC_QUOTA_REDIS_URL"] == backend_env["REDIS_URL"]
    if "$(REDIS_PASSWORD)" in backend_env["REDIS_URL"]:
        names = _env_names(docs, "agentcc-gateway")
        # Kubernetes expands $(NAME) only from entries earlier in the list.
        assert names.index("REDIS_PASSWORD") < names.index("AGENTCC_QUOTA_REDIS_URL")


@pytest.mark.parametrize(
    ("backend_env", "gateway_env", "password"),
    [
        ({"REDIS_PASSWORD": "synthetic-own"}, {}, "synthetic-own"),
        ({"MY_PW": "synthetic-own"}, {}, "synthetic-own"),
        ({}, {"MY_PW": "synthetic-gateway"}, "synthetic-gateway"),
    ],
    ids=["own-redis-password", "own-variable", "variable-of-the-gateway"],
)
def test_helm_gateway_fills_in_the_variables_of_the_backends_url(
    backend_env, gateway_env, password
):
    name = next(iter(backend_env or gateway_env))
    url = f"rediss://:$({name})@redis.internal:6380/2?ssl_cert_reqs=required"
    values = {
        "config": {
            "usageEvents": True,
            "extraEnv": {"REDIS_URL": url, **backend_env},
        },
        "agentccGateway": {"extraEnv": gateway_env},
    }
    docs = _render_with_values(values, "bundled.yaml")
    names = _env_names(docs, "agentcc-gateway")

    assert _env_map(docs, "agentcc-gateway")["AGENTCC_QUOTA_REDIS_URL"] == url
    assert _env_map(docs, "agentcc-gateway")[name] == password
    # Kubernetes expands $(NAME) only from entries earlier in the list.
    assert names.index(name) < names.index("AGENTCC_QUOTA_REDIS_URL")
    assert len(names) == len(set(names))


def test_helm_gateway_follows_billing_events_set_through_extra_env():
    values = {"config": {"extraEnv": {"USAGE_EVENTS_ENABLED": "true"}}}
    docs = _render_with_values(values, "bundled.yaml")
    backend_env = _env_map(docs, "backend")
    gateway_env = _env_map(docs, "agentcc-gateway")

    assert backend_env["USAGE_EVENTS_ENABLED"] == "true"
    assert gateway_env["AGENTCC_QUOTA_REDIS_URL"] == backend_env["REDIS_URL"]


def test_helm_gateway_keeps_its_own_redis_without_billing_events():
    names = _env_names(_helm_render(), "agentcc-gateway")
    assert "AGENTCC_REDIS_DB" in names
    assert "AGENTCC_QUOTA_REDIS_URL" not in names
    assert "REDIS_PASSWORD" not in names


def test_compose_collector_redis_db_matches_backend_redis_url():
    """Both docker-compose.yml (combined standalone app) and
    docker-compose.distributed.yml (split backend + fi-collector) must keep
    the collector's Redis DB aligned with backend/worker REDIS_URL."""
    for compose_name in ("docker-compose.yml", "docker-compose.distributed.yml"):
        compose_path = REPO_ROOT / compose_name
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        services = data.get("services") or {}
        collector_svc = services.get("fi-collector") or services.get("app")
        assert collector_svc is not None, f"collector service missing in {compose_name}"
        collector_env = _compose_env_dict(collector_svc.get("environment"))
        assert "FI_AUTH_REDIS_ADDR" in collector_env, (
            f"FI_AUTH_REDIS_ADDR missing in {compose_name}"
        )
        collector_db = collector_env.get("FI_AUTH_REDIS_DB", "0")

        backend_svc = services.get("backend") or services.get("app")
        assert backend_svc is not None, f"backend service missing in {compose_name}"
        backend_env = _compose_env_dict(backend_svc.get("environment"))
        assert "REDIS_URL" in backend_env, f"REDIS_URL missing on backend in {compose_name}"
        backend_db = _redis_db(backend_env["REDIS_URL"])

        assert collector_db == backend_db, (
            f"{compose_name}: fi-collector DB {collector_db} != backend REDIS_URL DB {backend_db}"
        )


def test_helm_collector_cloud_deployment_follows_config_extra_env():
    default_env = _env_map(_helm_render(), "fi-collector")
    assert "CLOUD_DEPLOYMENT" not in default_env

    cloud_docs = _render_with_values(
        {"config": {"extraEnv": {"CLOUD_DEPLOYMENT": "US"}}},
        "bundled.yaml",
    )
    assert _env_map(cloud_docs, "fi-collector")["CLOUD_DEPLOYMENT"] == "US"

    override_docs = _render_with_values(
        {
            "config": {"extraEnv": {"CLOUD_DEPLOYMENT": "US"}},
            "fiCollector": {"extraEnv": {"CLOUD_DEPLOYMENT": "false"}},
        },
        "bundled.yaml",
    )
    assert _env_map(override_docs, "fi-collector")["CLOUD_DEPLOYMENT"] == "false"

    blank_docs = _render_with_values(
        {
            "config": {"extraEnv": {"CLOUD_DEPLOYMENT": "US"}},
            "fiCollector": {"extraEnv": {"CLOUD_DEPLOYMENT": ""}},
        },
        "bundled.yaml",
    )
    assert _env_map(blank_docs, "fi-collector").get("CLOUD_DEPLOYMENT", "") == ""
