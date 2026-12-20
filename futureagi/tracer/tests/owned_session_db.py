"""Function-scoped CH database and transactional Django DB for session parity tests."""

import os
import re
import uuid
from contextlib import ExitStack, closing, nullcontext
from unittest.mock import MagicMock, Mock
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
    admin = Mock()
    admin.execute.return_value = []
    # Even a registered name and the shared guard's explicit nonlocal opt-in
    # must not enable cleanup on a nonlocal endpoint.
    monkeypatch.setenv("FI_ALLOW_NONLOCAL_CH25_TEST_MUTATIONS", "true")
    # For invalid names, grant registration so only the pattern rejects them.
    # For the valid local name, leave registration as the sole missing proof.
    registered = host not in _LOCAL_HOSTS or name in ("default", "test_tfc")
    monkeypatch.setattr(__name__ + "._created", {name} if registered else set())
    with pytest.raises(RuntimeError, match="Refusing unowned"):
        _drop_owned(admin, host, name)
    admin.execute.assert_not_called()


@pytest.mark.parametrize(
    "host,name",
    [
        pytest.param("remote.invalid", _PREFIX + "0" * 32, id="host"),
        pytest.param("localhost", "default", id="name"),
    ],
)
def test_owned_session_create_guard(host, name, monkeypatch):
    admin = Mock()
    registry: set[str] = set()
    monkeypatch.setattr(__name__ + "._created", registry)
    with pytest.raises(RuntimeError, match="Refusing unexpected database creation"):
        _create_owned(admin, host, name)
    admin.execute.assert_not_called()
    assert not registry


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"HOST": "remote.invalid"}, id="host"),
        pytest.param({"NAME": "test_tfc"}, id="maintenance"),
        pytest.param({"NAME": "postgres"}, id="postgres"),
        pytest.param({"ENGINE": "django.db.backends.sqlite3"}, id="engine"),
        pytest.param({"TEST": {"NAME": "test_tfc"}}, id="test-name"),
        pytest.param({"PORT": "5432"}, id="port"),
    ],
)
def test_owned_session_postgres_guard(override, monkeypatch):
    monkeypatch.setenv("FI_TEST_PG_PORT", "15432")
    config = {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "localhost",
        "NAME": "test_tfc_test",
        "TEST": {"NAME": "test_tfc_test"},
        "PORT": "15432",
    }
    _require_postgres(config, active=True)
    with pytest.raises(RuntimeError, match="Refusing non-local or non-test PostgreSQL"):
        _require_postgres({**config, **override}, active=True)


@pytest.mark.parametrize(
    "key,value,reason",
    [
        ("CH25_DATABASE", "default", "Refusing an external ClickHouse"),
        ("CH25_HOST", "remote.invalid", "Refusing an external ClickHouse"),
        ("PGHOSTADDR", "127.0.0.1", "Refusing libpq connection overrides"),
        ("PGSERVICE", "example", "Refusing libpq connection overrides"),
    ],
    ids=["ch-database", "ch-host", "pghostaddr", "pgservice"],
)
def test_owned_session_preflight_guard(key, value, reason, monkeypatch):
    # A previous DB case may have activated pytest-django's test database.
    # Recreate the pre-activation settings this startup guard inspects.
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", "test_tfc")
    preflight_owned_session_settings()  # All the unchanged settings must be safe.
    if key.startswith("CH25_"):
        # Remove the settings copy so get_v2_config reads this env var.
        monkeypatch.delitem(settings.CLICKHOUSE_V2, key, raising=False)
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match=reason):
        preflight_owned_session_settings()


