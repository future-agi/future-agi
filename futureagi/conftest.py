"""
Root conftest.py for core-backend tests.
Provides common fixtures for all test modules.
"""

import ipaddress
import os
import re
import sys
import types
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import pytest

_project_root = Path(__file__).parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

# Stub live-service credentials so import-time constructors do not fail during collection.
os.environ.setdefault("VAPI_API_KEY", "test-api-key-for-testing")
os.environ.setdefault("VAPI_API_BASE_URL", "https://test.vapi.local")

from tfc.ee_loader import has_ee
from tfc.logging.config import configure_structlog

EE_AVAILABLE = has_ee("ee")

_EE_CLOUD_DIR = _project_root / "ee" / "cloud"


def pytest_ignore_collect(collection_path, config):
    """Keep cloud-only suites out of non-cloud test runs.

    ee/cloud tests exercise Django apps (ee.cloud.control_plane, cloud
    billing/temporal) that only cloud-mode settings install. Collecting
    them under tfc.settings.test fails at import time ("Model class ...
    isn't in an application in INSTALLED_APPS"), so ignore the tree unless
    the control-plane app is installed.
    """
    try:
        Path(collection_path).relative_to(_EE_CLOUD_DIR)
    except ValueError:
        return None
    try:
        from django.apps import apps

        return not apps.is_installed("ee.cloud.control_plane")
    except Exception:
        # Apps registry not ready — the cloud suites can't import either.
        return True


def _install_ee_usage_stubs_if_missing() -> None:
    """Stub ``ee.usage.*`` patch targets in OSS builds; ``__spec__`` stays None so ``has_ee``/``is_oss`` don't flip — callers must catch ``ValueError`` alongside ``ModuleNotFoundError`` when using ``find_spec``."""
    if (_project_root / "ee").is_dir():
        return

    def _make(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        mod.__path__ = []
        # Keep __spec__ unset/None so importlib.find_spec stays falsy.
        mod.__spec__ = None
        sys.modules[name] = mod
        if "." in name:
            parent_name, child_name = name.rsplit(".", 1)
            parent = sys.modules.get(parent_name)
            if parent is not None:
                setattr(parent, child_name, mod)
        return mod

    _make("ee")
    _make("ee.usage")
    _make("ee.usage.services")
    _make("ee.usage.schemas")
    _make("ee.usage.utils")

    entitlements = _make("ee.usage.services.entitlements")

    class Entitlements:
        @staticmethod
        def check_feature(*args, **kwargs):
            return types.SimpleNamespace(allowed=True, reason="")

        @staticmethod
        def can_create(*args, **kwargs):
            return types.SimpleNamespace(allowed=True, reason="")

    entitlements.Entitlements = Entitlements

    metering = _make("ee.usage.services.metering")

    def check_usage(*args, **kwargs):
        return types.SimpleNamespace(allowed=True, reason="")

    metering.check_usage = check_usage

    emitter = _make("ee.usage.services.emitter")
    emitter.emit = lambda *args, **kwargs: None

    # Patch targets for tracer eval dual-write (_emit_eval_billing) and
    # tracer/tests/test_eval_credits_emit.py — OSS-safe mocks only.
    config = _make("ee.usage.services.config")

    class BillingConfig:
        @classmethod
        def get(cls):
            return cls()

        def get_eval_per_run_fee(self):
            return 0.0

        def calculate_ai_credits(self, cost_usd):
            try:
                return float(cost_usd or 0) * 100.0
            except (TypeError, ValueError):
                return 0.0

    config.BillingConfig = BillingConfig

    events = _make("ee.usage.schemas.events")

    class UsageEvent:
        def __init__(self, org_id, event_type, amount=0, properties=None, **kwargs):
            self.org_id = org_id
            self.event_type = event_type
            self.amount = amount
            self.properties = properties or {}
            for key, value in kwargs.items():
                setattr(self, key, value)

    events.UsageEvent = UsageEvent

    event_properties = _make("ee.usage.utils.event_properties")

    def token_usage_properties(token_usage):
        if not token_usage:
            return {}
        return {
            "prompt_tokens": token_usage.get("prompt_tokens", 0),
            "completion_tokens": token_usage.get("completion_tokens", 0),
            "total_tokens": token_usage.get("total_tokens", 0),
        }

    event_properties.token_usage_properties = token_usage_properties

    usage_entries = _make("ee.usage.utils.usage_entries")
    usage_entries.log_and_deduct_cost_for_api_request = None


_install_ee_usage_stubs_if_missing()


def pytest_configure(config):
    """Configure pytest before Django is set up.

    This hook runs before Django settings are loaded, ensuring
    the project root is in sys.path for imports like 'utils.utils'.
    """
    project_root = Path(__file__).parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    _configure_xdist_worker(config)
    # Under -n the controller runs no tests; each worker applies its own schema.
    if not _is_xdist_controller(config):
        _apply_ch25_schema_for_tests()


def pytest_unconfigure(config):
    if getattr(config, "workerinput", None):
        _reset_xdist_worker_ch_database(recreate=False)


# --- Opt-in pytest-xdist support. Without -n none of this runs. -------------

_XDIST_SERIAL_GROUP = "serial"
_XDIST_WORKER_CH_DATABASE = re.compile(r"^_?test_[a-z0-9_]+_gw\d+$", re.IGNORECASE)


def pytest_cmdline_main(config):
    """Cap -n at one Redis database per worker."""

    from tfc.settings.xdist_isolation import MAX_XDIST_WORKERS

    # Runs after xdist's own (tryfirst) hook has expanded -n N into --tx specs.
    workers = sum(
        int(spec.split("*", 1)[0]) if "*" in spec else 1
        for spec in config.getoption("tx", None) or []
    )
    if workers > MAX_XDIST_WORKERS:
        raise pytest.UsageError(
            f"{workers} xdist workers exceed the {MAX_XDIST_WORKERS}-worker cap "
            f"(one Redis database each); use -n {MAX_XDIST_WORKERS} or fewer"
        )


@pytest.hookimpl(tryfirst=True)
def pytest_report_to_serializable(config, report):
    """Under xdist, send subtest kwargs execnet cannot serialize as their repr."""

    if not getattr(config, "workerinput", None) or not hasattr(report, "context"):
        return None
    data = report._to_json()
    context = data.get("_subtest.context")
    if not context:
        return None
    from _pytest._io.saferepr import saferepr

    plain = (str, int, float, bool, type(None))
    context["kwargs"] = {
        key: value if type(value) in plain else saferepr(value)
        for key, value in context["kwargs"].items()
    }
    return data


def _is_xdist_controller(config: pytest.Config) -> bool:
    return (
        config.getoption("dist", "no") != "no"
        and bool(config.getoption("tx", None))
        and not config.getoption("collectonly")
    )


def _xdist_base_nodeid(item: pytest.Item) -> str:
    """Node id without the ``@group`` suffix xdist's loadgroup adds."""

    groups = {
        str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
        for mark in item.iter_markers("xdist_group")
    }
    nodeid: str = item.nodeid
    return nodeid.removesuffix(f"@{'_'.join(sorted(groups))}") if groups else nodeid


class _SerialGroupPlugin:
    """With ``-n N --dist loadgroup``, run ``serial`` tests on one worker."""

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        # Runs before xdist suffixes grouped node ids with "@<group>".
        for item in items:
            if item.get_closest_marker(_XDIST_SERIAL_GROUP) is not None:
                item.add_marker(pytest.mark.xdist_group(_XDIST_SERIAL_GROUP))


def _configure_xdist_worker(config: pytest.Config) -> None:
    workerinput = getattr(config, "workerinput", None)
    if not workerinput:
        return
    if config.getoption("loadgroup", False):
        config.pluginmanager.register(_SerialGroupPlugin(), "fi-xdist-serial-group")
    from tfc.tests import mem_trim

    if mem_trim.available():
        config.pluginmanager.register(mem_trim, "fi-xdist-mem-trim")
    _check_xdist_worker_redis_db()
    _reset_xdist_worker_ch_database(recreate=True)


def _check_xdist_worker_redis_db() -> None:
    """Fail clearly when the test Redis has no db for this worker."""
    from tfc.settings.xdist_isolation import BASE_REDIS_DBS, xdist_worker_index

    url = os.environ.get("REDIS_URL")
    index = xdist_worker_index()
    if not url or index is None or index + 2 < BASE_REDIS_DBS:
        return
    import redis

    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).ping()
    except redis.ResponseError as exc:
        raise pytest.UsageError(
            f"xdist worker gw{index} needs Redis db {index + 2} ({url}): {exc}. "
            "Start the test Redis with more --databases "
            "(docker-compose.test.yml) or run fewer workers."
        ) from exc
    except redis.RedisError:
        pass  # unreachable Redis fails the tests that need it, as serially


