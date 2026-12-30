"""The TrajectDB schema on the server a test run points at.

The root conftest calls ``apply_schema_for_tests`` before Django starts. CI has
applied the pack already (``.ci/prepare-trajectdb.sh``) and this then changes
nothing; it is what makes a local run work, and one that reuses its Postgres
database, whose migrations (``tracer`` 0078 applies the pack too) do not run
again.
"""

from __future__ import annotations

import ipaddress
import os
import sys
import urllib.request
from collections.abc import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

DEFAULT_URL = "http://localhost:14318"
ALLOW_NONLOCAL_VARIABLE = "FI_ALLOW_NONLOCAL_TRAJECTDB_TESTS"
SKIP_VARIABLE = "FI_SKIP_TRAJECTDB_SCHEMA_APPLY"
STRICT_VARIABLE = "FI_TRAJECTDB_SCHEMA_APPLY_STRICT"


class UnsafeTrajectDbTestTarget(RuntimeError):
    """A test run was pointed at a TrajectDB that is not on this machine."""


def _on(environ: Mapping[str, str], variable: str) -> bool:
    return environ.get(variable, "").strip().lower() in ("1", "true", "yes")


def _is_loopback(host: str) -> bool:
    """Only the name localhost and literal addresses. No DNS answer is trusted."""
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or bool(mapped and mapped.is_loopback)


def test_target(environ: Mapping[str, str] = os.environ) -> str:
    """The server of this run, or ``UnsafeTrajectDbTestTarget``.

    Tests write to and delete from it. A server on another host, such as the
    service of a test compose network, has to be allowed by name.
    """
    url = environ.get("TRAJECTDB_URL") or DEFAULT_URL
    host = urlsplit(url).hostname or ""
    if not _is_loopback(host) and not _on(environ, ALLOW_NONLOCAL_VARIABLE):
        raise UnsafeTrajectDbTestTarget(
            f"Refusing to run tests against TrajectDB on {host or url!r}: it is not"
            f" on this machine. For a disposable server set {ALLOW_NONLOCAL_VARIABLE}=1."
        )
    return url


test_target.__test__ = False  # type: ignore[attr-defined]


def _is_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/readyz", timeout=2):
            return True
    except HTTPError:
        # It answers; the schema apply names the problem better than this can.
        return True
    except (URLError, OSError):
        return False


def apply_schema_for_tests(environ: Mapping[str, str] = os.environ) -> bool:
    """Apply the schema pack. False when it was not applied.

    A run without a server goes on: most tests need none, and the live suites
    start their own. ``FI_TRAJECTDB_SCHEMA_APPLY_STRICT`` turns that and a
    failed apply into an error.
    """
    if _on(environ, SKIP_VARIABLE):
        return False
    url = test_target(environ)
    problem = "no server answers"
    if _is_ready(url):
        from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP

        key = environ.get("TRAJECTDB_ADMIN_API_KEY") or environ.get(
            "TRAJECTDB_API_KEY", ""
        )
        try:
            SchemaApplier(TrajectDBHTTP(url, api_key=key)).apply()
            return True
        except Exception as error:
            if _on(environ, STRICT_VARIABLE):
                raise
            problem = str(error)
    elif _on(environ, STRICT_VARIABLE):
        raise RuntimeError(f"TrajectDB schema apply: {problem} on {url}")
    print(f"⚠️  TrajectDB schema not applied to {url}: {problem}", file=sys.stderr)
    return False
