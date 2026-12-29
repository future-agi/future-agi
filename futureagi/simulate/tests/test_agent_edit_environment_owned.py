"""An agent an environment made is changed only from that environment. The edit
route, the operations update, the older version routes and a create that would
change its production project all refuse it, so none rewrites its provider row in
place, moves its versions or moves its production project. A re-connect that keeps
its project still answers as connected. No other agent takes its production project,
even with confirm_move, whether edited, created or connected."""

import uuid

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services import production_project as production_project_services
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.production_project import link_production_project
from simulate.services.voice_binding import MARKER
from simulate.views import agent_definition as agent_definition_views
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
CREATE = f"{AGENTS}create/"
CONNECT = "/simulate/agents/connect/"
OPERATIONS = "/simulate/api/agent-definition-operations/"
ARCHIVE_EXISTS = "simulate.services.harness_versioning.archives.archive_exists"
FINGERPRINT = "simulate.services.agent_connect.uploaded_fingerprint"
KEY = "first-example-value"
ROTATED = "rotated-example-key"
REFUSED = "An environment manages this agent; change it from there"
TAKEN = (
    "That tracing project is linked to support, which an environment manages; "
    "change it from there"
)


@pytest.fixture(autouse=True)
def reentry_enforced(settings):
    # As in the voice binding tests: a typed key is stamped and rotates in place.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        agent_name="support",
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
    )


@pytest.fixture
def version(auth_client, agent):
    version = agent.create_version("Initial", "First version", status="active")
    # Saved through the edit route, so the version has its own provider row.
    saved = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"provider": "vapi", "assistant_id": "assistant-a", "api_key": KEY},
        format="json",
    )
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert _binding(version)[2] == KEY
    return version


def _owned_by(version, owner):
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=version.agent_definition,
        organization=version.organization,
        workspace=version.workspace,
        hash="sha256:" + "e" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        agent_payload={"definition_owner": owner},
    )


@pytest.fixture
def checked(version):
    """The version an environment made the agent with."""
    _owned_by(version, "environment")
    return version


def _binding(version):
    """The provider row's id and revision named in the snapshot, and its key."""
    version.refresh_from_db()
    marker = version.configuration_snapshot[MARKER]
    return marker["row"], marker["revision"], version.credentials.get_api_key()


def _stored(agent, version):
    """The agent's row, its versions, their provider rows and the current binding."""
    versions = AgentVersion.no_workspace_objects.filter(agent_definition=agent)
    rows = ProviderCredentials.objects.filter(agent_version__agent_definition=agent)
    return (
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).values().get(),
        list(versions.order_by("version_number").values()),
        list(rows.order_by("pk").values()),
        _binding(version),
    )


def _assert_refused(response):
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", REFUSED)


@pytest.mark.parametrize(
    "body",
    [
        {"api_key": "new-key"},
        {"provider": "retell"},
        {"agent_name": "renamed"},
        # The route refuses before it checks the values, so a bad one is refused too.
        {"contact_number": "not-a-phone"},
    ],
)
def test_editing_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, body
):
    before = _stored(agent, checked)

    response = auth_client.put(f"{AGENTS}{agent.id}/edit/", body, format="json")

    _assert_refused(response)
    assert _stored(agent, checked) == before


@pytest.mark.parametrize(
    ("method", "body"),
    [
        (
            "put",
            {
                "agent_name": "renamed",
                "agent_type": "voice",
                "provider": "vapi",
                "inbound": True,
                "languages": ["en"],
                "description": "New settings",
                "contact_number": "+12025550123",
                "assistant_id": "assistant-a",
                "api_key": ROTATED,
            },
        ),
        ("patch", {"api_key": ROTATED}),
    ],
)
def test_the_operations_update_of_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, method, body
):
    before = _stored(agent, checked)

    response = getattr(auth_client, method)(
        f"{OPERATIONS}{agent.id}/", body, format="json"
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_a_version_made_on_the_old_agent_page_is_refused(auth_client, agent, checked):
    before = _stored(agent, checked)

    response = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "from the old page"},
        format="json",
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_activating_another_version_on_the_old_agent_page_is_refused(
    auth_client, agent, checked
):
    # Activating it would archive the version the environment checked.
    other = agent.create_version("Second", "Second version")
    before = _stored(agent, checked)

    response = auth_client.post(f"{AGENTS}{agent.id}/versions/{other.id}/activate/")

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_restoring_a_version_on_the_old_agent_page_is_refused(
    auth_client, agent, checked
):
    # A restore would write the version's settings back over these.
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        description="Current settings"
    )
    before = _stored(agent, checked)

    response = auth_client.post(f"{AGENTS}{agent.id}/versions/{checked.id}/restore/")

    _assert_refused(response)
    assert _stored(agent, checked) == before


