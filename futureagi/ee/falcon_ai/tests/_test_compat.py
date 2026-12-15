"""Test helper compatibility module for Falcon AI regression tests.

Delegates to platform test helpers when present on the branch, and provides
identical local implementations when running standalone against ``origin/dev``.
"""

from __future__ import annotations

import http.server
import importlib
import ipaddress
import json
import socket
import threading
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.conf import settings
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import WorkspaceMembership
from ee.falcon_ai import _ssrf_compat
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.middleware import workspace_context as _wc
from tfc.middleware.workspace_context import clear_workspace_context

LOOPBACK_V4 = "127.0.0.1"
PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def native_tool_agent(**attrs):
    """A stand-in AgentLoop with only the state that built-in tool dispatch reads.

    ``AgentLoop._execute_tool`` sends a tool that declares ``uses_database =
    False`` through ``_prepare_non_db_tool_context`` and ``_run_non_db_tool``,
    and every other tool through ``_execute_db_tool`` (#11003). The stand-in
    binds the real methods, so both routes run the production checks.
    """
    from ee.falcon_ai.agent import AgentLoop

    agent = SimpleNamespace(**attrs)
    for name in (
        "_execute_db_tool",
        "_prepare_non_db_tool_context",
        "_run_non_db_tool",
    ):
        setattr(agent, name, partial(AgentLoop.__dict__[name], agent))
    return agent


def dispatch_native_tool(agent, tool, params, *, use_async=False):
    """Run a built-in tool through ``AgentLoop``'s dispatch.

    ``use_async`` awaits ``AgentLoop._execute_tool`` itself. Otherwise the same
    route runs inline, without the executor hop: the access checks and the run
    for a tool that uses no database, or the database tool body.
    """
    from ee.falcon_ai.agent import AgentLoop

    if use_async:
        return async_to_sync(AgentLoop.__dict__["_execute_tool"])(agent, tool, params)
    if not getattr(tool, "uses_database", True):
        context, denial = AgentLoop.__dict__["_prepare_non_db_tool_context"].func(
            agent, tool
        )
        if denial is not None:
            return denial
        return AgentLoop.__dict__["_run_non_db_tool"](agent, tool, params, context)
    return AgentLoop.__dict__["_execute_db_tool"].func(agent, tool, params)


def set_workspace_context_compat(**kwargs):
    """Call ``tfc.middleware.workspace_context.set_workspace_context`` across dev and release signatures."""
    import inspect

    fn = _wc.set_workspace_context
    params = inspect.signature(fn).parameters
    if "require_workspace" in kwargs and "require_workspace" not in params:
        req = kwargs.pop("require_workspace")
        if "no_workspace_access" in params:
            kwargs["no_workspace_access"] = req
    return fn(**kwargs)


def workspace_scope_is_empty() -> bool:
    fn = getattr(_wc, "workspace_scope_is_empty", None)
    if callable(fn):
        return bool(fn())
    no_ws = getattr(_wc, "no_workspace_access_bound", None)
    cur_fn = getattr(_wc, "get_current_workspace", None)
    if callable(no_ws) and callable(cur_fn):
        return bool(no_ws()) and cur_fn() is None
    req = getattr(_wc, "_workspace_scope_required", None)
    cur = getattr(_wc, "_current_workspace", None)
    if req is not None and cur is not None:
        return bool(req.get()) and cur.get() is None
    return False


@contextmanager
def sql_authority(alias: str, mode: str = "erase"):
    try:
        mod = importlib.import_module("accounts.services.hard_erase_sql")
        fn = getattr(mod, "sql_authority", None)
        if callable(fn):
            from django.db import transaction

            with transaction.atomic(using=alias), fn(alias, mode):
                yield
            return
    except ImportError:
        pass
    yield


@pytest.fixture
def scope_no_egress(monkeypatch):
    allowed = {"localhost", "127.0.0.1", "::1"}
    allowed.update(
        db.get("HOST") for db in settings.DATABASES.values() if db.get("HOST")
    )
    original_lookup = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    addresses = set(allowed)
    for host in allowed:
        if str(host).startswith("/"):
            continue
        for row in original_lookup(host, None):
            addresses.add(row[4][0])

    def lookup(host, *args, **kwargs):
        if host not in allowed:
            raise AssertionError("Outbound DNS forbidden in scope regression tests")
        return original_lookup(host, *args, **kwargs)

    def connect(sock, address):
        if sock.family != socket.AF_UNIX and address[0] not in addresses:
            raise AssertionError("Outbound sockets forbidden in scope regression tests")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if sock.family != socket.AF_UNIX and address[0] not in addresses:
            raise AssertionError("Outbound sockets forbidden in scope regression tests")
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


