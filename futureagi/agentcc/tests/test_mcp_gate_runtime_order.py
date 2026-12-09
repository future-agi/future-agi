"""The MCP subfeature gate runs before every auth, scope, session and audit middleware.

Proved by behaviour on the installed production chain: a profiler records which
middleware objects Django actually calls, in call order, for real requests. At the
moment the gate is entered, nothing earlier in the chain may have touched the
database, opened a network connection, attached request.user (even lazily), loaded
a session or resolved a tenant. The order comes from the runtime call sequence; the
test never prints or compares the configured middleware list.
"""

import socket
import sys
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest
from django.db import connections
from django.test import Client

from accounts.tests.personal_keys import session_client_for
from agentcc.mcp_features import MCPSubfeatureMiddleware
from agentcc.tests.test_siem_early_boundary import ROUTES
from tfc.settings import settings as application_settings

pytestmark = pytest.mark.integration

GATE = MCPSubfeatureMiddleware.__name__
# Short class names that must only ever run after the gate.
LATER = (
    "CommonMiddleware",
    "CsrfViewMiddleware",
    "SessionMiddleware",
    "AuthenticationMiddleware",
    "AuthMonitoringMiddleware",
    "EEAgentKeyScopeMiddleware",
    "AuditMiddleware",
)
HOOKS = {"__call__", "process_request", "process_view"}
TENANT_ATTRS = (
    "user",
    "session",
    "auth",
    "organization",
    "org",
    "workspace",
    "tenant",
    "principal",
    "api_key",
)


def _is_middleware(obj):
    cls = type(obj)
    return cls is MCPSubfeatureMiddleware or (
        "middleware" in (cls.__module__ or "").lower() or cls.__name__.endswith("Middleware")
    )


class Recorder:
    """First-entry order of middleware hooks, plus a snapshot at gate entry."""

    def __init__(self):
        self.order = []
        self.gate_entered = False
        self.queries = 0
        self.pre_gate_connects = 0
        self.at_gate = None

    def profile(self, frame, event, arg):
        if event != "call" or frame.f_code.co_name not in HOOKS:
            return
        obj = frame.f_locals.get("self")
        if obj is None or not _is_middleware(obj):
            return
        name = type(obj).__name__
        if name not in self.order:
            self.order.append(name)
        if name == GATE and not self.gate_entered:
            request = frame.f_locals.get("request")
            attrs = getattr(request, "__dict__", {})
            self.at_gate = {
                "queries_before_gate": self.queries,
                "network_connects_before_gate": self.pre_gate_connects,
                "user_attached": "user" in attrs or "_cached_user" in attrs,
                "session_attached": "session" in attrs,
                "tenant_or_principal_attached": any(a in attrs for a in TENANT_ATTRS),
            }
            self.gate_entered = True

    def record_query(self, execute, sql, params, many, context):
        self.queries += 1
        return execute(sql, params, many, context)


@contextmanager
def recording():
    recorder = Recorder()
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded(real):
        def connect(sock, address):
            if not recorder.gate_entered:
                recorder.pre_gate_connects += 1
                raise ConnectionRefusedError("outbound connection before the MCP gate")
            return real(sock, address)

        return connect

    with ExitStack() as stack:
        stack.enter_context(patch.object(socket.socket, "connect", guarded(real_connect)))
        stack.enter_context(patch.object(socket.socket, "connect_ex", guarded(real_connect_ex)))
        for connection in connections.all():
            stack.enter_context(connection.execute_wrapper(recorder.record_query))
        previous = sys.getprofile()
        sys.setprofile(recorder.profile)
        try:
            yield recorder
        finally:
            sys.setprofile(previous)


def report(label, recorder):
    """Value-free output: short class names in call order up to the gate, booleans."""
    upto = recorder.order[: recorder.order.index(GATE) + 1] if GATE in recorder.order else recorder.order
    print(f"MWORDER {label} predecessors+gate={upto}")
    print(f"MWORDER {label} at_gate={recorder.at_gate}")


def assert_gate_first(label, recorder):
    report(label, recorder)
    assert GATE in recorder.order, f"{label}: the gate never ran"
    gate = recorder.order.index(GATE)
    for name in LATER:
        if name in recorder.order:
            assert recorder.order.index(name) > gate, f"{label}: {name} ran before the gate"
    # Checkout scopes redaction around MCP refusals, so it runs before the gate.
    if "CheckoutLoggingMiddleware" in recorder.order:
        assert recorder.order.index("CheckoutLoggingMiddleware") < gate, (
            f"{label}: checkout must wrap the gate"
        )
    snap = recorder.at_gate
    assert snap["queries_before_gate"] == 0, f"{label}: database queries before the gate"
    assert snap["network_connects_before_gate"] == 0, f"{label}: network before the gate"
    assert not snap["user_attached"], f"{label}: request.user attached before the gate"
    assert not snap["session_attached"], f"{label}: session attached before the gate"
    assert not snap["tenant_or_principal_attached"], f"{label}: principal before the gate"


@pytest.fixture
def production_chain(settings):
    settings.DEBUG = False
    settings.APPEND_SLASH = True
    # Test settings trim the chain; run the installed production chain, never printed.
    settings.MIDDLEWARE = list(application_settings.MIDDLEWARE)


def _session_clients(user, workspace):
    session = Client()
    session.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
    return session, session_client_for(user, user.organization, workspace)


@pytest.mark.django_db
def test_gate_precedes_auth_scope_session_audit_on_passthrough(
    production_chain, settings, user, workspace
):
    settings.AGENTCC_SIEM_EXPORT_ENABLED = True
    session, access_session = _session_clients(user, workspace)
    clients = {
        "unauthenticated": Client(),
        "invalid-bearer": Client(HTTP_AUTHORIZATION="Bearer invalid"),
        "django-session": session,
        "access-session": access_session,
    }
    for label, client in clients.items():
        client.handler.load_middleware()
        with recording() as recorder:
            client.get(ROUTES[0])
        assert_gate_first(label, recorder)
        later_seen = [n for n in LATER if n in recorder.order]
        print(f"MWORDER {label} later_classes_ran={bool(later_seen)}")
        assert later_seen, f"{label}: request did not traverse the chain past the gate"
    print("MWORDER passthrough PASS")


@pytest.mark.django_db
def test_siem_off_refused_by_gate_before_any_auth(production_chain, settings, user, workspace):
    settings.AGENTCC_SIEM_EXPORT_ENABLED = False
    session, _ = _session_clients(user, workspace)
    for label, client in {"unauthenticated": Client(), "django-session": session}.items():
        client.handler.load_middleware()
        with recording() as recorder:
            response = client.get(ROUTES[0])
        assert_gate_first(f"siem-off-{label}", recorder)
        assert response.status_code == 404
        assert response["Cache-Control"] == "no-store"
        ran = [n for n in LATER if n in recorder.order]
        print(f"MWORDER siem-off-{label} later_classes_ran={bool(ran)}")
        assert not ran, f"siem-off-{label}: {ran} ran although the gate refused"
    print("MWORDER siem-off PASS")
