"""Unified AgentDefinition.production_project across all agent kinds.

Covers:
- Reserving/linking/moving/unlinking across code, hosted voice (Vapi/Retell),
  endpoint (LiveKit), and phone agents.
- Project.source invariant: hosted voice -> "simulator" (voice UI switch),
  code/text/endpoint/phone -> "prototype"; simulation_agent rejection &
  reserved fi-simulation-<uuid> / fi.simulation.* name rejection.
- Go-collector name validation parity (UTF-8, <=255, control chars, visible rune)
  and workspace-locked slug + -2/-3 collision suffixing.
- Safe 1-project-per-agent move: 409 default, hard-409 active hosted poller,
  confirm_move=True atomic transfer, code-agent simulation switch unaffected.
- Hosted ObservabilityProvider sync in-transaction and reuse on turn-on without
  minting a second project.
- Explicit opt-in project fields on POST /agents/connect/ and
  POST /agent-definitions/create/ (zero auto-create when omitted, mutual
  exclusivity, re-connect preserves existing project unless overridden).
- Agent detail observe_project.has_traces (rollup, spans fallback, empty,
  fail-open None) and zero ClickHouse reads on agent list.
- build_preflight blocking legacy unlinked agents while accepting empty linked
  projects ("linked, waiting for its first trace").
- RunPython hosted backfill migration (hosted live linked, code skipped,
  deleted skipped, shared-project skipped and logged, idempotent).
- OSS boundary (zero ee imports across changed modules).
"""

from __future__ import annotations

import ast
import importlib
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.db import IntegrityError, connection
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition
from simulate.services import agent_versions
from simulate.services.agent_setup import store_agent
from simulate.services.production_project import (
    ProductionProjectError,
    link_production_project,
    project_has_traces,
    reserve_production_project,
    slugify_project_name,
    validate_project_name,
)
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project, ProjectSourceChoices
from tracer.services.observability_switch import (
    observability_is_on,
    set_agent_observability,
)
from tracer.services.project_deletion import soft_delete_projects
from tracer.services.simulation_project import ensure_simulation_project

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
CREATE = "/simulate/agent-definitions/create/"
CONNECT = "/simulate/agents/connect/"
ARCHIVE_ID = str(uuid.uuid4())
ARCHIVE = {"kind": "archive", "archive_artifact_id": ARCHIVE_ID}


def _observe_project(organization, workspace, name, *, source="prototype"):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        source=source,
    )


def _agent(
    organization,
    workspace,
    name,
    *,
    agent_type=AgentDefinition.AgentTypeChoices.VOICE,
    provider="vapi",
    contact_number="+12345678901",
    assistant_id="asst-1",
    api_key="test-key",
    production_project=None,
):
    return AgentDefinition.objects.create(
        agent_name=name,
        agent_type=agent_type,
        inbound=True,
        description=f"{name} prompt",
        provider=provider,
        contact_number=contact_number,
        assistant_id=assistant_id,
        api_key=api_key,
        organization=organization,
        workspace=workspace,
        production_project=production_project,
    )


def _code_agent(organization, workspace, name):
    agent = _agent(
        organization,
        workspace,
        name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="",
        contact_number=None,
        assistant_id=None,
        api_key=None,
    )
    version = agent.create_version(description="", commit_message="v1", status="active")
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    return agent


def _provider_row(agent, project, *, enabled=True, provider=ProviderChoices.VAPI):
    row = ObservabilityProvider.objects.create(
        project=project,
        provider=provider,
        enabled=enabled,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        observability_provider=row
    )
    agent.refresh_from_db()
    return row


def _edit(auth_client, agent, payload):
    return auth_client.put(f"{AGENTS}{agent.id}/edit/", payload, format="json")


# ---------------------------------------------------------------------------
# 1. Name validation & slugification (Go collector parity)
# ---------------------------------------------------------------------------


def test_validate_project_name_matches_collector_rules():
    assert validate_project_name("invoice-copies") == "invoice-copies"
    assert validate_project_name("Support Bot 2026") == "Support Bot 2026"
    assert validate_project_name("a" * 255) == "a" * 255

    bad_names = [
        "",
        "   \t  ",
        "\u200b\u200c",  # zero-width format characters only
        "\u0301",  # combining mark only
        "\u2800",  # braille pattern blank
        "\U0001d159",  # musical symbol null notehead
        "bad\x00name",  # NUL control char
        "bad\nname",  # newline control char
        "bad\x7fname",  # DEL control char
        "a" * 256,  # > 255 chars
        f"fi-simulation-{uuid.uuid4()}",
        "fi.simulation.origin",
        "FI.SIMULATION.custom",
    ]
    for bad in bad_names:
        with pytest.raises(ProductionProjectError):
            validate_project_name(bad)