@pytest.mark.parametrize(
    "key,value",
    [("CH25_DATABASE", "default"), ("CH25_HOST", "remote.invalid")],
    ids=["ch-database", "ch-host"],
)
def test_owned_session_fixture_target_guard(key, value, monkeypatch):
    # Exercise the second target check, after preflight but before any CH I/O.
    # Stub PG activation and current_database(), never opening a connection.
    pg = MagicMock()
    pg.settings_dict = {**settings.DATABASES["default"], "NAME": "test_tfc_test"}
    cursor = pg.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("test_tfc_test",)
    monkeypatch.setattr(__name__ + ".connection", pg)
    monkeypatch.setattr(
        __name__ + "._ch_test_http_port",
        lambda env: pytest.fail("CH port lookup reached"),
    )
    monkeypatch.delitem(settings.CLICKHOUSE_V2, key, raising=False)
    monkeypatch.setenv(key, value)
    with pytest.raises(
        RuntimeError, match="Refusing nonlocal or preselected ClickHouse"
    ):
        # pytest 9 types fixtures as FixtureFunctionDefinition.
        wrapped = owned_session_db.__wrapped__  # type: ignore[attr-defined]
        next(wrapped(Mock(), monkeypatch))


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
        {"DATABASE_URL": "postgres://remote.invalid:15432/test_tfc"},
    ],
)
def test_owned_session_refuses_connection_overrides(env):
    with pytest.raises(RuntimeError, match="Refusing"):
        _reject_overrides(env)


_LOCAL_PG_URL = "postgres://test_user:test_password@localhost:15432/test_tfc"


def _forbid_io(monkeypatch):
    """Fail the test if a guard lets PostgreSQL or ClickHouse I/O start."""

    def reached(*args, **kwargs):
        pytest.fail("DB or CH I/O reached")

    pg = MagicMock()
    pg.cursor.side_effect = reached
    monkeypatch.setattr(__name__ + ".connection", pg)
    for helper in (
        "_ch_test_http_port",
        "_ch_test_native_port",
        "_ch_test_native_client",
        "_open_ch_test_http_client",
        "_ch_test_apply_v2_schema",
    ):
        monkeypatch.setattr(f"{__name__}.{helper}", reached)


def test_owned_session_preflight_settings_module_guard(monkeypatch):
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", "test_tfc")
    preflight_owned_session_settings()  # All the unchanged settings must be safe.
    _forbid_io(monkeypatch)
    monkeypatch.setattr(settings, "SETTINGS_MODULE", "tfc.settings.settings")
    with pytest.raises(RuntimeError, match="Owned sessions require tfc.settings.test"):
        preflight_owned_session_settings()


@pytest.mark.parametrize(
    "key,value",
    [
        pytest.param("CH_HOST", "remote.invalid", id="ch-host"),
        pytest.param("CH_DATABASE", "default", id="ch-database"),
    ],
)
def test_owned_session_preflight_legacy_ch_guard(key, value, monkeypatch):
    from tracer.services.clickhouse.v2 import get_v2_config

    monkeypatch.setitem(settings.DATABASES["default"], "NAME", "test_tfc")
    preflight_owned_session_settings()  # All the unchanged settings must be safe.
    _forbid_io(monkeypatch)
    monkeypatch.setitem(settings.CLICKHOUSE, key, value)
    # The CH25 pair is still safe, so only the legacy pair can refuse.
    cfg = get_v2_config()
    assert cfg["host"] in _LOCAL_HOSTS and cfg["database"] == "test_tfc"
    with pytest.raises(
        RuntimeError, match="Refusing an external ClickHouse host or database override"
    ):
        preflight_owned_session_settings()


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(key, id=key)
        for key in (
            "CH_URL",
            "CH25_URL",
            "CH25_CONNECTION_URL",
            "FI_CH_URL",
            "CLICKHOUSE_URL",
            "CLICKHOUSE_DSN",
            "CLICKHOUSE_CONNECTION_URL",
            "FI_OBSERVED_CATALOG_CH_URL",
        )
    ],
)
def test_owned_session_refuses_each_ch_url_override(key, monkeypatch):
    _forbid_io(monkeypatch)
    env = {"FI_TEST_PG_PORT": "15432", "DATABASE_URL": _LOCAL_PG_URL}
    _reject_overrides(env)  # The safe baseline passes.
    # Even a local-looking value is refused: the owned database does not exist yet.
    with pytest.raises(
        RuntimeError, match=rf"\ARefusing {key} in owned session mode\Z"
    ):
        _reject_overrides({**env, key: "http://localhost:18123/test_tfc"})


