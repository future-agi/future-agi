"""Keyword blocklists must contain terms or regexes the gateway enforces."""

import uuid
from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.models.blocklist import AgentccBlocklist
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

POLICIES = "/agentcc/guardrail-policies/"
BLOCKLISTS = "/agentcc/blocklists/"


def _key(organization):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gateway-{uuid.uuid4()}",
        name="keyword blocklist test key",
    )


def _check(config, *, enabled=True):
    return {
        "name": "keyword-blocklist",
        "enabled": enabled,
        "action": "block",
        "config": config,
    }


def _body(organization, scope, checks, *, is_active=True):
    body = {
        "name": f"keyword-{scope}-{uuid.uuid4()}",
        "scope": scope,
        "mode": "enforce",
        "is_active": is_active,
        "checks": checks,
    }
    if scope == "key":
        body["applied_keys"] = [str(_key(organization).id)]
    return body


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project", "key"])
@pytest.mark.parametrize(
    "config",
    [
        {"blocklist_id": str(uuid.uuid4())},
        {"blocklist_ids": [str(uuid.uuid4())]},
        {"words": ["inline-term"], "blocklist_id": str(uuid.uuid4())},
        {"patterns": [r"secret-\d+"], "blocklist_id": str(uuid.uuid4())},
        {},
        {"words": []},
        {"words": [" "]},
        {"patterns": []},
        {"patterns": [" "]},
        {"words": [], "patterns": []},
        {"patterns": ["(unclosed"]},
    ],
)
def test_policy_create_rejects_dead_keyword_blocklist_config(
    auth_client, organization, scope, config
):
    with patch("agentcc.services.config_push.get_gateway_client") as gateway:
        response = auth_client.post(
            POLICIES, _body(organization, scope, [_check(config)]), format="json"
        )

    assert response.status_code == 400, response.json()
    body = str(response.json())
    assert "keyword-blocklist" in body
    if "blocklist_id" in config or "blocklist_ids" in config:
        assert "config.words" in body
        assert "config.patterns" in body
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    ).exists()
    gateway.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project", "key"])
@pytest.mark.parametrize(
    "config",
    [
        {"words": ["inline-term"]},
        {"patterns": [r"\bproject-[a-z]+\b"]},
        {"words": ["inline-term"], "patterns": [r"secret-\d+"]},
        {"words": [], "patterns": [r"secret-\d+"]},
        {"words": ["inline-term"], "patterns": [], "remediation": "mask"},
    ],
)
def test_policy_create_accepts_inline_words_or_patterns(
    auth_client, organization, scope, config
):
    with patch("agentcc.services.config_push.get_gateway_client"):
        response = auth_client.post(
            POLICIES, _body(organization, scope, [_check(config)]), format="json"
        )

    assert response.status_code in (200, 201), response.json()
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name=response.json()["result"]["name"]
    )
    assert policy.checks[0]["config"] == config


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project", "key"])
@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize("config", [{"blocklist_id": str(uuid.uuid4())}, {}])
def test_policy_update_rejects_dead_keyword_blocklist_config(
    auth_client, organization, scope, method, config
):
    body = _body(organization, scope, [_check({"words": ["before"]})])
    with patch("agentcc.services.config_push.get_gateway_client"):
        create = auth_client.post(POLICIES, body, format="json")
    assert create.status_code in (200, 201), create.json()
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name=create.json()["result"]["name"]
    )

    with patch("agentcc.services.config_push.get_gateway_client") as gateway:
        update = {"checks": [_check(config)]}
        if method == "put":
            update = {**body, "checks": [_check(config)]}
        response = getattr(auth_client, method)(
            f"{POLICIES}{policy.id}/", update, format="json"
        )

    assert response.status_code == 400, response.json()
    policy.refresh_from_db()
    assert policy.checks[0]["config"] == {"words": ["before"]}
    gateway.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project", "key"])
