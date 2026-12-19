"""Unit tests for RL session relay response header defaults."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.http import StreamingHttpResponse

FUTUREAGI_DIR = Path(__file__).resolve().parents[2]


def _load_rl_sessions():
    try:
        return importlib.import_module("simulate.services.rl_sessions")
    except Exception:
        pass

    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEFAULT_CHARSET="utf-8",
            SECRET_KEY="test-secret-key",
            USE_TZ=True,
        )
        django.setup()

    for pkg in ("simulate", "simulate.services"):
        if pkg not in sys.modules:
            m = types.ModuleType(pkg)
            m.__path__ = [str(FUTUREAGI_DIR / pkg.replace(".", "/"))]
            sys.modules[pkg] = m

    stub_defs: dict[str, tuple[bool, list[str]]] = {
        "simulate.models": (
            True,
            [
                "HarnessEnvironmentRelease",
                "HarnessLockedVersion",
                "HarnessSuiteRelease",
                "HostedHarnessJob",
                "RlSession",
            ],
        ),
        "simulate.models.harness_versioning": (False, ["HashKind", "TaskSplit"]),
        "simulate.services.rl_built": (False, []),
        "simulate.services.rl_gateway_metering": (False, []),
        "simulate.services.harness_environment": (False, ["environment_name"]),
        "simulate.services.harness_provider": (
            False,
            ["request_organization", "scope_jobs"],
        ),
        "simulate.services.harness_usage": (
            False,
            [
                "check_harness_action",
                "require_harness_call_usage",
                "usage_limit_error",
            ],
        ),
        "simulate.services.harness_versioning": (True, []),
        "simulate.services.harness_versioning.locked_versions": (
            False,
            ["lock_drift", "locked_version_splits"],
        ),
        "simulate.services.harness_versioning.versions": (False, ["default_pair"]),
        "simulate.services.hosted_harness": (
            False,
            ["PLATFORM_FAILURE_DOMAINS", "HostedHarnessError"],
        ),
        "simulate.services.hosted_sandbox": (
            False,
            [
                "SANDBOX_ISOLATION_UNAVAILABLE",
                "SandboxCommandRequest",
                "SandboxCommandStep",
                "SandboxIsolationUnavailable",
                "SandboxLaunchSpec",
                "SandboxNotFoundError",
                "SandboxPreview",
                "get_sandbox_provider",
            ],
        ),
        "tfc": (True, []),
        "tfc.ee_gating": (False, ["is_oss"]),
        "tfc.utils": (True, []),
        "tfc.utils.distributed_locks": (
            False,
            ["LockAcquisitionError", "get_distributed_lock_manager"],
        ),
    }
    for name, (is_pkg, attrs) in stub_defs.items():
        if name not in sys.modules:
            stub = types.ModuleType(name)
            if is_pkg:
                stub.__path__ = []
            for attr in attrs:
                setattr(
                    stub,
                    attr,
                    type(attr, (Exception,), {})
                    if attr.endswith("Error")
                    else MagicMock(),
                )
            sys.modules[name] = stub
            parent, _, leaf = name.rpartition(".")
            if parent and parent in sys.modules:
                setattr(sys.modules[parent], leaf, stub)

    relay_mod_name = "simulate.services.sandbox_relay"
    if relay_mod_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            relay_mod_name, FUTUREAGI_DIR / "simulate/services/sandbox_relay.py"
        )
        assert spec and spec.loader
        relay_mod = importlib.util.module_from_spec(spec)
        sys.modules[relay_mod_name] = relay_mod
        spec.loader.exec_module(relay_mod)

    mod_name = "simulate.services.rl_sessions"
    spec = importlib.util.spec_from_file_location(
        mod_name, FUTUREAGI_DIR / "simulate/services/rl_sessions.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeUpstream:
    def __init__(self, headers: dict[str, str], status_code: int = 200) -> None:
        self.status_code = status_code
        self.headers = headers
        self.closed = False

    def iter_content(self, chunk_size: int = 8192):
        yield b"<html><body>hello</body></html>"

    def close(self) -> None:
        self.closed = True


def test_relay_applies_safe_response_headers_for_html_upstream() -> None:
    rl_sessions = _load_rl_sessions()
    upstream = _FakeUpstream(
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": "default-src *",
            "X-Content-Type-Options": "invalid",
            "Content-Disposition": "inline",
            "Set-Cookie": "sid=upstream-cookie",
            "X-Upstream-Trace": "trace-42",
        }
    )
    session = SimpleNamespace(id=uuid4())

    with patch.object(
        rl_sessions,
        "_send_upstream",
        return_value=(upstream, b"", False),
    ):
        response = rl_sessions.relay(session, "POST", "env/call", b"{}")

    assert isinstance(response, StreamingHttpResponse)
    assert response.status_code == 200
    assert response["Content-Type"] == "text/html; charset=utf-8"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert response["Content-Disposition"] == "attachment"
    assert response["X-Upstream-Trace"] == "trace-42"
    assert "Set-Cookie" not in response


def test_relay_omits_attachment_disposition_for_json_upstream() -> None:
    rl_sessions = _load_rl_sessions()
    for content_type in ("application/json", "application/problem+json; charset=utf-8"):
        upstream = _FakeUpstream(
            headers={
                "Content-Type": content_type,
                "Content-Security-Policy": "default-src *",
                "Set-Cookie": "sid=upstream-cookie",
            }
        )
        session = SimpleNamespace(id=uuid4())

        with patch.object(
            rl_sessions,
            "_send_upstream",
            return_value=(upstream, b"", False),
        ):
            response = rl_sessions.relay(session, "GET", "env/tools", b"")

        assert response["Content-Type"] == content_type
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
        assert "Content-Disposition" not in response
        assert "Set-Cookie" not in response


def test_buffered_and_tools_http_responses_apply_safe_headers() -> None:
    rl_sessions = _load_rl_sessions()

    html_resp = rl_sessions.buffered_http_response(
        200, b"<html>hello</html>", "text/html; charset=utf-8"
    )
    assert html_resp.status_code == 200
    assert html_resp["X-Content-Type-Options"] == "nosniff"
    assert html_resp["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert html_resp["Content-Disposition"] == "attachment"

    json_resp = rl_sessions.buffered_http_response(
        200, b'{"ok": true}', "application/json"
    )
    assert json_resp["X-Content-Type-Options"] == "nosniff"
    assert json_resp["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert "Content-Disposition" not in json_resp

    tools_503 = rl_sessions.tools_http_response(
        503, b'{"retry_after": 7}', "application/json"
    )
    assert tools_503.status_code == 503
    assert tools_503["X-Backend-State"] == "starting"
    assert tools_503["Retry-After"] == "7"
    assert tools_503["X-Content-Type-Options"] == "nosniff"
    assert tools_503["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert "Content-Disposition" not in tools_503

    tools_html = rl_sessions.tools_http_response(
        200, b"<html>tools</html>", "text/html"
    )
    assert tools_html["X-Content-Type-Options"] == "nosniff"
    assert tools_html["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert tools_html["Content-Disposition"] == "attachment"
