"""Every shipped Compose service bounds container stdout/stderr log growth."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = ROOT / ".env.example"
ENV_REFERENCE_SCRIPT = ROOT / "scripts" / "env_reference.py"

EXPECTED_LOGGING = {
    "driver": "${DOCKER_LOG_DRIVER:-json-file}",
    "options": {
        "max-size": "${DOCKER_LOG_MAX_SIZE:-50m}",
        "max-file": "${DOCKER_LOG_MAX_FILE:-3}",
    },
}
LOGGING_ENV_KEYS = frozenset(
    {"DOCKER_LOG_DRIVER", "DOCKER_LOG_MAX_SIZE", "DOCKER_LOG_MAX_FILE"}
)


def _load_env_reference():
    spec = importlib.util.spec_from_file_location("env_reference", ENV_REFERENCE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("relative", "min_services"),
    [
        ("docker-compose.yml", 5),
        ("docker-compose.distributed.yml", 40),
    ],
)
def test_every_compose_service_has_bounded_log_rotation(
    relative: str, min_services: int
) -> None:
    doc = yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))
    services = doc.get("services") or {}
    assert len(services) >= min_services

    missing_or_wrong = {
        name: (spec or {}).get("logging")
        for name, spec in services.items()
        if (spec or {}).get("logging") != EXPECTED_LOGGING
    }
    assert not missing_or_wrong, (
        f"{relative} services without default logging: {missing_or_wrong}"
    )


def test_compose_logging_variables_are_documented_and_advertised() -> None:
    env_reference = _load_env_reference()
    ref = env_reference.load()
    assert env_reference.validate(ref) == []

    rows_by_key = {
        key: row
        for row in env_reference.rows(ref)
        for key in row["keys"]
        if key in LOGGING_ENV_KEYS
    }
    assert set(rows_by_key) == LOGGING_ENV_KEYS
    for key, row in rows_by_key.items():
        assert set(row["setups"]) == {"S", "D"}, key

    example_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for key in sorted(LOGGING_ENV_KEYS):
        assert f"# {key}=" in example_text
