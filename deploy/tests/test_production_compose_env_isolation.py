"""Verify production Compose overlay does not inherit root .env into backend."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


# What the production overlay does not render without.
PRODUCTION_ENV = (
    "FUTURE_AGI_VERSION=v1.66.0",
    "FI_COLLECTOR_VERSION=v1.0.0",
    "AGENTCC_GATEWAY_VERSION=v1.0.0",
    "CODE_EXECUTOR_VERSION=v1.0.0",
    "CH_PASSWORD=test-ch-password",
    "CLICKHOUSE_PASSWORD=test-ch-password",
    "REDIS_PASSWORD=test-redis-password",
    "BASE_URL=https://api.example.com",
    "FRONTEND_URL=https://app.example.com",
    "SECRET_KEY=test-secret-key-32-bytes-minimum-value",
    "AGENTCC_INTERNAL_API_KEY=test-internal-api-key",
    "AGENTCC_ADMIN_TOKEN=test-admin-token",
    "PG_PASSWORD=test-pg-password",
    "MINIO_ROOT_PASSWORD=test-minio-password",
    "PROPERTY_CATALOG_API_PASSWORD=test-catalog-api-password",
    "PROPERTY_CATALOG_CONSUMER_PASSWORD=test-catalog-consumer-password",
    "FRONTEND_VERSION=test-frontend_version",
    "SERVING_VERSION=test-serving_version",
    "SIMULATION_RUNNER_VERSION=test-simulation_runner_version",
    "VAR=test-var",
    "VITE_HOST_API=test-vite_host_api",
)
TOPICS_POSTGRES_ENV = ("TOPICS_READER_CONNECTIONS", "TOPICS_READ_WORK_MEM")


def _production_files(tmp_path, *settings: str) -> tuple[Path, Path]:
    """The production env file, with ``settings`` in it, and the directory of
    the protected service env files the admin tokens come from."""
    prod_env = tmp_path / ".env.production"
    prod_env.write_text(
        "\n".join([*PRODUCTION_ENV, *settings]) + "\n", encoding="utf-8"
    )
    admin_dir = tmp_path / "admin-env"
    admin_dir.mkdir(mode=0o700)
    (admin_dir / "backend.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n", encoding="utf-8"
    )
    (admin_dir / "gateway.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n"
        "AGENTCC_CONTROL_PLANE_TOKEN=test-admin-token\n",
        encoding="utf-8",
    )
    return prod_env, admin_dir


@pytest.mark.parametrize("values", [("4", "64MB"), (None, None)], ids=["set", "unset"])
def test_production_compose_passes_what_topics_pages_may_take_of_postgres(
    tmp_path, values
):
    """The one way an operator short of connections has to hold them back: as
    set in the production env file, in the API and every worker. Left out, the
    containers get neither, and size themselves."""
    expected = dict(zip(TOPICS_POSTGRES_ENV, values, strict=True))
    prod_env, admin_dir = _production_files(
        tmp_path, *(f"{key}={value}" for key, value in expected.items() if value)
    )
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(prod_env),
            "-f",
            str(REPO_ROOT / "docker-compose.distributed.yml"),
            "-f",
            str(REPO_ROOT / "deploy" / "docker-compose.production.yml"),
            # The per-queue workers too.
            "--profile",
            "workers",
            "config",
        ],
        cwd=str(REPO_ROOT),
        env={
            **{k: v for k, v in os.environ.items() if k not in expected},
            "FI_ADMIN_ENV_DIR": str(admin_dir),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    services = yaml.safe_load(proc.stdout)["services"]
    for name in ("backend", "worker", "worker-default", "worker-tasks-xl"):
        environment = services[name]["environment"]
        assert {key: environment.get(key) for key in expected} == expected, name


def _render_hub_overlay(tmp_path, *settings: str) -> subprocess.CompletedProcess:
    certificates = tmp_path / "client"
    certificates.mkdir()
    prod_env, admin_dir = _production_files(
        tmp_path,
        "OMEGA_HUB_PUBLIC_API_URL=https://api.example.com/omega-hub/v1",
        "OMEGA_HUB_APP_URL=https://app.example.com/dashboard/hub",
        "OMEGA_HUB_CHECKER_TOKEN=test-checker-token",
        "OMEGA_HUB_CHECKER_VERSION=v1.0.0",
        "OMEGA_HUB_RUNNER_IMAGE=registry.example.com/runner@sha256:" + "1" * 64,
        "OMEGA_HUB_RUNNER_DOCKER_HOST=tcp://runner.example.com:2376",
        f"OMEGA_HUB_RUNNER_TLS_DIR={certificates}",
        *settings,
    )
    files = (
        "docker-compose.distributed.yml",
        "deploy/docker-compose.production.yml",
        "deploy/docker-compose.production.hub.yml",
    )
    return subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(prod_env),
            *(arg for name in files for arg in ("-f", str(REPO_ROOT / name))),
            "config",
        ],
        cwd=str(REPO_ROOT),
        env={
            **{k: v for k, v in os.environ.items() if k != "OMEGA_HUB_URL"},
            "FI_ADMIN_ENV_DIR": str(admin_dir),
        },
        capture_output=True,
        text=True,
    )


# The checker's own client, with the address it is given: the request of its first claim.
CLAIM_WITH_THE_CHECKERS_CLIENT = """
const { registryClient } = await import(process.argv[1]);
const fetchImpl = async (url) => { console.log(url); return new Response(null, { status: 204 }); };
await registryClient({ baseUrl: process.argv[2], token: "t", checkerId: "c", fetchImpl }).claim();
"""


def test_production_hub_overlay_gives_the_checker_settings_it_accepts(tmp_path):
    """No other Compose file has the checker, so what the overlay leaves out it
    does not get: it would look for the Hub API on itself, and talk to the
    runner host without TLS."""
    proc = _render_hub_overlay(tmp_path, "OMEGA_HUB_URL=https://api.example.com")
    assert proc.returncode == 0, proc.stderr
    services = yaml.safe_load(proc.stdout)["services"]
    assert "hub-runner" not in services
    checker = services["hub-checker"]
    environment = checker["environment"]
    client = REPO_ROOT / "services" / "omega-hub-checker" / "src" / "client.mjs"
    claim = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            CLAIM_WITH_THE_CHECKERS_CLIENT,
            client.as_uri(),
            environment["OMEGA_HUB_URL"],
        ],
        capture_output=True,
        text=True,
    )
    assert claim.returncode == 0, claim.stderr
    assert (
        claim.stdout.strip()
        == "https://api.example.com/omega-hub/internal/checker/claim"
    )
    assert environment["DOCKER_HOST"] == "tcp://runner.example.com:2376"
    assert environment["DOCKER_TLS_VERIFY"] == "1"
    mounted = {volume["target"]: volume["source"] for volume in checker["volumes"]}
    assert mounted[environment["DOCKER_CERT_PATH"]] == str(tmp_path / "client")


def test_production_hub_overlay_needs_the_address_of_the_api(tmp_path):
    proc = _render_hub_overlay(tmp_path)
    assert proc.returncode != 0
    assert "OMEGA_HUB_URL" in proc.stderr
    assert "HTTPS address" in proc.stderr


def test_production_compose_backend_ignores_root_dotenv_password_reset_override(
    tmp_path,
):
    prod_env, admin_dir = _production_files(
        tmp_path,
        "OSS_RETURN_PASSWORD_RESET_LINK=false",
        "CORS_RESTRICT_TO_UI=true",
        "CORS_ALLOWED_ORIGINS=https://app.example.com,https://tools.example.com",
        "EXTRA_CSRF_ORIGINS=https://second.example.com",
    )

    # Simulate a checkout root .env carrying a local password-reset opt-in.
    root_dotenv = REPO_ROOT / ".env"
    existed = root_dotenv.exists()
    original = root_dotenv.read_text(encoding="utf-8") if existed else None
    try:
        root_dotenv.write_text(
            "OSS_RETURN_PASSWORD_RESET_LINK=true\nLOCAL_ONLY_BLEED_TEST=leaked\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(prod_env),
                "-f",
                str(REPO_ROOT / "docker-compose.distributed.yml"),
                "-f",
                str(REPO_ROOT / "deploy" / "docker-compose.production.yml"),
                "config",
            ],
            cwd=str(REPO_ROOT),
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k
                    not in {
                        "OSS_RETURN_PASSWORD_RESET_LINK",
                        "CORS_RESTRICT_TO_UI",
                        "CORS_ALLOWED_ORIGINS",
                        "CORS_ALLOWED_ORIGIN_REGEXES",
                        "EXTRA_CSRF_ORIGINS",
                    }
                },
                "FI_ADMIN_ENV_DIR": str(admin_dir),
            },
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        if existed and original is not None:
            root_dotenv.write_text(original, encoding="utf-8")
        elif root_dotenv.exists():
            root_dotenv.unlink()

    rendered = yaml.safe_load(proc.stdout)
    backend_env = rendered["services"]["backend"].get("environment", {})
    assert str(backend_env.get("OSS_RETURN_PASSWORD_RESET_LINK")).lower() == "false"
    assert "LOCAL_ONLY_BLEED_TEST" not in backend_env
    assert backend_env.get("AGENTCC_ADMIN_TOKEN") == "test-admin-token"
    # The backend reads no .env here, so the overlay has to pass the origins on.
    assert (
        backend_env.get("CORS_ALLOWED_ORIGINS")
        == "https://app.example.com,https://tools.example.com"
    )
    assert not backend_env.get("CORS_ALLOWED_ORIGIN_REGEXES")
    assert backend_env.get("EXTRA_CSRF_ORIGINS") == "https://second.example.com"


# Each Insights key: a value an operator sets, and the one used when left out.
INSIGHTS_ENV = {
    "TOPICS_LIVE": ("off", "on"),
    "TOPICS_MAX_UNITS_PER_DAY": ("500", "20000"),
    "TOPICS_MAP": ("off", "on"),
    "TOPICS_EXPLORE": ("off", "on"),
    "INSIGHTS_HUB": ("off", "on"),
    "WHY_EXPLAINER": ("off", "on"),
    "ASK_VERSION_SPLIT": ("off", "on"),
}
INSIGHTS_SET = tuple(f"{key}={value}" for key, (value, _) in INSIGHTS_ENV.items())
REQUIRED_PRODUCTION_ENV = (
    "FUTURE_AGI_VERSION=v1.66.0",
    "FI_COLLECTOR_VERSION=v1.0.0",
    "AGENTCC_GATEWAY_VERSION=v1.0.0",
    "CODE_EXECUTOR_VERSION=v1.0.0",
    "CH_PASSWORD=test-ch-password",
    "CLICKHOUSE_PASSWORD=test-ch-password",
    "REDIS_PASSWORD=test-redis-password",
    "BASE_URL=https://api.example.com",
    "FRONTEND_URL=https://app.example.com",
    "SECRET_KEY=test-secret-key-32-bytes-minimum-value",
    "AGENTCC_INTERNAL_API_KEY=test-internal-api-key",
    "AGENTCC_ADMIN_TOKEN=test-admin-token",
    "PG_PASSWORD=test-pg-password",
    "MINIO_ROOT_PASSWORD=test-minio-password",
    "PROPERTY_CATALOG_API_PASSWORD=test-catalog-api-password",
    "PROPERTY_CATALOG_CONSUMER_PASSWORD=test-catalog-consumer-password",
    "FRONTEND_VERSION=test-frontend_version",
    "SERVING_VERSION=test-serving_version",
    "SIMULATION_RUNNER_VERSION=test-simulation_runner_version",
    "VITE_HOST_API=test-vite_host_api",
)


def _render(tmp_path, env_lines: tuple[str, ...], *args: str, **env: str) -> dict:
    """What Compose renders for ``args`` from an env file of ``env_lines``.
    With an env file given, Compose does not read the checkout's .env for the
    values it fills in."""
    env_file = tmp_path / "compose.env"
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    proc = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), *args, "config"],
        cwd=str(REPO_ROOT),
        env={**{k: v for k, v in os.environ.items() if k not in INSIGHTS_ENV}, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return yaml.safe_load(proc.stdout)


def _render_production(tmp_path, extra: tuple[str, ...]) -> dict:
    """The production overlay, from an env file with the required keys and
    ``extra``."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    admin_dir = tmp_path / "admin-env"
    admin_dir.mkdir(mode=0o700)
    (admin_dir / "backend.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n", encoding="utf-8"
    )
    (admin_dir / "gateway.env").write_text(
        "AGENTCC_ADMIN_TOKEN=test-admin-token\n"
        "AGENTCC_CONTROL_PLANE_TOKEN=test-admin-token\n",
        encoding="utf-8",
    )
    return _render(
        tmp_path,
        (*REQUIRED_PRODUCTION_ENV, *extra),
        "-f",
        str(REPO_ROOT / "docker-compose.distributed.yml"),
        "-f",
        str(REPO_ROOT / "deploy" / "docker-compose.production.yml"),
        # The per-queue workers too.
        "--profile",
        "workers",
        FI_ADMIN_ENV_DIR=str(admin_dir),
    )


