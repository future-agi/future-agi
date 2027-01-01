"""What a ready environment's tool listing remembers when its discovery does not succeed.

Every organization shares a ready environment, so its cache holds only what is true for all of
them. A refusal that concerns one organization is answered to that organization."""

from types import SimpleNamespace

import pytest
from django.core.cache import cache

from simulate.models import RlSession
from simulate.services import hosted_sandbox, rl_sessions
from simulate.services.hosted_sandbox.base import SandboxProviderUnavailableError
from simulate.tests.test_rl_front_door import BASE, ENV, _tenant
from simulate.tests.test_rl_front_door import provider as _provider_fixture
from simulate.tests.test_rl_ors_compat import _install_sandbox_tools
from simulate.tests.test_rl_ready_releases import READY
from simulate.tests.test_rl_ready_releases import ready as _ready_fixture

pytestmark = pytest.mark.django_db

provider = _provider_fixture
ready = _ready_fixture

REASON = "The plan's chat allowance is used up."


@pytest.fixture(autouse=True)
def nothing_remembered(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    cache.clear()
    rl_sessions._TOOLS_NEGATIVE_FALLBACK.clear()
    yield
    rl_sessions._TOOLS_NEGATIVE_FALLBACK.clear()


@pytest.fixture
def without_credits(monkeypatch, workspace):
    """The trainer's organization is out of credits; every other organization is not."""

    def check(organization_id, _action):
        if str(organization_id) == str(workspace.organization_id):
            return {"allowed": False, "reason": REASON}
        return {"allowed": True}

    monkeypatch.setattr(rl_sessions, "check_harness_action", check)


def _tools(client):
    return client.get(f"{BASE}/{READY}/tools")


def _discover_for(ready, workspace):
    """The background discovery, as a request of ``workspace``'s organization starts it."""
    rl_sessions.run_tools_discovery(
        suite_release_id=str(ready.id),
        organization_id=str(workspace.organization_id),
    )


def _remembered(ready):
    return rl_sessions._get_tools_negative(rl_sessions.Playable.of_release(ready))


def _assert_gets_the_tools(client):
    """A first request starts the organization's own discovery, and the next has its tools."""
    first = _tools(client)
    assert first.status_code == 503, first.content
    assert first["X-Backend-State"] == "starting"
    second = _tools(client)
    assert second.status_code == 200, second.content
    assert "orders.get" in [tool["name"] for tool in second.json()["tools"]]


def test_a_discovery_refused_over_credits_is_not_remembered(
    ready, provider, workspace, without_credits, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV)

    _discover_for(ready, workspace)

    assert _remembered(ready) is None
    _assert_gets_the_tools(_tenant())


def test_the_organization_without_credits_is_told_so_itself(
    trainer, ready, provider, without_credits, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV)

    refused = _tools(trainer)

    assert refused.status_code == 402, refused.content
    assert refused.json()["error"] == "out_of_credits"
    assert REASON in refused.json()["message"]
    assert _remembered(ready) is None
    assert not RlSession.no_workspace_objects.exists()
    _assert_gets_the_tools(_tenant())


def test_a_usage_check_that_does_not_answer_leaves_it_to_the_discovery(
    trainer, ready, monkeypatch
):
    def unavailable(_organization_id, _action):
        raise ConnectionError("usage service is unavailable")

    started = []
    monkeypatch.setattr(rl_sessions, "check_harness_action", unavailable)
    monkeypatch.setattr(
        rl_sessions, "_start_tools_discovery", lambda base, **_kw: started.append(base)
    )

    response = _tools(trainer)

    assert response.status_code == 503, response.content
    assert response["X-Backend-State"] == "starting"
    assert len(started) == 1


@pytest.mark.parametrize("state", ["CLOSED", "EXPIRED"])
def test_a_discovery_session_that_ended_is_not_remembered(
    ready, provider, workspace, monkeypatch, state
):
    _install_sandbox_tools(monkeypatch, env_name=ENV)

    def ended_while_starting(session_id):
        RlSession.no_workspace_objects.filter(id=session_id).update(
            state=RlSession.State[state]
        )

    with monkeypatch.context() as patched:
        patched.setattr(rl_sessions, "_start_boot", ended_while_starting)
        _discover_for(ready, workspace)

    assert _remembered(ready) is None
    _assert_gets_the_tools(_tenant())


def test_a_refusal_stored_earlier_is_not_answered(ready, provider, monkeypatch):
    _install_sandbox_tools(monkeypatch, env_name=ENV)
    base = rl_sessions._tools_cache_base(rl_sessions.Playable.of_release(ready))
    cache.set(
        f"rl_sandbox_tools_neg:v1:{base}",
        {
            "kind": "failed",
            "code": "out_of_credits",
            "message": f"Out of credits: {REASON}",
            "status": 402,
            "retryable": False,
        },
        60,
    )

    _assert_gets_the_tools(_tenant())


def test_a_sandbox_that_cannot_start_is_remembered_for_everyone(
    ready, provider, workspace, monkeypatch
):
    boots = []

    def unavailable():
        boots.append(1)
        raise SandboxProviderUnavailableError("no sandbox provider")

    monkeypatch.setattr(hosted_sandbox, "get_sandbox_provider", unavailable)
    _discover_for(ready, workspace)

    response = _tools(_tenant())

    assert response.status_code == 503, response.content
    assert response.json()["error"] == "sandbox_start_failed"
    assert len(boots) == 1


def test_an_organization_s_own_release_has_its_own_entry():
    def base(organization_id):
        return rl_sessions._tools_cache_base(
            SimpleNamespace(
                lock=None,
                environment_release=SimpleNamespace(digest="sha256:env"),
                suite_release=SimpleNamespace(
                    digest="sha256:suite", organization_id=organization_id
                ),
            )
        )

    # A ready release keeps the key its cached tool listings already have.
    assert base(None) == "release:sha256:env:sha256:suite"
    assert len({base(None), base("one"), base("two")}) == 3