def _reset_xdist_worker_ch_database(*, recreate: bool) -> None:
    """Drop (and optionally recreate) this xdist worker's ClickHouse database.

    Recreating at start also clears what a killed earlier worker left behind.
    Uses the live-test guards (named port, no forwarded port, sidecar proof).
    Unreachable ClickHouse warns, like the schema apply; at start
    ``FI_CH25_SCHEMA_APPLY_STRICT`` makes it fatal. Unsafe targets always raise.
    """

    if os.getenv("FI_SKIP_CH25_SCHEMA_APPLY", "").lower() in ("1", "true", "yes"):
        return
    database = os.environ.get("CH25_DATABASE", "")
    if database != os.environ.get("CH_DATABASE"):
        raise pytest.UsageError(
            "pytest -n needs CH_DATABASE and CH25_DATABASE to name one database"
        )
    if not _XDIST_WORKER_CH_DATABASE.fullmatch(database):
        raise UnsafeClickHouseTestTarget(
            f"Refusing to reset {database!r}: an xdist worker database must be "
            "test_<name>_gwN"
        )
    # Same host fallback as _apply_ch25_schema_for_tests.
    env_host = os.getenv("CH_HOST")
    host = os.getenv("CH25_HOST") or (
        env_host if env_host and env_host != "clickhouse" else "localhost"
    )
    _require_safe_ch25_test_target(host=host, database=database)
    try:
        target = _ch_test_http_port()
    except pytest.skip.Exception as exc:
        if recreate:
            # Without a worker database every CH test on this worker would fail.
            raise pytest.UsageError(
                f"pytest -n needs a named ClickHouse test port: {exc}"
            ) from exc
        print(f"⚠️  xdist worker ClickHouse reset skipped: {exc}", file=sys.stderr)
        return
    # The schema apply and the app use _ch25_http_port(); never reset another server.
    if target.port != _ch25_http_port():
        raise UnsafeClickHouseTestTarget(
            f"Refusing to reset {database!r} on port {target.port}: the schema "
            f"apply and the app use port {_ch25_http_port()}"
        )
    try:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=host,
            port=target.port,
            username=os.getenv("CH25_USER") or os.getenv("CH_USERNAME") or "default",
            password=os.getenv("CH25_PASSWORD") or os.getenv("CH_PASSWORD") or "",
        )
        try:
            _require_ch_test_sidecar(
                target, lambda statement: client.query(statement).result_rows
            )
            client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
            if recreate:
                client.command(f"CREATE DATABASE {database}")
        finally:
            client.close()
    except UnsafeClickHouseTestTarget:
        raise
    except (Exception, pytest.skip.Exception) as exc:
        if recreate and _strict_ch25_apply():
            raise RuntimeError(f"xdist worker ClickHouse reset failed: {exc}") from exc
        print(f"⚠️  xdist worker ClickHouse reset skipped: {exc}", file=sys.stderr)


def _ch25_http_port() -> int:
    return int(os.getenv("CH25_HTTP_PORT") or os.getenv("CH_HTTP_PORT") or 18123)


def _strict_ch25_apply() -> bool:
    import os as _os

    return _os.getenv("FI_CH25_SCHEMA_APPLY_STRICT", "").lower() in ("1", "true", "yes")


class UnsafeClickHouseTestTarget(RuntimeError):
    """Raised before a test helper can mutate an unsafe ClickHouse target."""


_CLICKHOUSE_DATABASE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CLICKHOUSE_TEST_DATABASE_NAME = re.compile(r"^_?test_[a-z0-9_]+$", re.IGNORECASE)