def _assert_insights_env(set_: dict, left_out: dict, services: tuple[str, ...]):
    for name in services:
        for key, (value, default) in INSIGHTS_ENV.items():
            for config, expected in ((set_, value), (left_out, default)):
                environment = config["services"][name]["environment"]
                assert environment.get(key) == expected, (name, key)


def test_production_compose_passes_the_insights_settings_to_api_and_workers(
    tmp_path,
):
    """The production backend reads only its protected env file, so the
    Insights switches and limits reach the API and the workers through the
    Compose environment: as set in the production env file, or the backend's
    own default when left out."""
    _assert_insights_env(
        _render_production(tmp_path / "set", INSIGHTS_SET),
        _render_production(tmp_path / "left-out", ()),
        ("backend", "worker", "worker-default", "worker-tasks-l"),
    )


def test_standalone_compose_passes_the_insights_settings(tmp_path):
    base = ("-f", str(REPO_ROOT / "docker-compose.yml"))
    _assert_insights_env(
        _render(tmp_path, INSIGHTS_SET, *base), _render(tmp_path, (), *base), ("app",)
    )


def test_an_empty_topics_map_stays_empty(tmp_path):
    """The backend reads an empty TOPICS_MAP as off, so Compose passes it on
    empty instead of filling in the default."""
    base = ("-f", str(REPO_ROOT / "docker-compose.yml"))
    standalone = _render(tmp_path, ("TOPICS_MAP=",), *base)
    production = _render_production(tmp_path / "empty", ("TOPICS_MAP=",))
    for config, name in ((standalone, "app"), (production, "backend")):
        assert config["services"][name]["environment"]["TOPICS_MAP"] == "", name
