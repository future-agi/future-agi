"""tfc.settings.bundled_object_storage: a process deploy/standalone/bin/start
did not launch (``docker compose exec``) signs with the keys bin/start gave the
bundled object storage when its own keys are shipped values (the compose
defaults or the installer's CHANGEME- placeholders), and keeps keys an operator
set."""

from pathlib import Path

import pytest

from tfc.settings import bundled_object_storage
from tfc.settings.bundled_object_storage import (
    apply_bundled_store_keys,
    is_shipped_key,
    read_keys,
)

ACCESS = "0123456789ABCDEF0123"
SECRET = "0123456789abcdef0123456789abcdef01234567"
# MINIO_ROOT_PASSWORD as .env.example ships it.
ENV_EXAMPLE_PASSWORD = "CHANGEME-set-by-bin-install"
KEY_NAMES = (
    *bundled_object_storage.ACCESS_KEY_NAMES,
    *bundled_object_storage.SECRET_KEY_NAMES,
)


def compose_environment(**overrides: str) -> dict[str, str]:
    """What docker-compose.yml and the Standalone image give a `docker compose
    exec` session in the app container without ./bin/install's .env."""
    environ = {
        "STORAGE_BUNDLED_SERVER": "versitygw",
        "STORAGE_BACKEND": "minio",
        "STORAGE_BUNDLED": "true",
        "S3_ENDPOINT_URL": "http://127.0.0.1:9005",
        "MINIO_ROOT_USER": "futureagi",
        "MINIO_ROOT_PASSWORD": "futureagi",
        "S3_ACCESS_KEY": "futureagi",
        "S3_SECRET_KEY": "futureagi",
    }
    environ.update(overrides)
    return environ


@pytest.fixture
def keys_file(tmp_path: Path) -> Path:
    path = tmp_path / "object-storage"
    path.write_text(f"access_key={ACCESS}\nsecret_key={SECRET}\n", encoding="utf-8")
    return path


def test_defaults_and_the_file_give_every_name_the_stores_keys(keys_file: Path):
    environ = compose_environment()

    assert apply_bundled_store_keys(environ, keys_file) is True

    for name in bundled_object_storage.ACCESS_KEY_NAMES:
        assert environ[name] == ACCESS, name
    for name in bundled_object_storage.SECRET_KEY_NAMES:
        assert environ[name] == SECRET, name


@pytest.mark.parametrize(
    "overrides",
    [
        # `cp .env.example .env`: compose passes the placeholder as the
        # password and S3_SECRET_KEY; the user stays the default.
        {
            "MINIO_ROOT_PASSWORD": ENV_EXAMPLE_PASSWORD,
            "S3_SECRET_KEY": ENV_EXAMPLE_PASSWORD,
        },
        {
            "MINIO_ROOT_USER": "CHANGEME-user",
            "S3_ACCESS_KEY": "CHANGEME-user",
            "MINIO_ROOT_PASSWORD": "CHANGEME-password",
            "S3_SECRET_KEY": "CHANGEME-password",
        },
        {"S3_ACCESS_KEY": "CHANGEME-user"},
        {"ROOT_SECRET_ACCESS_KEY": "CHANGEME-"},
    ],
)
def test_placeholders_count_as_shipped_keys(keys_file: Path, overrides):
    environ = compose_environment(**overrides)

    assert apply_bundled_store_keys(environ, keys_file) is True

    for name in bundled_object_storage.ACCESS_KEY_NAMES:
        assert environ[name] == ACCESS, name
    for name in bundled_object_storage.SECRET_KEY_NAMES:
        assert environ[name] == SECRET, name


@pytest.mark.parametrize(
    ("value", "shipped"),
    [
        ("futureagi", True),
        (ENV_EXAMPLE_PASSWORD, True),
        ("CHANGEME-", True),
        ("CHANGEME", False),
        ("changeme-x", False),
        ("Futureagi", False),
        ("operator", False),
    ],
)
def test_is_shipped_key_follows_bin_start(value: str, shipped: bool):
    assert is_shipped_key(value) is shipped