def _is_loopback_ch25_host(host: str) -> bool:
    """Return true only for explicit loopback names or literal addresses.

    Hostnames are deliberately not DNS-resolved here: a mutable DNS answer must
    not be able to turn a non-local test target into an implicitly trusted one.
    """

    normalized = str(host or "").strip().lower().rstrip(".")
    if normalized == "localhost":
        return True
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def _require_safe_ch25_test_target(*, host: str, database: str) -> None:
    """Fail closed before pytest issues ClickHouse DDL or mutation commands.

    Literal loopback targets are trusted for local development. A Docker/CI
    sidecar addressed by a non-loopback hostname must be opted into explicitly
    with ``FI_ALLOW_NONLOCAL_CH25_TEST_MUTATIONS=true`` and must use a database
    beginning with ``test_`` (or ``_test_``). Never set that opt-in for a shared
    or production ClickHouse service.
    """

    normalized_host = str(host or "").strip()
    normalized_database = str(database or "").strip()
    if not normalized_host:
        raise UnsafeClickHouseTestTarget(
            "Refusing ClickHouse test mutations without an explicit host."
        )
    if not _CLICKHOUSE_DATABASE_NAME.fullmatch(normalized_database):
        raise UnsafeClickHouseTestTarget(
            "Refusing ClickHouse test mutations without a valid database name."
        )
    if _is_loopback_ch25_host(normalized_host):
        return

    opted_in = (
        os.getenv("FI_ALLOW_NONLOCAL_CH25_TEST_MUTATIONS", "").strip().lower() == "true"
    )
    if not opted_in or not _CLICKHOUSE_TEST_DATABASE_NAME.fullmatch(
        normalized_database
    ):
        raise UnsafeClickHouseTestTarget(
            "Refusing ClickHouse test mutations on non-loopback host "
            f"{normalized_host!r} with database {normalized_database!r}. "
            "An isolated sidecar requires "
            "FI_ALLOW_NONLOCAL_CH25_TEST_MUTATIONS=true and a test_* database."
        )


# Ports an operator host forwards a remote ClickHouse onto. A live test never
# takes one of them from a general port variable, whatever else the environment
# says, and never defaults to a port: with no port named, it skips.
_FORWARDED_CH_PORTS = frozenset({19010, 19000, 19001, 19002, 18230, 18231, 18232})
_GENERAL_CH_NATIVE_PORT_VARIABLES = (
    "CH25_NATIVE_PORT",
    "CH25_TCP_PORT",
    "CH_NATIVE_PORT",
)
# CI's own ClickHouse is published on 19000 (``docker-compose.test.yml``), one
# of those ports, so the CI job names it through this variable instead. A port
# taken from it is trusted only after the server proves it is the test sidecar:
# ``.ci/clickhouse-test-config.xml`` sets the replica macro below, and no
# production server carries it. Every client proves it before its caller can
# issue a statement.
CH_TEST_SIDECAR_NATIVE_PORT_VARIABLE = "FI_CH_TEST_SIDECAR_NATIVE_PORT"
# The same for the sidecar's HTTP interface (published on 18123).
_GENERAL_CH_HTTP_PORT_VARIABLES = ("CH25_HTTP_PORT", "CH_HTTP_PORT")
CH_TEST_SIDECAR_HTTP_PORT_VARIABLE = "FI_CH_TEST_SIDECAR_HTTP_PORT"
_CH_TEST_SIDECAR_REPLICA = "test-01"
_CH_TEST_SIDECAR_STATEMENT = "SELECT getMacro('replica')"


class ClickHouseTestPort(NamedTuple):
    port: int
    requires_test_sidecar: bool


def _resolve_ch_test_port(
    environ: Mapping[str, str], *, opt_in: str, general: tuple[str, ...]
) -> ClickHouseTestPort:
    """Resolve a live test's port, refusing a forwarded one before any socket."""

    opted_in = (environ.get(opt_in) or "").strip()
    if opted_in:
        return ClickHouseTestPort(int(opted_in), requires_test_sidecar=True)
    port_text = next(
        (text for name in general if (text := (environ.get(name) or "").strip())),
        "",
    )
    if not port_text:
        pytest.skip(f"no test ClickHouse named: set {' or '.join((opt_in, *general))}")
    port = int(port_text)
    if port in _FORWARDED_CH_PORTS:
        raise UnsafeClickHouseTestTarget(
            f"Refusing ClickHouse test statements on forwarded port {port}. A"
            f" disposable ClickHouse on such a port is named through {opt_in},"
            " which requires the server to prove it is the test sidecar."
        )
    return ClickHouseTestPort(port, requires_test_sidecar=False)


def _ch_test_native_port(
    environ: Mapping[str, str] = os.environ, *, allow_legacy_ch_port: bool = False
) -> ClickHouseTestPort:
    # Only legacy callers that explicitly named a CH25 host used CH_PORT.
    general: tuple[str, ...] = _GENERAL_CH_NATIVE_PORT_VARIABLES
    if allow_legacy_ch_port and environ.get("CH25_HOST"):
        general += ("CH_PORT",)
    return _resolve_ch_test_port(
        environ,
        opt_in=CH_TEST_SIDECAR_NATIVE_PORT_VARIABLE,
        general=general,
    )


def _ch_test_http_port(
    environ: Mapping[str, str] = os.environ,
) -> ClickHouseTestPort:
    return _resolve_ch_test_port(
        environ,
        opt_in=CH_TEST_SIDECAR_HTTP_PORT_VARIABLE,
        general=_GENERAL_CH_HTTP_PORT_VARIABLES,
    )


