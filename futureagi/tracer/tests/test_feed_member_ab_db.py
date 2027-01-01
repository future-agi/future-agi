"""Exercise the benchmark's pre-seed guard with synthetic connection wrappers."""

from types import SimpleNamespace

import pytest

from tracer.tests import _feed_member_ab_db as guard

_ALIASES = ("default", "default_direct")


class _Wrapper:
    vendor = "postgresql"

    def __init__(self, host, test):
        self.settings_dict = {
            "HOST": host,
            "PORT": "15432",
            "NAME": "test_tfc_test",
            "TEST": test,
        }
        self.param_overrides = {}
        addr = "127.0.0.1" if host == "localhost" else host
        self.session = SimpleNamespace(
            info=SimpleNamespace(hostaddr=addr, port=15432, dbname="test_tfc_test")
        )
        self.connection = None
        self.opens = 0

    def get_connection_params(self):
        return {
            "host": self.settings_dict["HOST"],
            "port": self.settings_dict["PORT"],
            "dbname": self.settings_dict["NAME"],
            **self.param_overrides,
        }

    def ensure_connection(self):
        if self.connection is None:
            self.opens += 1
            self.connection = self.session


def _connections(host="localhost"):
    return {
        "default": _Wrapper(host, {}),
        "default_direct": _Wrapper(host, {"MIRROR": "default"}),
    }


@pytest.fixture(autouse=True)
def routing_env(monkeypatch):
    # Do not inspect or mutate the test process's real environment.
    env = {}
    monkeypatch.setattr(guard, "environ", env)
    return env


def _expect_preflight_failure(connections, reason):
    with pytest.raises(AssertionError, match=reason):
        guard.require_test_db(connections)
    assert all(db.opens == 0 for db in connections.values())


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_accepts_separate_settings_and_opens_unopened_mirror(host):
    connections = _connections(host)
    primary, direct = connections["default"], connections["default_direct"]
    primary.connection = primary.session
    if host != "localhost":
        direct.param_overrides["hostaddr"] = host
    guard.require_test_db(connections)
    assert primary.opens == 0 and direct.opens == 1


def test_rejects_same_non_loopback_target():
    _expect_preflight_failure(
        _connections(host="remote.invalid"), "unexpected test database target"
    )


@pytest.mark.parametrize("alias", _ALIASES)
@pytest.mark.parametrize(
    "vendor, overrides",
    [
        ("postgresql", {"HOST": "::1"}),  # Still loopback, but not the same host.
        ("postgresql", {"PORT": "5432"}),
        ("postgresql", {"NAME": "other_db"}),
        ("postgresql", {"OPTIONS": {"pool": True}}),
        ("sqlite", {}),
    ],
    ids=["different-host", "wrong-port", "wrong-name", "pool", "wrong-vendor"],
)
def test_rejects_target_change_on_either_alias(alias, vendor, overrides):
    connections = _connections()
    connections[alias].vendor = vendor
    connections[alias].settings_dict.update(overrides)
    _expect_preflight_failure(connections, "unexpected test database target")


@pytest.mark.parametrize(
    "alias, declaration",
    [
        ("default_direct", {}),
        ("default_direct", {"MIRROR": "replica"}),
        ("default", {"MIRROR": "default_direct"}),
    ],
    ids=["missing-mirror", "wrong-mirror", "mirrored-primary"],
)
def test_same_safe_target_requires_correct_declaration(alias, declaration):
    connections = _connections()
    connections[alias].settings_dict["TEST"] = declaration
    _expect_preflight_failure(connections, f"unexpected test database mirror: {alias}$")


@pytest.mark.parametrize("alias", _ALIASES)
@pytest.mark.parametrize(
    "key, value",
    [
        ("host", "remote.invalid"),
        ("port", 5432),
        ("dbname", "other_db"),
        ("service", "other"),
        ("conninfo", "service=other"),
        ("hostaddr", "192.0.2.1"),
    ],
)
def test_rejects_effective_routing_override_before_any_open(alias, key, value):
    connections = _connections()
    connections[alias].param_overrides[key] = value
    _expect_preflight_failure(
        connections, f"unexpected effective test database target: {alias}$"
    )


@pytest.mark.parametrize("key", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_rejects_environment_override_before_any_open(routing_env, key):
    routing_env[key] = "unexpected"
    _expect_preflight_failure(
        _connections(), "unexpected test database routing environment"
    )


@pytest.mark.parametrize("alias", _ALIASES)
@pytest.mark.parametrize(
    "key, value",
    [
        ("hostaddr", "192.0.2.1"),
        ("hostaddr", "localhost"),
        ("port", 5432),
        ("dbname", "other_db"),
    ],
)
def test_rejects_wrong_connected_target_despite_safe_parameters(alias, key, value):
    connections = _connections()
    connections["default"].connection = connections["default"].session
    setattr(connections[alias].session.info, key, value)
    with pytest.raises(
        AssertionError, match=f"unexpected connected test database target: {alias}$"
    ):
        guard.require_test_db(connections)


@pytest.mark.parametrize("alias", _ALIASES)
@pytest.mark.parametrize("field", ["hostaddr", "port", "dbname"])
def test_requires_all_connection_metadata(alias, field):
    connections = _connections()
    delattr(connections[alias].session.info, field)
    with pytest.raises(
        AssertionError, match=f"test database connection unavailable: {alias}$"
    ):
        guard.require_test_db(connections)