def test_slugify_project_name_handles_punctuation_and_empty():
    assert slugify_project_name("Invoice Copies (Prod)") == "invoice-copies-prod"
    assert slugify_project_name("   ---   ") == "agent"
    assert len(slugify_project_name("a" * 300)) == 245


# ---------------------------------------------------------------------------
# 2. Reserve, collision -2/-3, Project.source invariant, workspace=None
# ---------------------------------------------------------------------------


def test_reserve_sets_project_source_by_agent_kind(
    auth_client, organization, workspace, user
):
    vapi = _agent(organization, workspace, "Vapi Reception", provider="vapi")
    retell = _agent(organization, workspace, "Retell Intake", provider="retell")
    code = _code_agent(organization, workspace, "Invoice Copies")
    livekit = _agent(organization, workspace, "LiveKit Desk", provider="livekit")
    phone = _agent(organization, workspace, "Phone Line", provider="phone")

    for agent, expected_source, expected_slug in (
        (vapi, ProjectSourceChoices.SIMULATOR.value, "vapi-reception"),
        (retell, ProjectSourceChoices.SIMULATOR.value, "retell-intake"),
        (code, ProjectSourceChoices.PROTOTYPE.value, "invoice-copies"),
        (livekit, ProjectSourceChoices.PROTOTYPE.value, "livekit-desk"),
        (phone, ProjectSourceChoices.PROTOTYPE.value, "phone-line"),
    ):
        resp = _edit(auth_client, agent, {"reserve_project": True})
        assert resp.status_code == status.HTTP_200_OK, resp.content
        agent.refresh_from_db()
        project = agent.production_project
        assert project is not None
        assert project.name == expected_slug
        assert project.source == expected_source
        assert project.trace_type == "observe"
        assert project.simulation_agent_id is None


def test_reserve_suffixes_collisions_with_dash_2_and_dash_3(
    organization, workspace, user
):
    _observe_project(organization, workspace, "billing-bot")
    first = _code_agent(organization, workspace, "Billing Bot")
    second = _code_agent(organization, workspace, "Billing Bot")

    p1 = reserve_production_project(
        agent_definition=first, workspace=workspace, user_id=str(user.id)
    )
    p2 = reserve_production_project(
        agent_definition=second, workspace=workspace, user_id=str(user.id)
    )

    assert p1.name == "billing-bot-2"
    assert p2.name == "billing-bot-3"
    assert first.production_project_id == p1.id
    assert second.production_project_id == p2.id


def test_reserve_resolves_workspace_none_to_active_default_workspace(
    organization, workspace, user
):
    agent = _code_agent(organization, None, "Workspaceless Bot")
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(workspace=None)
    agent.refresh_from_db()

    project = reserve_production_project(
        agent_definition=agent, workspace=None, user_id=str(user.id)
    )

    assert project.workspace_id == workspace.id
    assert project.name == "workspaceless-bot"


def test_linking_rejects_hidden_simulation_project(
    auth_client, organization, workspace
):
    code = _code_agent(organization, workspace, "Hidden Target")
    hidden = ensure_simulation_project(code)

    resp = _edit(auth_client, code, {"production_project_id": str(hidden.id)})

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    code.refresh_from_db()
    assert code.production_project_id is None


# ---------------------------------------------------------------------------
# 3. Safe 1-project-per-agent move & active hosted poller hard 409
# ---------------------------------------------------------------------------


def test_linking_project_owned_by_another_agent_returns_409_until_confirm_move(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace, "Shared Project")
    owner = _code_agent(organization, workspace, "Owner Agent")
    challenger = _code_agent(organization, workspace, "Challenger Agent")
    link_production_project(
        agent_definition=owner, project_id=project.id, workspace=workspace
    )

    refused = _edit(auth_client, challenger, {"production_project_id": str(project.id)})

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["code"] == "project_already_linked"
    assert body["linked_agent"] == {"id": str(owner.id), "name": "Owner Agent"}
    assert body["active_poller"] is False
    owner.refresh_from_db()
    challenger.refresh_from_db()
    assert owner.production_project_id == project.id
    assert challenger.production_project_id is None

    moved = _edit(
        auth_client,
        challenger,
        {"production_project_id": str(project.id), "confirm_move": True},
    )

    assert moved.status_code == status.HTTP_200_OK, moved.content
    owner.refresh_from_db()
    challenger.refresh_from_db()
    assert owner.production_project_id is None
    assert challenger.production_project_id == project.id