@pytest.mark.parametrize(
    "url,pg_port",
    [
        pytest.param(
            "mysql://test_user:test_password@localhost:15432/test_tfc",
            "15432",
            id="scheme",
        ),
        pytest.param(
            "postgres://test_user:test_password@remote.invalid:15432/test_tfc",
            "15432",
            id="host",
        ),
        pytest.param(
            "postgres://test_user:test_password@localhost:15432/postgres",
            "15432",
            id="path",
        ),
        pytest.param(
            "postgres://test_user:test_password@localhost:15432/test_tfc_other",
            "15432",
            id="path-suffix",
        ),
        pytest.param(
            "postgres://test_user:test_password@localhost:5432/test_tfc",
            "15432",
            id="port",
        ),
        pytest.param(_LOCAL_PG_URL, "25432", id="port-env"),
        pytest.param(
            "postgres://test_user:test_password@localhost/test_tfc",
            "15432",
            id="port-missing",
        ),
        pytest.param(_LOCAL_PG_URL + "?host=remote.invalid", "15432", id="query"),
        pytest.param(_LOCAL_PG_URL + "#remote", "15432", id="fragment"),
    ],
)
def test_owned_session_database_url_guard(url, pg_port, monkeypatch):
    _forbid_io(monkeypatch)
    # Each case changes one component of an accepted URL.
    for valid in (
        _LOCAL_PG_URL,
        "postgresql://test_user:test_password@127.0.0.1:15432/test_tfc",
    ):
        _reject_overrides({"FI_TEST_PG_PORT": "15432", "DATABASE_URL": valid})
    with pytest.raises(RuntimeError, match=r"\ARefusing external PostgreSQL URL\Z"):
        _reject_overrides({"FI_TEST_PG_PORT": pg_port, "DATABASE_URL": url})


def _stub_active_postgres(monkeypatch, current):
    pg = MagicMock()
    pg.settings_dict = {**settings.DATABASES["default"], "NAME": "test_tfc_test"}
    cursor = pg.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (current,)
    monkeypatch.setattr(__name__ + ".connection", pg)


def test_owned_session_fixture_postgres_identity_guard(monkeypatch):
    monkeypatch.setenv("FI_OWNED_SESSION_TESTS", "1")
    _stub_active_postgres(monkeypatch, "test_tfc")
    monkeypatch.setattr(
        __name__ + "._ch_test_http_port",
        lambda env: pytest.fail("CH port lookup reached"),
    )
    with pytest.raises(RuntimeError, match="Unexpected active PostgreSQL database"):
        # pytest 9 types fixtures as FixtureFunctionDefinition.
        wrapped = owned_session_db.__wrapped__  # type: ignore[attr-defined]
        next(wrapped(Mock(), monkeypatch))


class _SchemaReached(Exception):
    """Raised by the schema stub once every earlier fixture check has passed."""


@pytest.mark.parametrize(
    "current,http_uuid,expected",
    [
        pytest.param(None, "admin-uuid", _SchemaReached, id="control"),
        pytest.param("test_tfc", "admin-uuid", RuntimeError, id="current-database"),
        pytest.param(None, "other-uuid", RuntimeError, id="database-uuid"),
    ],
)
def test_owned_session_fixture_clickhouse_identity_guard(
    current, http_uuid, expected, monkeypatch
):
    # Stub every PG and CH client; only the fixture's own checks run for real.
    monkeypatch.setenv("FI_OWNED_SESSION_TESTS", "1")
    monkeypatch.setenv("FI_CH_TEST_SIDECAR_HTTP_PORT", "18123")
    monkeypatch.setenv("FI_CH_TEST_SIDECAR_NATIVE_PORT", "19000")
    _stub_active_postgres(monkeypatch, "test_tfc_test")
    registry: set[str] = set()
    monkeypatch.setattr(__name__ + "._created", registry)
    statements = []
    opened = {}

    def admin_execute(sql, params=None):
        statements.append(sql)
        if sql.startswith("SELECT toString(uuid)"):
            return [("admin-uuid",)]
        if sql.startswith("SELECT name FROM system.databases"):
            return []
        return None

    admin = Mock()
    admin.execute.side_effect = admin_execute
    client = Mock()
    client.query.return_value.result_rows = [(http_uuid,)]

    def native_client(*, owned_database, environ):
        opened["native"] = owned_database
        return nullcontext(admin)

    def http_client(*, database, environ):
        opened["http"] = database
        client.command.return_value = database if current is None else current
        return client

    def apply_schema(database, *, environ):
        raise _SchemaReached(database)

    monkeypatch.setattr(__name__ + "._ch_test_native_client", native_client)
    monkeypatch.setattr(__name__ + "._open_ch_test_http_client", http_client)
    monkeypatch.setattr(__name__ + "._ch_test_apply_v2_schema", apply_schema)
    refused = expected is RuntimeError
    match = "Unexpected active ClickHouse database" if refused else None
    with pytest.raises(expected, match=match):
        # pytest 9 types fixtures as FixtureFunctionDefinition.
        wrapped = owned_session_db.__wrapped__  # type: ignore[attr-defined]
        next(wrapped(Mock(), monkeypatch))
    name = opened["native"]
    assert opened["http"] == name and _OWNED_NAME.fullmatch(name)
    # The created database is still dropped and unregistered on refusal.
    assert statements[0] == f"CREATE DATABASE {name}"
    assert f"DROP DATABASE {name} SYNC" in statements
    assert not registry


