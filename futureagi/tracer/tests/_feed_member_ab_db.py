"""Pre-seed target guard for the feed projection benchmark; no probe SQL."""

from os import environ

_ADDRESSES = ("127.0.0.1", "::1")
_HOSTS = (*_ADDRESSES, "localhost")
_PORT = "15432"
_DBNAME = "test_tfc_test"
_MIRRORS = {"default": None, "default_direct": "default"}


def _effective_target_ok(db, host):
    params = db.get_connection_params()
    return (
        params.get("host") == host
        and str(params.get("port")) == _PORT
        and params.get("dbname") == _DBNAME
        and ("hostaddr" not in params or params["hostaddr"] in _ADDRESSES)
        and "service" not in params
        and "conninfo" not in params  # No secondary source of connection parameters.
    )


def require_test_db(connections):
    # host/port/dbname must be explicit below. libpq can still get a separate
    # hostaddr or service from the environment; the test apparatus needs neither.
    if any(key in environ for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")):
        raise AssertionError("unexpected test database routing environment")

    # Preflight BOTH aliases before letting Django open either one.
    primary_host = connections["default"].settings_dict.get("HOST")
    for alias, mirror in _MIRRORS.items():
        db = connections[alias]
        cfg = db.settings_dict
        if not (
            db.vendor == "postgresql"
            and primary_host in _HOSTS
            and cfg.get("HOST") == primary_host
            and str(cfg.get("PORT")) == _PORT
            and cfg.get("NAME") == _DBNAME
            and not cfg.get("OPTIONS", {}).get("pool")  # No separately configured pool.
        ):
            raise AssertionError(f"unexpected test database target: {alias}")
        # Django copies NAME, not the settings mapping or its MIRROR declaration.
        if cfg.get("TEST", {}).get("MIRROR") != mirror:
            raise AssertionError(f"unexpected test database mirror: {alias}")
        try:
            effective_ok = _effective_target_ok(db, primary_host)
        except Exception:
            # Driver parameters/errors can contain credentials; report only the alias.
            raise AssertionError(
                f"test database parameters unavailable: {alias}"
            ) from None
        if not effective_ok:
            raise AssertionError(f"unexpected effective test database target: {alias}")

    for alias in _MIRRORS:
        db = connections[alias]
        try:
            db.ensure_connection()  # A declared mirror can still be unopened.
            info = db.connection.info
            connected_ok = (
                info.hostaddr in _ADDRESSES
                and str(info.port) == _PORT
                and info.dbname == _DBNAME
            )
        except Exception:
            raise AssertionError(
                f"test database connection unavailable: {alias}"
            ) from None
        if not connected_ok:
            raise AssertionError(f"unexpected connected test database target: {alias}")
