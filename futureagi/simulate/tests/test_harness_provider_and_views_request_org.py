"""Regression tests for strict request-bound organization resolution in simulate."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.services.harness_provider import request_organization as hp_request_org
from simulate.views.agent_version_diff import _get_org
from simulate.views.persona import PersonaViewSet
from simulate.views.run_asks import _organization


@pytest.mark.unit
def test_harness_provider_request_organization_refuses_user_fallback():
    legacy_org = SimpleNamespace(id="legacy-org-id")
    request = SimpleNamespace(user=SimpleNamespace(organization=legacy_org))

    assert hp_request_org(request) is None


@pytest.mark.unit
def test_harness_provider_request_organization_preserves_bound_and_scope():
    bound_org = SimpleNamespace(id="bound-org-id")
    legacy_org = SimpleNamespace(id="legacy-org-id")

    direct = SimpleNamespace(
        organization=bound_org,
        user=SimpleNamespace(organization=legacy_org),
    )
    assert hp_request_org(direct) is bound_org

    scoped = SimpleNamespace(
        _authenticated_request_scope=(bound_org, None),
        user=SimpleNamespace(organization=legacy_org),
    )
    assert hp_request_org(scoped) is bound_org

    explicit_none = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=legacy_org),
    )
    assert hp_request_org(explicit_none) is None


@pytest.mark.unit
def test_view_org_helpers_ignore_user_organization_fallback():
    bound_org = SimpleNamespace(id="bound-org-id")
    legacy_org = SimpleNamespace(id="legacy-org-id")

    unbound = SimpleNamespace(user=SimpleNamespace(organization=legacy_org))
    bound = SimpleNamespace(
        organization=bound_org,
        user=SimpleNamespace(organization=legacy_org),
    )
    scoped = SimpleNamespace(
        _authenticated_request_scope=(bound_org, None),
        user=SimpleNamespace(organization=legacy_org),
    )

    assert _get_org(unbound) is None
    assert _get_org(bound) is bound_org
    assert _get_org(scoped) is bound_org

    assert _organization(unbound) is None
    assert _organization(bound) is bound_org
    assert _organization(scoped) is bound_org


@pytest.mark.unit
def test_persona_workspace_personas_refuses_unbound_request_with_user_org():
    legacy_org = SimpleNamespace(id="legacy-org-id")
    request = SimpleNamespace(user=SimpleNamespace(organization=legacy_org))

    viewset = PersonaViewSet()
    viewset._gm = MagicMock()
    viewset._gm.bad_request.return_value = SimpleNamespace(status_code=400)

    response = viewset.workspace_personas(request)

    assert response.status_code == 400
    viewset._gm.bad_request.assert_called_once_with("Organization context required")


def test_bind_runner_request_scope_binds_org_without_org_api_rate_limit(monkeypatch):
    from accounts import authentication as accounts_auth
    from simulate.authentication import _bind_runner_request_scope
    from simulate.services.harness_provider import request_organization

    def _boom(*args, **kwargs):
        raise AssertionError("runner callbacks must not trigger org API rate limit")

    monkeypatch.setattr(accounts_auth, "_enforce_org_api_rate_limit", _boom)

    org = SimpleNamespace(id="org-runner-1")
    ws = SimpleNamespace(id="ws-runner-1")
    raw_req = SimpleNamespace()
    req = SimpleNamespace(_request=raw_req)

    _bind_runner_request_scope(req, organization=org, workspace=ws)

    assert request_organization(req) is org
    assert raw_req._authenticated_request_scope == (org, ws)