@pytest.mark.parametrize(
    "leftover",
    [
        pytest.param([], id="control"),
        pytest.param([(_PREFIX + "1" * 32,)], id="leftover"),
    ],
)
def test_owned_session_drop_leftover_guard(leftover, monkeypatch):
    name = _PREFIX + "0" * 32
    statements = []

    def execute(sql, params=None):
        statements.append(sql)
        if sql.startswith("SELECT name FROM system.databases"):
            assert params == {"prefix": _PREFIX}
            return leftover
        return None

    admin = Mock()
    admin.execute.side_effect = execute
    registry = {name}
    monkeypatch.setattr(__name__ + "._created", registry)
    if leftover:
        with pytest.raises(
            AssertionError, match="Owned session database was left behind"
        ):
            _drop_owned(admin, "localhost", name)
    else:
        _drop_owned(admin, "localhost", name)
    assert statements[0] == f"DROP DATABASE {name} SYNC" and len(statements) == 2
    assert not registry


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(_PREFIX, id="bare-prefix"),
        pytest.param(_PREFIX + "0" * 31, id="short"),
        pytest.param(_PREFIX + "0" * 33, id="long"),
        pytest.param(_PREFIX + "A" * 32, id="uppercase-hex"),
        pytest.param(_PREFIX + "g" * 32, id="non-hex"),
        pytest.param(_PREFIX + "0" * 32 + "\n", id="trailing-newline"),
        pytest.param(_PREFIX + "0" * 32 + " ", id="trailing-space"),
        pytest.param(_PREFIX + "0" * 32 + "_x", id="name-suffix"),
        pytest.param(_PREFIX + "0" * 32 + "; DROP DATABASE default", id="statement"),
        pytest.param(_PREFIX.upper() + "0" * 32, id="uppercase-prefix"),
        pytest.param(" " + _PREFIX + "0" * 32, id="leading-space"),
        pytest.param("x" + _PREFIX + "0" * 32, id="embedded-prefix"),
    ],
)
def test_owned_session_name_pattern_guard(name, monkeypatch):
    registry: set[str] = set()
    monkeypatch.setattr(__name__ + "._created", registry)
    # Control: a well-formed name on the same local host is accepted.
    control = Mock()
    valid = _PREFIX + uuid.uuid4().hex
    _create_owned(control, "localhost", valid)
    control.execute.assert_called_once_with(f"CREATE DATABASE {valid}")
    _require_owned("localhost", valid)

    admin = Mock()
    admin.execute.return_value = []
    with pytest.raises(RuntimeError, match="Refusing unexpected database creation"):
        _create_owned(admin, "localhost", name)
    assert name not in registry
    # Grant registration so only the name pattern can refuse the drop.
    registry.add(name)
    with pytest.raises(RuntimeError, match="Refusing unowned"):
        _drop_owned(admin, "localhost", name)
    admin.execute.assert_not_called()
    assert name in registry
