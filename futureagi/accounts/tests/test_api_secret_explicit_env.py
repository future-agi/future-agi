"""The API-secret pepper is derived from SECRET_KEY only on an explicit local or test ENV_TYPE (TH-11028).

Settings fill ``ENV_TYPE = "local"`` whenever the process environment leaves it
unset (docs/th11028/FINDINGS.md), so ``settings.ENV_TYPE == "local"`` alone is no
evidence that anyone chose a local install. A production migrate job started
without ``ENV_TYPE`` and without ``FI_API_SECRET_PEPPER`` would otherwise seal
every API key (accounts 0027) under a pepper derived from SECRET_KEY, which the
running app, configured with the real pepper, can never verify.

Rule under test: with no pepper configured, the derive path needs ENV_TYPE
``local`` or ``test`` in the process environment. Anything else is refused with an
error that names FI_API_SECRET_PEPPER and ENV_TYPE and quotes no secret or pepper.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings
from django.test import override_settings

from accounts import api_secrets
from accounts.api_secrets import ApiSecretConfigError
from accounts.models import OrgApiKey
from accounts.tests.api_secret_migration_probes import (
    BEFORE,
    SCHEMA,
    SEAL,
    applied,
    migrate_to,
    migrate_to_latest,
    plaintext_ids,
    seed_plaintext_keys,
    two_tenants,
)

# Made up for these tests; neither is a real secret.
SECRET_KEY = "th11028-made-up-secret-key-0123456789abcdef"
CONFIGURED_PEPPER = "th11028-configured-pepper-0123456789abcdef"
WHAT_TO_SET = (
    "set FI_API_SECRET_PEPPER (production) or ENV_TYPE=local/test (development)"
)


def _derived_pepper() -> bytes:
    return api_secrets.local_pepper_from_secret_key(SECRET_KEY.encode())


def _assert_names_the_settings_and_quotes_no_secret(message: str) -> None:
    assert "FI_API_SECRET_PEPPER" in message
    assert "ENV_TYPE" in message
    assert WHAT_TO_SET in message
    derived = _derived_pepper().decode()
    for value in (
        SECRET_KEY,
        derived,
        api_secrets.pepper_id(_derived_pepper()),
        CONFIGURED_PEPPER,
    ):
        assert value not in message


@pytest.fixture
def no_env_type(monkeypatch):
    monkeypatch.delenv("ENV_TYPE", raising=False)
    monkeypatch.delenv("FI_API_SECRET_PEPPER", raising=False)
    api_secrets._resolve_peppers.cache_clear()
    yield
    api_secrets._resolve_peppers.cache_clear()


class TestImplicitLocalIsRefused:
    # The value settings fill in when the environment leaves ENV_TYPE unset, and
    # the value a settings module may carry without the environment choosing it.
    @pytest.mark.parametrize("settings_env_type", ["local", "test", "LOCAL"])
    def test_no_pepper_and_env_type_only_from_settings_is_refused(
        self, no_env_type, settings_env_type
    ):
        with override_settings(
            API_SECRET_PEPPER="", ENV_TYPE=settings_env_type, SECRET_KEY=SECRET_KEY
        ):
            with pytest.raises(ApiSecretConfigError) as caught:
                api_secrets.peppers()
            _assert_names_the_settings_and_quotes_no_secret(str(caught.value))
            # Every path that needs the pepper refuses the same way.
            with pytest.raises(ApiSecretConfigError):
                api_secrets.hash_secret("anything")
            with pytest.raises(ApiSecretConfigError):
                api_secrets.verify_secret("", "", "anything")
            with pytest.raises(ApiSecretConfigError):
                api_secrets.seal("anything", recoverable=False)

    def test_no_pepper_and_no_env_type_anywhere_is_refused(self, no_env_type):
        # The module's own fallback, for a process whose settings define no ENV_TYPE.
        with override_settings(API_SECRET_PEPPER="", SECRET_KEY=SECRET_KEY):
            del settings.ENV_TYPE
            with pytest.raises(ApiSecretConfigError) as caught:
                api_secrets.peppers()
            _assert_names_the_settings_and_quotes_no_secret(str(caught.value))

    @pytest.mark.parametrize("environment_value", ["", " ", "production", "staging"])
    def test_an_environment_value_other_than_local_or_test_is_refused(
        self, no_env_type, monkeypatch, environment_value
    ):
        monkeypatch.setenv("ENV_TYPE", environment_value)
        with override_settings(
            API_SECRET_PEPPER="", ENV_TYPE="local", SECRET_KEY=SECRET_KEY
        ):
            with pytest.raises(ApiSecretConfigError) as caught:
                api_secrets.peppers()
            _assert_names_the_settings_and_quotes_no_secret(str(caught.value))

    def test_production_settings_are_still_refused_with_a_local_environment(
        self, no_env_type, monkeypatch
    ):
        monkeypatch.setenv("ENV_TYPE", "local")
        with override_settings(
            API_SECRET_PEPPER="", ENV_TYPE="production", SECRET_KEY=SECRET_KEY
        ):
            with pytest.raises(ApiSecretConfigError) as caught:
                api_secrets.peppers()
            _assert_names_the_settings_and_quotes_no_secret(str(caught.value))


class TestExplicitChoicesAreUnchanged:
    @pytest.mark.parametrize(
        "environment_value", ["local", "test", "Local", "TEST", " local "]
    )
    def test_explicit_local_or_test_derives_the_pepper_from_secret_key(
        self, no_env_type, monkeypatch, environment_value
    ):
        monkeypatch.setenv("ENV_TYPE", environment_value)
        with override_settings(
            API_SECRET_PEPPER="",
            ENV_TYPE=environment_value.strip().lower(),
            SECRET_KEY=SECRET_KEY,
        ):
            current, known = api_secrets.peppers()
        assert current.key == _derived_pepper()
        assert known == {current.id: current}

    @pytest.mark.parametrize("environment_value", [None, "local", "production"])
    @pytest.mark.parametrize("settings_env_type", ["local", "production"])
    def test_a_configured_pepper_is_used_whatever_env_type_says(
        self, no_env_type, monkeypatch, environment_value, settings_env_type
    ):
        if environment_value is not None:
            monkeypatch.setenv("ENV_TYPE", environment_value)
        with override_settings(
            API_SECRET_PEPPER=CONFIGURED_PEPPER,
            ENV_TYPE=settings_env_type,
            SECRET_KEY=SECRET_KEY,
        ):
            current, _known = api_secrets.peppers()
        assert current.key == CONFIGURED_PEPPER.encode()

    def test_a_short_configured_pepper_is_still_refused(self, no_env_type):
        with override_settings(
            API_SECRET_PEPPER="short", ENV_TYPE="local", SECRET_KEY=SECRET_KEY
        ):
            with pytest.raises(ApiSecretConfigError, match="at least 32"):
                api_secrets.peppers()


@pytest.mark.django_db(transaction=True)
def test_migration_0027_without_an_explicit_env_type_refuses_before_writing(
    no_env_type,
):
    tenants = two_tenants()
    try:
        old_apps = migrate_to(BEFORE)
        keys = seed_plaintext_keys(old_apps, tenants, per_tenant=2)
        migrate_to(SCHEMA)
        with override_settings(
            ENV_TYPE="local", API_SECRET_PEPPER="", SECRET_KEY=SECRET_KEY
        ):
            with pytest.raises(ApiSecretConfigError) as caught:
                migrate_to(SEAL)
        _assert_names_the_settings_and_quotes_no_secret(str(caught.value))
        for key in keys:
            assert key.secret not in str(caught.value)
        # Nothing was written: the migration is unapplied and every row keeps its plaintext.
        assert not applied(SEAL)
        assert plaintext_ids() == {key.id for key in keys}
    finally:
        migrate_to_latest()


@pytest.mark.django_db(transaction=True)
def test_migration_0027_with_an_explicit_local_env_type_seals_as_before(
    no_env_type, monkeypatch
):
    monkeypatch.setenv("ENV_TYPE", "local")
    tenants = two_tenants()
    try:
        old_apps = migrate_to(BEFORE)
        keys = seed_plaintext_keys(old_apps, tenants, per_tenant=2)
        migrate_to(SCHEMA)
        with override_settings(
            ENV_TYPE="local", API_SECRET_PEPPER="", SECRET_KEY=SECRET_KEY
        ):
            migrate_to(SEAL)
            assert applied(SEAL) and plaintext_ids() == set()
            stored = dict(
                OrgApiKey._base_manager.filter(
                    id__in=[key.id for key in keys]
                ).values_list("id", "secret_key_hash")
            )
            for key in keys:
                assert api_secrets.verify_secret(stored[key.id], "", key.secret).ok
    finally:
        migrate_to_latest()


# The production settings module, as a migrate job without ENV_TYPE and without a
# pepper would load it. The child prints only a verdict, never a setting.
_CHILD = """
import os, sys
import django
django.setup()
from django.conf import settings
if "ENV_TYPE" in os.environ or getattr(settings, "API_SECRET_PEPPER", ""):
    print("SKIP: a .env file supplied ENV_TYPE or a pepper")
    sys.exit(0)