@pytest.mark.parametrize(
    "overrides",
    [
        # ./bin/install's .env: a generated password, the default user.
        {"MINIO_ROOT_PASSWORD": "operator-password", "S3_SECRET_KEY": "op-pass"},
        # An operator's user with the placeholder password.
        {
            "MINIO_ROOT_USER": "operator",
            "S3_ACCESS_KEY": "operator",
            "MINIO_ROOT_PASSWORD": ENV_EXAMPLE_PASSWORD,
            "S3_SECRET_KEY": ENV_EXAMPLE_PASSWORD,
        },
        # Only the exact, upper-case CHANGEME- prefix is a placeholder, as in
        # bin/lib/secrets.sh.
        {"MINIO_ROOT_PASSWORD": "CHANGEME", "S3_SECRET_KEY": "CHANGEME"},
        {"MINIO_ROOT_PASSWORD": "changeme-x", "S3_SECRET_KEY": "changeme-x"},
        {"MINIO_ROOT_USER": "operator", "S3_ACCESS_KEY": "operator"},
        {
            "S3_ACCESS_KEY": "operator",
            "S3_SECRET_KEY": "operator-secret",
            "MINIO_ROOT_USER": "operator",
            "MINIO_ROOT_PASSWORD": "operator-secret",
        },
        {"ROOT_ACCESS_KEY_ID": "operator", "ROOT_SECRET_ACCESS_KEY": "op-secret"},
    ],
)
def test_keys_an_operator_set_are_left_as_they_are(keys_file: Path, overrides):
    environ = compose_environment(**overrides)
    before = dict(environ)

    assert apply_bundled_store_keys(environ, keys_file) is False

    assert environ == before


def test_without_the_file_the_environment_is_left_as_it_is(tmp_path: Path):
    environ = compose_environment()
    before = dict(environ)

    assert apply_bundled_store_keys(environ, tmp_path / "object-storage") is False

    assert environ == before


@pytest.mark.parametrize(
    "overrides",
    [
        {"STORAGE_BUNDLED_SERVER": ""},
        {"STORAGE_BACKEND": "s3"},
        {"STORAGE_BUNDLED": "false"},
        # A compose override that points S3_* at another store.
        {"S3_ENDPOINT_URL": "http://minio:9000"},
        {"S3_ENDPOINT": "files.example.com", "S3_ENDPOINT_URL": ""},
    ],
)
def test_only_the_bundled_versitygw_endpoint_takes_the_keys(keys_file: Path, overrides):
    environ = compose_environment(**overrides)
    before = dict(environ)

    assert apply_bundled_store_keys(environ, keys_file) is False

    assert environ == before


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:9005",
        "http://127.0.0.1:9005/",
        "HTTP://LOCALHOST:9005",
        "127.0.0.1:9007",
        "https://[::1]:9005",
        " http://127.0.0.1:9005\n",
    ],
)
def test_every_form_of_the_bundled_endpoint_counts(keys_file: Path, endpoint):
    environ = compose_environment(S3_ENDPOINT_URL=endpoint)

    assert apply_bundled_store_keys(environ, keys_file) is True
    assert environ["S3_ACCESS_KEY"] == ACCESS


def test_unset_keys_resolve_to_the_defaults_as_in_bin_start(keys_file: Path):
    environ = compose_environment()
    for name in KEY_NAMES:
        environ.pop(name, None)
    environ["S3_SECRET_KEY"] = ""

    assert apply_bundled_store_keys(environ, keys_file) is True
    assert environ["S3_SECRET_KEY"] == SECRET


@pytest.mark.parametrize(
    "content",
    [
        "",
        f"access_key={ACCESS}\n",
        f"secret_key={SECRET}\n",
        f"access_key=short\nsecret_key={SECRET}\n",
        f"access_key={ACCESS}\nsecret_key={SECRET[:-1]}!\n",
        f"access_key={ACCESS} \nsecret_key={SECRET}\n",
        f"access_key={'A' * 129}\nsecret_key={SECRET}\n",
    ],
)
def test_a_file_without_a_valid_pair_changes_nothing(tmp_path: Path, content):
    path = tmp_path / "object-storage"
    path.write_text(content, encoding="utf-8")
    environ = compose_environment()
    before = dict(environ)

    assert read_keys(path) is None
    assert apply_bundled_store_keys(environ, path) is False
    assert environ == before


def test_the_last_line_needs_no_newline(tmp_path: Path):
    path = tmp_path / "object-storage"
    path.write_text(f"access_key={ACCESS}\nsecret_key={SECRET}", encoding="utf-8")

    assert read_keys(path) == (ACCESS, SECRET)


def test_settings_read_the_file_bin_start_writes():
    assert bundled_object_storage.KEYS_FILE == Path("/data/secrets/object-storage")