def _require_ch_test_sidecar(
    target: ClickHouseTestPort, query_rows: Callable[[str], object]
) -> None:
    """Refuse an opted-in port until its server proves it is the test sidecar."""

    if not target.requires_test_sidecar:
        return
    try:
        rows = [tuple(row) for row in query_rows(_CH_TEST_SIDECAR_STATEMENT)]
    except Exception as exc:
        # A server with no replica macro at all raises here (code 139).
        raise UnsafeClickHouseTestTarget(
            f"Refusing ClickHouse test statements on port {target.port}: the server"
            " did not report a replica macro, so it is not the test sidecar"
            f" ({type(exc).__name__})."
        ) from exc
    if rows != [(_CH_TEST_SIDECAR_REPLICA,)]:
        raise UnsafeClickHouseTestTarget(
            f"Refusing ClickHouse test statements on port {target.port}: its replica"
            f" macro is not {_CH_TEST_SIDECAR_REPLICA!r}, so it is not the test sidecar."
        )


def _open_ch_test_native_client(
    *,
    database: str = "default",
    owned_database: str | None = None,
    allow_legacy_ch_port: bool = False,
    environ: Mapping[str, str] = os.environ,
    **client_kwargs,
):
    """A native client on a safe test ClickHouse, or skip. The caller disconnects.

    Nothing is constructed for a forwarded or unnamed port. On an opted-in port
    the server proves it is the test sidecar before this returns, so before the
    caller's first statement. ``owned_database`` names a database the caller
    will create; the mutation policy is checked against it.
    """

    from clickhouse_driver import Client

    target = _ch_test_native_port(environ, allow_legacy_ch_port=allow_legacy_ch_port)
    host = environ.get("CH25_HOST", "127.0.0.1")
    _require_safe_ch25_test_target(host=host, database=owned_database or database)
    options = {
        "user": environ.get("CH25_USER") or environ.get("CH_USERNAME") or "default",
        "password": environ.get("CH25_PASSWORD") or environ.get("CH_PASSWORD") or "",
        "connect_timeout": 3,
        **client_kwargs,
    }
    client = Client(host=host, port=target.port, database=database, **options)
    try:
        try:
            client.execute("SELECT 1")
        except Exception as exc:
            pytest.skip(
                f"test ClickHouse is not reachable on {host}:{target.port} ({exc!r})"
            )
        _require_ch_test_sidecar(target, client.execute)
    except BaseException:
        client.disconnect()
        raise
    return client


@contextmanager
def _ch_test_native_client(**kwargs) -> Iterator:
    """``_open_ch_test_native_client`` as a context manager that disconnects."""

    client = _open_ch_test_native_client(**kwargs)
    try:
        yield client
    finally:
        client.disconnect()


@contextmanager
def _ch_test_owned_database(
    prefix: str, *, environ: Mapping[str, str] = os.environ
) -> Iterator[str]:
    """Create one uniquely named test database and drop it on exit."""

    database = f"{prefix}{uuid.uuid4().hex}"
    with _ch_test_native_client(owned_database=database, environ=environ) as admin:
        admin.execute(f"CREATE DATABASE {database}")
        try:
            yield database
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")


def _open_ch_test_http_client(
    *,
    database: str = "default",
    environ: Mapping[str, str] = os.environ,
    **client_kwargs,
):
    """``_open_ch_test_native_client`` over HTTP. The caller closes the client."""

    import clickhouse_connect

    target = _ch_test_http_port(environ)
    host = environ.get("CH25_HOST", "127.0.0.1")
    _require_safe_ch25_test_target(host=host, database=database)
    options = {
        "username": environ.get("CH25_USER") or environ.get("CH_USERNAME") or "default",
        "password": environ.get("CH25_PASSWORD") or environ.get("CH_PASSWORD") or "",
        **client_kwargs,
    }
    try:
        client = clickhouse_connect.get_client(
            host=host, port=target.port, database=database, **options
        )
    except Exception as exc:
        pytest.skip(
            f"test ClickHouse is not reachable on {host}:{target.port} ({exc!r})"
        )
    try:
        _require_ch_test_sidecar(
            target, lambda statement: client.query(statement).result_rows
        )
    except BaseException:
        client.close()
        raise
    return client


def _ch_test_apply_v2_schema(
    database: str, *, environ: Mapping[str, str] = os.environ
) -> None:
    """Apply the repo's v2 schema to one owned test database, or fail the test."""

    from tracer.services.clickhouse.v2 import apply_schema

    _open_ch_test_http_client(database=database, environ=environ).close()
    rc = apply_schema.main(
        [
            "--schema-dir",
            str(
                Path(__file__).parent
                / "tracer"
                / "services"
                / "clickhouse"
                / "v2"
                / "schema"
            ),
            "--ch-host",
            environ.get("CH25_HOST", "127.0.0.1"),
            "--ch-http-port",
            str(_ch_test_http_port(environ).port),
            "--ch-user",
            environ.get("CH25_USER") or environ.get("CH_USERNAME") or "default",
            "--ch-password",
            environ.get("CH25_PASSWORD") or environ.get("CH_PASSWORD") or "",
            "--ch-database",
            database,
        ]
    )
    assert rc == 0, f"v2 schema apply failed with rc={rc}"


