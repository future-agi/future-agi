from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from accounts.models import Workspace
from accounts.models.organization import Organization
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    ProviderCredentials,
)
from simulate.services import voice_binding
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observability_provider import ObservabilityProvider
from tracer.services import observability_providers as providers
from tracer.utils import observability_provider as poll
from tracer.utils import vapi

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def reentry_off(settings):
    # Today's default. Cases that need re-entry enforced turn it on themselves.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False


@pytest.fixture
def connection(observe_project):
    def create(key="definition-key", *, enabled=True):
        provider = ObservabilityProvider.objects.create(
            project=observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            provider="vapi",
            enabled=enabled,
        )
        AgentDefinition.objects.create(
            organization=provider.organization,
            workspace=provider.workspace,
            observability_provider=provider,
            agent_name="Test voice agent",
            inbound=True,
            provider="vapi",
            api_key=key,
            assistant_id="definition-assistant",
        )
        return provider

    return create


def version(agent, assistant, *, status="active", provider="vapi"):
    return AgentVersion.objects.create(
        agent_definition=agent,
        organization=agent.organization,
        workspace=agent.workspace,
        status=status,
        commit_message="Test configuration",
        configuration_snapshot={"provider": provider, "assistant_id": assistant},
    )


def credential(*, key="row-key", assistant="", provider="vapi", **links):
    is_raw_enc = isinstance(key, str) and key.startswith("enc::")
    row = ProviderCredentials.objects.create(
        api_key="" if is_raw_enc else key,
        assistant_id=assistant,
        provider_type=provider,
        **links,
    )
    if is_raw_enc:
        ProviderCredentials.no_workspace_objects.filter(pk=row.pk).update(api_key=key)
        row.refresh_from_db()
    return row


def test_activation_during_listing_keeps_the_pair_for_every_page_and_recording(
    connection, monkeypatch
):
    provider = connection()
    agent = provider.agent_definition
    credential(agent_version=version(agent, "active-assistant"), key="active-key")
    draft = version(agent, "draft-assistant", status="draft")
    credential(agent_version=draft, key="draft-key")
    url = "https://recordings.example.invalid/audio"
    recording = {
        "mono": {"combinedUrl": url, "assistantUrl": url, "customerUrl": url},
        "stereoUrl": url,
    }
    call = {
        "id": "call-1",
        "updatedAt": "2026-01-01T12:00:00Z",
        "artifact": {"recording": recording},
    }
    pages = iter([[call], []])

    def respond(*args, **kwargs):
        batch = next(pages)
        if batch:
            draft.activate()
        return Mock(json=lambda: batch)

    get = Mock(side_effect=respond)
    copy = Mock(side_effect=lambda **kwargs: (kwargs["audio_url"], 0))
    monkeypatch.setattr(providers, "VAPI_PAGE_LIMIT", 1)
    monkeypatch.setattr(providers.requests, "get", get)
    monkeypatch.setattr(vapi, "_extract_call_logs", Mock())
    monkeypatch.setattr(vapi, "convert_audio_url_to_s3_sync", copy)
    monkeypatch.setattr(poll, "_export_provider_call_to_collector", lambda *args: 1)

    outcome = poll._poll_other_provider(provider, start_time=None, end_time=None)
    assert outcome.stored == 1
    assert get.call_count == 2
    for request in get.call_args_list:
        assert request.kwargs["headers"]["Authorization"] == "Bearer active-key"
        assert request.kwargs["params"]["assistantId"] == "active-assistant"
    assert sorted(item.kwargs["url_type"] for item in copy.call_args_list) == [
        "mono_assistant",
        "mono_combined",
        "mono_customer",
        "stereo",
    ]
    assert all(item.kwargs["api_key"] == "active-key" for item in copy.call_args_list)


@pytest.mark.parametrize(
    "state,expected_key,expected_assistant",
    [
        ("latest", "draft-key", "row-assistant"),
        ("migrated", "legacy-key", "owner-assistant"),
        ("pre-versioned", "legacy-key", "definition-assistant"),
        ("unversioned-legacy", "legacy-key", "definition-assistant"),
        ("moved-definition", "legacy-key", "selected-assistant"),
        ("raw-empty", "definition-key", "definition-assistant"),
        ("absent", "definition-key", "definition-assistant"),
    ],
)
def test_listing_uses_the_selected_sources_pair(
    connection, monkeypatch, state, expected_key, expected_assistant
):
    provider = connection()
    unstamped_source(provider.agent_definition, state)

    get = Mock(return_value=Mock(json=lambda: []))
    monkeypatch.setattr(providers.requests, "get", get)
    providers.ObservabilityService.get_call_logs(provider)
    get.assert_called_once()
    assert get.call_args.kwargs["headers"]["Authorization"] == f"Bearer {expected_key}"
    assert get.call_args.kwargs["params"]["assistantId"] == expected_assistant


