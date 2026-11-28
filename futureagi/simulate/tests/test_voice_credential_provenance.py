import pytest

from accounts.tests.test_rbac_regressions import _member_client
from simulate.models import AgentDefinition
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import (
    MASKED_VALUE,
    resolve_api_key_for_version,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput

pytestmark = pytest.mark.django_db


@pytest.fixture
def phone_agent(organization, workspace):
    return AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Phone agent",
        agent_type="voice",
        contact_number="+15551234567",
        inbound=True,
        provider="others",
        languages=["en"],
    )


def _version(agent, status="active"):
    return agent.create_version(description="", commit_message="", status=status)


def _save(agent, route, **fields):
    client = _member_client(agent.organization, agent.workspace)
    url = f"/simulate/agent-definitions/{agent.pk}/"
    if route == "create":
        return client.post(f"{url}versions/create/", fields, format="json")
    if route == "edit":
        return client.put(f"{url}edit/", fields, format="json")
    return client.patch(
        f"/simulate/api/agent-definition-operations/{agent.pk}/", fields, format="json"
    )


@pytest.mark.parametrize("route", ["edit", "create", "operations"])
@pytest.mark.parametrize("fields", [{}, {"api_key": ""}, {"api_key": MASKED_VALUE}])
def test_switch_checks_pre_edit_key_without_a_version(phone_agent, route, fields):
    phone_agent.api_key = "old-definition-key"
    phone_agent.save(update_fields=["api_key"])

    response = _save(phone_agent, route, provider="retell", **fields)

    assert response.status_code == 400
    assert "new API key" in str(response.data)
    phone_agent.refresh_from_db()
    assert phone_agent.provider == "others"
    assert phone_agent.api_key == "old-definition-key"
    assert not phone_agent.versions.exists()


@pytest.mark.parametrize("source", ["legacy", "archived"])
def test_switch_counts_nonempty_storage_without_decrypting(phone_agent, source):
    _version(phone_agent)
    owner = (
        {"agent_definition": phone_agent}
        if source == "legacy"
        else {"agent_version": _version(phone_agent, "archived")}
    )
    row = ProviderCredentials.objects.create(
        **owner, provider_type="vapi", api_key="enc::unreadable"
    )
    response = _save(phone_agent, "create", provider="vapi")
    assert response.status_code == 400
    assert "new API key" in str(response.data)
    row.refresh_from_db()
    assert row.api_key == "enc::unreadable"
    phone_agent.refresh_from_db()
    assert phone_agent.provider == "others"


@pytest.mark.parametrize("route,success", [("edit", 200), ("create", 201)])
def test_keyless_phone_can_switch_but_not_with_a_mask(phone_agent, route, success):
    pin = _version(phone_agent)
    ProviderCredentials.objects.create(agent_version=pin, provider_type="vapi")
    refused = _save(phone_agent, route, provider="retell", api_key=MASKED_VALUE)
    assert refused.status_code == 400
    assert "new API key" in str(refused.data)
    assert _save(phone_agent, route, provider="retell").status_code == success
    phone_agent.refresh_from_db()
    assert phone_agent.provider == "retell"
    assert not phone_agent.api_key


@pytest.mark.parametrize("route", ["edit", "create", "operations"])
def test_mask_cannot_retype_a_conflicting_version_row(phone_agent, route):
    phone_agent.provider = "retell"
    phone_agent.save(update_fields=["provider"])
    pin = _version(phone_agent)
    row = ProviderCredentials.objects.create(
        agent_version=pin, provider_type="vapi", api_key="old-version-key"
    )
    stored = row.api_key

    response = _save(phone_agent, route, agent_name="changed", api_key=MASKED_VALUE)

    assert response.status_code == 400
    assert "new API key" in str(response.data)
    phone_agent.refresh_from_db()
    row.refresh_from_db()
    assert phone_agent.agent_name == "Phone agent"
    assert phone_agent.version_count == 1
    assert (row.provider_type, row.api_key) == ("vapi", stored)