def _apply_ch25_schema_for_tests():
    """Apply the CH 25.3 v2 schema to the test ClickHouse BEFORE
    Django app startup runs `model_hub.apps._ensure_analytics_schema`.

    The legacy analytics path creates a `spans` table with the old
    `metadata_map` / `_peerdb_is_deleted` / `span_attributes_raw` columns.
    The CH25 reader needs the v2 typed-JSON `spans` table (`metadata` as
    JSON, `is_deleted` UInt8, `attributes_extra` String). Both layers try
    to own the same table name. Running v2 schema FIRST means the legacy
    `CREATE TABLE IF NOT EXISTS spans` issued during Django startup is a
    no-op (table already exists) and the v2 typed-JSON schema wins.

    Production matches this ordering via `manage.py ch25_apply_schema` in
    the deploy entrypoint, which runs before gunicorn boots. Tests don't
    have that entrypoint, so we hook it in here.

    Skipped if not running tests with a configured CH host, or if
    `FI_SKIP_CH25_SCHEMA_APPLY=1`. Apply failures print a warning and
    continue unless `FI_CH25_SCHEMA_APPLY_STRICT=1`, which re-raises them
    (CI sets this so a broken schema apply fails the session loudly).
    """
    import os as _os

    if _os.getenv("FI_SKIP_CH25_SCHEMA_APPLY", "").lower() in ("1", "true", "yes"):
        return

    # Outside Docker, the `clickhouse` hostname from the dev .env doesn't
    # resolve; force the test sidecar at localhost:18123.
    is_test = (
        _os.getenv("DJANGO_SETTINGS_MODULE", "").endswith(".test")
        or _os.getenv("TESTING") == "true"
    )
    ch_host = _os.getenv("CH25_HOST")
    if not ch_host:
        env_host = _os.getenv("CH_HOST")
        if env_host and env_host != "clickhouse":
            ch_host = env_host
        else:
            ch_host = "localhost" if is_test else env_host
    if not ch_host:
        return

    ch_http_port = _ch25_http_port()
    ch_user = _os.getenv("CH25_USER") or _os.getenv("CH_USERNAME") or "default"
    ch_db = _os.getenv("CH25_DATABASE") or _os.getenv("CH_DATABASE") or "test_tfc"
    ch_password = _os.getenv("CH25_PASSWORD") or _os.getenv("CH_PASSWORD") or ""

    # This must remain outside the broad schema-apply error handler below. A
    # safety-policy failure is never a best-effort warning.
    _require_safe_ch25_test_target(host=ch_host, database=ch_db)

    schema_dir = (
        Path(__file__).parent / "tracer" / "services" / "clickhouse" / "v2" / "schema"
    )
    if not schema_dir.is_dir():
        return

    try:
        _os.environ.setdefault("CH_PASSWORD", ch_password)

        from tracer.services.clickhouse.v2 import apply_schema as _v2_apply

        rc = _v2_apply.main(
            [
                "--schema-dir",
                str(schema_dir),
                "--ch-host",
                ch_host,
                "--ch-http-port",
                str(ch_http_port),
                "--ch-user",
                ch_user,
                "--ch-database",
                ch_db,
            ]
        )
        if rc not in (0, 2):
            if _strict_ch25_apply():
                raise RuntimeError(f"CH25 schema apply failed with rc={rc}")
            import sys as _sys

            print(
                f"⚠️  CH25 schema apply returned rc={rc} during pytest_configure",
                file=_sys.stderr,
            )
    except Exception as exc:
        if _strict_ch25_apply():
            raise
        import sys as _sys

        print(
            f"⚠️  CH25 schema apply skipped during pytest_configure: {exc}",
            file=_sys.stderr,
        )


_CH25_SKIP_PATH = Path(__file__).parent / "tracer" / "tests" / "_ch25_skip.txt"
_CH25_IGNORE_PATH = Path(__file__).parent / "tracer" / "tests" / "_ch25_ignore.txt"
_CH25_SKIP_REASON = (
    "CH25 migration test debt — see internal-docs repo: "
    "clickhouse-analytics/migration-to-ch25/MIGRATION_TEST_DEBT.md"
)


def _load_ch25_ignore_paths():
    if not _CH25_IGNORE_PATH.exists():
        return []
    paths = []
    for raw in _CH25_IGNORE_PATH.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        paths.append(line)
    return paths


collect_ignore_glob = _load_ch25_ignore_paths()


def _load_ch25_skip_set():
    if not _CH25_SKIP_PATH.exists():
        return frozenset()
    ids = set()
    for raw in _CH25_SKIP_PATH.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        ids.add(line)
    return frozenset(ids)


_QUARANTINE_PATH = Path(__file__).parent / ".test_quarantine.json"
_QUARANTINE_REQUIRED_KEYS = ("id", "reason", "owner", "expires")


def _load_quarantine_entries():
    """Active (unexpired), well-formed quarantine entries. Fail-open: any
    problem reading the file disables quarantine rather than breaking
    collection, and a malformed entry is dropped rather than taking the whole
    session down when the marker code subscripts it."""
    import datetime as _dt
    import json as _json

    try:
        raw = _json.loads(_QUARANTINE_PATH.read_text())
        today = _dt.date.today().isoformat()
        return [
            e
            for e in raw["entries"]
            if all(isinstance(e.get(k), str) for k in _QUARANTINE_REQUIRED_KEYS)
            and e["expires"] >= today
        ]
    except Exception:
        return []


def pytest_collection_modifyitems(config, items):
    """Auto-skip requires_ee tests when ee/ is absent + the CH25 frozen skip list."""
    import pytest as _pytest

    skip_ids = _load_ch25_skip_set()
    ch25_marker = _pytest.mark.skip(reason=_CH25_SKIP_REASON) if skip_ids else None
    ee_marker = (
        _pytest.mark.skip(reason="requires ee/ (skipped in OSS lane)")
        if not EE_AVAILABLE
        else None
    )
    quarantine = _load_quarantine_entries()

    loadgroup = config.getoption("loadgroup", False)
    for item in items:
        nodeid = _xdist_base_nodeid(item) if loadgroup else item.nodeid
        if ch25_marker is not None and nodeid in skip_ids:
            item.add_marker(ch25_marker)
        if ee_marker is not None and item.get_closest_marker("requires_ee") is not None:
            item.add_marker(ee_marker)
        for entry in quarantine:
            sel = entry["id"]
            if nodeid == sel or nodeid.startswith(sel + "::"):
                reason = f"quarantined: {entry['reason']} (owner {entry['owner']})"
                if entry.get("mode", "run") == "skip":
                    item.add_marker(_pytest.mark.skip(reason=reason))
                else:
                    # Strict unless the entry opts out with a literal JSON
                    # ``false``; a quarantined test that starts passing then
                    # fails the run as XPASS and the entry has to be removed.
                    # ``is not False`` always yields a bool, so a hand-edited
                    # non-bool value cannot crash the session.
                    strict = entry.get("strict", True) is not False
                    item.add_marker(_pytest.mark.xfail(reason=reason, strict=strict))
                break