def unstamped_source(agent, state):
    """A key saved before bindings: no version carries a binding marker."""
    if state != "pre-versioned":
        status = "draft" if state == "latest" else "active"
        selected = version(agent, "selected-assistant", status=status)
    if state == "latest":
        draft = version(agent, "snapshot-assistant", status="draft")
        credential(agent_version=draft, key="draft-key", assistant="row-assistant")
    elif state == "migrated":
        owner = version(agent, "owner-assistant", status="archived")
        credential(agent_definition=agent, agent_version=owner, key="legacy-key")
    elif state == "moved-definition":
        agent.provider = "retell"
        agent.save(update_fields=["provider"])
        credential(
            agent_definition=agent, key="legacy-key", assistant="selected-assistant"
        )
    elif state in ("pre-versioned", "unversioned-legacy", "raw-empty"):
        credential(agent_definition=agent, key="legacy-key")
        if state == "raw-empty":
            credential(agent_version=selected, key="", assistant="unused")


@pytest.mark.parametrize(
    "state",
    [
        "wrong-version",
        "wrong-row",
        "empty-wrong-row",
        "wrong-owner",
        "foreign-owner",
        "unmatched-legacy",
        "unreadable",
        "blank-key",
        "no-assistant",
    ],
)
def test_unusable_pair_preserves_watermark(connection, monkeypatch, state):
    provider = connection()
    agent = provider.agent_definition
    selected = version(
        agent,
        "" if state == "no-assistant" else "selected-assistant",
        provider="bland" if state == "wrong-version" else "vapi",
    )
    if state in ("wrong-owner", "foreign-owner"):
        foreign = state == "foreign-owner"
        owner = version(
            connection().agent_definition if foreign else agent,
            "owner-assistant",
            status="draft",
            provider="vapi" if foreign else "bland",
        )
        credential(agent_definition=agent, agent_version=owner)
    elif state == "unmatched-legacy":
        agent.provider = "bland"
        agent.save(update_fields=["provider"])
        credential(agent_definition=agent, assistant="another-assistant")
    else:
        credential(agent_definition=agent, key="other-legacy-key")
        keys = {"empty-wrong-row": "", "unreadable": "enc::invalid", "blank-key": " "}
        credential(
            agent_version=selected,
            key=keys.get(state, "row-key"),
            provider="retell" if state.endswith("wrong-row") else "vapi",
        )

    get = Mock(return_value=Mock(json=lambda: []))
    monkeypatch.setattr(providers.requests, "get", get)
    watermark = provider.last_fetched_at
    outcome = poll.fetch_logs_for_provider(
        provider.pk, scheduled=True, start_time=None, end_time=None
    )
    assert outcome is None
    get.assert_not_called()
    provider.refresh_from_db()
    assert provider.last_fetched_at == watermark


def test_direct_processing_uses_only_the_linked_agent(connection, monkeypatch):
    other = connection()
    other_version = version(other.agent_definition, "other-assistant")
    credential(agent_version=other_version, key="other-key")
    target = connection(enabled=False)
    normalize = Mock(return_value={})
    monkeypatch.setattr(poll, "normalize_vapi_data", normalize)
    poll.process_and_store_logs([{}], target)
    normalize.assert_called_once_with(
        {},
        api_key="definition-key",
        project_id=str(target.project_id),
        organization_id=str(target.organization_id),
    )
    normalize.reset_mock()
    with pytest.raises(ValueError, match="Vapi API key"):
        poll.process_and_store_logs([{}], target, api_key="")

    target.agent_definition.api_key = ""
    target.agent_definition.save(update_fields=["api_key"])
    with pytest.raises(ValueError, match="Vapi API key"):
        poll.process_and_store_logs([{}], target)
    normalize.assert_not_called()


def bind(selected, *, key, assistant, provider="vapi"):
    """A credential saved with its binding marker, as the writer saves it."""
    row = credential(agent_version=selected, key=key, assistant=assistant)
    row.refresh_from_db()
    snapshot = {
        **selected.configuration_snapshot,
        "provider": provider,
        "assistant_id": assistant,
        voice_binding.MARKER: voice_binding.marker(
            selected, row, provider, assistant, ""
        ),
    }
    AgentVersion.no_workspace_objects.filter(pk=selected.pk).update(
        configuration_snapshot=snapshot
    )
    selected.refresh_from_db()
    return row


