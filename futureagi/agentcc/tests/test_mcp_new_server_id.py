# ruff: noqa: F811 - ``gateway`` is an imported fixture
"""Adding a tool server never replaces one, and one bad server never blocks the others.

The gateway is faked at its HTTP client. Token values are synthetic.
"""

import pytest

from agentcc.tests.test_mcp_console_server_token import (
    BEARER,
    GATEWAY,
    MOVED_URL,
    SERVER,
    _active,
    _credentials,
    _entry,
    _seed,
    gateway,  # noqa: F401
)

SAVE = f"{GATEWAY}/update-mcp-server/"
REMOVE = f"{GATEWAY}/remove-mcp-server/"
UPDATE = f"{GATEWAY}/update-config/"
CREATE = "/agentcc/org-configs/"
MOVED = {**SERVER, "url": MOVED_URL}
# Stored without a complaint, such a server blocked every later save of another one.
BAD = {**SERVER, "credential": {"mode": "per_user", "kind": "oauth"}}

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def post(auth_client, django_capture_on_commit_callbacks):
    def send(path, body):
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(path, body, format="json")

    return send


def _add(post, server_id, config, **more):
    body = {"server_id": server_id, "config": config, "add_only": True, **more}
    return post(SAVE, body)


def test_a_new_server_does_not_replace_the_one_with_its_id(post, gateway, user):
    assert _add(post, "tools", {**SERVER, "auth": BEARER}).status_code == 200
    before, version = _entry(user), _active(user).version
    answer = _add(post, "tools", MOVED)
    assert answer.status_code == 409, answer.content
    assert answer.json()["code"] == "mcp_server_exists"
    assert 'the ID "tools" exists already' in answer.json()["message"]
    assert (_entry(user), _active(user).version) == (before, version)
    assert _credentials(user).get().status == "active"
    assert len(gateway.configs) == 1
    # The ID is free again once the server is gone.
    assert post(REMOVE, {"server_id": "tools"}).status_code == 200
    assert _add(post, "tools", MOVED).status_code == 200
    assert _entry(user)["url"] == MOVED_URL


def test_a_client_that_does_not_say_new_still_replaces(post, gateway, user):
    _seed(user, {"tools": SERVER})
    for more in ({}, {"add_only": False}):
        body = {"server_id": "tools", "config": MOVED, **more}
        assert post(SAVE, body).status_code == 200
        assert _entry(user)["url"] == MOVED_URL


def test_the_same_id_in_another_organization_is_free(post, gateway, user):
    from accounts.models import Organization

    other = Organization.objects.create(name="Another organization")
    theirs = type(_seed(user, {})).no_workspace_objects.create(
        organization=other,
        version=1,
        is_active=True,
        mcp={"enabled": True, "servers": {"tools": SERVER}},
    )
    assert _add(post, "tools", MOVED).status_code == 200
    theirs.refresh_from_db()
    assert theirs.mcp["servers"]["tools"] == SERVER


@pytest.mark.parametrize("route", [UPDATE, CREATE], ids=["update", "create"])
def test_a_server_that_blocks_the_others_is_refused(post, gateway, user, route):
    _seed(user, {"tools": SERVER})
    servers = {"tools": SERVER, "tracker": BAD}
    answer = post(route, {"mcp": {"enabled": True, "servers": servers}})
    assert answer.status_code == 400, answer.content
    assert "mcp.servers.tracker" in answer.content.decode()
    assert set(_active(user).mcp["servers"]) == {"tools"}


def test_one_that_is_stored_already_is_named_and_can_go(post, gateway, user):
    _seed(user, {"tools": SERVER, "tracker": BAD, "notes": BAD})
    answer = post(REMOVE, {"server_id": "tools"})
    assert answer.status_code == 400
    assert "mcp.servers.tracker" in answer.json()["message"]
    # Each of them goes, by the general save too, whatever is wrong with the other.
    gone = post(UPDATE, {"mcp": {"servers": {"notes": None}}})
    assert gone.status_code == 200, gone.content
    assert post(REMOVE, {"server_id": "tracker"}).status_code == 200
    assert post(REMOVE, {"server_id": "tools"}).status_code == 200
    assert _active(user).mcp["servers"] == {}


@pytest.mark.parametrize(
    "stored, config, enabled, turned_on",
    [
        ({}, SERVER, True, True),
        ({"enabled": False}, SERVER, True, True),
        ({"enabled": False}, {**SERVER, "enabled": True}, True, True),
        ({"enabled": False}, {**SERVER, "enabled": False}, False, False),
        ({"enabled": True}, {**SERVER, "enabled": False}, True, False),
        ({"enabled": True}, SERVER, True, False),
    ],
)
def test_a_saved_server_turns_mcp_on_unless_it_is_off_itself(
    post, gateway, user, stored, config, enabled, turned_on
):
    row = _seed(user, {})
    row.mcp = {**stored, "servers": {}}
    row.save(update_fields=["mcp"])
    answer = post(SAVE, {"server_id": "tools", "config": config})
    assert answer.status_code == 200, answer.content
    result = answer.json()["result"]
    assert (result["mcp_enabled"], result["mcp_turned_on"]) == (enabled, turned_on)
    assert (_active(user).mcp.get("enabled") is True) == enabled
    assert "tools" in _active(user).mcp["servers"]