from rest_framework.test import APIClient
from rest_framework.views import APIView


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    """Drop the legacy ``spans_mv`` / ``span_metrics_hourly_mv`` once Django
    has finished booting. These MVs are recreated by
    ``model_hub.apps._ensure_analytics_schema`` and they read
    ``_peerdb_is_deleted`` from ``spans`` — a column that doesn't exist on
    the v2 typed-JSON schema (the v2 column is ``is_deleted``). Every test
    seed INSERT into ``spans`` would otherwise blow up trying to feed those
    MVs.

    Runs AFTER Django startup (pytest fixture order guarantees this) so the
    drop sticks; the same MVs are not re-created by anything else.
    """
    try:
        import clickhouse_connect

        from tracer.services.clickhouse.v2 import get_v2_config

        cfg = get_v2_config()
        host = cfg["host"]
        # `clickhouse` is the dev compose hostname; in tests force localhost.
        if host == "clickhouse":
            host = "localhost"
        _require_safe_ch25_test_target(host=host, database=cfg["database"])
        client = clickhouse_connect.get_client(
            host=host,
            port=cfg["http_port"],
            username=cfg["user"],
            password=cfg["password"],
            database=cfg["database"],
        )
        try:
            for mv in ("spans_mv", "span_metrics_hourly_mv"):
                client.command(f"DROP VIEW IF EXISTS {mv}")
        finally:
            client.close()
    except UnsafeClickHouseTestTarget:
        # Never let the fixture's best-effort cleanup behavior swallow the
        # fail-closed target policy.
        raise
    except Exception:
        # Don't fail the suite if the CH test sidecar isn't reachable; the
        # tests that actually need CH will fail with a clearer error.
        pass
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    """Mirror the deployed Score tenant column in disposable CH25 tests only.

    Production and dev already have ``model_hub_score.tracer_project_id``.
    The legacy schema constant used to bootstrap a fresh CI sidecar does not,
    and changing that production bootstrap is outside this no-schema-change
    release. This fixture runs only under pytest and inherits the same
    fail-closed test-target policy as all other ClickHouse test mutations.
    """
    try:
        import clickhouse_connect

        from tracer.services.clickhouse.schema import (
            CDC_MODEL_HUB_SCORE,
            _to_single_node_engine,
        )
        from tracer.services.clickhouse.v2 import get_v2_config

        cfg = get_v2_config()
        host = cfg["host"]
        if host == "clickhouse":
            host = "localhost"
        _require_safe_ch25_test_target(host=host, database=cfg["database"])
        client = clickhouse_connect.get_client(
            host=host,
            port=cfg["http_port"],
            username=cfg["user"],
            password=cfg["password"],
            database=cfg["database"],
        )
        try:
            # The CH25 SQL set owns direct-write span tables only; a pristine
            # CI sidecar therefore needs the legacy CDC Score table bootstrapped
            # explicitly before its deployed tenant column can be mirrored.
            # Worker databases are single-node (see tfc/settings/xdist_isolation.py).
            client.command(
                _to_single_node_engine(CDC_MODEL_HUB_SCORE)
                if os.environ.get("PYTEST_XDIST_WORKER")
                else CDC_MODEL_HUB_SCORE
            )
            client.command(
                "ALTER TABLE model_hub_score "
                "ADD COLUMN IF NOT EXISTS tracer_project_id UUID"
            )
        finally:
            client.close()
    except UnsafeClickHouseTestTarget:
        raise
    except Exception as exc:
        # A missing sidecar is handled by the tests that require ClickHouse;
        # the integration fixture repeats this parity ALTER after its schema
        # bootstrap so fixture ordering cannot hide a missing column.
        print(
            f"⚠️  Score tenant-column test parity skipped: {exc}",
            file=sys.stderr,
        )
    yield


@pytest.fixture(autouse=True, scope="session")
def _force_flush_cascade():
    """Force TRUNCATE ... CASCADE in TransactionTestCase teardown.

    pytest-django's ``transaction=True`` tests fall back to a Django
    ``TransactionTestCase`` whose teardown calls ``connection.ops.sql_flush``
    with ``allow_cascade=False``. On PostgreSQL this raises
    ``cannot truncate a table referenced in a foreign key constraint`` whenever
    a model has FK references from a table outside the truncate set, which
    leaks data into subsequent tests and breaks fixtures relying on a clean
    DB. Forcing CASCADE keeps teardown working across the whole project.
    """
    from django.db.backends.postgresql.operations import DatabaseOperations as _PgOps

    _original = _PgOps.sql_flush

    def _cascade_flush(
        self, style, tables, *, reset_sequences=False, allow_cascade=False
    ):
        return _original(
            self,
            style,
            tables,
            reset_sequences=reset_sequences,
            allow_cascade=True,
        )

    _PgOps.sql_flush = _cascade_flush
    try:
        yield
    finally:
        _PgOps.sql_flush = _original


from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

# Store original APIView.initial for patching
_original_apiview_initial = APIView.initial


# Registry of all live WorkspaceAwareAPIClient instances. An autouse fixture
# below tears down any clients that weren't explicitly stopped by the test,
# preventing their injected APIView.initial patch from leaking into later tests
# in the same pytest process. Several helper functions across the test suite
# (`_make_client` and friends) skip the cleanup step — centralising it here
# makes the leak impossible regardless of how the client is instantiated.
_LIVE_WORKSPACE_AWARE_CLIENTS: list = []
_WORKSPACE_INITIAL_PATCH_ACTIVE = False


def _initial_with_workspace(view_self, request, *args, **view_kwargs):
    # Only inject workspace + organization for requests that carry the
    # X-Workspace-Id header (set by set_workspace credentials). Resolve from
    # the header so multiple clients in the same test can target different
    # workspaces without nested client-specific APIView.initial patches.
    ws_header = request.META.get("HTTP_X_WORKSPACE_ID")
    if ws_header:
        from accounts.models.workspace import Workspace

        workspace = (
            Workspace.no_workspace_objects.select_related("organization")
            .filter(id=ws_header, is_active=True)
            .first()
        )
    else:
        workspace = None
    if workspace:
        request.workspace = workspace
        request.organization = workspace.organization
        # Also set thread-local context so permission checks (which use
        # get_current_organization()) and model managers work correctly.
        # This runs AFTER URL resolution/view import, so class-level viewset
        # querysets are already evaluated cleanly.
        set_workspace_context(
            workspace=workspace,
            organization=workspace.organization,
        )
    return _original_apiview_initial(view_self, request, *args, **view_kwargs)