def assert_refused_before_listing(provider, monkeypatch, reason, *, scheduled=True):
    """Refused for *reason*: no listing call, no watermark or checkpoint write,
    and the run failed."""
    future = timezone.now() + timedelta(days=1)
    ObservabilityProvider.all_objects.filter(pk=provider.pk).update(
        last_fetched_at=future, poll_state={"retell": {"bootstrapped": True}}
    )
    get = Mock(return_value=Mock(json=lambda: []))
    monkeypatch.setattr(providers.requests, "get", get)
    outcome = poll.fetch_logs_for_provider(
        provider.pk,
        scheduled=scheduled,
        start_time=None if scheduled else timezone.now() - timedelta(hours=1),
        end_time=None,
    )
    assert outcome is None
    get.assert_not_called()
    provider.refresh_from_db()
    assert provider.last_fetched_at == future
    assert provider.poll_state == {"retell": {"bootstrapped": True}}
    # The run failed on the refusal itself, not on some other error.
    fresh = ObservabilityProvider.objects.get(pk=provider.pk)
    with pytest.raises(providers.VapiConfigurationError, match=f"refused: {reason}$"):
        providers.ObservabilityService.resolve_vapi_configuration(fresh)
    get.assert_not_called()


def test_bound_pair_serves_every_page_call_log_and_recording(
    connection, monkeypatch, settings
):
    # Enforced, so only the binding itself can supply the pair.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    provider = connection()
    agent = provider.agent_definition
    active = version(agent, "active-assistant")
    bind(active, key="active-key", assistant="active-assistant")
    draft = version(agent, "draft-assistant", status="draft")
    bind(draft, key="draft-key", assistant="draft-assistant")
    url = "https://recordings.example.invalid/audio"
    recording = {
        "mono": {"combinedUrl": url, "assistantUrl": url, "customerUrl": url},
        "stereoUrl": url,
    }
    call = {
        "id": "call-1",
        "updatedAt": "2026-01-01T12:00:00Z",
        "artifact": {"recording": recording},
    }
    pages = iter([[call], []])

    def respond(*args, **kwargs):
        batch = next(pages)
        if batch:
            draft.activate()
        return Mock(json=lambda: batch)

    get = Mock(side_effect=respond)
    copy = Mock(side_effect=lambda **kwargs: (kwargs["audio_url"], 0))
    call_logs = Mock()
    resolve = Mock(wraps=voice_binding.resolve_voice_binding)
    monkeypatch.setattr(voice_binding, "resolve_voice_binding", resolve)
    monkeypatch.setattr(providers, "VAPI_PAGE_LIMIT", 1)
    monkeypatch.setattr(providers.requests, "get", get)
    monkeypatch.setattr(vapi, "_extract_call_logs", call_logs)
    monkeypatch.setattr(vapi, "convert_audio_url_to_s3_sync", copy)
    monkeypatch.setattr(poll, "_export_provider_call_to_collector", lambda *args: 1)

    outcome = poll._poll_other_provider(provider, start_time=None, end_time=None)
    assert outcome.stored == 1
    resolve.assert_called_once()
    assert resolve.call_args.kwargs["purpose"] == "import"
    assert resolve.call_args.kwargs["expected_provider"] == "vapi"
    assert resolve.call_args.kwargs["selection"] == active.pk
    assert resolve.call_args.kwargs["organization_id"] == provider.organization_id
    assert resolve.call_args.kwargs["workspace"] == provider.workspace
    assert get.call_count == 2
    for request in get.call_args_list:
        assert request.kwargs["headers"]["Authorization"] == "Bearer active-key"
        assert request.kwargs["params"]["assistantId"] == "active-assistant"
    call_logs.assert_called_once()
    assert call_logs.call_args.kwargs["api_key"] == "active-key"
    assert copy.call_count == 4
    assert all(item.kwargs["api_key"] == "active-key" for item in copy.call_args_list)


