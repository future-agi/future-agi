"""Static invariant tests for the scale compose overlay, allowlisted env, and gateway config."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml

SCALE_DIR = Path(__file__).resolve().parent
STACK_DIR = SCALE_DIR.parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import preflight

COMPOSE_SCALE_PATH = STACK_DIR / "docker-compose.scale.yml"
SCALE_ENV_PATH = STACK_DIR / "scale.env"
GATEWAY_SCALE_PATH = STACK_DIR / "gateway.scale.yaml"

EXPECTED_WORKERS = (
    "worker-default",
    "worker-exact-aggregation",
    "worker-tasks-s",
    "worker-tasks-l",
    "worker-tasks-xl",
    "worker-simulation-runner",
)


class _TaggedValue:
    def __init__(self, tag: str, value: Any) -> None:
        self.tag = tag
        self.value = value


class _ComposeSafeLoader(yaml.SafeLoader):
    pass


def _construct_tagged(
    loader: _ComposeSafeLoader, tag_suffix: str, node: yaml.Node
) -> _TaggedValue:
    if isinstance(node, yaml.SequenceNode):
        val = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        val = loader.construct_mapping(node, deep=True)
    else:
        val = loader.construct_scalar(node)
    return _TaggedValue(tag_suffix, val)


_ComposeSafeLoader.add_multi_constructor("!", _construct_tagged)


def _load_compose_scale() -> dict[str, Any]:
    return yaml.load(
        COMPOSE_SCALE_PATH.read_text(encoding="utf-8"), Loader=_ComposeSafeLoader
    )


def _parse_scale_env() -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in SCALE_ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _is_reset_empty_list(value: Any) -> bool:
    return (
        isinstance(value, _TaggedValue) and value.tag == "reset" and value.value == []
    )


def test_all_compose_networks_are_internal() -> None:
    doc = _load_compose_scale()
    networks = doc["networks"]
    for name in ("default", "link-public", "link-private", "executor"):
        assert networks[name]["internal"] is True, f"network {name} must be internal"


def test_ports_and_env_file_are_reset_on_critical_services() -> None:
    doc = _load_compose_scale()
    services = doc["services"]

    for name in ("backend", "agentcc-gateway", "mock-daytona"):
        assert _is_reset_empty_list(services[name]["ports"]), f"{name} must reset ports"

    for name in (
        "backend",
        "agentcc-gateway",
        "scale-omega-investigator",
        "worker-sql-workbench",
        *EXPECTED_WORKERS,
    ):
        assert _is_reset_empty_list(services[name]["env_file"]), (
            f"{name} must reset env_file directly (not inside YAML merge anchor)"
        )

    sql_wb = services["worker-sql-workbench"]
    sql_vols = sql_wb["volumes"]
    assert isinstance(sql_vols, _TaggedValue) and sql_vols.tag == "override"
    assert "scale-fixture-tls:/run/scale-fixture-tls:ro" in sql_vols.value
    assert "./e2e/stack/scale/preflight.py:/srv/scale/preflight.py:ro" in sql_vols.value
    assert "scale-fixture-init" in sql_wb["depends_on"]

    # Scratch-based agentcc-gateway has no Python runtime; do not mount preflight.py into it.
    gw_vols = services["agentcc-gateway"]["volumes"]
    assert isinstance(gw_vols, _TaggedValue) and gw_vols.tag == "override"
    assert not any("preflight.py" in str(v) for v in gw_vols.value)


def test_six_per_queue_workers_replace_monolithic_and_reading_workers() -> None:
    doc = _load_compose_scale()
    services = doc["services"]

    assert services["worker"]["profiles"] == ["disabled-in-scale"]
    assert services["worker-reading"]["profiles"] == ["disabled-in-scale"]

    expected_queues = {
        "worker-default": "default",
        "worker-exact-aggregation": "exact_aggregation",
        "worker-tasks-s": "tasks_s",
        "worker-tasks-l": "tasks_l",
        "worker-tasks-xl": "tasks_xl",
        "worker-simulation-runner": "simulation_runner",
    }

    for name, queue in expected_queues.items():
        svc = services[name]
        assert _is_reset_empty_list(svc["profiles"]), (
            f"{name} must clear profiles directly"
        )
        assert svc["cpuset"] == "0-5"
        env = svc["environment"]
        assert env["TEMPORAL_WORKER_RELOAD"] == "false"
        assert env["TEMPORAL_ALL_QUEUES"] == "false"
        assert env["TEMPORAL_TASK_QUEUE"] == queue
        assert env["PGBOUNCER_HOST"] == "pgbouncer"
        assert env["AGENTCC_INTERNAL_URL"] == "http://agentcc-gateway:8080"
        assert env["GOOGLE_APPLICATION_CREDENTIALS"] == "/dev/null"
        assert env["GOOGLE_CLOUD_PROJECT"] == "scale-mock"
        assert env["GOOGLE_API_KEY"] == "scale-mock"
        assert env["OPENAI_API_KEY"] == "scale-mock"
        assert env["ANTHROPIC_API_KEY"] == "scale-mock"
        assert env["AWS_REGION"] == ""
        assert "24" in str(env["TEMPORAL_MAX_CONCURRENT_ACTIVITIES"])

    sim_env = services["worker-simulation-runner"]["environment"]
    assert sim_env["HARNESS_PROVIDER"] == "hosted"
    assert sim_env["HOSTED_SANDBOX_PROVIDER"] == "daytona"
    assert sim_env["DAYTONA_API_URL"] == "http://mock-daytona:8080/api"


def test_pgbouncer_and_schema_bootstrap_db_routing() -> None:
    doc = _load_compose_scale()
    services = doc["services"]

    pgb = services["pgbouncer"]
    assert pgb["cpuset"] == "0-5"
    pgb_env = pgb["environment"]
    assert pgb_env["POOL_MODE"] == "transaction"
    assert pgb_env["SERVER_RESET_QUERY_ALWAYS"] == "1"
    assert pgb_env["IGNORE_STARTUP_PARAMETERS"] == "extra_float_digits,search_path"
    assert pgb_env["DEFAULT_POOL_SIZE"] == "40"
    assert pgb_env["MAX_CLIENT_CONN"] == "500"

    assert services["backend"]["environment"]["PGBOUNCER_HOST"] == "pgbouncer"
    bootstrap_env = services["postgres-schema-bootstrap"]["environment"]
    assert bootstrap_env["PGBOUNCER_HOST"] == "postgres"
    assert bootstrap_env["PG_DIRECT_HOST"] == "postgres"


def test_mock_daytona_mock_llm_and_omega_investigator_wiring() -> None:
    doc = _load_compose_scale()
    services = doc["services"]

    md = services["mock-daytona"]
    assert md["cpuset"] == "0-5"
    assert (
        md["environment"]["MOCK_DAYTONA_TLS_CERT"]
        == "/run/scale-fixture-tls/mock-daytona.crt"
    )
    assert (
        md["environment"]["MOCK_DAYTONA_TLS_KEY"]
        == "/run/scale-fixture-tls/mock-daytona.key"
    )
    assert "8443" in str(md["environment"]["MOCK_DAYTONA_TLS_PORT"])
    assert "https://mock-daytona:8443" in str(
        md["environment"]["MOCK_DAYTONA_PREVIEW_ORIGIN"]
    )

    ml = services["mock-llm"]
    assert ml["cpuset"] == "0-5"
    for key in (
        "MOCK_LLM_LATENCY_MIN_MS",
        "MOCK_LLM_LATENCY_MAX_MS",
        "MOCK_LLM_ERROR_RATE_429",
        "MOCK_LLM_ERROR_RATE_500",
        "MOCK_LLM_SEED",
    ):
        assert key in ml["environment"]

    omega = services["scale-omega-investigator"]
    assert omega["cpuset"] == "0-5"
    assert omega["entrypoint"] == ["python", "/srv/scale/omega_investigator.py"]
    assert omega["environment"]["ERROR_FEED_OMEGA_DELAY_SECONDS"] == "0"
    assert omega["environment"]["ERROR_FEED_GROUPING_BUDGET_ENFORCED"] == "false"

    # Every active scale service declared in the overlay must be pinned to CPUs 0-5.
    for name, svc in services.items():
        if svc.get("profiles") == ["disabled-in-scale"]:
            continue
        assert svc.get("cpuset") == "0-5", f"service {name} missing cpuset: 0-5"


def test_scale_env_contract_and_zero_external_keys() -> None:
    env = _parse_scale_env()
    assert preflight.audit_environ(env) == []
    assert env["ENV_TYPE"] == "test"
    assert env["DEBUG"] == "false"
    assert env["ENABLE_GRPC"] == "false"
    assert env["GRANIAN_RELOAD"] == "false"
    assert env["TEMPORAL_WORKER_RELOAD"] == "false"
    assert env["MOCK_LLM_LATENCY_MIN_MS"] == "1000"
    assert env["MOCK_LLM_LATENCY_MAX_MS"] == "3000"
    assert env["MOCK_LLM_ERROR_RATE_429"] == "0.01"
    assert env["MOCK_LLM_ERROR_RATE_500"] == "0.01"
    assert env["MOCK_DAYTONA_SCALE_MODE"] == "1"
    assert env["MOCK_DAYTONA_BOOT_MIN_MS"] == "15000"
    assert env["MOCK_DAYTONA_BOOT_MAX_MS"] == "30000"
    assert env["HOSTED_SANDBOX_PROVIDER"] == "daytona"
    assert env["DAYTONA_API_URL"] == "http://mock-daytona:8080/api"
    assert env["OPENAI_BASE_URL"] == "http://mock-llm:8080/v1"
    assert env["MODEL_SERVING_URL"] == "http://mock-llm:8080"
    assert env["AGENTCC_INTERNAL_URL"] == "http://agentcc-gateway:8080"
    assert env["ERROR_FEED_OMEGA_DELAY_SECONDS"] == "0"
    assert env["ERROR_FEED_GROUPING_BUDGET_ENFORCED"] == "false"
    services = _load_compose_scale()["services"]
    gw_env = services["agentcc-gateway"]["environment"]
    for blank_gw_key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "FI_API_KEY",
    ):
        assert gw_env[blank_gw_key] == "", (
            f"agentcc-gateway {blank_gw_key} must stay blank"
        )

    for placeholder_key, expected in preflight.APPROVED_PLACEHOLDER_ENV_VARS.items():
        assert env.get(placeholder_key) == expected, (
            f"{placeholder_key} must equal exact harmless placeholder {expected!r}"
        )
    for blank_key in (
        "GEMINI_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "E2B_API_KEY",
        "MAILGUN_API_KEY",
    ):
        assert env.get(blank_key) == "", (
            f"{blank_key} must be explicitly blank in scale.env"
        )


def test_gateway_scale_yaml_routes_only_to_mock_llm_with_250_pool() -> None:
    doc = yaml.safe_load(GATEWAY_SCALE_PATH.read_text(encoding="utf-8"))
    providers = doc["providers"]
    assert {"openai", "vertex", "anthropic", "gemini"} <= set(providers.keys())

    seen_models: set[str] = set()
    for pname, pcfg in providers.items():
        assert pcfg["base_url"] == "http://mock-llm:8080", (
            f"provider {pname} must target local mock-llm"
        )
        assert pcfg["max_concurrent"] == 250
        assert pcfg["conn_pool_size"] == 250
        for model in pcfg["models"]:
            assert model not in seen_models, f"duplicate model route: {model}"
            seen_models.add(model)

    for required_model in (
        "gpt-4o",
        "gpt-4o-mini",
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.7-flash",
        "claude-sonnet-4-20250514",
        "gemini-2.0-flash",
        "text-embedding-3-small",
    ):
        assert required_model in seen_models
