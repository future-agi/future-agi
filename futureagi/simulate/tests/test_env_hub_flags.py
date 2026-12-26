from __future__ import annotations

import contextlib
import importlib
import importlib.util
import tomllib
from pathlib import Path

import pytest
import yaml
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = REPO_ROOT / "futureagi" / "docker-compose.yml"
ENV_REFERENCE_PATH = REPO_ROOT / "deploy" / "env-reference.toml"
ENV_REFERENCE_SCRIPT = REPO_ROOT / "scripts" / "env_reference.py"
UPDATE_SAFETY_SCRIPT = REPO_ROOT / "scripts" / "check_update_safety.py"

FLAG_NAMES = (
    "ENV_HUB_PUBLIC_API",
    "ENV_HUB_PRIVATE_PUBLISH",
    "ENV_HUB_PUBLIC_PUBLISH",
)
TTL_NAME = "ENV_HUB_CERTIFY_TTL_SECONDS"
DEFAULT_CERTIFY_TTL_SECONDS = 1800
ALL_ENV_HUB_SETTINGS = (*FLAG_NAMES, TTL_NAME)


def _load_script_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _settings_reload_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str | None],
):
    import tfc.settings.settings as settings_module

    for name in ALL_ENV_HUB_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for name, value in overrides.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    try:
        yield settings_module
    finally:
        for name in ALL_ENV_HUB_SETTINGS:
            monkeypatch.delenv(name, raising=False)
        importlib.reload(settings_module)


def _parse_compose_environment(entries) -> dict[str, str]:
    if isinstance(entries, dict):
        return {
            str(key): "" if value is None else str(value)
            for key, value in entries.items()
        }
    parsed: dict[str, str] = {}
    for entry in entries or []:
        key, separator, value = str(entry).partition("=")
        if separator:
            parsed[key] = value
    return parsed


def test_django_settings_expose_env_hub_defaults() -> None:
    for flag_name in FLAG_NAMES:
        assert getattr(django_settings, flag_name) is False

    ttl_value = getattr(django_settings, TTL_NAME)
    assert type(ttl_value) is int
    assert ttl_value == DEFAULT_CERTIFY_TTL_SECONDS


def test_settings_module_defaults_when_env_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _settings_reload_env(monkeypatch, {}) as settings_module:
        reloaded = importlib.reload(settings_module)
        for flag_name in FLAG_NAMES:
            assert getattr(reloaded, flag_name) is False
        assert getattr(reloaded, TTL_NAME) == DEFAULT_CERTIFY_TTL_SECONDS

    blank_overrides = dict.fromkeys(ALL_ENV_HUB_SETTINGS, "   ")
    with _settings_reload_env(monkeypatch, blank_overrides) as settings_module:
        reloaded = importlib.reload(settings_module)
        for flag_name in FLAG_NAMES:
            assert getattr(reloaded, flag_name) is False
        assert getattr(reloaded, TTL_NAME) == DEFAULT_CERTIFY_TTL_SECONDS


@pytest.mark.parametrize("flag_name", FLAG_NAMES)
def test_each_flag_enables_independently_on_reload(
    monkeypatch: pytest.MonkeyPatch, flag_name: str
) -> None:
    with _settings_reload_env(monkeypatch, {flag_name: "true"}) as settings_module:
        reloaded = importlib.reload(settings_module)
        for other_flag in FLAG_NAMES:
            assert getattr(reloaded, other_flag) is (other_flag == flag_name)


@pytest.mark.parametrize("flag_name", FLAG_NAMES)
def test_invalid_flag_refuses_settings_reload(
    monkeypatch: pytest.MonkeyPatch, flag_name: str
) -> None:
    with _settings_reload_env(monkeypatch, {flag_name: "maybe"}) as settings_module:
        with pytest.raises(ImproperlyConfigured, match=flag_name):
            importlib.reload(settings_module)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("", False),
        ("   ", False),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("no", False),
        ("off", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        ("on", True),
        (" true ", True),
    ],
)
def test_env_switch_parses_all_supported_boolean_tokens(
    monkeypatch: pytest.MonkeyPatch, raw_value: str, expected: bool
) -> None:
    from tfc.settings.settings import _env_switch

    monkeypatch.setenv("ENV_HUB_PUBLIC_API", raw_value)
    assert _env_switch("ENV_HUB_PUBLIC_API", False) is expected