@pytest.mark.parametrize("owner", [None, "connected"])
def test_an_agent_no_environment_made_is_still_edited_here(
    auth_client, agent, version, owner
):
    if owner is not None:
        _owned_by(version, owner)
    row, revision, _ = _binding(version)

    response = auth_client.put(
        f"{AGENTS}{agent.id}/edit/", {"api_key": ROTATED}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    after_row, after_revision, key = _binding(version)
    assert (after_row, key) == (row, ROTATED)
    assert after_revision != revision


def _observe_project(agent, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=agent.organization,
        workspace=agent.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _linked_to(agent, project, *, enabled=True):
    """Make ``project`` the agent's production project, with its poller on it."""
    poller = ObservabilityProvider.objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=enabled,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        production_project=project, observability_provider=poller
    )
    return poller


def _create_with(**project_fields):
    """The Agents page create for the agent's assistant, with the given project
    fields. No key, so the provider is not read."""
    return {
        "agent_name": "support",
        "agent_type": "voice",
        "provider": "vapi",
        "assistant_id": "assistant-a",
        "contact_number": "+12025550123",
        "commit_message": "Connected again",
        **project_fields,
    }


def _found_only_when_locked(monkeypatch):
    # Only the locked lookup finds the agent, as when it is made between the two.
    real = agent_definition_views.provider_agent

    def locked_only(*args, lock=True, **kwargs):
        return real(*args, lock=lock, **kwargs) if lock else None

    monkeypatch.setattr(agent_definition_views, "provider_agent", locked_only)


@pytest.mark.parametrize("found_late", [False, True])
@pytest.mark.parametrize(
    ("linked", "fields"),
    [
        (True, lambda first, second: {"production_project_id": str(second.id)}),
        (True, lambda first, second: {"production_project_name": "renamed-project"}),
        # With no live project, the default Agents page create would reserve one.
        (False, lambda first, second: {"reserve_project": True}),
        (False, lambda first, second: {"production_project_id": str(second.id)}),
    ],
    ids=["other-project", "new-name", "reserve-none-live", "link-none-live"],
)
def test_a_project_change_on_create_for_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, monkeypatch, found_late, linked, fields
):
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first) if linked else None
    second = _observe_project(agent, "second-project")
    if found_late:
        _found_only_when_locked(monkeypatch)
    before = _stored(agent, checked)
    projects = Project.no_workspace_objects.count()

    response = auth_client.post(
        CREATE, _create_with(**fields(first, second)), format="json"
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before
    assert Project.no_workspace_objects.count() == projects
    if poller is not None:
        poller.refresh_from_db()
        assert poller.project_id == first.id


def _route_check_passes(monkeypatch):
    # As when an environment takes the agent after the route's own check: only the
    # write, under the agent's row lock, is left to refuse it.
    monkeypatch.setattr(
        agent_definition_views, "_refuse_environment_owned", lambda *args: None
    )


@pytest.mark.parametrize(
    ("linked", "fields"),
    [
        (True, lambda first, second: {"production_project_id": str(second.id)}),
        (True, lambda first, second: {"production_project_name": "renamed-project"}),
        (False, lambda first, second: {"reserve_project": True}),
        (False, lambda first, second: {"production_project_id": str(second.id)}),
    ],
    ids=["other-project", "new-name", "reserve-none-live", "link-none-live"],
)
def test_the_locked_write_refuses_an_agent_an_environment_took_after_the_check(
    auth_client, agent, checked, monkeypatch, linked, fields
):
    first = _observe_project(agent, "first-project")
    # Its poller is off, so nothing but the refusal stops the write.
    poller = _linked_to(agent, first, enabled=False) if linked else None
    second = _observe_project(agent, "second-project")
    _route_check_passes(monkeypatch)
    before = _stored(agent, checked)
    projects = Project.no_workspace_objects.count()

    response = auth_client.post(
        CREATE, _create_with(**fields(first, second)), format="json"
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before
    assert Project.no_workspace_objects.count() == projects
    if poller is not None:
        assert _poller(poller) == (first.id, False, False)


@pytest.mark.parametrize("found_late", [False, True])
@pytest.mark.parametrize(
    "fields",
    [
        lambda first: {"production_project_id": str(first.id)},
        # What the Agents page connect form sends by default.
        lambda first: {"reserve_project": True},
        lambda first: {"production_project_id": None},
    ],
    ids=["same-project", "reserve-on-live", "explicit-null"],
)
def test_a_reconnect_keeping_the_project_still_connects_an_environment_agent(
    auth_client, agent, checked, monkeypatch, found_late, fields
):
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first)
    if found_late:
        _found_only_when_locked(monkeypatch)
    before = _stored(agent, checked)
    projects = Project.no_workspace_objects.count()

    response = auth_client.post(CREATE, _create_with(**fields(first)), format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert (body["exists"], body["agent"]["id"]) == (True, str(agent.id))
    assert _stored(agent, checked) == before
    assert Project.no_workspace_objects.count() == projects
    poller.refresh_from_db()
    assert poller.project_id == first.id


def test_reconnect_checks_environment_ownership_under_the_project_lock(
    auth_client, agent, checked, monkeypatch
):
    first = _observe_project(agent, "first-project")
    second = _observe_project(agent, "second-project")
    _linked_to(agent, first)
    observed = []
    real_lock_org = agent_definition_views.lock_org_project_links
    real_lock_project = agent_definition_views.lock_project_row
    real_link = production_project_services.link_production_project

    def lock_org(organization_id):
        observed.append("lock_org_project_links")
        return real_lock_org(organization_id)

    def lock_project(organization_id, project_id):
        observed.append("lock_project_row")
        return real_lock_project(organization_id, project_id)

    def link_project(**kwargs):
        observed.append("link_production_project")
        return real_link(**kwargs)

    def refuse_environment_owned(*args):
        observed.append("ownership_check")

    monkeypatch.setattr(agent_definition_views, "lock_org_project_links", lock_org)
    monkeypatch.setattr(agent_definition_views, "lock_project_row", lock_project)
    monkeypatch.setattr(
        agent_definition_views, "_refuse_environment_owned", refuse_environment_owned
    )
    monkeypatch.setattr(
        production_project_services, "_refuse_environment_owned", lambda *args: None
    )
    monkeypatch.setattr(
        production_project_services, "link_production_project", link_project
    )

    response = auth_client.post(
        CREATE,
        _create_with(production_project_id=str(second.id)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert observed[:4] == [
        "lock_org_project_links",
        "lock_project_row",
        "ownership_check",
        "link_production_project",
    ]


def test_reconnect_of_environment_owned_livekit_agent_with_empty_prompt_is_unchanged(
    auth_client,
):
    payload = {
        "agent_name": "livekit-support",
        "agent_type": "voice",
        "provider": "livekit_bridge",
        "languages": ["en"],
        "commit_message": "Connected from Agents",
        "inbound": True,
        "target_speaks_first": True,
        "description": "Original prompt.",
        "livekit_agent_name": "front-desk",
        "livekit_url": "wss://lk.example.com",
        "livekit_api_key": "lk-key-123456",
        "livekit_api_secret": "lk-secret-123456",
        "livekit_config_json": {},
        "livekit_max_concurrency": 5,
    }
    created = auth_client.post(CREATE, payload, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content

    connected = AgentDefinition.objects.get(id=created.json()["agent"]["id"])
    version = AgentVersion.objects.get(agent_definition=connected)
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=version)
    runtime.agent_payload = {
        **runtime.agent_payload,
        "definition_owner": "environment",
        "config": {
            **runtime.agent_payload.get("config", {}),
            "target_system_prompt": "",
        },
    }
    runtime.save(update_fields=["agent_payload"])
    version.description = ""
    version.save(update_fields=["description"])

    response = auth_client.post(
        CREATE,
        {**payload, "description": "Reconnect prompt."},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["message"] == (
        "This agent is already connected; its system prompt was left unchanged"
    )
    runtime.refresh_from_db()
    assert runtime.agent_payload["config"]["target_system_prompt"] == ""
    assert AgentVersion.objects.filter(agent_definition=connected).count() == 1


def test_naming_a_project_on_create_still_links_an_agent_no_environment_made(
    auth_client, agent, version
):
    _owned_by(version, "connected")
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first)
    second = _observe_project(agent, "second-project")

    response = auth_client.post(
        CREATE, _create_with(production_project_id=str(second.id)), format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert (body["exists"], body["agent"]["id"]) == (True, str(agent.id))
    agent.refresh_from_db()
    poller.refresh_from_db()
    assert (agent.production_project_id, poller.project_id) == (second.id, second.id)


def _other_agent(agent):
    """An agent no environment made, beside ``agent``."""
    return AgentDefinition.objects.create(
        organization=agent.organization,
        workspace=agent.workspace,
        provider="vapi",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        agent_name="other",
        description="Other settings",
        contact_number="+12025550124",
        inbound=True,
    )


def _take(auth_client, other, project, confirm_move=True):
    """Edit ``other`` to use ``project`` as its production project."""
    return auth_client.put(
        f"{AGENTS}{other.id}/edit/",
        {"production_project_id": str(project.id), "confirm_move": confirm_move},
        format="json",
    )


def _poller(poller):
    """The poller's project, and whether it is on and whether it was removed."""
    poller.refresh_from_db()
    return poller.project_id, poller.enabled, poller.deleted


def _assert_taken(response):
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", TAKEN)


def _new_agent_with(**project_fields):
    """The Agents page create for an assistant no agent has, so the route makes a
    new agent rather than finding one."""
    return {
        **_create_with(**project_fields),
        "agent_name": "new",
        "assistant_id": "assistant-b",
    }


def _connect_with(**project_fields):
    """A connect of a new upload, with the given project fields."""
    return {
        "kind": "archive",
        "archive_artifact_id": str(uuid.uuid4()),
        "entry": "support/agent.py",
        "name": "connected",
        **project_fields,
    }


def _uploads_connect(settings, monkeypatch):
    # As in the connect tests: reading is on and the upload is found.
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False
    monkeypatch.setattr(ARCHIVE_EXISTS, lambda *args, **kwargs: True)
    monkeypatch.setattr(FINGERPRINT, lambda *args, **kwargs: None)


@pytest.mark.parametrize("confirm_move", [True, False])
def test_another_agent_taking_the_project_of_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, confirm_move
):
    # Its poller is off, so only the environment's ownership keeps the project.
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    other = _other_agent(agent)
    before = _stored(agent, checked)

    response = _take(auth_client, other, first, confirm_move)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", TAKEN)
    assert _stored(agent, checked) == before
    assert _poller(poller) == (first.id, False, False)
    other.refresh_from_db()
    assert other.production_project_id is None


def test_creating_an_agent_on_the_project_of_an_environment_agent_is_refused(
    auth_client, agent, checked
):
    # The route checks only an agent it finds; the link refuses a new one.
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    before = _stored(agent, checked)
    agents = AgentDefinition.no_workspace_objects.count()

    response = auth_client.post(
        CREATE,
        _new_agent_with(production_project_id=str(first.id), confirm_move=True),
        format="json",
    )

    _assert_taken(response)
    assert _stored(agent, checked) == before
    assert _poller(poller) == (first.id, False, False)
    assert AgentDefinition.no_workspace_objects.count() == agents


def test_connecting_an_agent_to_the_project_of_an_environment_agent_is_refused(
    auth_client, agent, checked, settings, monkeypatch
):
    # The connect route has no check of its own; the link refuses the move.
    _uploads_connect(settings, monkeypatch)
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    before = _stored(agent, checked)
    agents = AgentDefinition.no_workspace_objects.count()

    response = auth_client.post(
        CONNECT,
        _connect_with(production_project_id=str(first.id), confirm_move=True),
        format="json",
    )

    _assert_taken(response)
    assert _stored(agent, checked) == before
    assert _poller(poller) == (first.id, False, False)
    assert AgentDefinition.no_workspace_objects.count() == agents


def test_linking_another_agent_to_the_project_of_an_environment_agent_is_refused(
    agent, checked, workspace
):
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    other = _other_agent(agent)
    before = _stored(agent, checked)

    with pytest.raises(HostedHarnessError) as refused:
        link_production_project(
            agent_definition=other,
            project_id=first.id,
            workspace=workspace,
            confirm_move=True,
        )

    error = refused.value
    assert (error.code, error.status_code) == ("managed_by_environment", 409)
    assert _stored(agent, checked) == before
    assert _poller(poller) == (first.id, False, False)
    other.refresh_from_db()
    assert other.production_project_id is None


def test_unlinking_the_project_of_an_agent_an_environment_made_is_refused(
    agent, checked, workspace
):
    # The edit route refuses before it gets here; the locked write refuses too.
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    before = _stored(agent, checked)

    with pytest.raises(HostedHarnessError) as refused:
        link_production_project(
            agent_definition=agent, project_id=None, workspace=workspace
        )

    error = refused.value
    assert (error.code, error.status_code) == ("managed_by_environment", 409)
    assert _stored(agent, checked) == before
    assert _poller(poller) == (first.id, False, False)


@pytest.mark.parametrize("owner", [None, "connected"])
def test_another_agent_still_takes_the_project_of_an_agent_no_environment_made(
    auth_client, agent, version, owner
):
    if owner is not None:
        _owned_by(version, owner)
    first = _observe_project(agent, "first-project")
    poller = _linked_to(agent, first, enabled=False)
    other = _other_agent(agent)

    response = _take(auth_client, other, first)

    assert response.status_code == status.HTTP_200_OK, response.content
    agent.refresh_from_db()
    other.refresh_from_db()
    assert agent.production_project_id is None
    assert agent.observability_provider_id is None
    assert other.production_project_id == first.id
    # The move removes the poller that was off along with the link.
    assert _poller(poller) == (first.id, False, True)


def _environment_job_for(agent, version):
    from django.utils import timezone

    from simulate.models import HostedHarnessJob

    return HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"env-obs-{uuid.uuid4().hex[:12]}",
        request_digest="a" * 64,
        schema_version="futureagi.harness-job.v1",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
        organization=agent.organization,
        workspace=agent.workspace,
        agent_version=version,
        payload={"metadata": {"agent_definition_id": str(agent.id)}},
    )


def test_edit_route_still_refuses_observability_toggle_for_environment_owned_agent(
    auth_client, agent, checked
):
    before = _stored(agent, checked)

    response = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"observability_enabled": True},
        format="json",
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_environment_observability_route_links_project_and_enables_observability(
    auth_client, agent, checked, monkeypatch
):
    from tracer.services import observability_switch

    job = _environment_job_for(agent, checked)
    project = _observe_project(agent, "env-observe-project")
    calls = []

    def _fake_set_obs(**kwargs):
        calls.append(kwargs["enabled"])
        return None

    monkeypatch.setattr(observability_switch, "set_agent_observability", _fake_set_obs)

    link_resp = auth_client.put(
        f"/simulate/api/harness-environments/{job.id}/observability/",
        {"production_project_id": str(project.id)},
        format="json",
    )
    assert link_resp.status_code == status.HTTP_200_OK, link_resp.content
    agent.refresh_from_db()
    assert agent.production_project_id == project.id

    obs_resp = auth_client.put(
        f"/simulate/api/harness-environments/{job.id}/observability/",
        {"observability_enabled": True},
        format="json",
    )
    assert obs_resp.status_code == status.HTTP_200_OK, obs_resp.content
    assert calls == [True]


def test_environment_observability_route_cannot_steal_another_environments_project(
    auth_client, agent, checked
):
    first = _observe_project(agent, "owned-by-env-a")
    _linked_to(agent, first, enabled=False)

    other = _other_agent(agent)
    other_version = other.create_version("Initial", "First version", status="active")
    _owned_by(other_version, "environment")
    other_job = _environment_job_for(other, other_version)

    response = auth_client.put(
        f"/simulate/api/harness-environments/{other_job.id}/observability/",
        {"production_project_id": str(first.id), "confirm_move": True},
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", TAKEN)
    other.refresh_from_db()
    assert other.production_project_id is None


def _set_snapshot_flag(version, enabled):
    snapshot = dict(version.configuration_snapshot or {})
    snapshot["observability_enabled"] = enabled
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        configuration_snapshot=snapshot
    )


def _snapshots(agent):
    """Each version's stored snapshot, by version number."""
    return {
        number: snapshot or {}
        for number, snapshot in AgentVersion.no_workspace_objects.filter(
            agent_definition=agent
        ).values_list("version_number", "configuration_snapshot")
    }


def _environment_obs(auth_client, job, body):
    return auth_client.put(
        f"/simulate/api/harness-environments/{job.id}/observability/",
        body,
        format="json",
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_environment_observability_route_switches_the_real_poller_and_mirrors_active_and_latest_snapshots(
    auth_client, agent, checked, enabled
):
    # The real switch, not a stub: the agent's poller starts the other way round.
    project = _observe_project(agent, f"env-obs-{enabled}")
    poller = _linked_to(agent, project, enabled=not enabled)
    middle = agent.create_version("Middle", "Second version")
    latest = agent.create_version("Latest", "Third version")
    for version in (checked, middle, latest):
        _set_snapshot_flag(version, not enabled)
    job = _environment_job_for(agent, checked)

    response = _environment_obs(auth_client, job, {"observability_enabled": enabled})

    assert response.status_code == status.HTTP_200_OK, response.content
    assert str(response.json()["agent"]["observability_provider"]) == str(poller.pk)
    poller.refresh_from_db()
    assert (poller.enabled, poller.deleted) == (enabled, False)
    agent.refresh_from_db()
    assert agent.observability_provider_id == poller.pk
    assert agent.production_project_id == project.id
    snapshots = _snapshots(agent)
    # Only the active and the latest version mirror the switch.
    assert snapshots[checked.version_number]["observability_enabled"] is enabled
    assert snapshots[latest.version_number]["observability_enabled"] is enabled
    assert snapshots[middle.version_number]["observability_enabled"] is (not enabled)
    # The rest of the active snapshot, its provider binding included, is kept.
    assert MARKER in snapshots[checked.version_number]


def test_environment_observability_route_turning_off_an_unlinked_agent_makes_nothing(
    auth_client, agent, checked
):
    _set_snapshot_flag(checked, True)
    job = _environment_job_for(agent, checked)

    response = _environment_obs(auth_client, job, {"observability_enabled": False})

    assert response.status_code == status.HTTP_200_OK, response.content
    agent.refresh_from_db()
    assert agent.observability_provider_id is None
    assert agent.production_project_id is None
    assert not ObservabilityProvider.objects.filter(
        organization=agent.organization
    ).exists()
    assert _snapshots(agent)[checked.version_number]["observability_enabled"] is False


@pytest.mark.parametrize(
    ("owner", "managed"), [("environment", True), ("connected", False), (None, False)]
)
def test_the_agents_list_row_says_whether_an_environment_manages_the_agent(
    auth_client, agent, version, owner, managed
):
    # The Agents page and the project "Link an agent" picker read this list, so
    # the row must carry the flag the detail route answers.
    if owner is not None:
        _owned_by(version, owner)

    listed = auth_client.get(AGENTS)
    detail = auth_client.get(f"{AGENTS}{agent.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    rows = [row for row in listed.json()["results"] if row["id"] == str(agent.id)]
    assert len(rows) == 1
    assert rows[0]["managed_by_environment"] is managed
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["managed_by_environment"] is managed