@pytest.mark.parametrize("scheduled", [True, False])
@pytest.mark.parametrize(
    "state",
    [
        "latest",
        "migrated",
        "pre-versioned",
        "unversioned-legacy",
        "moved-definition",
        "raw-empty",
        "absent",
    ],
)
def test_enforced_reentry_refuses_keys_saved_before_bindings(
    connection, monkeypatch, settings, state, scheduled
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    provider = connection()
    unstamped_source(provider.agent_definition, state)
    assert_refused_before_listing(
        provider, monkeypatch, "credentials_need_reentry", scheduled=scheduled
    )


@pytest.mark.parametrize("state", ["rotated-row", "bound-to-another-version"])
def test_a_stamped_key_is_never_read_as_a_key_saved_before_bindings(
    connection, monkeypatch, state
):
    provider = connection()
    agent = provider.agent_definition
    if state == "rotated-row":
        selected = version(agent, "selected-assistant")
        row = bind(selected, key="bound-key", assistant="selected-assistant")
        # Saved outside the writer: the row no longer matches its binding.
        row.api_key = "rotated-key"
        row.save()
    else:
        owner = version(agent, "owner-assistant", status="archived")
        row = bind(owner, key="owner-key", assistant="owner-assistant")
        ProviderCredentials.objects.filter(pk=row.pk).update(agent_definition=agent)
        version(agent, "owner-assistant")
    # Re-entry off (the default). The binding refuses for re-entry, a reason a
    # key saved before bindings is read for; only the marker keeps it out.
    resolved = voice_binding.resolve_voice_binding(
        organization_id=provider.organization_id,
        workspace=provider.workspace,
        definition_id=agent.pk,
        expected_provider="vapi",
        purpose="import",
    )
    assert resolved == voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)
    legacy = Mock()
    monkeypatch.setattr(providers, "resolve_vapi_configuration_for_version", legacy)
    assert_refused_before_listing(provider, monkeypatch, "credentials_need_reentry")
    legacy.assert_not_called()