@pytest.mark.parametrize("invalid_value", ["maybe", "2", "enabled", "disabled"])
def test_env_switch_rejects_unrecognized_tokens(
    monkeypatch: pytest.MonkeyPatch, invalid_value: str
) -> None:
    from tfc.settings.settings import _env_switch

    monkeypatch.setenv("ENV_HUB_PUBLIC_API", invalid_value)
    with pytest.raises(ImproperlyConfigured, match="ENV_HUB_PUBLIC_API"):
        _env_switch("ENV_HUB_PUBLIC_API", False)


@pytest.mark.parametrize(
    ("raw_value", "expected"), [("1", 1), ("900", 900), (" 3600 ", 3600)]
)
def test_certify_ttl_accepts_positive_integer_overrides(
    monkeypatch: pytest.MonkeyPatch, raw_value: str, expected: int
) -> None:
    with _settings_reload_env(monkeypatch, {TTL_NAME: raw_value}) as settings_module:
        reloaded = importlib.reload(settings_module)
        ttl_value = getattr(reloaded, TTL_NAME)
        assert type(ttl_value) is int
        assert ttl_value == expected


@pytest.mark.parametrize(
    "invalid_value", ["0", "-1", "-1800", "not-a-number", "1800.5"]
)
def test_certify_ttl_rejects_non_positive_or_non_integer_values(
    monkeypatch: pytest.MonkeyPatch, invalid_value: str
) -> None:
    with _settings_reload_env(
        monkeypatch, {TTL_NAME: invalid_value}
    ) as settings_module:
        with pytest.raises(ImproperlyConfigured, match=TTL_NAME):
            importlib.reload(settings_module)


def test_docker_compose_defines_defaults_for_env_hub_settings() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    backend_environment = _parse_compose_environment(
        compose["services"]["backend"]["environment"]
    )
    expected_defaults = {
        "ENV_HUB_PUBLIC_API": "${ENV_HUB_PUBLIC_API:-false}",
        "ENV_HUB_PRIVATE_PUBLISH": "${ENV_HUB_PRIVATE_PUBLISH:-false}",
        "ENV_HUB_PUBLIC_PUBLISH": "${ENV_HUB_PUBLIC_PUBLISH:-false}",
        "ENV_HUB_CERTIFY_TTL_SECONDS": "${ENV_HUB_CERTIFY_TTL_SECONDS:-1800}",
    }
    for key, expected_expression in expected_defaults.items():
        assert backend_environment.get(key) == expected_expression


def test_env_reference_documents_env_hub_settings_and_validates() -> None:
    reference_text = ENV_REFERENCE_PATH.read_text(encoding="utf-8")
    reference_data = tomllib.loads(reference_text)

    rows_by_key: dict[str, dict] = {}
    for part in reference_data["part"]:
        for section in part.get("section", []):
            for row in section.get("row", []):
                for key in row.get("keys", []):
                    rows_by_key[key] = row

    expected_defaults = {
        "ENV_HUB_PUBLIC_API": "`false`",
        "ENV_HUB_PRIVATE_PUBLISH": "`false`",
        "ENV_HUB_PUBLIC_PUBLISH": "`false`",
        "ENV_HUB_CERTIFY_TTL_SECONDS": "`1800`",
    }
    for key, expected_default in expected_defaults.items():
        assert key in rows_by_key, f"{key} missing from deploy/env-reference.toml"
        row = rows_by_key[key]
        assert row["default"] == expected_default
        assert set(row["setups"]) == {"S", "D", "H"}
        assert str(row["text"]).strip()

    env_reference_module = _load_script_module(
        "env_reference_check", ENV_REFERENCE_SCRIPT
    )
    assert env_reference_module.validate(reference_data) == []

    update_safety_module = _load_script_module(
        "update_safety_check", UPDATE_SAFETY_SCRIPT
    )
    parsed_rows = update_safety_module.env_rows(reference_text)
    for key in ALL_ENV_HUB_SETTINGS:
        assert key in parsed_rows