@pytest.fixture
def write_effects(scope_no_egress, monkeypatch):
    from model_hub.views import develop_dataset
    from model_hub.views.datasets.create import blank_grid

    quota = Mock(return_value=SimpleNamespace(status="success", save=Mock()))
    create = Mock(wraps=blank_grid.create_blank_grid)
    monkeypatch.setattr(
        develop_dataset, "log_and_deduct_cost_for_resource_request", quota
    )
    monkeypatch.setattr(blank_grid, "create_blank_grid", create)
    with override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    ):
        yield SimpleNamespace(quota=quota, create=create)
    clear_workspace_context()


def encrypted_token(user, auth_type):
    row = AuthToken.objects.create(
        user=user, auth_type=auth_type, is_active=True, last_used_at=timezone.now()
    )
    return generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})


def credential_headers(user, organization, credential="session"):
    clear_workspace_context()
    if credential == "key":
        key = OrgApiKey.no_workspace_objects.create(
            name="Scope regression", user=user, organization=organization, type="user"
        )
        return {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}
    token = encrypted_token(user, AuthTokenType.ACCESS.value)
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def request_view(path, headers, data=None, *, method="post"):
    clear_workspace_context()
    request = getattr(APIRequestFactory(), method)(
        path, data or {}, format="json", HTTP_HOST="localhost", **headers
    )
    match = resolve(path)
    request.resolver_match = match
    try:
        return match.func(request, *match.args, **match.kwargs)
    finally:
        clear_workspace_context()


def membership_snapshot():
    return {
        model.__name__: list(model._base_manager.order_by("pk").values())
        for model in (OrganizationMembership, WorkspaceMembership)
    }


def write_snapshot():
    models: list[Any] = [Dataset, Column, Row, Cell]
    for label in (
        "falcon_ai.FalconMemory",
        "falcon_ai.Conversation",
        "falcon_ai.Message",
    ):
        try:
            models.append(apps.get_model(label))
        except LookupError:
            pass
    return {
        model.__name__: list(model._base_manager.order_by("pk").values())
        for model in models
    }


class FakeResolver:
    def __init__(self, table=None):
        self.table: dict[str, list[str]] = {}
        self.lookups: list[Any] = []
        self._real_getaddrinfo = socket.getaddrinfo
        for host, ips in (table or {}).items():
            self.add(host, *ips)

    def add(self, host, *ips):
        self.table[str(host).lower().rstrip(".")] = list(ips)

    def __call__(self, host, port=None, *args, **kwargs):
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            pass
        else:
            return self._real_getaddrinfo(host, port, *args, **kwargs)
        self.lookups.append(host)
        ips = self.table.get(str(host).lower().rstrip("."))
        if ips is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        out = []
        for ip in ips:
            if ":" in ip:
                out.append(
                    (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port or 0, 0, 0))
                )
            else:
                out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)))
        return out

    def install(self, monkeypatch):
        monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", self)
        monkeypatch.setattr("ee.falcon_ai._ssrf_compat.socket.getaddrinfo", self)
        return self


class RecordedRequest:
    def __init__(self, method, target, headers, body):
        self.method = method
        self.target = target
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body

    def __repr__(self):
        return f"<{self.method} {self.target}>"


def _json_headers():
    return {"Content-Type": "application/json"}


class LoopbackServer:
    def __init__(self, answer=None, ipv6=False):
        self.requests: list[RecordedRequest] = []
        server = self
        answer = answer or (
            lambda request: (200, _json_headers(), json.dumps({}).encode())
        )

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                request = RecordedRequest(
                    self.command, self.path, dict(self.headers), body
                )
                server.requests.append(request)
                status, headers, payload = answer(request)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            do_GET = _serve
            do_POST = _serve
            do_PUT = _serve
            do_CONNECT = _serve

            def log_message(self, *args):
                pass

        class _Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ipv6 else socket.AF_INET
            daemon_threads = True

        self._server = _Server(("::1" if ipv6 else LOOPBACK_V4, 0), _Handler)
        self.port = self._server.server_address[1]
        self.host = "[::1]" if ipv6 else LOOPBACK_V4
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base(self):
        return f"http://{self.host}:{self.port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def treat_as_public(monkeypatch, address=LOOPBACK_V4):
    real = _ssrf_compat.endpoint_address_allowed

    def allowed(ip, policy):
        if str(ip) == address:
            return True
        return real(ip, policy)

    monkeypatch.setattr(_ssrf_compat, "endpoint_address_allowed", allowed)
    from tfc.utils import ssrf_guard

    if hasattr(ssrf_guard, "endpoint_address_allowed"):
        real_base = ssrf_guard.endpoint_address_allowed

        def allowed_base(ip, policy):
            if str(ip) == address:
                return True
            return real_base(ip, policy)

        monkeypatch.setattr(ssrf_guard, "endpoint_address_allowed", allowed_base)


def clear_proxy_env(monkeypatch):
    for name in PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
