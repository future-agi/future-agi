"""Verify Compose model serving receives only its explicit env allowlist."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

ALLOWED_SERVING_ENV_KEYS = frozenset(
    {
        "DEFAULT_EMBEDDING_MODEL",
        "TEXT_EMBEDDING_MODEL",
        "SYN_DATA_EMBEDDING_MODEL",
        "IMAGE_EMBEDDING_MODEL",
        "IMAGE_TEXT_EMBEDDING_MODEL",
        "AUDIO_EMBEDDING_MODEL",
        "MODEL_LOADING_TIMEOUT",
        "MODEL_LOADING_RETRIES",
        "MODEL_LOADING_RETRY_DELAY",
        "MAX_MODELS_IN_MEMORY",
        "MODEL_UNLOAD_AFTER_SECONDS",
        "ENABLE_MODEL_UNLOADING",
        "REQUEST_TIMEOUT",
        "MAX_BATCH_SIZE",
        "ENABLE_BATCHING",
        "AUDIO_INFER_CONCURRENCY",
        "MODEL_SERVING_HOST",
        "MODEL_SERVING_PORT",
        "MODEL_SERVING_MAX_REQUEST_MODELS",
        "MODEL_SERVING_MAX_MODEL_BYTES",
        "MODEL_SERVING_STAGING_MAX_AGE_HOURS",
        "ENABLE_DOCS",
        "CORS_ORIGINS",
        "LOG_LEVEL",
        "LOG_FORMAT",
        "ENABLE_PERFORMANCE_LOGGING",
        "OTEL_ENABLED",
        "OTEL_SERVICE_NAME",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_TRACES_SAMPLER_ARG",
        "APP_VERSION",
        "ENVIRONMENT",
        "SENTRY_DSN",
        "SENTENCE_TRANSFORMERS_HOME",
        "HF_ENDPOINT",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "MODEL_SERVING_API_TOKEN",
        "MODEL_SERVING_API_TOKEN_FILE",
        "STORAGE_BACKEND",
        "S3_ENDPOINT_URL",
        "S3_ENDPOINT",
        "S3_SECURE",
        "MINIO_URL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)

PASSTHROUGH_ENV = {
    "HTTP_PROXY": "http://proxy.internal:3128",
    "HTTPS_PROXY": "http://proxy.internal:3128",
    "NO_PROXY": "localhost,127.0.0.1,backend",
    "http_proxy": "http://proxy.internal:3128",
    "https_proxy": "http://proxy.internal:3128",
    "no_proxy": "localhost,127.0.0.1,backend",
    "MODEL_SERVING_API_TOKEN": "test-serving-bearer-token",
    "MODEL_SERVING_API_TOKEN_FILE": "/run/secrets/serving_token",
    "STORAGE_BACKEND": "minio",
    "S3_ENDPOINT_URL": "http://minio:9000",
    "S3_ENDPOINT": "minio:9000",
    "S3_SECURE": "false",
    "MINIO_URL": "http://localhost:9005",
    "SSL_CERT_FILE": "/etc/ssl/certs/custom-ca.pem",
    "SSL_CERT_DIR": "/etc/ssl/certs",
    "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/custom-ca.pem",
    "CURL_CA_BUNDLE": "/etc/ssl/certs/custom-ca.pem",
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
}

FORBIDDEN_BACKEND_KEYS = (
    "SECRET_KEY",
    "SECRET_KEY_FILE",
    "ENV_TYPE",
    "BASE_URL",
    "PG_PASSWORD",
    "CH_PASSWORD",
    "CLICKHOUSE_PASSWORD",
    "REDIS_PASSWORD",
    "MINIO_ROOT_PASSWORD",
    "AGENTCC_ADMIN_TOKEN",
    "AGENTCC_INTERNAL_API_KEY",
    "CODE_EXECUTOR_API_TOKEN",
    "UNRELATED_DOTENV_KEY",
)


def _render_serving_env(
    tmp_path: Path, *, include_production: bool
) -> dict[str, object]:
    env_file = tmp_path / ".env.test"
    env_lines = [
        "FUTURE_AGI_VERSION=v1.68.0",
        "FI_COLLECTOR_VERSION=v1.0.0",
        "AGENTCC_GATEWAY_VERSION=v1.0.0",
        "CODE_EXECUTOR_VERSION=v1.0.0",
        "FRONTEND_VERSION=v1.68.0",
        "SERVING_VERSION=v1.68.0",
        "SIMULATION_RUNNER_VERSION=v1.68.0",
        "CH_PASSWORD=test-ch-password",
        "CLICKHOUSE_PASSWORD=test-ch-password",
        "REDIS_PASSWORD=test-redis-password",
        "BASE_URL=https://api.example.com",
        "FRONTEND_URL=https://app.example.com",
        "SECRET_KEY=test-secret-key-32-bytes-minimum-value",
        "AGENTCC_INTERNAL_API_KEY=test-internal-api-key",
        "AGENTCC_ADMIN_TOKEN=test-admin-token",
        "CODE_EXECUTOR_API_TOKEN=test-exec-token",
        "PG_PASSWORD=test-pg-password",
        "MINIO_ROOT_PASSWORD=test-minio-password",
        "PROPERTY_CATALOG_API_PASSWORD=test-catalog-api-password",
        "PROPERTY_CATALOG_CONSUMER_PASSWORD=test-catalog-consumer-password",
        "VAR=test-var",
        "VITE_HOST_API=test-vite-host-api",
        "UNRELATED_DOTENV_KEY=should-not-enter-serving",
        *[f"{k}={v}" for k, v in PASSTHROUGH_ENV.items()],
    ]
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    admin_dir = tmp_path / "admin-env"
    admin_dir.mkdir(mode=0o700, exist_ok=True)
    (admin_dir / "backend.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n", encoding="utf-8"
    )
    (admin_dir / "gateway.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n"
        "AGENTCC_CONTROL_PLANE_TOKEN=test-admin-token\n",
        encoding="utf-8",
    )

    cmd = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(REPO_ROOT / "docker-compose.distributed.yml"),
    ]
    if include_production:
        cmd.extend(["-f", str(REPO_ROOT / "deploy" / "docker-compose.production.yml")])
    cmd.append("config")

    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env={**os.environ, "FI_ADMIN_ENV_DIR": str(admin_dir)},
        capture_output=True,
        text=True,
        check=True,
    )
    rendered = yaml.safe_load(proc.stdout)
    serving = rendered["services"]["serving"]
    assert not serving.get("env_file")
    return serving.get("environment") or {}


def test_distributed_serving_env_uses_explicit_allowlist_only(tmp_path):
    serving_env = _render_serving_env(tmp_path, include_production=False)
    unexpected = set(serving_env.keys()) - ALLOWED_SERVING_ENV_KEYS
    assert unexpected == set()
    for forbidden in FORBIDDEN_BACKEND_KEYS:
        assert forbidden not in serving_env
    for key, value in PASSTHROUGH_ENV.items():
        assert str(serving_env.get(key)) == value


def test_production_overlay_serving_env_uses_explicit_allowlist_only(tmp_path):
    serving_env = _render_serving_env(tmp_path, include_production=True)
    unexpected = set(serving_env.keys()) - ALLOWED_SERVING_ENV_KEYS
    assert unexpected == set()
    for forbidden in FORBIDDEN_BACKEND_KEYS:
        assert forbidden not in serving_env
    for key, value in PASSTHROUGH_ENV.items():
        assert str(serving_env.get(key)) == value