@pytest.mark.parametrize("enforced", [False, True])
def test_a_bland_binding_is_not_a_vapi_import_destination(
    connection, monkeypatch, settings, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection()
    selected = version(provider.agent_definition, "pathway-id", provider="bland")
    bind(selected, key="bland-key", assistant="pathway-id", provider="bland")
    resolved = voice_binding.resolve_voice_binding(
        organization_id=provider.organization_id,
        workspace=provider.workspace,
        definition_id=provider.agent_definition.pk,
        expected_provider="vapi",
        purpose="import",
    )
    assert resolved == voice_binding.Refused(voice_binding.Reason.MOVED)
    assert_refused_before_listing(
        provider, monkeypatch, "credential_destination_changed"
    )


@pytest.mark.parametrize("enforced", [False, True])
def test_a_keyless_agent_is_not_imported(connection, monkeypatch, settings, enforced):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection(key="")
    selected = version(provider.agent_definition, "selected-assistant")
    AgentVersionSetup.objects.create(
        agent_version=selected, status="stored", agent_kind="source"
    )
    resolved = voice_binding.resolve_voice_binding(
        organization_id=provider.organization_id,
        workspace=provider.workspace,
        definition_id=provider.agent_definition.pk,
        expected_provider="vapi",
        purpose="import",
    )
    assert resolved == voice_binding.Keyless()
    assert_refused_before_listing(provider, monkeypatch, "keyless")


@pytest.mark.parametrize("enforced", [False, True])
def test_an_agent_outside_the_connections_organization_is_not_imported(
    connection, monkeypatch, settings, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection()
    agent = provider.agent_definition
    selected = version(agent, "selected-assistant")
    bind(selected, key="bound-key", assistant="selected-assistant")
    other = Organization.objects.create(name="Another organization")
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(organization=other)
    assert_refused_before_listing(provider, monkeypatch, "credential_owner_mismatch")


def refusal_id(binding):
    if isinstance(binding, voice_binding.Refused):
        return binding.reason.value
    return "keyless"


@pytest.mark.parametrize(
    "stamped,enforced", [(False, False), (False, True), (True, False)]
)
@pytest.mark.parametrize(
    "binding",
    [*map(voice_binding.Refused, voice_binding.Reason), voice_binding.Keyless()],
    ids=refusal_id,
)
def test_only_a_reentry_or_missing_key_refusal_reads_a_key_saved_before_bindings(
    connection, monkeypatch, settings, binding, stamped, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection()
    agent = provider.agent_definition
    selected = version(agent, "selected-assistant")
    if stamped:
        bind(selected, key="bound-key", assistant="selected-assistant")
    credential(agent_definition=agent, key="legacy-key")
    pair = object()
    legacy = Mock(return_value=pair)
    monkeypatch.setattr(providers, "resolve_vapi_configuration_for_version", legacy)
    monkeypatch.setattr(
        voice_binding, "resolve_voice_binding", Mock(return_value=binding)
    )
    # Written out here, not taken from the code under test.
    allowed = {voice_binding.Reason.AMBIGUOUS, voice_binding.Reason.KEY}
    service = providers.ObservabilityService
    if (
        isinstance(binding, voice_binding.Refused)
        and binding.reason in allowed
        and not stamped
        and not enforced
    ):
        assert service.resolve_vapi_configuration(provider) is pair
        legacy.assert_called_once()
        assert legacy.call_args.args[1].pk == selected.pk
    else:
        with pytest.raises(
            providers.VapiConfigurationError,
            match=f"refused: {refusal_id(binding)}$",
        ):
            service.resolve_vapi_configuration(provider)
        legacy.assert_not_called()


@pytest.fixture
def second_workspace(observe_project, user):
    return Workspace.objects.create(
        name="Second workspace",
        organization=observe_project.organization,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def foreign_workspace(user):
    return Workspace.objects.create(
        name="Foreign workspace",
        organization=Organization.objects.create(name="Another organization"),
        is_active=True,
        created_by=user,
    )


def place(provider, connection_workspace, agent_workspace):
    """The connection and its agent in the given workspaces, the agent in its
    workspace's organization. Read as a worker reads them: with no request
    workspace in scope."""
    clear_workspace_context()
    ObservabilityProvider.all_objects.filter(pk=provider.pk).update(
        workspace=connection_workspace
    )
    agents = AgentDefinition.no_workspace_objects.filter(
        observability_provider_id=provider.pk
    )
    agents.update(organization=agent_workspace.organization, workspace=agent_workspace)
    return ObservabilityProvider.all_objects.get(pk=provider.pk)


def add_source(agent, kind):
    """A current version, in the agent's scope, and the key for it."""
    selected = version(agent, "selected-assistant")
    if kind == "bound":
        bind(selected, key="bound-key", assistant="selected-assistant")
    elif kind == "version-row":
        # Saved on the version before bindings: no marker.
        credential(
            agent_version=selected, key="row-key", assistant="selected-assistant"
        )
    elif kind == "legacy-row":
        credential(agent_definition=agent, key="legacy-key")
    # "definition-key": only the agent's own key.


@pytest.mark.parametrize(
    "kind,enforced,key,assistant",
    [
        ("bound", False, "bound-key", "selected-assistant"),
        ("bound", True, "bound-key", "selected-assistant"),
        ("legacy-row", False, "legacy-key", "definition-assistant"),
        ("definition-key", False, "definition-key", "definition-assistant"),
    ],
)
def test_a_connection_saved_without_a_workspace_imports_its_agents_workspace(
    connection, second_workspace, monkeypatch, settings, kind, enforced, key, assistant
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    # Older connections were saved without a workspace whatever their agent's was.
    provider = place(connection(), None, second_workspace)
    add_source(provider.agent_definition, kind)
    resolve = Mock(wraps=voice_binding.resolve_voice_binding)
    monkeypatch.setattr(voice_binding, "resolve_voice_binding", resolve)
    get = Mock(return_value=Mock(json=lambda: []))
    monkeypatch.setattr(providers.requests, "get", get)
    providers.ObservabilityService.get_call_logs(provider)
    resolve.assert_called_once()
    assert resolve.call_args.kwargs["organization_id"] == provider.organization_id
    assert resolve.call_args.kwargs["workspace"] == second_workspace
    get.assert_called_once()
    assert get.call_args.kwargs["headers"]["Authorization"] == f"Bearer {key}"
    assert get.call_args.kwargs["params"]["assistantId"] == assistant


@pytest.mark.parametrize("enforced", [False, True])
@pytest.mark.parametrize("kind", ["bound", "definition-key", "version-row"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "no-workspace"])
def test_an_agent_in_another_organization_is_never_imported(
    connection, foreign_workspace, monkeypatch, settings, named, kind, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection()
    # The agent and its version sit wholly in the other organization, so only
    # the comparison with the connection's organization can refuse them.
    provider = place(provider, provider.workspace if named else None, foreign_workspace)
    add_source(provider.agent_definition, kind)
    legacy = Mock()
    monkeypatch.setattr(providers, "resolve_vapi_configuration_for_version", legacy)
    assert_refused_before_listing(provider, monkeypatch, "credential_owner_mismatch")
    legacy.assert_not_called()


@pytest.mark.parametrize("enforced", [False, True])
@pytest.mark.parametrize("kind", ["bound", "definition-key"])
@pytest.mark.parametrize("moved", ["agent", "connection"])
def test_an_agent_outside_the_connections_workspace_is_not_imported(
    connection, second_workspace, monkeypatch, settings, moved, kind, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    provider = connection()
    first = provider.workspace
    if moved == "agent":
        provider = place(provider, first, second_workspace)
    else:
        provider = place(provider, second_workspace, first)
    add_source(provider.agent_definition, kind)
    legacy = Mock()
    monkeypatch.setattr(providers, "resolve_vapi_configuration_for_version", legacy)
    assert_refused_before_listing(provider, monkeypatch, "credential_owner_mismatch")
    legacy.assert_not_called()