@pytest.mark.parametrize(
    "owner,assistant,allowed",
    [
        ("bland", "other", True),
        ("vapi", "pathway", False),
        ("missing-provider", "pathway", False),
        ("unversioned", "pathway", True),
        ("unversioned", "other", False),
        ("unversioned", "", False),
    ],
)
def test_bland_legacy_key_needs_an_owner_or_matching_assistant(
    phone_agent, owner, assistant, allowed
):
    phone_agent.provider = "bland"
    phone_agent.assistant_id = "pathway"
    phone_agent.save()
    pin = _version(phone_agent)
    old = None
    if owner != "unversioned":
        old = _version(phone_agent, "archived")
        old.configuration_snapshot = {"assistant_id": "pathway"}
        if owner != "missing-provider":
            old.configuration_snapshot["provider"] = owner
        old.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_definition=phone_agent,
        agent_version=old,
        provider_type="vapi",
        assistant_id=assistant,
        api_key="historical-key",
    )
    assert resolve_api_key_for_version(pin) == ("historical-key" if allowed else None)
    sync_provider_credentials(pin, ProviderCredentialsInput(provider="bland"))
    row.refresh_from_db()
    # Only a proven unversioned row may move; an owned row stays with its owner.
    assert row.agent_version_id == (old.pk if old else pin.pk if allowed else None)


def test_matching_bland_provider_on_another_agent_is_not_an_owner(phone_agent):
    phone_agent.provider = "bland"
    phone_agent.save(update_fields=["provider"])
    pin = _version(phone_agent)
    other = AgentDefinition.objects.create(
        agent_name="Other agent",
        agent_type="voice",
        inbound=True,
        organization=phone_agent.organization,
        workspace=phone_agent.workspace,
        provider="bland",
    )
    ProviderCredentials.objects.create(
        agent_definition=phone_agent,
        agent_version=_version(other),
        provider_type="vapi",
        api_key="other-key",
    )
    assert resolve_api_key_for_version(pin) is None


def test_definition_provider_does_not_supply_a_missing_bland_pin(phone_agent):
    pin = _version(phone_agent)
    pin.configuration_snapshot = {"assistant_id": "same"}
    pin.save(update_fields=["configuration_snapshot"])
    phone_agent.provider = "bland"
    phone_agent.save(update_fields=["provider"])
    ProviderCredentials.objects.create(
        agent_version=pin, provider_type="vapi", api_key="old-key"
    )
    assert resolve_api_key_for_version(pin) is None
    refused = _save(phone_agent, "edit", provider="bland", api_key=MASKED_VALUE)
    assert refused.status_code == 400
    assert "new API key" in str(refused.data)


def test_omitted_key_after_switch_keeps_new_provider_key(phone_agent):
    phone_agent.provider = "vapi"
    phone_agent.save(update_fields=["provider"])
    _version(phone_agent)
    legacy = ProviderCredentials.objects.create(
        agent_definition=phone_agent,
        provider_type="vapi",
        api_key="old-key",
        assistant_id="old",
    )
    response = _save(
        phone_agent,
        "create",
        provider="bland",
        api_key="new-key",
        assistant_id="pathway",
    )
    assert response.status_code == 201
    response = _save(phone_agent, "create", provider="bland", assistant_id="updated")
    assert response.status_code == 201
    assert phone_agent.active_version.credentials.get_api_key() == "new-key"
    legacy.refresh_from_db()
    assert legacy.agent_version_id is None
    assert legacy.get_api_key() == "old-key"


@pytest.mark.parametrize(
    "before,restored,expected",
    [
        ("retell", "vapi", ""),
        ("vapi", "bland", ""),
        ("retell", "retell", "fallback"),
        ("livekit_bridge", "livekit", "fallback"),
    ],
)
def test_restore_keeps_fallback_only_within_family(
    phone_agent, before, restored, expected
):
    phone_agent.provider = restored
    phone_agent.save(update_fields=["provider"])
    pin = _version(phone_agent)
    # Restore must compare the persisted definition, not the instance cached on pin.
    AgentDefinition.objects.filter(pk=phone_agent.pk).update(
        provider=before, api_key="fallback"
    )
    pin.restore_from_snapshot()
    phone_agent.refresh_from_db()
    assert (phone_agent.provider, phone_agent.api_key) == (restored, expected)
