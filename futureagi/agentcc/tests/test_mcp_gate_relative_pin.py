"""The gate's contract is relative, not positional.

A request-shaping middleware inserted ahead of the gate (it only adds a response
header: no auth, no session, no tenant, no I/O) must not break the installed-stack
contract. A positional pin ("the gate is at index 1") fails on such an insertion;
the contract that matters, "the gate precedes every auth, scope, session and audit
middleware", still holds and is checked here and by the runtime recorder.
"""

import pytest
from django.test import Client

from agentcc.tests.test_mcp_gate_runtime_order import (
    GATE,
    assert_gate_first,
    recording,
)
from agentcc.tests.test_siem_early_boundary import ROUTES
from agentcc.tests.test_siem_early_boundary_stack import installed_stack  # noqa: F401
from tfc.settings import settings as application_settings

pytestmark = pytest.mark.integration

SHAPER = "agentcc.tests.test_mcp_gate_relative_pin.HeaderShaperMiddleware"


class HeaderShaperMiddleware:
    """Request shaping only: adds a response header, touches nothing else."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Request-Shaped"] = "1"
        return response


@pytest.fixture
def shaper_ahead_of_chain(monkeypatch):
    chain = list(application_settings.MIDDLEWARE)
    monkeypatch.setattr(application_settings, "MIDDLEWARE", [SHAPER, *chain])


def test_request_shaping_predecessor_keeps_the_gate_contract(
    shaper_ahead_of_chain, installed_stack  # noqa: F811
):
    client = Client()
    client.handler.load_middleware()
    with recording() as recorder:
        response = client.get(ROUTES[0])
    assert_gate_first("shaper-ahead", recorder)
    order = recorder.order
    assert order.index("HeaderShaperMiddleware") < order.index(GATE)
    assert response.status_code == 404
    print("MWORDER shaper-ahead PASS")