def test_active_hosted_poller_hard_refuses_move_even_with_confirm_move(
    auth_client, organization, workspace
):
    project = _observe_project(
        organization,
        workspace,
        "Active Voice Project",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    hosted = _agent(
        organization,
        workspace,
        "Live Vapi",
        production_project=project,
        provider="vapi",
    )
    _provider_row(hosted, project, enabled=True)
    challenger = _code_agent(organization, workspace, "Challenger")

    refused = _edit(
        auth_client,
        challenger,
        {"production_project_id": str(project.id), "confirm_move": True},
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["code"] == "project_already_linked"
    assert body["linked_agent"] == {"id": str(hosted.id), "name": "Live Vapi"}
    assert body["active_poller"] is True
    hosted.refresh_from_db()
    challenger.refresh_from_db()
    assert hosted.production_project_id == project.id
    assert challenger.production_project_id is None

    # Turning off observability on the hosted agent allows moving the project
    # and retires the old disabled provider row so no split-brain remains.
    ObservabilityProvider.no_workspace_objects.filter(
        pk=hosted.observability_provider_id
    ).update(enabled=False)

    moved = _edit(
        auth_client,
        challenger,
        {"production_project_id": str(project.id), "confirm_move": True},
    )
    assert moved.status_code == status.HTTP_200_OK, moved.content
    hosted.refresh_from_db()
    challenger.refresh_from_db()
    assert hosted.production_project_id is None
    assert hosted.observability_provider_id is None
    assert challenger.production_project_id == project.id


def test_code_agent_simulation_switch_does_not_block_confirm_move(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace, "Code Prod")
    code_owner = _code_agent(organization, workspace, "Code Owner")
    link_production_project(
        agent_definition=code_owner, project_id=project.id, workspace=workspace
    )
    # Turn on simulation export switch on the code agent (separate from production_project).
    _provider_row(
        code_owner,
        _observe_project(organization, workspace, "Sim Switch Dummy"),
        enabled=True,
        provider=ProviderChoices.OTHERS,
    )
    other = _code_agent(organization, workspace, "Other Code")

    moved = _edit(
        auth_client,
        other,
        {"production_project_id": str(project.id), "confirm_move": True},
    )

    assert moved.status_code == status.HTTP_200_OK, moved.content
    code_owner.refresh_from_db()
    other.refresh_from_db()
    assert code_owner.production_project_id is None
    assert code_owner.observability_provider.enabled is True
    assert other.production_project_id == project.id


def test_hosted_agent_cannot_unlink_while_poller_enabled_but_can_disable_and_unlink(
    auth_client, organization, workspace
):
    project = _observe_project(
        organization,
        workspace,
        "Live Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    hosted = _agent(organization, workspace, "Hosted Voice", production_project=project)
    _provider_row(hosted, project, enabled=True)

    refused = _edit(auth_client, hosted, {"production_project_id": None})
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    hosted.refresh_from_db()
    assert hosted.production_project_id == project.id

    unlinked = _edit(
        auth_client,
        hosted,
        {"observability_enabled": False, "production_project_id": None},
    )
    assert unlinked.status_code == status.HTTP_200_OK, unlinked.content
    hosted.refresh_from_db()
    assert hosted.production_project_id is None
    assert hosted.observability_provider_id is None


# ---------------------------------------------------------------------------
# 4. Hosted ObservabilityProvider reuse & atomic sync
# ---------------------------------------------------------------------------


def test_hosted_connect_with_obs_off_reserves_project_and_turn_on_reuses_it(
    auth_client, organization, workspace, user
):
    before_projects = Project.no_workspace_objects.count()
    with patch("simulate.views.agent_definition.connect_document", return_value=None):
        created = auth_client.post(
            CREATE,
            {
                "agent_name": "Retell Front Desk",
                "agent_type": "voice",
                "provider": "retell",
                "contact_number": "+12345678901",
                "inbound": True,
                "commit_message": "Initial version",
                "languages": ["en"],
                "api_key": "test-key",
                "assistant_id": "retell-asst-1",
                "authentication_method": "api_key",
                "observability_enabled": False,
                "reserve_project": True,
            },
            format="json",
        )

    assert created.status_code == status.HTTP_201_CREATED, created.content
    agent = AgentDefinition.no_workspace_objects.get(pk=created.json()["agent"]["id"])
    assert agent.observability_provider_id is None
    assert agent.production_project is not None
    assert agent.production_project.name == "retell-front-desk"
    assert agent.production_project.source == ProjectSourceChoices.SIMULATOR.value
    assert Project.no_workspace_objects.count() == before_projects + 1

    # Turning observability on MUST reuse the reserved production_project (no 2nd project).
    row = set_agent_observability(
        agent_definition=agent,
        enabled=True,
        user_id=str(user.id),
        organization=organization,
        workspace=workspace,
    )
    assert row is not None
    assert row.enabled is True
    assert row.project_id == agent.production_project_id
    assert Project.no_workspace_objects.count() == before_projects + 1

    # Re-linking the hosted agent updates provider.project in the same atomic tx.
    other = _observe_project(
        organization,
        workspace,
        "Retell Production V2",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    moved = _edit(auth_client, agent, {"production_project_id": str(other.id)})
    assert moved.status_code == status.HTTP_200_OK, moved.content
    agent.refresh_from_db()
    row.refresh_from_db()
    assert agent.production_project_id == other.id
    assert row.project_id == other.id


def test_reserve_refuses_when_hosted_poller_is_active_and_succeeds_after_disable(
    auth_client, organization, workspace
):
    project = _observe_project(
        organization,
        workspace,
        "Live Poller Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    hosted = _agent(
        organization, workspace, "Hosted Poller", production_project=project
    )
    _provider_row(hosted, project, enabled=True)

    refused = _edit(auth_client, hosted, {"reserve_project": True})
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    hosted.refresh_from_db()
    assert hosted.production_project_id == project.id

    disabled_and_reserved = _edit(
        auth_client,
        hosted,
        {"observability_enabled": False, "production_project_name": "fresh-calls"},
    )
    assert disabled_and_reserved.status_code == status.HTTP_200_OK, (
        disabled_and_reserved.content
    )
    hosted.refresh_from_db()
    assert hosted.production_project.name == "fresh-calls"
    assert hosted.observability_provider.enabled is False
    assert hosted.observability_provider.project_id == hosted.production_project_id


def test_reserve_retries_on_validation_error_collision_and_reraises_unrelated_error(
    organization, workspace, user
):
    agent = _code_agent(organization, workspace, "Race Bot")
    # Pre-insert the exact slug and hide it from the initial prefetch to simulate
    # a concurrent collector committing right before Project.save() -> full_clean().
    _observe_project(organization, workspace, "race-bot")

    with patch(
        "simulate.services.production_project._taken_project_names",
        return_value=set(),
    ):
        project = reserve_production_project(
            agent_definition=agent, workspace=workspace, user_id=str(user.id)
        )

    assert project.name == "race-bot-2"

    # Unrelated IntegrityError (name is NOT taken) must surface immediately,
    # never burn retries under the workspace lock.
    other = _code_agent(organization, workspace, "Broken FK Bot")
    unrelated_calls = {"count": 0}

    def broken_create(**kwargs):
        unrelated_calls["count"] += 1
        raise IntegrityError("foreign key violation")

    with (
        patch.object(Project.no_workspace_objects, "create", side_effect=broken_create),
        pytest.raises(IntegrityError, match="foreign key violation"),
    ):
        reserve_production_project(
            agent_definition=other, workspace=workspace, user_id=str(user.id)
        )
    assert unrelated_calls["count"] == 1


def test_hosted_reenable_after_concurrent_unlink_creates_fresh_provider(
    organization, workspace, user
):
    project = _observe_project(
        organization,
        workspace,
        "Concurrent Unlink Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    hosted = _agent(
        organization, workspace, "Stale Row Hosted", production_project=project
    )
    stale_row = _provider_row(hosted, project, enabled=False)
    # Keep a stale in-memory copy of hosted holding stale_row while another
    # request unlinks and soft-deletes stale_row in Postgres.
    stale_copy = AgentDefinition.no_workspace_objects.select_related(
        "observability_provider__project"
    ).get(pk=hosted.pk)
    link_production_project(
        agent_definition=hosted, project_id=None, workspace=workspace
    )
    stale_row.refresh_from_db()
    assert stale_row.deleted is True

    new_row = set_agent_observability(
        agent_definition=stale_copy,
        enabled=True,
        user_id=str(user.id),
        organization=organization,
        workspace=workspace,
    )

    assert new_row is not None
    assert new_row.pk != stale_row.pk
    assert new_row.enabled is True
    assert new_row.deleted is False
    stale_row.refresh_from_db()
    assert stale_row.deleted is True
    assert stale_row.enabled is False
    hosted.refresh_from_db()
    assert hosted.observability_provider_id == new_row.pk
    assert hosted.production_project_id == new_row.project_id


def test_hosted_reenable_when_disabled_project_claimed_by_other_agent_mints_fresh(
    organization, workspace, user
):
    shared = _observe_project(
        organization,
        workspace,
        "Claimed By Other",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    hosted = _agent(organization, workspace, "Legacy Hosted", provider="vapi")
    old_row = _provider_row(hosted, shared, enabled=False)
    # Another agent already owns ``shared`` as its production_project.
    other = _code_agent(organization, workspace, "Real Owner")
    link_production_project(
        agent_definition=other, project_id=shared.id, workspace=workspace
    )

    new_row = set_agent_observability(
        agent_definition=hosted,
        enabled=True,
        user_id=str(user.id),
        organization=organization,
        workspace=workspace,
    )

    assert new_row is not None
    assert new_row.pk != old_row.pk
    assert new_row.project_id != shared.id
    assert new_row.enabled is True
    old_row.refresh_from_db()
    assert old_row.deleted is True
    assert old_row.enabled is False
    hosted.refresh_from_db()
    assert hosted.production_project_id == new_row.project_id
    other.refresh_from_db()
    assert other.production_project_id == shared.id


def test_hosted_connect_with_obs_on_and_reserve_mints_only_one_project(auth_client):
    before_projects = Project.no_workspace_objects.count()
    with patch("simulate.views.agent_definition.connect_document", return_value=None):
        created = auth_client.post(
            CREATE,
            {
                "agent_name": "Vapi Sales",
                "agent_type": "voice",
                "provider": "vapi",
                "contact_number": "+12345678901",
                "inbound": True,
                "commit_message": "Initial version",
                "languages": ["en"],
                "api_key": "test-key",
                "assistant_id": "vapi-asst-99",
                "authentication_method": "api_key",
                "observability_enabled": True,
                "production_project_name": "vapi-sales-prod",
            },
            format="json",
        )

    assert created.status_code == status.HTTP_201_CREATED, created.content
    agent = AgentDefinition.no_workspace_objects.get(pk=created.json()["agent"]["id"])
    assert Project.no_workspace_objects.count() == before_projects + 1
    assert agent.production_project.name == "vapi-sales-prod"
    assert agent.production_project.source == ProjectSourceChoices.SIMULATOR.value
    assert agent.observability_provider is not None
    assert agent.observability_provider.enabled is True
    assert agent.observability_provider.project_id == agent.production_project_id


# ---------------------------------------------------------------------------
# 5. Explicit opt-in on Create & Connect + re-connect preservation
# ---------------------------------------------------------------------------


def test_create_without_project_params_does_not_auto_create_project(auth_client):
    before_projects = Project.no_workspace_objects.count()
    created = auth_client.post(
        CREATE,
        {
            "agent_name": "SDK Text Agent",
            "agent_type": "text",
            "commit_message": "Initial version",
        },
        format="json",
    )

    assert created.status_code == status.HTTP_201_CREATED, created.content
    agent = AgentDefinition.no_workspace_objects.get(pk=created.json()["agent"]["id"])
    assert agent.production_project_id is None
    assert Project.no_workspace_objects.count() == before_projects


def test_create_rejects_mutually_exclusive_project_params(
    auth_client, organization, workspace
):
    existing = _observe_project(organization, workspace, "Existing")
    for extra in (
        {"production_project_id": str(existing.id), "reserve_project": True},
        {"production_project_id": str(existing.id), "production_project_name": "new"},
    ):
        resp = auth_client.post(
            CREATE,
            {
                "agent_name": "Conflicting Params",
                "agent_type": "text",
                "commit_message": "Initial",
                **extra,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content


def test_connect_opt_in_reserve_and_reconnect_preserves_existing_project(
    auth_client, organization, workspace, settings
):
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False
    other_project = _observe_project(organization, workspace, "Explicit Override")

    with (
        patch(
            "simulate.services.harness_versioning.archives.archive_exists",
            return_value=True,
        ),
        patch(
            "simulate.services.agent_connect.uploaded_fingerprint", return_value=None
        ),
    ):
        # 1. Omitting project params creates zero projects.
        before = Project.no_workspace_objects.count()
        plain = auth_client.post(
            CONNECT,
            {**ARCHIVE, "entry": "plain/agent.py", "name": "Plain Agent"},
            format="json",
        )
        assert plain.status_code == status.HTTP_201_CREATED, plain.content
        assert Project.no_workspace_objects.count() == before
        plain_agent = AgentDefinition.objects.get(pk=plain.json()["agent_id"])
        assert plain_agent.production_project_id is None

        # 2. Opt-in reserve creates a prototype project named after the slug.
        reserved = auth_client.post(
            CONNECT,
            {
                **ARCHIVE,
                "entry": "billing/agent.py",
                "name": "Invoice Copies",
                "reserve_project": True,
            },
            format="json",
        )
        assert reserved.status_code == status.HTTP_201_CREATED, reserved.content
        agent = AgentDefinition.objects.get(pk=reserved.json()["agent_id"])
        original_project_id = agent.production_project_id
        assert original_project_id is not None
        assert agent.production_project.name == "invoice-copies"
        assert agent.production_project.source == ProjectSourceChoices.PROTOTYPE.value
        count_after_reserve = Project.no_workspace_objects.count()

        # 3. Re-connect with bare reserve_project=True keeps existing project (no -2 duplicate).
        again = auth_client.post(
            CONNECT,
            {
                **ARCHIVE,
                "entry": "billing/agent.py",
                "name": "Invoice Copies",
                "reserve_project": True,
            },
            format="json",
        )
        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["exists"] is True
        agent.refresh_from_db()
        assert agent.production_project_id == original_project_id
        assert Project.no_workspace_objects.count() == count_after_reserve

        # 4. Re-connect with explicit production_project_id overrides the link.
        overridden = auth_client.post(
            CONNECT,
            {
                **ARCHIVE,
                "entry": "billing/agent.py",
                "name": "Invoice Copies",
                "production_project_id": str(other_project.id),
            },
            format="json",
        )
        assert overridden.status_code == status.HTTP_200_OK, overridden.content
        agent.refresh_from_db()
        assert agent.production_project_id == other_project.id


# ---------------------------------------------------------------------------
# 6. observe_project.has_traces on detail only (bounded CH, fail-open None)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("in_rollup", "live", "expected"),
    [
        # The rollup never takes a deleted trace back, so live spans decide.
        (True, True, True),
        (True, False, False),
        (False, True, True),
        (False, False, False),
        # The sample could not tell: only a project with no trace at all is empty.
        (True, None, True),
        # The live read failed: the rollup answers, or nothing does.
        (True, RuntimeError("too slow"), True),
        (False, RuntimeError("too slow"), None),
    ],
)
def test_project_has_traces_follows_live_spans_and_fails_open(
    organization, workspace, in_rollup, live, expected
):
    project = _observe_project(organization, workspace, "CH Check")
    module = "simulate.services.production_project"
    with (
        patch(f"{module}.V2AnalyticsQueryService") as svc_cls,
        patch(f"{module}.project_has_live_span") as live_span,
    ):
        svc = svc_cls.return_value
        svc.supports_per_query_read_settings = True
        rows = [{"hit": 1}] if in_rollup else []
        svc.execute_ch_query.return_value = SimpleNamespace(data=rows)
        if isinstance(live, Exception):
            live_span.side_effect = live
        else:
            live_span.return_value = live
        assert project_has_traces(project.id) is expected
        assert "FROM trace_count_rollup" in svc.execute_ch_query.call_args.args[0]
        read, project_id = live_span.call_args.args
        assert project_id == str(project.id)
        # Its statements run under the same limits and wall as the rollup read.
        assert read("SELECT 1", {"pid": project_id}) == rows
        first, second = svc.execute_ch_query.call_args_list
        assert first.kwargs["settings"] == second.kwargs["settings"]


def test_project_has_traces_is_unknown_without_clickhouse(organization, workspace):
    project = _observe_project(organization, workspace, "CH Down")

    # CH error / timeout -> fail-open None (never false "waiting for first trace").
    with patch(
        "simulate.services.production_project.V2AnalyticsQueryService",
        side_effect=RuntimeError("clickhouse down"),
    ):
        assert project_has_traces(project.id) is None


def test_agent_detail_includes_has_traces_and_list_never_queries_clickhouse(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace, "Traced Project")
    agent = _code_agent(organization, workspace, "Observed Agent")
    link_production_project(
        agent_definition=agent, project_id=project.id, workspace=workspace
    )

    with patch(
        "simulate.services.agent_overview.project_has_traces",
        side_effect=AssertionError("list must never call ClickHouse"),
    ):
        listed = auth_client.get(AGENTS, {"limit": 50})
        assert listed.status_code == status.HTTP_200_OK, listed.content
        row = next(r for r in listed.json()["results"] if r["id"] == str(agent.id))
        assert row["observe_project"] == {
            "id": str(project.id),
            "name": "Traced Project",
        }

    with patch(
        "simulate.services.agent_overview.project_has_traces", return_value=False
    ) as check:
        detail = auth_client.get(f"{AGENTS}{agent.id}/")
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["observe_project"] == {
            "id": str(project.id),
            "name": "Traced Project",
            "has_traces": False,
        }
        check.assert_called_once_with(str(project.id))


# ---------------------------------------------------------------------------
# 7. build_preflight: unlinked and empty-linked agents both accepted
# ---------------------------------------------------------------------------


def test_build_preflight_accepts_unlinked_and_empty_linked_project(
    auth_client, organization, workspace, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False

    agent = AgentDefinition.objects.create(
        agent_name="Legacy Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        found_checked_at=timezone.now(),
    )
    version = _connect(agent)
    with patch(
        "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
    ):
        _preflight(version)

    # Unlinked -> accepted (no tracing_project blocker).
    unlinked = agent_versions.build_preflight(agent, version)
    assert unlinked["ok"] is True
    assert all(c["name"] != "tracing_project" for c in unlinked["checks"])

    # Linked to a brand-new empty project (0 traces) -> accepted without CH call!
    project = _observe_project(organization, workspace, "empty-waiting")
    link_production_project(
        agent_definition=agent, project_id=project.id, workspace=workspace
    )
    agent.refresh_from_db()
    with patch(
        "simulate.services.production_project.V2AnalyticsQueryService",
        side_effect=AssertionError("build_preflight must not query ClickHouse"),
    ):
        linked = agent_versions.build_preflight(agent, version)
    assert linked["ok"] is True
    assert all(c["name"] != "tracing_project" for c in linked["checks"])


def test_build_preflight_never_asks_a_phone_agent_for_a_tracing_project(
    auth_client, organization, workspace, settings
):
    from simulate.models import HarnessAgentVersionRuntime

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False

    agent = AgentDefinition.objects.create(
        agent_name="Phone Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        organization=organization,
        workspace=workspace,
        found_checked_at=timezone.now(),
    )
    version = _connect(agent)
    with patch(
        "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
    ):
        _preflight(version)
    HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
        source_kind=HarnessAgentVersionRuntime.SourceKind.PHONE
    )

    preflight = agent_versions.build_preflight(agent, version)

    assert agent.production_project_id is None
    assert all(c["name"] != "tracing_project" for c in preflight["checks"])


# ---------------------------------------------------------------------------
# 8. RunPython hosted backfill migration
# ---------------------------------------------------------------------------


def test_hosted_backfill_migration_links_unique_hosted_and_skips_code_and_shared(
    organization, workspace
):
    migration = importlib.import_module(
        "simulate.migrations.0141_backfill_hosted_production_projects"
    )

    # 1. Eligible hosted agent (enabled=True) -> backfilled.
    hosted_on = _agent(organization, workspace, "Hosted On", provider="vapi")
    p_on = _observe_project(
        organization,
        workspace,
        "Hosted On Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    _provider_row(hosted_on, p_on, enabled=True)

    # 2. Eligible hosted agent (enabled=False, live row & live project) -> backfilled.
    hosted_off = _agent(organization, workspace, "Hosted Off", provider="retell")
    p_off = _observe_project(
        organization,
        workspace,
        "Hosted Off Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    _provider_row(hosted_off, p_off, enabled=False)

    # 3. Code agent with observability_provider (simulation switch) -> MUST be skipped.
    code = _code_agent(organization, workspace, "Code Switch")
    p_code_sim = _observe_project(organization, workspace, "Code Sim Switch")
    _provider_row(code, p_code_sim, enabled=True, provider=ProviderChoices.OTHERS)

    # 4. Two hosted agents sharing one provider project -> BOTH skipped & logged.
    shared_project = _observe_project(
        organization,
        workspace,
        "Shared Calls",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    shared_a = _agent(organization, workspace, "Shared A", provider="vapi")
    shared_b = _agent(organization, workspace, "Shared B", provider="vapi")
    _provider_row(shared_a, shared_project, enabled=True)
    _provider_row(shared_b, shared_project, enabled=True)

    # 5. Provider project already linked as another agent's production_project -> skipped.
    taken_project = _observe_project(organization, workspace, "Taken Project")
    _code_agent(organization, workspace, "Existing Owner")
    existing_owner = AgentDefinition.objects.get(agent_name="Existing Owner")
    AgentDefinition.objects.filter(pk=existing_owner.pk).update(
        production_project=taken_project
    )
    hosted_taken = _agent(organization, workspace, "Hosted Taken", provider="vapi")
    _provider_row(hosted_taken, taken_project, enabled=False)

    # 6. Hosted agent with soft-deleted provider project -> skipped.
    hosted_deleted_proj = _agent(
        organization, workspace, "Deleted Proj", provider="vapi"
    )
    p_del = _observe_project(organization, workspace, "Deleted Calls")
    _provider_row(hosted_deleted_proj, p_del, enabled=True)
    Project.all_objects.filter(pk=p_del.pk).update(deleted=True)

    # 7. Non-observe (experiment) project -> skipped.
    hosted_exp = _agent(organization, workspace, "Experiment Proj", provider="vapi")
    p_exp = Project.no_workspace_objects.create(
        name="Exp Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        source="prototype",
    )
    _provider_row(hosted_exp, p_exp, enabled=True)

    # 8. Cross-org project -> skipped.
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    hosted_cross_org = _agent(organization, workspace, "Cross Org", provider="vapi")
    p_cross = Project.no_workspace_objects.create(
        name="Cross Org Observe",
        organization=other_org,
        workspace=None,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        source="simulator",
    )
    _provider_row(hosted_cross_org, p_cross, enabled=True)

    # 9. Reserved simulation project names (fi.simulation.* & fi-simulation-<uuid>) -> skipped.
    hosted_dot_sim = _agent(organization, workspace, "Dot Sim", provider="vapi")
    p_dot_sim = _observe_project(organization, workspace, "fi.simulation.legacy")
    _provider_row(hosted_dot_sim, p_dot_sim, enabled=True)

    hosted_dash_sim = _agent(organization, workspace, "Dash Sim", provider="vapi")
    p_dash_sim = _observe_project(
        organization, workspace, f"fi-simulation-{uuid.uuid4()}"
    )
    _provider_row(hosted_dash_sim, p_dash_sim, enabled=True)

    schema_editor = SimpleNamespace(connection=connection)
    with patch.object(migration.logger, "warning") as warn:
        migration.backfill_hosted_production_projects(django_apps, schema_editor)

    for obj in (
        hosted_on,
        hosted_off,
        code,
        shared_a,
        shared_b,
        hosted_taken,
        hosted_deleted_proj,
        hosted_exp,
        hosted_cross_org,
        hosted_dot_sim,
        hosted_dash_sim,
    ):
        obj.refresh_from_db()

    assert hosted_on.production_project_id == p_on.id
    assert hosted_off.production_project_id == p_off.id
    assert code.production_project_id is None
    assert shared_a.production_project_id is None
    assert shared_b.production_project_id is None
    assert hosted_taken.production_project_id is None
    assert hosted_deleted_proj.production_project_id is None
    assert hosted_exp.production_project_id is None
    assert hosted_cross_org.production_project_id is None
    assert hosted_dot_sim.production_project_id is None
    assert hosted_dash_sim.production_project_id is None
    assert warn.call_count == 3  # shared_a, shared_b, hosted_taken

    # Idempotent rerun changes nothing.
    migration.backfill_hosted_production_projects(django_apps, schema_editor)
    hosted_on.refresh_from_db()
    assert hosted_on.production_project_id == p_on.id


def test_agent_list_has_constant_queries_for_observe_project(
    auth_client, organization, workspace
):
    first_proj = _observe_project(organization, workspace, "List Proj 0")
    _agent(organization, workspace, "List Agent 0", production_project=first_proj)
    with patch(
        "simulate.services.agent_overview.project_has_traces",
        side_effect=AssertionError("list must never call ClickHouse"),
    ):
        # Warm any one-time auth/middleware caches before counting queries.
        warmup = auth_client.get(AGENTS, {"limit": 50})
        assert warmup.status_code == status.HTTP_200_OK, warmup.content

        queries_one: list[str] = []

        def count_one(execute, sql, params, many, ctx):
            queries_one.append(sql)
            return execute(sql, params, many, ctx)

        with connection.execute_wrapper(count_one):
            r1 = auth_client.get(AGENTS, {"limit": 50})
        assert r1.status_code == status.HTTP_200_OK

        for i in range(1, 6):
            proj = _observe_project(organization, workspace, f"List Proj {i}")
            _agent(organization, workspace, f"List Agent {i}", production_project=proj)

        queries_six: list[str] = []

        def count_six(execute, sql, params, many, ctx):
            queries_six.append(sql)
            return execute(sql, params, many, ctx)

        with connection.execute_wrapper(count_six):
            r6 = auth_client.get(AGENTS, {"limit": 50})
        assert r6.status_code == status.HTTP_200_OK, r6.content

    assert len(queries_six) == len(queries_one)
    items = r6.json()["results"]
    linked_names = {
        row["observe_project"]["name"]
        for row in items
        if row.get("observe_project") is not None
    }
    for i in range(6):
        assert f"List Proj {i}" in linked_names


def test_relink_after_project_delete_keeps_provider_disabled(organization, workspace):
    p1 = _observe_project(organization, workspace, "Voice P1", source="simulator")
    p2 = _observe_project(organization, workspace, "Voice P2", source="simulator")
    agent = _agent(organization, workspace, "Hosted Voice", production_project=p1)
    provider = ObservabilityProvider.no_workspace_objects.create(
        project=p1,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    agent.observability_provider = provider
    agent.save(update_fields=["observability_provider", "updated_at"])

    with (
        patch("tracer.services.project_deletion.publish_project_invalidation"),
        patch("tracer.utils.media_offload.delete_media_object"),
    ):
        soft_delete_projects(Project.no_workspace_objects.filter(pk=p1.pk), "observe")

    link_production_project(
        agent_definition=agent, project_id=p2.id, workspace=workspace
    )

    provider.refresh_from_db()
    agent.refresh_from_db()
    assert provider.project_id == p2.id
    assert provider.enabled is False
    assert observability_is_on(agent) is False


# ---------------------------------------------------------------------------
# 9. OSS boundary (zero ee/ imports in new/updated production project modules)
# ---------------------------------------------------------------------------


def test_unified_production_project_modules_have_zero_ee_imports():
    root = Path(__file__).resolve().parents[2]
    checked_paths = [
        root / "simulate/services/production_project.py",
        root / "simulate/services/agent_overview.py",
        root / "simulate/serializers/requests/production_project.py",
        root / "simulate/serializers/requests/agent_connect.py",
        root / "simulate/serializers/requests/agent_definition.py",
        root / "simulate/serializers/response/agent_definition.py",
        root / "simulate/services/agent_connect.py",
        root / "simulate/views/agent_connect.py",
        root / "simulate/migrations/0141_backfill_hosted_production_projects.py",
        root / "tracer/services/observability_switch.py",
    ]
    for path in checked_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("ee.") and alias.name != "ee", (
                        f"Forbidden ee import in {path}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("ee.") and module != "ee", (
                    f"Forbidden ee import in {path}: from {module}"
                )