class WorkspaceAwareAPIClient(APIClient):
    """Custom APIClient that injects request.workspace for tests.

    This is needed because force_authenticate bypasses the authentication
    class that normally sets request.workspace.

    Thread-local workspace context is NOT set during requests to avoid
    polluting class-level ViewSet querysets (BaseModelManager applies
    _apply_workspace_filter using thread-local context). Instead, the
    BaseModelViewSetMixin correctly filters using request.workspace and
    request.organization attributes injected by the patcher.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._workspace = None
        self._patcher = None
        _LIVE_WORKSPACE_AWARE_CLIENTS.append(self)

    def set_workspace(self, workspace):
        """Set the workspace for subsequent requests."""
        self._workspace = workspace
        if workspace:
            self.credentials(
                HTTP_X_WORKSPACE_ID=str(workspace.id),
                HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
            )
            # Start patching APIView.initial to inject workspace + organization
            self._start_workspace_injection()

    def _start_workspace_injection(self):
        """Patch APIView.initial to inject workspace into requests."""
        global _WORKSPACE_INITIAL_PATCH_ACTIVE
        if (
            _WORKSPACE_INITIAL_PATCH_ACTIVE
            and APIView.__dict__.get("initial") is _initial_with_workspace
        ):
            return
        APIView.initial = _initial_with_workspace
        _WORKSPACE_INITIAL_PATCH_ACTIVE = True

    def _request_with_clean_context(self, method, *args, **kwargs):
        """Clear thread-local workspace context before and after each request.

        Before: prevents BaseModelManager._apply_workspace_filter from
        polluting class-level ViewSet querysets when view modules are lazily
        imported during the first request.

        During: initial_with_workspace sets thread-local context so permission
        checks (get_current_organization) and managers work correctly.

        After: prevents thread-local context from leaking into subsequent ORM
        queries in test code (e.g. WorkspaceMembership.objects.filter).

        This mimics the production auth middleware lifecycle.
        """
        if self._workspace is not None:
            self._start_workspace_injection()
            # Keep workspace routing tied to this client instance on every
            # request. Some tests create multiple authenticated clients in the
            # same function; passing headers per request avoids any process-
            # global DRF client credential state from making both requests use
            # the last-created workspace.
            self.credentials(
                HTTP_X_WORKSPACE_ID=str(self._workspace.id),
                HTTP_X_ORGANIZATION_ID=str(self._workspace.organization_id),
            )
            kwargs.setdefault("HTTP_X_WORKSPACE_ID", str(self._workspace.id))
            kwargs.setdefault(
                "HTTP_X_ORGANIZATION_ID", str(self._workspace.organization_id)
            )
        clear_workspace_context()
        try:
            return method(*args, **kwargs)
        finally:
            clear_workspace_context()

    def get(self, *args, **kwargs):
        return self._request_with_clean_context(super().get, *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._request_with_clean_context(super().post, *args, **kwargs)

    def put(self, *args, **kwargs):
        return self._request_with_clean_context(super().put, *args, **kwargs)

    def patch(self, *args, **kwargs):
        return self._request_with_clean_context(super().patch, *args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._request_with_clean_context(super().delete, *args, **kwargs)

    def options(self, *args, **kwargs):
        return self._request_with_clean_context(super().options, *args, **kwargs)

    def head(self, *args, **kwargs):
        return self._request_with_clean_context(super().head, *args, **kwargs)

    def stop_workspace_injection(self):
        """Stop the workspace injection patch."""
        from rest_framework.views import APIView

        global _WORKSPACE_INITIAL_PATCH_ACTIVE
        if APIView.__dict__.get("initial") is _initial_with_workspace:
            APIView.initial = _original_apiview_initial
            _WORKSPACE_INITIAL_PATCH_ACTIVE = False
        self._patcher = None


@pytest.fixture(autouse=True)
def clean_workspace_context():
    """Clean workspace thread-local context before and after each test.

    Also ensures all view modules are imported (and class-level querysets
    evaluated) while no thread-local context is active, preventing
    queryset pollution.
    """
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture(autouse=True)
def _structlog_capturable():
    """Uncached structlog before each test so capture_logs()/caplog survive
    global reconfig leaked by other tests in a full session (some suites reset
    structlog defaults per test - hence function scope). The logging.disable
    reset undoes a global stdlib disable that a few collected integration test
    scripts apply at import; no product code calls logging.disable, so it masks
    nothing."""
    import logging

    configure_structlog(cache_logger_on_first_use=False)
    logging.disable(logging.NOTSET)


@pytest.fixture(autouse=True)
def _model_serving_reachable(monkeypatch):
    """Report model serving as reachable unless a test asks otherwise.

    No test run has a ``serving`` container, so every path gated on
    ``serving_available()`` would take its fail-open branch and skip the
    embedding mocks the test installed. Tests of that branch request
    ``model_serving_down``. The probe cache is per-process, so it is cleared
    both ways to keep one test's verdict out of the next.
    """
    from agentic_eval.core.embeddings import serving_client

    monkeypatch.setattr(serving_client, "_probe", lambda base_url: True)
    serving_client._probe_cache.clear()
    yield
    serving_client._probe_cache.clear()


@pytest.fixture
def model_serving_down(monkeypatch):
    """Model serving is not running, as in the standalone install without ``ml``."""
    from agentic_eval.core.embeddings import serving_client

    monkeypatch.setattr(serving_client, "_probe", lambda base_url: False)
    serving_client._probe_cache.clear()


@pytest.fixture(autouse=True)
def _teardown_workspace_aware_clients():
    """Stop any APIView.initial patches left behind by leaked clients.

    Several test helpers (e.g. ``_make_client``) create a
    ``WorkspaceAwareAPIClient``, call ``set_workspace`` (which installs a
    process-global ``APIView.initial`` patch) and never tear it down. Without
    this fixture, the patch survives and contaminates every subsequent test
    in the pytest process — causing ``request.workspace`` in later tests to
    point at a workspace from a long-finished test, which typically surfaces
    as 404/400/403 responses where 200 was expected.

    Forcibly restore ``APIView.initial`` to the original method captured when
    this module was imported. Restoring to a per-test snapshot is insufficient:
    if a prior test already leaked a patch, the snapshot itself is
    contaminated and cross-org tests will keep using a stale workspace.
    """
    from rest_framework.views import APIView

    global _WORKSPACE_INITIAL_PATCH_ACTIVE
    APIView.initial = _original_apiview_initial
    _WORKSPACE_INITIAL_PATCH_ACTIVE = False
    yield
    # Drain the registry, stopping each live patcher.
    while _LIVE_WORKSPACE_AWARE_CLIENTS:
        client = _LIVE_WORKSPACE_AWARE_CLIENTS.pop()
        try:
            client.stop_workspace_injection()
        except Exception:
            pass
    # Forcibly restore APIView.initial. If it differs, a leaked patch
    # survived stop_workspace_injection (e.g. out-of-order stop or silent
    # exception). Restoring the class attribute directly is the only
    # reliable way to unwind it.
    APIView.initial = _original_apiview_initial
    _WORKSPACE_INITIAL_PATCH_ACTIVE = False


if os.environ.get("PYTEST_XDIST_WORKER"):
    # Serial runs keep pytest-django's own django_db_setup; this copy of it
    # (pytest-django 4.11) clones a worker's missing test DB from a template.

    @pytest.fixture(scope="session")
    def django_db_setup(
        request,
        django_test_environment,
        django_db_blocker,
        django_db_use_migrations,
        django_db_keepdb,
        django_db_createdb,
        django_db_modify_db_settings,
    ):
        from django.conf import settings
        from django.test.utils import setup_databases, teardown_databases
        from pytest_django.fixtures import (
            _disable_migrations,
            _get_databases_for_setup,
        )

        from tfc.tests import db_template

        setup_args: dict[str, bool] = {}
        if not django_db_use_migrations:
            _disable_migrations()
        if django_db_keepdb and not django_db_createdb:
            setup_args["keepdb"] = True
        aliases, serialized_aliases = _get_databases_for_setup(request.session.items)

        def setup(**extra: bool):
            return setup_databases(
                verbosity=request.config.option.verbose,
                interactive=False,
                aliases=aliases,
                serialized_aliases=serialized_aliases,
                **{**setup_args, **extra},
            )

        # workerinput, not the env: a pytest a test starts inherits the env.
        workerinput = getattr(request.config, "workerinput", None)
        drop_template = None
        with django_db_blocker.unblock():
            db = settings.DATABASES["default"]
            worker_db = db["TEST"]["NAME"]
            if (
                workerinput
                and "default" in aliases
                and not (setup_args.get("keepdb") and db_template.exists(db, worker_db))
            ):
                # The migrations key a kept template; a model-built (--nomigrations)
                # or --create-db run uses its own, dropped at the end.
                fresh = django_db_createdb or not django_db_use_migrations
                run_id = workerinput["testrunuid"] if fresh else None
                template = db_template.template_name(
                    re.sub(r"_gw\d+$", "", worker_db), run_id
                )
                built = {}
                if db_template.clone_or_build(
                    db, worker_db, template, lambda: built.update(cfg=setup())
                ):
                    built["cfg"] = setup(keepdb=True)
                if run_id:
                    drop_template = (db, template)
                db_cfg = built["cfg"]
            else:
                db_cfg = setup()

        yield

        if not django_db_keepdb:
            with django_db_blocker.unblock():
                try:
                    teardown_databases(db_cfg, verbosity=request.config.option.verbose)
                except Exception as exc:  # noqa: BLE001
                    request.node.warn(
                        pytest.PytestWarning(
                            f"Error when trying to teardown test databases: {exc!r}"
                        )
                    )
        if drop_template:
            db_template.drop(*drop_template)


@pytest.fixture
def organization(db):
    """Create a test organization."""
    return Organization.objects.create(name="Test Organization")


@pytest.fixture
def user(db, organization):
    """Create a test user with organization.

    Uses @futureagi.com email to bypass recaptcha verification in tests.
    Also creates a default workspace and sets up thread-local context.
    """
    clear_workspace_context()
    set_workspace_context(organization=organization)

    # Create user first
    # Use unique email to avoid duplicate-key collisions when prior test
    # teardown (flush) fails to clean rows in transaction=True tests.
    import uuid as _uuid

    user = User.objects.create_user(
        email=f"test-{_uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Test User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )

    # Create OrganizationMembership (source of truth for org access)
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )

    # Create workspace with user as creator
    workspace = Workspace.objects.create(
        name="Test Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )

    # Create WorkspaceMembership so user appears in workspace-scoped queries
    from accounts.models.workspace import WorkspaceMembership

    org_membership = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).first()
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )

    # Now set the workspace context for subsequent operations
    set_workspace_context(workspace=workspace, organization=organization, user=user)

    return user


@pytest.fixture
def workspace(db, user):
    """Get the test workspace (created by user fixture)."""
    return Workspace.objects.get(organization=user.organization, is_default=True)


@pytest.fixture
def api_client():
    """Unauthenticated API client."""
    return WorkspaceAwareAPIClient()


@pytest.fixture
def auth_client(user, workspace):
    """Authenticated API client with workspace context."""
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    yield client
    # Clean up the workspace injection patcher
    client.stop_workspace_injection()


def create_categorical_label(auth_client, name="Default Queue Label"):
    """Create a categorical annotation label via the API and return its id.

    Shared across annotation test modules so queue-creation helpers can attach
    the label the serializer now requires (>=1 label per queue). Exposed as a
    plain function (not only a fixture) because several call sites are
    module-level helpers, not fixtures/tests.
    """
    auth_client.post(
        "/model-hub/annotations-labels/",
        {
            "name": name,
            "type": "categorical",
            "settings": {
                "options": [{"label": "A"}, {"label": "B"}],
                "multi_choice": False,
                "rule_prompt": "",
                "auto_annotate": False,
                "strategy": None,
            },
        },
        format="json",
    )
    resp = auth_client.get("/model-hub/annotations-labels/", {"search": name})
    return resp.data["results"][0]["id"]


@pytest.fixture
def make_label(auth_client):
    """Factory fixture wrapping create_categorical_label for the active client."""

    def _make(name="Default Queue Label"):
        return create_categorical_label(auth_client, name=name)

    return _make