from accounts import api_secrets
try:
    api_secrets.peppers()
except api_secrets.ApiSecretConfigError as exc:
    message = str(exc)
    secret_key = str(getattr(settings, "SECRET_KEY", ""))
    derived = api_secrets.local_pepper_from_secret_key(secret_key.encode()).decode()
    quotes = bool(secret_key) and (secret_key in message or derived in message)
    print("REFUSED" if not quotes else "REFUSED-BUT-QUOTES-A-SECRET")
    print("NAMES:" + ",".join(
        name for name in ("FI_API_SECRET_PEPPER", "ENV_TYPE") if name in message
    ))
else:
    print("DERIVED")
"""


def test_production_settings_module_without_env_type_or_pepper_refuses():
    backend_root = Path(__file__).resolve().parents[2]
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("ENV_TYPE", "FI_API_SECRET_PEPPER", "SECRET_KEY")
    }
    environment["DJANGO_SETTINGS_MODULE"] = "tfc.settings.settings"
    environment["PYTHONPATH"] = str(backend_root)
    result = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=backend_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
    )
    lines = result.stdout.strip().splitlines()
    assert result.returncode == 0, result.stderr[-2000:]
    if lines and lines[-1].startswith("SKIP"):
        pytest.skip(lines[-1])
    assert lines[-2:] == ["REFUSED", "NAMES:FI_API_SECRET_PEPPER,ENV_TYPE"], lines