def test_broken_keyword_policy_can_deactivate_or_disable_but_not_activate(
    auth_client, organization, scope
):
    bad_config = {"blocklist_id": str(uuid.uuid4())}
    kwargs = {
        "organization": organization,
        "name": f"stored-bad-{scope}-{uuid.uuid4()}",
        "scope": scope,
        "mode": "enforce",
        "is_active": True,
        "checks": [_check(bad_config)],
    }
    if scope == "key":
        kwargs["applied_keys"] = [str(_key(organization).id)]
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(**kwargs)

    with patch("agentcc.services.config_push.get_gateway_client"):
        deactivated = auth_client.patch(
            f"{POLICIES}{policy.id}/", {"is_active": False}, format="json"
        )
    assert deactivated.status_code == 200, deactivated.json()
    policy.refresh_from_db()
    assert policy.is_active is False

    with patch("agentcc.services.config_push.get_gateway_client"):
        resubmitted = auth_client.patch(
            f"{POLICIES}{policy.id}/",
            {"checks": [_check(bad_config)], "is_active": False},
            format="json",
        )
    assert resubmitted.status_code == 200, resubmitted.json()

    with patch("agentcc.services.config_push.get_gateway_client") as gateway:
        reactivated = auth_client.patch(
            f"{POLICIES}{policy.id}/", {"is_active": True}, format="json"
        )
    assert reactivated.status_code == 400, reactivated.json()
    assert "config.words" in str(reactivated.json())
    assert "config.patterns" in str(reactivated.json())
    policy.refresh_from_db()
    assert policy.is_active is False
    gateway.assert_not_called()

    with patch("agentcc.services.config_push.get_gateway_client"):
        disabled_check = auth_client.patch(
            f"{POLICIES}{policy.id}/",
            {"is_active": True, "checks": [_check(bad_config, enabled=False)]},
            format="json",
        )
    assert disabled_check.status_code == 200, disabled_check.json()
    policy.refresh_from_db()
    assert policy.is_active is True
    assert policy.checks[0]["enabled"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize(
    "check",
    [
        {"name": "prompt-injection", "enabled": True, "config": {"categories": [42]}},
        {
            "name": "content-moderation",
            "enabled": True,
            "config": {"category_threshold": 50.5},
        },
    ],
)
def test_non_blocklist_legacy_checks_stay_unchanged_on_global_and_project_scopes(
    auth_client, organization, scope, check
):
    with patch("agentcc.services.config_push.get_gateway_client"):
        response = auth_client.post(
            POLICIES, _body(organization, scope, [check]), format="json"
        )

    assert response.status_code in (200, 201), response.json()


@pytest.mark.django_db
def test_stored_blocklist_writes_refused_while_reads_and_delete_remain_available(
    auth_client, organization
):
    blocklist = AgentccBlocklist.no_workspace_objects.create(
        organization=organization, name="legacy", words=["before"]
    )
    writes = [
        ("post", BLOCKLISTS, {"name": "new", "words": ["term"]}),
        (
            "put",
            f"{BLOCKLISTS}{blocklist.id}/",
            {"name": "legacy", "words": ["after"]},
        ),
        ("patch", f"{BLOCKLISTS}{blocklist.id}/", {"words": ["after"]}),
        ("post", f"{BLOCKLISTS}{blocklist.id}/add-words/", {"words": ["after"]}),
        ("post", f"{BLOCKLISTS}{blocklist.id}/remove-words/", {"words": ["before"]}),
    ]

    for method, path, body in writes:
        response = getattr(auth_client, method)(path, body, format="json")
        assert response.status_code == 400, response.json()
        text = str(response.json())
        assert "config.words" in text
        assert "config.patterns" in text

    blocklist.refresh_from_db()
    assert blocklist.words == ["before"]
    assert not AgentccBlocklist.no_workspace_objects.filter(name="new").exists()

    listed = auth_client.get(BLOCKLISTS)
    assert listed.status_code == 200, listed.json()
    detail = auth_client.get(f"{BLOCKLISTS}{blocklist.id}/")
    assert detail.status_code == 200, detail.json()

    deleted = auth_client.delete(f"{BLOCKLISTS}{blocklist.id}/")
    assert deleted.status_code == 200, deleted.json()
    blocklist = AgentccBlocklist.all_objects.get(id=blocklist.id)
    assert blocklist.deleted is True
