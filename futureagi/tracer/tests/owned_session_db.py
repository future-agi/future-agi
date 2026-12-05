"""Function-scoped CH database and transactional Django DB for session parity tests."""

import os
import re
import uuid
from contextlib import ExitStack, closing
from urllib.parse import urlsplit

import pytest
from django.conf import settings
from django.db import connection

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_native_port,
    _open_ch_test_http_client,
)

_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_PREFIX = "test_owned_session_"
_OWNED_NAME = re.compile(r"test_owned_session_[0-9a-f]{32}\Z")
# Register only AFTER CREATE succeeds. A plausible name is not evidence of ownership.
_created = set()


def _require_owned(host, name):
    if not (host in _LOCAL_HOSTS and _OWNED_NAME.fullmatch(name) and name in _created):
        raise RuntimeError(f"Refusing unowned ClickHouse database {host!r}/{name!r}")


def _create_owned(admin, host, name):
    if host not in _LOCAL_HOSTS or not _OWNED_NAME.fullmatch(name):
        raise RuntimeError("Refusing unexpected database creation target")
    admin.execute(f"CREATE DATABASE {name}")
    _created.add(name)


def _drop_owned(admin, host, name):
    _require_owned(host, name)
    admin.execute(f"DROP DATABASE {name} SYNC")
    _created.remove(name)
    assert (
        admin.execute(
            "SELECT name FROM system.databases WHERE startsWith(name, %(prefix)s)",
            {"prefix": _PREFIX},
        )
        == []
    ), "Owned session database was left behind"


def _require_postgres(config, *, active):
    expected = "test_tfc_test" if active else "test_tfc"
    if not (
        config["ENGINE"] == "django.db.backends.postgresql"
        and config["HOST"] in _LOCAL_HOSTS
        and config["NAME"] == expected
        and config["TEST"]["NAME"] == "test_tfc_test"
        and str(config["PORT"]) == os.getenv("FI_TEST_PG_PORT", "15432")
    ):
        raise RuntimeError("Refusing non-local or non-test PostgreSQL database")


def _reject_overrides(env):
    # The database does not exist until this process creates it. No caller
    # can legitimately supply a ClickHouse connection URL in this mode.
    for key in (
        "CH_URL",
        "CH25_URL",
        "CH25_CONNECTION_URL",
        "FI_CH_URL",
        "CLICKHOUSE_URL",
        "CLICKHOUSE_DSN",
        "CLICKHOUSE_CONNECTION_URL",
        "FI_OBSERVED_CATALOG_CH_URL",
    ):
        if env.get(key):
            raise RuntimeError(f"Refusing {key} in owned session mode")
    if env.get("DATABASE_URL"):
        url = urlsplit(env["DATABASE_URL"])
        if (
            url.scheme not in ("postgres", "postgresql")
            or url.hostname not in _LOCAL_HOSTS
            or url.path != "/test_tfc"
            or url.port != int(env.get("FI_TEST_PG_PORT", "15432"))
            or url.query
            or url.fragment
        ):
            raise RuntimeError("Refusing external PostgreSQL URL")


def preflight_owned_session_settings():
    from tracer.services.clickhouse.v2 import get_v2_config

    if settings.SETTINGS_MODULE != "tfc.settings.test":
        raise RuntimeError("Owned sessions require tfc.settings.test")
    _require_postgres(settings.DATABASES["default"], active=False)
    if any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE")):
        raise RuntimeError("Refusing libpq connection overrides in owned session mode")
    _reject_overrides(os.environ)
    cfg = get_v2_config()
    legacy = settings.CLICKHOUSE
    for host, name in (
        (cfg["host"], cfg["database"]),
        (legacy["CH_HOST"], legacy["CH_DATABASE"]),
    ):
        # test_tfc is bin/test's neutral startup default, NEVER a DDL target.
        if host not in _LOCAL_HOSTS or name != "test_tfc":
            raise RuntimeError(
                "Refusing an external ClickHouse host or database override"
            )


@pytest.fixture
def owned_session_db(request, monkeypatch):
    """Yield a real HTTP client; apps use the same DB via their normal readers."""
    if os.getenv("FI_OWNED_SESSION_TESTS") != "1":
        pytest.fail(
            "run the isolated session suites with FI_OWNED_SESSION_TESTS=1 bin/test"
        )
    request.getfixturevalue("db")  # pytest-django owns setup and rolls back our PG rows
    _require_postgres(connection.settings_dict, active=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        if cursor.fetchone() != ("test_tfc_test",):
            raise RuntimeError("Unexpected active PostgreSQL database")

    from tracer.services.clickhouse.v2 import (
        get_v2_config,
        query_service,
        trace_session_dict_reader,
    )

    cfg = get_v2_config()
    host = cfg["host"]
    database = f"test_owned_session_{uuid.uuid4().hex}"
    if host not in _LOCAL_HOSTS or cfg["database"] != "test_tfc":
        raise RuntimeError("Refusing nonlocal or preselected ClickHouse database")
    # Require identity proof on BOTH transports (including a forwarded port).
    # The shared helpers accept other opt-ins; this fixture is intentionally stricter.
    env = {
        **os.environ,
        "CH25_HOST": host,
        "CH25_USER": cfg["user"],
        "CH25_PASSWORD": cfg["password"],
    }
    if not (
        env.get("FI_CH_TEST_SIDECAR_HTTP_PORT", "").strip()
        and env.get("FI_CH_TEST_SIDECAR_NATIVE_PORT", "").strip()
    ):
        raise RuntimeError(
            "Owned sessions require compose test sidecar ports (use bin/test)"
        )
    http_port, native_port = (
        _ch_test_http_port(env).port,
        _ch_test_native_port(env).port,
    )
    with ExitStack() as stack:
        try:
            admin = stack.enter_context(
                _ch_test_native_client(owned_database=database, environ=env)
            )
            _create_owned(admin, host, database)

            stack.callback(_drop_owned, admin, host, database)
            _require_owned(host, database)
            client = stack.enter_context(
                closing(_open_ch_test_http_client(database=database, environ=env))
            )
            # The two local port mappings must address the same database, not
            # just two databases on test servers with a matching name/macro.
            identity = "SELECT toString(uuid) FROM system.databases WHERE name = %(db)s"
            params = {"db": database}
            if client.command("SELECT currentDatabase()") != database or (
                admin.execute(identity, params)
                != client.query(identity, parameters=params).result_rows
            ):
                raise RuntimeError("Unexpected active ClickHouse database")
            _ch_test_apply_v2_schema(database, environ=env)
        except pytest.skip.Exception as exc:
            pytest.fail(f"Explicitly requested test sidecar unavailable: {exc}")
        overrides = {
            "CH_DATABASE": database,
            "CH25_DATABASE": database,
            "CH25_TCP_PORT": str(native_port),
            "CH25_HTTP_PORT": str(http_port),
            "CH_PORT": str(native_port),
        }
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)
            target = (
                settings.CLICKHOUSE_V2
                if key.startswith("CH25_")
                else settings.CLICKHOUSE
            )
            monkeypatch.setitem(target, key, value)
        for reset in (
            trace_session_dict_reader._reset_client,
            query_service.reset_v2_query_client,
        ):
            reset()
            stack.callback(reset)
        effective = get_v2_config()
        _require_owned(effective["host"], effective["database"])
        _require_owned(
            settings.CLICKHOUSE["CH_HOST"], settings.CLICKHOUSE["CH_DATABASE"]
        )
        yield client


@pytest.mark.parametrize(
    "host,name",
    [
        ("localhost", "default"),
        ("localhost", "test_tfc"),
        ("127.0.0.2", "test_owned_session_" + "0" * 32),
        ("localhost", "test_owned_session_" + "0" * 32),
        ("remote.example", "test_owned_session_" + "0" * 32),
    ],
)
def test_owned_session_database_guard(host, name, monkeypatch):
    from unittest.mock import Mock

    admin = Mock()
    # Even a registered name and the shared guard's explicit nonlocal opt-in
    # must not enable cleanup on a nonlocal endpoint.
    monkeypatch.setenv("FI_ALLOW_NONLOCAL_CH25_TEST_MUTATIONS", "true")
    if host not in _LOCAL_HOSTS:
        monkeypatch.setattr(__name__ + "._created", {name})
    with pytest.raises(RuntimeError, match="Refusing unowned"):
        _drop_owned(admin, host, name)
    admin.execute.assert_not_called()


@pytest.mark.parametrize(
    "host,name",
    [
        ("remote.example", "test_tfc_test"),
        ("localhost", "test_tfc"),
        ("localhost", "postgres"),
    ],
)
def test_owned_session_postgres_guard(host, name):
    with pytest.raises(RuntimeError, match="Refusing"):
        _require_postgres(
            {**settings.DATABASES["default"], "HOST": host, "NAME": name}, active=True
        )


def test_preexisting_session_database_is_not_adopted(owned_session_db, monkeypatch):
    from clickhouse_driver.errors import ServerException

    name = owned_session_db.database
    # Simulate another process seeing this existing database but not owning it.
    with monkeypatch.context() as patch:
        patch.setattr(__name__ + "._created", set())
        with _ch_test_native_client(owned_database=name) as admin:
            with pytest.raises(ServerException) as exc:
                _create_owned(admin, os.environ["CH25_HOST"], name)
            assert exc.value.code == 82  # DATABASE_ALREADY_EXISTS
            with pytest.raises(RuntimeError, match="unowned"):
                _drop_owned(admin, os.environ["CH25_HOST"], name)
            assert admin.execute(
                "SELECT count() FROM system.databases WHERE name = %(name)s",
                {"name": name},
            ) == [(1,)]


@pytest.mark.parametrize(
    "env",
    [
        {"CLICKHOUSE_URL": "http://remote.invalid/db"},
        {"CH_URL": "http://localhost/default"},
        {"DATABASE_URL": "postgres://remote.invalid/test_tfc"},
    ],
)
def test_owned_session_refuses_connection_overrides(env):
    with pytest.raises(RuntimeError, match="Refusing"):
        _reject_overrides(env)
