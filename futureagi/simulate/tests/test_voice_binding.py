"""Voice binding selection and transactional writes through the public edit surfaces."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models import Workspace
from simulate.models import AgentDefinition, AgentVersion, AgentVersionSetup, RunTest
from simulate.models import TestExecution as SimulationExecution
from simulate.models.agent_definition import ProviderCredentials

# Assert the public write behavior on the base as well as the new code: the
# failing-first endpoint cases must collect without importing the new resolver.
MARKER = "_voice_binding"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def reentry_enforced(settings):
    # These cases pin the binding rules with re-entry enforced. The default-off
    # path, which keeps today's Save for unstamped history, has its own tests.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type="voice",
        agent_name="Dispatch test",
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
    )


@pytest.fixture
def version(agent):
    return agent.create_version("Initial", "First version", status="active")


def resolve(agent, **overrides):
    from simulate.services.voice_binding import resolve_voice_binding

    return resolve_voice_binding(
        **{
            "organization_id": agent.organization_id,
            "workspace": agent.workspace,
            "definition_id": agent.pk,
            "expected_provider": "vapi",
            "purpose": "import",
            **overrides,
        }
    )


def edit(client, agent, **values):
    return client.put(
        f"/simulate/agent-definitions/{agent.pk}/edit/", values, format="json"
    )


def create_version(client, agent, **values):
    return client.post(
        f"/simulate/agent-definitions/{agent.pk}/versions/create/",
        values,
        format="json",
    )


def fresh(client, agent):
    response = edit(
        client,
        agent,
        provider="vapi",
        assistant_id="assistant-a",
        api_key="first-example-value",
    )
    assert response.status_code == 200


def assert_marker(version, provider, target):
    version.refresh_from_db()
    row = version.credentials
    m = version.configuration_snapshot[MARKER]
    assert (m["version"], m["row"]) == (str(version.pk), str(row.pk))
    assert (m["provider"], m["target"]) == (provider, target)
    bound_target = (
        row.agent_name or version.configuration_snapshot.get("assistant_id")
        if provider == "livekit"
        else row.assistant_id
    )
    assert bound_target == target
    return m


@pytest.mark.parametrize("method", ["put", "patch"])
def test_edit_preserves_omission_and_honors_clear(auth_client, agent, version, method):
    from simulate.services.voice_binding import Reason, Refused

    fresh(auth_client, agent)
    before = assert_marker(version, "vapi", "assistant-a")
    url = (
        f"/simulate/agent-definitions/{agent.id}/edit/"
        if method == "put"
        else f"/simulate/api/agent-definition-operations/{agent.id}/"
    )
    send = getattr(auth_client, method)
    rotated = send(url, {"api_key": "rotated-example-key"}, format="json")
    assert rotated.status_code == 200
    after = assert_marker(version, "vapi", "assistant-a")
    assert agent.active_version == version
    assert agent.versions.count() == 1
    assert after["row"] == before["row"]
    assert after["revision"] != before["revision"]
    assert version.credentials.get_api_key() == "rotated-example-key"
    assert send(url, {"assistant_id": ""}, format="json").status_code == 200
    assert_marker(version, "vapi", "")
    agent.refresh_from_db()
    assert not agent.assistant_id
    assert resolve(agent) == Refused(Reason.TARGET)


@pytest.mark.parametrize("method", ["put", "patch"])
def test_a_destination_edit_that_forks_moves_the_agent_in_the_list(
    auth_client, agent, version, method
):
    from datetime import timedelta

    from django.utils import timezone

    fresh(auth_client, agent)
    long_ago = timezone.now() - timedelta(days=30)
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(updated_at=long_ago)
    values = {"provider": "vapi", "assistant_id": "assistant-b", "api_key": "k-two"}
    if method == "put":
        response = edit(auth_client, agent, source_version_id=str(version.pk), **values)
    else:
        response = auth_client.patch(
            f"/simulate/api/agent-definition-operations/{agent.pk}/",
            values,
            format="json",
        )
    assert response.status_code == 200
    assert AgentDefinition.no_workspace_objects.get(pk=agent.pk).updated_at > long_ago


def test_a_livekit_destination_edit_without_a_provider_moves_the_agent_in_the_list(
    auth_client,
):
    from datetime import timedelta
    from unittest.mock import patch

    from django.utils import timezone

    from simulate.tests.test_harness_agent_versions import _preflight

    response = auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": "Bridge list agent",
            "agent_type": "voice",
            "commit_message": "Initial version",
            "provider": "livekit_bridge",
            "description": "Greet callers.",
            "livekit_agent_name": "dispatch",
            "livekit_url": "wss://room.example",
            "livekit_api_key": "initial-example-key",
            "livekit_api_secret": "initial-example-secret",
        },
        format="json",
    )
    assert response.status_code == 201
    agent = AgentDefinition.objects.get(pk=response.json()["agent"]["id"])
    with patch(NUDGE):
        assert _preflight(agent.latest_version).status == "passed"
    first = agent.active_version.pk
    long_ago = timezone.now() - timedelta(days=30)
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(updated_at=long_ago)

    # No provider in the request: only the destination changes, so the edit
    # forks a new version without saving the agent row itself.
    response = edit(
        auth_client,
        agent,
        livekit_agent_name="dispatch",
        livekit_url="wss://second.example",
        livekit_api_key="next-example-key",
        livekit_api_secret="next-example-secret",
    )
    assert response.status_code == 200
    agent.refresh_from_db()
    assert agent.active_version.pk != first
    assert agent.updated_at > long_ago


def _bridge_agent(auth_client):
    from unittest.mock import patch

    from simulate.tests.test_harness_agent_versions import _preflight

    response = auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": "Bridge in-place agent",
            "agent_type": "voice",
            "commit_message": "Initial version",
            "provider": "livekit_bridge",
            "description": "Greet callers.",
            "livekit_agent_name": "dispatch",
            "livekit_url": "wss://room.example",
            "livekit_api_key": "initial-example-key",
            "livekit_api_secret": "initial-example-secret",
        },
        format="json",
    )
    assert response.status_code == 201
    agent = AgentDefinition.objects.get(pk=response.json()["agent"]["id"])
    with patch(NUDGE):
        assert _preflight(agent.latest_version).status == "passed"
    return agent


def _a_long_time_ago(agent):
    from datetime import timedelta

    from django.utils import timezone

    long_ago = timezone.now() - timedelta(days=30)
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(updated_at=long_ago)
    return long_ago


@pytest.mark.parametrize(
    "values",
    [
        {"livekit_max_concurrency": 9},
        {"livekit_config_json": {"room": "lobby"}},
        {"livekit_api_key": "rotated-example-key"},
    ],
)
def test_a_partial_in_place_livekit_edit_moves_the_agent_in_the_list(
    auth_client, values
):
    agent = _bridge_agent(auth_client)
    first = agent.active_version.pk
    long_ago = _a_long_time_ago(agent)

    # The destination is unchanged, so the edit rewrites the version's provider
    # row in place and no field of the agent row itself changes.
    response = edit(auth_client, agent, **values)
    assert response.status_code == 200
    agent.refresh_from_db()
    assert agent.active_version.pk == first
    assert agent.updated_at > long_ago


@pytest.mark.parametrize(
    "values", [{"vapi_public_key": "public-example-key"}, {"vapi_public_key": None}]
)
def test_a_partial_in_place_vapi_public_key_edit_moves_the_agent_in_the_list(
    auth_client, agent, version, values
):
    fresh(auth_client, agent)
    long_ago = _a_long_time_ago(agent)

    response = edit(auth_client, agent, **values)
    assert response.status_code == 200
    agent.refresh_from_db()
    assert agent.active_version == version
    assert agent.updated_at > long_ago


def test_an_edit_that_writes_nothing_leaves_the_agent_where_it_was(
    auth_client, agent, version
):
    fresh(auth_client, agent)
    long_ago = _a_long_time_ago(agent)

    response = edit(auth_client, agent)
    assert response.status_code == 200
    assert AgentDefinition.no_workspace_objects.get(pk=agent.pk).updated_at == long_ago


@pytest.mark.parametrize(
    ("method", "provider", "target"),
    [("put", "bland", "assistant-a"), ("patch", "vapi", "assistant-b")],
)
def test_edit_forks_without_rebinding_an_execution(
    auth_client, agent, version, method, provider, target
):
    fresh(auth_client, agent)
    parent = AgentVersion.objects.filter(pk=version.pk).values()
    credential = ProviderCredentials.objects.filter(agent_version=version).values()
    parent_before, credential_before = parent.get(), credential.get()
    run = RunTest.objects.create(
        name="Pinned run",
        agent_definition=agent,
        agent_version=version,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    execution = SimulationExecution.objects.create(
        run_test=run, agent_definition=agent, agent_version=version
    )
    values = {
        "provider": provider,
        "assistant_id": target,
        "api_key": "second-example-value",
        "description": "New settings",
    }
    if method == "put":
        response = edit(auth_client, agent, source_version_id=str(version.pk), **values)
    else:
        response = auth_client.patch(
            f"/simulate/api/agent-definition-operations/{agent.pk}/",
            values,
            format="json",
        )
    assert response.status_code == 200
    assert parent.get() == parent_before
    assert credential.get() == credential_before
    execution.refresh_from_db()
    assert execution.agent_version_id == version.pk
    pinned = resolve(
        agent,
        definition_id=execution.agent_definition_id,
        selection=execution.agent_version_id,
        organization_id=execution.run_test.organization_id,
        workspace=execution.run_test.workspace,
        purpose="call_logs",
    )
    assert (pinned.row_id, pinned.target, pinned.api_key) == (
        credential_before["id"],
        "assistant-a",
        "first-example-value",
    )

    child = agent.active_version
    assert agent.versions.count() == 2
    assert child.version_number == version.version_number + 1
    assert child.configuration_snapshot["description"] == "New settings"
    assert assert_marker(child, provider, target)["row"] != str(pinned.row_id)
    current = resolve(agent, expected_provider=provider)
    assert (current.version_id, current.target, current.api_key) == (
        child.pk,
        target,
        "second-example-value",
    )


def assert_no_binding_writes(queries):
    prefixes = ('UPDATE "simulate_', 'INSERT INTO "simulate_', 'DELETE FROM "simulate_')
    assert not any(query["sql"].lstrip().startswith(prefixes) for query in queries)


@pytest.mark.parametrize(
    "values",
    [
        {"provider": "bland", "assistant_id": "pathway"},
        {"assistant_id": "b"},
        {"assistant_id": "b", "api_key": "firs...alue"},
        {"api_key": "nope...xxxx"},
    ],
)
def test_refuses_before_any_save(auth_client, agent, version, values):
    fresh(auth_client, agent)
    before = assert_marker(version, "vapi", "assistant-a")
    with CaptureQueriesContext(connection) as queries:
        response = edit(auth_client, agent, description="must not persist", **values)
    assert response.status_code == 400
    assert_no_binding_writes(queries)
    assert assert_marker(version, "vapi", "assistant-a") == before
    assert agent.versions.count() == 1
    agent.refresh_from_db()
    assert agent.description == "Initial settings"


@pytest.mark.parametrize(
    "values", [{MARKER: {}}, {"configuration_snapshot": {MARKER: {}}}]
)
def test_marker_is_not_client_input(auth_client, agent, version, values):
    assert edit(auth_client, agent, **values).status_code == 400
    assert create_version(auth_client, agent, **values).status_code == 400
    response = auth_client.patch(
        f"/simulate/api/agent-definition-operations/{agent.id}/", values, format="json"
    )
    assert response.status_code == 400
    version.refresh_from_db()
    assert MARKER not in version.configuration_snapshot


@pytest.mark.parametrize("stored_on", ["definition", "version"])
def test_version_copy_outside_voice_storage_omits_stale_key(
    auth_client, agent, stored_on
):
    agent.provider = "others"
    if stored_on == "definition":
        agent.api_key = "previous-example"
    agent.save()
    parent = agent.create_version("Initial", "First version", status="active")
    if stored_on == "version":
        ProviderCredentials.objects.create(
            agent_version=parent, provider_type="vapi", api_key="previous-example"
        )

    rejected = create_version(auth_client, agent, api_key="replacement-example")
    assert rejected.status_code == 400
    assert create_version(auth_client, agent).status_code == 201
    child = agent.active_version
    assert child != parent
    assert not ProviderCredentials.objects.filter(agent_version=child).exists()
    assert MARKER not in child.configuration_snapshot
    if stored_on == "version":
        assert parent.credentials.get_api_key() == "previous-example"


def test_version_copy_activate_restore_and_projection(auth_client, agent, version):
    fresh(auth_client, agent)
    original = assert_marker(version, "vapi", "assistant-a")
    result = create_version(auth_client, agent)
    assert result.status_code == 201
    assert MARKER not in result.json()["version"]["configuration_snapshot"]
    clone = agent.active_version
    assert clone.pk != version.pk
    assert assert_marker(clone, "vapi", "assistant-a")["row"] != original["row"]
    assert clone.credentials.get_api_key() == version.credentials.get_api_key()
    result = create_version(
        auth_client,
        agent,
        source_version_id=str(version.id),
        provider="bland",
        api_key="bland-example-key",
        assistant_id="pathway",
    )
    assert result.status_code == 201
    bland = agent.active_version
    assert_marker(bland, "bland", "pathway")
    root = f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/"
    assert auth_client.post(root + "restore/", {}, format="json").status_code == 200
    agent.refresh_from_db()
    assert not agent.api_key
    assert agent.provider == "vapi"
    assert agent.active_version.pk == bland.pk
    assert auth_client.post(root + "activate/", {}, format="json").status_code == 200
    assert agent.active_version.pk == version.pk
    assert assert_marker(version, "vapi", "assistant-a") == original
    assert_marker(bland, "bland", "pathway")


@pytest.mark.parametrize("provider", ["vapi", "bland"])
def test_restore_keeps_current_definition_key_only_for_same_assistant(
    auth_client, agent, version, provider
):
    response = edit(
        auth_client,
        agent,
        provider=provider,
        assistant_id="target",
        api_key="row-example",
    )
    assert response.status_code == 200
    # Imports read the current definition key, not the version row's key.
    AgentDefinition.objects.filter(pk=agent.pk).update(api_key="current-example")
    url = f"/simulate/agent-definitions/{agent.pk}/versions/{version.pk}/restore/"
    assert auth_client.post(url, {}, format="json").status_code == 200
    agent.refresh_from_db()
    assert agent.api_key == "current-example"

    AgentDefinition.objects.filter(pk=agent.pk).update(assistant_id="different-target")
    assert auth_client.post(url, {}, format="json").status_code == 200
    agent.refresh_from_db()
    assert agent.assistant_id == "target"
    assert not agent.api_key
    assert_marker(version, provider, "target")


@pytest.mark.parametrize("target", ["assistant-a", "assistant-b"])
def test_lock_and_row_rollback_on_snapshot_failure(
    auth_client, agent, version, monkeypatch, target
):
    fresh(auth_client, agent)
    before = assert_marker(version, "vapi", "assistant-a")
    original = AgentVersion.save

    def fail_snapshot(self, *args, **kwargs):
        if "configuration_snapshot" in (kwargs.get("update_fields") or ()):
            raise DatabaseError("snapshot not saved")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(AgentVersion, "save", fail_snapshot)
    response = edit(
        auth_client, agent, assistant_id=target, api_key="other-example-key"
    )
    assert response.status_code == 500
    agent.refresh_from_db()
    assert agent.versions.count() == 1
    assert agent.assistant_id == "assistant-a"
    assert agent.api_key == "first-example-value"
    assert assert_marker(version, "vapi", "assistant-a") == before
    assert version.credentials.get_api_key() == "first-example-value"


NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"


def test_livekit_bridge_label_survives_create_edit_and_new_version(auth_client):
    from unittest.mock import patch

    from simulate.tests.test_harness_agent_versions import _preflight

    def passes_check(version_id):
        # A connected agent's version is a draft until its check passes.
        with patch(NUDGE):
            checked = _preflight(AgentVersion.objects.get(pk=version_id))
        assert checked.status == "passed", checked

    response = auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": "Bridge agent",
            "agent_type": "voice",
            "commit_message": "Initial version",
            "provider": "livekit_bridge",
            "description": "Greet callers.",
            "livekit_agent_name": "dispatch",
            "livekit_url": "wss://room.example",
            "livekit_api_key": "initial-example-key",
            "livekit_api_secret": "initial-example-secret",
        },
        format="json",
    )
    assert response.status_code == 201
    agent = AgentDefinition.objects.get(pk=response.json()["agent"]["id"])
    passes_check(agent.latest_version.pk)

    def assert_bridge():
        agent.refresh_from_db()
        version = agent.active_version
        assert agent.provider == "livekit_bridge"
        assert version.configuration_snapshot["provider"] == agent.provider
        assert_marker(version, "livekit", "dispatch")
        return version.pk

    initial = assert_bridge()
    response = edit(auth_client, agent, livekit_api_key="rotated-example-key")
    assert response.status_code == 200
    assert assert_bridge() == initial
    # A connected agent's next version is made from its agent page, then checked
    # and made production.
    changed = auth_client.post(
        f"/simulate/agent-definitions/{agent.pk}/versions/change/",
        {"kind": "manual", "prompt": "Greet callers by name."},
        format="json",
    )
    assert changed.status_code == 202, changed.content
    child = changed.json()["version"]["id"]
    passes_check(child)
    production = f"/simulate/agent-definitions/{agent.pk}/versions/{child}/production/"
    with patch(NUDGE):
        promoted = auth_client.post(production)
    assert promoted.status_code == 200, promoted.content
    parent = agent.active_version
    assert str(parent.pk) == child
    assert assert_bridge() != initial
    move = {
        "livekit_agent_name": "dispatch",
        "livekit_url": "wss://second.example",
        "livekit_api_key": "next-example-key",
    }
    with CaptureQueriesContext(connection) as queries:
        response = edit(auth_client, agent, **move)
    assert response.status_code == 400
    assert_no_binding_writes(queries)
    response = edit(
        auth_client, agent, **move, livekit_api_secret="next-example-secret"
    )
    assert response.status_code == 200
    assert assert_bridge() != parent.pk
    assert parent.credentials.server_url == "wss://room.example"
    current = resolve(agent, expected_provider="livekit_bridge")
    assert (current.server, current.api_key, current.api_secret) == (
        "wss://second.example",
        "next-example-key",
        "next-example-secret",
    )


def test_stale_livekit_rotation_and_child_fallback_dispatch(
    auth_client, agent, version
):
    from simulate.services.voice_binding import Bound, Reason, Refused

    agent.provider = "livekit"
    agent.assistant_id = "dispatch-not-display-name"
    agent.save(update_fields=["provider", "assistant_id"])
    version.configuration_snapshot["assistant_id"] = "dispatch-not-display-name"
    version.save(update_fields=["configuration_snapshot"])
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        server_url="wss://room.example",
        api_key="initial-example-key",
        api_secret="initial-example-secret",
    )
    assert resolve(agent, expected_provider="livekit") == Refused(Reason.AMBIGUOUS)
    rotated = edit(auth_client, agent, livekit_api_key="rotated-example-key")
    assert rotated.status_code == 200
    assert_marker(version, "livekit", "dispatch-not-display-name")
    assert version.credentials.get_api_secret() == "initial-example-secret"
    assert version.credentials.server_url == "wss://room.example"
    for url in ("", "wss://different.example"):
        assert edit(auth_client, agent, livekit_url=url).status_code == 400
    result = create_version(
        auth_client,
        agent,
        provider="livekit_bridge",
        livekit_api_key="child-example-key",
    )
    assert result.status_code == 201
    child = agent.active_version
    assert_marker(child, "livekit", "dispatch-not-display-name")
    assert child.credentials.assistant_id == ""
    assert child.credentials.get_api_secret() == "initial-example-secret"
    bound = resolve(
        agent, expected_provider="livekit_bridge", selection=child.pk, purpose="hosted"
    )
    assert isinstance(bound, Bound)
    assert (bound.target, bound.server) == (
        "dispatch-not-display-name",
        "wss://room.example",
    )


@pytest.mark.parametrize("selection", [None, "not-a-uuid", uuid4()])
def test_only_omission_defaults(agent, version, selection):
    from simulate.services.voice_binding import Reason, Refused

    assert resolve(agent, selection=selection) == Refused(Reason.SOURCE)
    assert resolve(agent, purpose="call_logs") == Refused(Reason.SOURCE)
    assert resolve(agent) == Refused(Reason.KEY)


def test_wrong_scope_and_both_owner_links_checked_before_decrypt(
    agent, version, monkeypatch
):
    from simulate.services.voice_binding import Reason, Refused

    other = AgentDefinition.objects.get(pk=agent.pk)
    other.id = uuid4()
    other.save(force_insert=True)
    row = ProviderCredentials.objects.create(
        agent_version=version,
        agent_definition=other,
        provider_type="retell",
        api_key="test-key",
    )
    monkeypatch.setattr(
        ProviderCredentials,
        "get_api_key",
        lambda self: pytest.fail("unexpected decryption"),
    )
    assert resolve(agent, organization_id=uuid4()) == Refused(Reason.OWNER)
    assert resolve(agent, workspace=None) == Refused(Reason.OWNER)
    assert resolve(other, selection=version.id) == Refused(Reason.SOURCE)
    assert resolve(agent) == Refused(Reason.OWNER)
    row.delete()
    assert resolve(agent) == Refused(Reason.SOURCE)
    version.delete()
    assert resolve(agent, selection=version.id) == Refused(Reason.SOURCE)


@pytest.mark.parametrize(
    "case", ["shared", "definition", "sibling", "empty", "unknown", "conflict"]
)
def test_ambiguous_history_is_never_a_pair(agent, version, case):
    from simulate.services.voice_binding import Reason, Refused

    if case in {"empty", "definition"}:
        agent.api_key = "definition-example"
        agent.save()
    if case != "definition":
        owner = (
            agent.create_version("Archived", "Second") if case == "sibling" else version
        )
        ProviderCredentials.objects.create(
            agent_definition=agent,
            agent_version=owner,
            provider_type="retell" if case in {"unknown", "conflict"} else "vapi",
            assistant_id="row-target",
            api_key="" if case == "empty" else "row-example-key",
        )
    if case in {"unknown", "conflict"}:
        version.configuration_snapshot.update(
            provider="" if case == "unknown" else "retell", assistant_id="other-target"
        )
        version.save(update_fields=["configuration_snapshot"])
    assert resolve(agent) == Refused(Reason.AMBIGUOUS)


def test_redaction_mask_target_and_revision(auth_client, agent, version):
    from simulate.services.voice_binding import Bound, Reason, Refused

    fresh(auth_client, agent)
    bound = resolve(agent)
    assert isinstance(bound, Bound) and bound.source == "version"
    assert bound.api_key not in repr(bound)
    shown = resolve(agent, purpose="display")
    assert isinstance(shown, Bound) and shown.api_key == "firs...alue"
    assert resolve(agent, expected_target="b") == Refused(Reason.MOVED)
    assert resolve(agent, expected_provider="bland") == Refused(Reason.MOVED)
    assert resolve(agent, masked_key="aaaa...bbbb") == Refused(Reason.MASK)
    version.refresh_from_db()
    row = version.credentials
    row.save()
    assert resolve(agent) == Refused(Reason.AMBIGUOUS)


def test_proven_unowned_row_and_unreadable_owned_row(agent, version):
    from simulate.services.voice_binding import Bound, Reason, Refused

    version.configuration_snapshot.update(provider="retell", assistant_id="retell-a")
    version.save(update_fields=["configuration_snapshot"])
    ProviderCredentials.objects.create(
        agent_definition=agent,
        provider_type="retell",
        api_key="legacy-example",
        assistant_id="retell-a",
    )
    result = resolve(agent, expected_provider="retell")
    assert isinstance(result, Bound) and result.source == "legacy"
    unreadable = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="retell",
        api_key="",
        assistant_id="retell-a",
    )
    ProviderCredentials.no_workspace_objects.filter(pk=unreadable.pk).update(
        api_key="enc::unreadable"
    )
    assert resolve(agent, expected_provider="retell") == Refused(Reason.UNREADABLE)


def test_keyless_platform_and_source_are_not_authenticated(agent, version):
    from simulate.services.voice_binding import Keyless

    for purpose in ("sip", "platform_egress"):
        assert resolve(agent, selection=version.pk, purpose=purpose) == Keyless()
    AgentVersionSetup.objects.create(
        agent_version=version, agent_kind="source", status="stored"
    )
    assert resolve(agent) == Keyless()


def test_incomplete_livekit_pair_does_not_fall_back(agent, version):
    from simulate.services.voice_binding import Reason, Refused

    version.configuration_snapshot.update(
        provider="livekit", assistant_id="dispatch", livekit_url=""
    )
    version.save(update_fields=["configuration_snapshot"])
    ProviderCredentials.objects.create(
        agent_version=version, provider_type="livekit", api_key="example-key"
    )
    assert resolve(agent, expected_provider="livekit") == Refused(Reason.KEY)


@pytest.mark.django_db(transaction=True)
def test_concurrent_destination_edits_fork_once(
    auth_client, agent, version, user, workspace
):
    fresh(auth_client, agent)
    url = f"/simulate/agent-definitions/{agent.pk}/edit/"

    def competing_edit():
        client = APIClient()
        client.force_authenticate(user=user)
        try:
            return client.put(
                url,
                {"assistant_id": "third-target", "api_key": "third-example"},
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.pk),
                HTTP_X_ORGANIZATION_ID=str(agent.organization_id),
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        # Keep the winning edit uncommitted. The other request omits the source
        # and names a different target, so simple serialization would fork twice.
        with transaction.atomic():
            first = edit(
                auth_client,
                agent,
                assistant_id="second-target",
                api_key="second-example",
            )
            assert first.status_code == 200
            pending = pool.submit(competing_edit)
            with connection.cursor() as cursor:
                deadline = monotonic() + 15
                while monotonic() < deadline:
                    cursor.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                    )
                    if cursor.fetchone()[0]:
                        break
                    sleep(0.025)
                else:
                    pytest.fail("the competing request never waited for the edit lock")
        second = pending.result(timeout=15)

    assert second.status_code == 400
    assert second.json()["message"] == (
        "Enter the API key again to change the provider or assistant."
    )
    assert agent.versions.count() == 2
    assert_marker(version, "vapi", "assistant-a")
    assert_marker(agent.active_version, "vapi", "second-target")
    assert agent.active_version.credentials.get_api_key() == "second-example"


@pytest.mark.django_db(transaction=True)
def test_parallel_create_edit_activate_restore(
    auth_client, agent, version, user, workspace
):
    from simulate.services.voice_binding import Bound

    # Each request has its own database connection. The four operations can win
    # in any order, but neither a mixed row/snapshot nor two active versions can.
    fresh(auth_client, agent)
    assert create_version(auth_client, agent).status_code == 201
    start = Barrier(4, timeout=15)
    versions = f"/simulate/agent-definitions/{agent.id}/versions/"
    operations = [
        ("post", versions + "create/", {}),
        (
            "put",
            f"/simulate/agent-definitions/{agent.id}/edit/",
            {"api_key": "parallel-example"},
        ),
        ("post", versions + f"{version.id}/activate/", {}),
        ("post", versions + f"{version.id}/restore/", {}),
    ]

    def execute(operation):
        method, url, data = operation
        client = APIClient()
        client.force_authenticate(user=user)
        try:
            start.wait()
            return getattr(client, method)(
                url,
                data,
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.pk),
                HTTP_X_ORGANIZATION_ID=str(agent.organization_id),
            ).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(execute, operations)) == [201, 200, 200, 200]
    assert agent.versions.filter(status="active").count() == 1
    assert agent.versions.count() == 3
    for item in agent.versions.all():
        assert_marker(item, "vapi", "assistant-a")
        assert isinstance(resolve(agent, selection=item.pk, purpose="call_logs"), Bound)


def test_version_reloads_use_explicit_organization_and_workspace(
    agent, version, organization, workspace, user
):
    from simulate.services.voice_binding_writer import definitions_for_edit
    from tfc.middleware.workspace_context import workspace_context

    other_workspace = Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    with workspace_context(other_workspace, organization=organization):
        reloaded = definitions_for_edit(
            organization_id=organization.pk, workspace=workspace
        ).get(pk=agent.pk)
        assert reloaded.pk == agent.pk

        made = agent.create_version(
            description="Scoped version",
            commit_message="Scoped version",
            organization_id=organization.pk,
            workspace=workspace,
        )
        assert made.workspace_id == workspace.pk
        version.activate(organization_id=organization.pk, workspace=workspace)
        assert version.refresh_from_db() is None
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        restored = version.restore_from_snapshot(
            organization_id=organization.pk, workspace=workspace
        )
        assert restored.pk == agent.pk

        with pytest.raises(AgentDefinition.DoesNotExist):
            definitions_for_edit(
                organization_id=organization.pk, workspace=other_workspace
            ).get(pk=agent.pk)
        with pytest.raises(AgentDefinition.DoesNotExist):
            agent.create_version(
                description="Wrong scope",
                commit_message="Wrong scope",
                organization_id=uuid4(),
                workspace=workspace,
            )
        with pytest.raises(AgentVersion.DoesNotExist):
            version.activate(organization_id=organization.pk, workspace=other_workspace)
        with pytest.raises(AgentVersion.DoesNotExist):
            version.restore_from_snapshot(
                organization_id=organization.pk, workspace=other_workspace
            )


def test_default_workspace_can_read_legacy_null_version(
    auth_client, agent, version, workspace
):
    from simulate.services.voice_binding import Bound

    AgentVersion.objects.filter(pk=version.pk).update(workspace=None)
    fresh(auth_client, agent)
    assert workspace.is_default
    assert isinstance(resolve(agent, selection=version.pk, purpose="call_logs"), Bound)


def test_default_workspace_can_switch_versions_with_a_legacy_sibling(
    auth_client, agent, version, workspace
):
    assert workspace.is_default
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(workspace=None)
    assert create_version(auth_client, agent).status_code == 201
    assert agent.active_version.pk != version.pk

    root = f"/simulate/agent-definitions/{agent.pk}/versions/{version.pk}/"
    assert auth_client.post(root + "restore/", {}, format="json").status_code == 200
    assert auth_client.post(root + "activate/", {}, format="json").status_code == 200
    assert agent.active_version.pk == version.pk


def test_unversioned_retell_pair_needs_its_own_target(agent):
    from simulate.services.voice_binding import Bound, Reason, Refused

    agent.provider = "retell"
    agent.assistant_id = "retell-a"
    agent.save()
    row = ProviderCredentials.objects.create(
        agent_definition=agent, provider_type="retell", api_key="example-key"
    )
    assert resolve(agent, expected_provider="retell") == Refused(Reason.AMBIGUOUS)
    row.assistant_id = "retell-a"
    row.save()
    bound = resolve(agent, expected_provider="retell")
    assert isinstance(bound, Bound) and bound.version_id is None


def test_invalid_explicit_source_does_not_create_a_child(auth_client, agent, version):
    fresh(auth_client, agent)
    for requested in (None, str(uuid4())):
        result = create_version(auth_client, agent, source_version_id=requested)
        assert result.status_code == 400
    assert agent.versions.count() == 1


def test_provider_sync_rechecks_before_recording_remote_results(
    auth_client, agent, version, monkeypatch
):
    from simulate.services import provider_profile
    from simulate.services.agent_versions import provider_sync
    from simulate.services.hosted_harness import HostedHarnessError

    fresh(auth_client, agent)
    version.refresh_from_db()
    calls = []

    def read(provider, *, assistant_id, api_key, modality):
        calls.append((provider, assistant_id))
        assert api_key == "first-example-value"
        replacement = edit(auth_client, agent, api_key="replacement-example")
        assert replacement.status_code == 200
        return {}

    monkeypatch.setattr(provider_profile, "read_profile", read)
    monkeypatch.setattr(provider_profile, "profile_digest", lambda profile: "digest")
    monkeypatch.setattr(
        provider_profile, "profile_document", lambda *args, **kwargs: {}
    )
    with pytest.raises(HostedHarnessError) as failure:
        provider_sync(agent, version, None)
    assert failure.value.status_code == 409
    assert calls == [("vapi", "assistant-a")]
    assert agent.versions.count() == 1
    assert not AgentVersionSetup.objects.filter(agent_version=version).exists()


@pytest.mark.parametrize("enforced", [True, False])
def test_provider_sync_accepts_null_workspace_in_default_scope(
    auth_client, agent, version, settings, monkeypatch, enforced
):
    """Version Sync keeps the explicit organization scope for legacy null rows."""
    from simulate.services import provider_profile
    from simulate.services.agent_versions import provider_sync

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    AgentDefinition.objects.filter(pk=agent.pk).update(workspace=None)
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(workspace=None)
    agent.refresh_from_db()
    version.refresh_from_db()
    fresh(auth_client, agent)
    version.refresh_from_db()

    calls = []

    def read(provider, *, assistant_id, api_key, modality):
        calls.append((provider, assistant_id, api_key))
        return {}

    monkeypatch.setattr(provider_profile, "read_profile", read)
    monkeypatch.setattr(provider_profile, "profile_digest", lambda profile: "same")
    monkeypatch.setattr(
        provider_profile, "profile_document", lambda *args, **kwargs: {}
    )

    synced = provider_sync(
        agent,
        version,
        {"provider": "vapi", "assistant_id": "assistant-a", "profile_digest": "same"},
    )

    assert synced.pk == version.pk
    assert calls == [("vapi", "assistant-a", "first-example-value")]
    assert agent.versions.count() == 1


def test_existing_unstamped_key_survives_save_and_version_sync(
    auth_client, agent, version, settings, monkeypatch
):
    # An agent saved before bindings resends its own mask on the same provider and
    # assistant: Save and Version Sync both keep working, and nothing is stamped.
    from agentcc.services.credential_manager import mask_key
    from simulate.services import provider_profile
    from simulate.services.agent_versions import provider_sync

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider="vapi", assistant_id="assistant-a"
    )
    agent.refresh_from_db()
    version.configuration_snapshot.update(provider="vapi", assistant_id="assistant-a")
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="assistant-a",
        api_key="existing-customer-key",
    )

    saved = edit(
        auth_client,
        agent,
        provider="vapi",
        assistant_id="assistant-a",
        api_key=mask_key("existing-customer-key"),
    )
    assert saved.status_code == 200, saved.content
    assert agent.versions.count() == 1
    version.refresh_from_db()
    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.pk == row.pk
    assert stored.get_api_key() == "existing-customer-key"
    assert stored.assistant_id == "assistant-a"
    assert MARKER not in version.configuration_snapshot

    calls = []

    def read(provider, *, assistant_id, api_key, modality):
        calls.append((provider, assistant_id, api_key))
        return {}

    def document(*args, **kwargs):
        return {}

    def digest(profile):
        return "same-digest"

    monkeypatch.setattr(provider_profile, "read_profile", read)
    monkeypatch.setattr(provider_profile, "profile_digest", digest)
    monkeypatch.setattr(provider_profile, "profile_document", document)
    synced = provider_sync(
        agent,
        version,
        {
            "provider": "vapi",
            "assistant_id": "assistant-a",
            "profile_digest": "same-digest",
        },
    )
    assert synced.pk == version.pk
    assert calls == [("vapi", "assistant-a", "existing-customer-key")]
    assert agent.versions.count() == 1
    stored.refresh_from_db()
    assert stored.get_api_key() == "existing-customer-key"


def test_agent_saved_before_versions_keeps_its_key_on_save(
    auth_client, organization, workspace, settings
):
    # A definition-only key with no version: a Save that resends its mask for the
    # same provider and assistant, and a new version, both succeed unchanged.
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        assistant_id="assistant-a",
        api_key="definition-customer-key",
        agent_type="voice",
        agent_name="Saved before versions",
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
    )

    saved = edit(
        auth_client,
        agent,
        provider="vapi",
        assistant_id="assistant-a",
        api_key=mask_key("definition-customer-key"),
        description="Edited settings",
    )
    assert saved.status_code == 200, saved.content
    agent.refresh_from_db()
    assert agent.api_key == "definition-customer-key"
    assert (agent.provider, agent.assistant_id) == ("vapi", "assistant-a")
    assert agent.description == "Edited settings"

    made = create_version(auth_client, agent, commit_message="Next")
    assert made.status_code == 201, made.content
    agent.refresh_from_db()
    assert agent.api_key == "definition-customer-key"


def test_reentry_off_keeps_todays_save_for_an_unstamped_key(
    auth_client, agent, version, settings
):
    from simulate.services.voice_binding import Reason, Refused

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(api_key="legacy-example")
    agent.refresh_from_db()

    copied = create_version(auth_client, agent, commit_message="Settings only")
    assert copied.status_code == 201, copied.content
    edited = edit(auth_client, agent, api_key="rotated-example")
    assert edited.status_code == 200, edited.content

    # Saved as before, but never stamped: no reader treats it as a binding.
    assert agent.versions.count() == 2
    for each in agent.versions.all():
        assert MARKER not in (each.configuration_snapshot or {})
    assert resolve(agent) == Refused(Reason.AMBIGUOUS)


def test_reentry_off_still_forks_a_destination_change(
    auth_client, agent, version, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    fresh(auth_client, agent)

    moved = edit(auth_client, agent, provider="bland", assistant_id="pathway")
    assert moved.status_code == 400
    assert agent.versions.count() == 1
    assert_marker(version, "vapi", "assistant-a")


def test_reentry_off_refuses_a_changed_assistant_when_only_the_row_names_one(
    auth_client, agent, version, settings
):
    # Neither the definition nor the snapshot names an assistant; only the stored
    # row does. Pointing the save at another assistant must not keep that key.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="old-assistant",
        api_key="existing-customer-key",
    )

    moved = edit(auth_client, agent, provider="vapi", assistant_id="new-assistant")
    assert moved.status_code == 400, moved.content
    assert agent.versions.count() == 1
    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.pk == row.pk
    assert stored.assistant_id == "old-assistant"
    assert stored.get_api_key() == "existing-customer-key"


def test_reentry_off_keeps_a_same_assistant_save_when_only_the_row_names_one(
    auth_client, agent, version, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="old-assistant",
        api_key="existing-customer-key",
    )

    saved = edit(auth_client, agent, provider="vapi", assistant_id="old-assistant")
    assert saved.status_code == 200, saved.content
    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.get_api_key() == "existing-customer-key"


def test_reentry_off_refuses_a_changed_assistant_when_only_a_retell_row_names_one(
    auth_client, agent, version, settings
):
    # A Retell agent whose key was saved before versions: only that row names
    # the assistant. A save naming another assistant must not keep the key.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(provider="retell")
    agent.refresh_from_db()
    version.configuration_snapshot["provider"] = "retell"
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_definition=agent,
        provider_type="retell",
        assistant_id="old-agent",
        api_key="existing-customer-key",
    )

    moved = edit(auth_client, agent, provider="retell", assistant_id="new-agent")

    assert moved.status_code == 400, moved.content
    assert moved.json()["code"] == "credentials_need_reentry"
    assert agent.versions.count() == 1
    row.refresh_from_db()
    assert (row.agent_version_id, row.assistant_id) == (None, "old-agent")
    assert row.get_api_key() == "existing-customer-key"
    version.refresh_from_db()
    assert not version.configuration_snapshot.get("assistant_id")


@pytest.mark.parametrize("credentials", ["omitted", "masked"])
def test_reentry_off_version_copy_refuses_a_new_assistant_when_only_the_row_names_one(
    auth_client, agent, version, settings, credentials
):
    # The same rule for a new version: a copy that names another assistant needs
    # the key typed again, whether it resends the mask or omits the key.
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    version.configuration_snapshot["provider"] = "vapi"
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="old-assistant",
        api_key="existing-customer-key",
    )
    values = {"commit_message": "New assistant", "assistant_id": "new-assistant"}
    if credentials == "masked":
        values["api_key"] = mask_key("existing-customer-key")

    response = create_version(auth_client, agent, **values)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credentials_need_reentry"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == version.pk
    stored = ProviderCredentials.objects.get(agent_version__agent_definition=agent)
    assert stored.pk == row.pk
    assert stored.assistant_id == "old-assistant"
    assert stored.get_api_key() == "existing-customer-key"


@pytest.mark.parametrize(
    ("provider", "stored_as"),
    [("vapi", "vapi"), ("bland", "vapi"), ("retell", "retell")],
)
def test_reentry_off_keeps_a_key_only_where_its_row_and_snapshot_agree(
    auth_client, agent, version, settings, provider, stored_as
):
    # The snapshot and the stored row name different assistants. Neither one
    # alone shows where the key belongs, so a save naming either needs it again.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider=provider, assistant_id="snapshot-assistant"
    )
    agent.refresh_from_db()
    version.configuration_snapshot.update(
        provider=provider, assistant_id="snapshot-assistant"
    )
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type=stored_as,
        assistant_id="row-assistant",
        api_key="existing-customer-key",
    )

    for target in ("snapshot-assistant", "row-assistant"):
        saved = edit(auth_client, agent, provider=provider, assistant_id=target)
        assert saved.status_code == 400, (target, saved.content)
        assert saved.json()["code"] == "credentials_need_reentry"
        assert agent.versions.count() == 1
        stored = ProviderCredentials.objects.get(agent_version=version)
        assert stored.pk == row.pk
        assert stored.assistant_id == "row-assistant"
        assert stored.get_api_key() == "existing-customer-key"
        version.refresh_from_db()
        assert version.configuration_snapshot["assistant_id"] == "snapshot-assistant"


@pytest.mark.parametrize("provider", ["vapi", "bland"])
@pytest.mark.parametrize("blank", ["", None])
def test_reentry_off_keeps_a_stored_key_with_its_assistant_after_a_blank_save(
    auth_client, agent, version, settings, provider, blank
):
    # Clearing the assistant counts as a destination change, so the stored key
    # stays with its assistant.
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider=provider, assistant_id="assistant-a"
    )
    agent.refresh_from_db()
    version.configuration_snapshot.update(provider=provider, assistant_id="assistant-a")
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="assistant-a",
        api_key="existing-customer-key",
    )

    cleared = edit(auth_client, agent, assistant_id=blank)
    renamed = edit(
        auth_client,
        agent,
        assistant_id="assistant-b",
        api_key=mask_key("existing-customer-key"),
    )

    for response in (cleared, renamed):
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "credentials_need_reentry"
    assert agent.versions.count() == 1
    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.pk == row.pk
    assert stored.assistant_id == "assistant-a"
    assert stored.get_api_key() == "existing-customer-key"
    version.refresh_from_db()
    assert version.configuration_snapshot["assistant_id"] == "assistant-a"
    agent.refresh_from_db()
    assert agent.assistant_id == "assistant-a"


@pytest.mark.parametrize("blank", ["", None])
def test_reentry_off_version_copy_keeps_a_stored_key_with_its_assistant(
    auth_client, agent, version, settings, blank
):
    # The same rule for a new version: a copy that clears the assistant and
    # resends the mask needs the key typed again.
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider="vapi", assistant_id="assistant-a"
    )
    agent.refresh_from_db()
    version.configuration_snapshot.update(provider="vapi", assistant_id="assistant-a")
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="assistant-a",
        api_key="existing-customer-key",
    )

    response = create_version(
        auth_client,
        agent,
        commit_message="Cleared assistant",
        assistant_id=blank,
        api_key=mask_key("existing-customer-key"),
    )

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credentials_need_reentry"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == version.pk
    stored = ProviderCredentials.objects.get(agent_version__agent_definition=agent)
    assert stored.pk == row.pk
    assert stored.assistant_id == "assistant-a"
    assert stored.get_api_key() == "existing-customer-key"
    version.refresh_from_db()
    assert version.configuration_snapshot["assistant_id"] == "assistant-a"
    agent.refresh_from_db()
    assert agent.assistant_id == "assistant-a"


OPERATIONS = "/simulate/api/agent-definition-operations/{}/"


@pytest.mark.parametrize("method", ["put", "patch"])
def test_unchanged_assistant_edit_leaves_older_version_credentials_in_place(
    auth_client, agent, version, settings, method
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = ProviderCredentials.objects.create(
        agent_definition=agent,
        agent_version=version,
        provider_type="vapi",
        assistant_id="older-assistant",
        api_key="older-example-key",
    )
    original_revision = row.updated_at
    agent.assistant_id = "current-assistant"
    agent.save(update_fields=["assistant_id"])
    current = agent.create_version("Current settings", "Next version", status="active")
    url = (
        f"/simulate/agent-definitions/{agent.pk}/edit/"
        if method == "put"
        else OPERATIONS.format(agent.pk)
    )
    response = getattr(auth_client, method)(
        url, {"assistant_id": agent.assistant_id}, format="json"
    )

    assert response.status_code == 200
    assert agent.active_version == current
    current.refresh_from_db()
    assert current.configuration_snapshot["assistant_id"] == "current-assistant"
    assert not ProviderCredentials.objects.filter(agent_version=current).exists()
    row.refresh_from_db()
    assert (row.agent_definition_id, row.agent_version_id) == (agent.pk, version.pk)
    assert row.assistant_id == "older-assistant"
    assert row.updated_at == original_revision


@pytest.mark.parametrize("enforced", [True, False])
def test_patch_provider_switch_without_a_key_saves_nothing(
    auth_client, agent, version, settings, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    fresh(auth_client, agent)
    before = assert_marker(version, "vapi", "assistant-a")
    rows = ProviderCredentials.objects.filter(agent_version=version)
    row_before = rows.values().get()
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.patch(
            OPERATIONS.format(agent.pk),
            {
                "provider": "bland",
                "assistant_id": "pathway",
                "description": "must not persist",
            },
            format="json",
        )
    assert response.status_code == 400
    assert response.json()["code"] == "credential_destination_changed"
    assert response.json()["message"] == (
        "Enter the API key again to change the provider or assistant."
    )
    assert_no_binding_writes(queries)
    assert rows.values().get() == row_before
    assert assert_marker(version, "vapi", "assistant-a") == before
    assert agent.versions.count() == 1
    agent.refresh_from_db()
    assert (agent.provider, agent.assistant_id, agent.description) == (
        "vapi",
        "assistant-a",
        "Initial settings",
    )


@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize("enforced", [True, False])
def test_livekit_row_under_a_vapi_snapshot_and_definition_is_ambiguous(
    auth_client, agent, version, settings, method, enforced
):
    from simulate.services.voice_binding import Reason, Refused

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    # Both mutable labels say Vapi, so nothing corroborates the LiveKit row.
    assert agent.provider == "vapi"
    assert version.configuration_snapshot["provider"] == "vapi"
    rows = ProviderCredentials.objects.filter(agent_version=version)
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        server_url="wss://room.example",
        agent_name="dispatch",
        api_key="initial-example-key",
        api_secret="initial-example-secret",
    )
    row_before = rows.values().get()
    version_before = AgentVersion.objects.filter(pk=version.pk).values().get()
    assert resolve(agent, expected_provider="livekit") == Refused(Reason.AMBIGUOUS)

    url = (
        f"/simulate/agent-definitions/{agent.pk}/edit/"
        if method == "put"
        else OPERATIONS.format(agent.pk)
    )
    with CaptureQueriesContext(connection) as queries:
        response = getattr(auth_client, method)(
            url, {"livekit_api_key": "rotated-example-key"}, format="json"
        )
    assert response.status_code == 400
    assert response.json()["code"] == "credentials_need_reentry"
    assert response.json()["message"] == (
        "Enter the provider, assistant ID and API key again."
    )
    assert_no_binding_writes(queries)
    assert rows.values().get() == row_before
    assert AgentVersion.objects.filter(pk=version.pk).values().get() == version_before
    assert agent.versions.count() == 1
    row = rows.get()
    assert (row.get_api_key(), row.get_api_secret()) == (
        "initial-example-key",
        "initial-example-secret",
    )


@pytest.mark.parametrize(
    ("dispatch_name", "target"),
    [("", "dispatch-not-display-name"), ("dispatch", "dispatch")],
)
def test_patch_key_rotation_keeps_the_livekit_dispatch_target(
    auth_client, agent, version, dispatch_name, target
):
    from simulate.services.voice_binding import Bound

    agent.provider = "livekit"
    agent.assistant_id = "dispatch-not-display-name"
    agent.save(update_fields=["provider", "assistant_id"])
    version.configuration_snapshot.update(
        provider="livekit",
        assistant_id="dispatch-not-display-name",
        livekit_url="wss://room.example",
        livekit_agent_name=dispatch_name,
    )
    version.save(update_fields=["configuration_snapshot"])
    created = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        server_url="wss://room.example",
        agent_name=dispatch_name,
        api_key="initial-example-key",
        api_secret="initial-example-secret",
    )

    for key in ("first-rotated-key", "second-rotated-key"):
        response = auth_client.patch(
            OPERATIONS.format(agent.pk), {"livekit_api_key": key}, format="json"
        )
        assert response.status_code == 200, response.content
        # A same-destination rotation stays on the version; nothing forks.
        assert agent.versions.count() == 1
        assert agent.active_version.pk == version.pk
        assert assert_marker(version, "livekit", target)["row"] == str(created.pk)
        row = version.credentials
        assert (row.agent_name, row.assistant_id, row.server_url) == (
            dispatch_name,
            "",
            "wss://room.example",
        )
        assert (row.get_api_key(), row.get_api_secret()) == (
            key,
            "initial-example-secret",
        )
        snapshot = version.configuration_snapshot
        assert snapshot["assistant_id"] == "dispatch-not-display-name"
        assert (snapshot.get("livekit_agent_name") or "") == dispatch_name
        bound = resolve(agent, expected_provider="livekit")
        assert isinstance(bound, Bound)
        assert (bound.target, bound.server, bound.api_key) == (
            target,
            "wss://room.example",
            key,
        )
    agent.refresh_from_db()
    assert (agent.assistant_id, agent.agent_name) == (
        "dispatch-not-display-name",
        "Dispatch test",
    )


def stale_livekit(agent, version):
    """A LiveKit row whose version was snapshotted before the row was written, as
    the classic create did: the snapshot names no server or dispatch name."""
    AgentDefinition.objects.filter(pk=agent.pk).update(provider="livekit")
    agent.refresh_from_db()
    version.configuration_snapshot.update(
        provider="livekit", livekit_url="", livekit_agent_name=""
    )
    version.save(update_fields=["configuration_snapshot"])
    return ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        server_url="wss://room.example",
        agent_name="dispatch",
        api_key="initial-example-key",
        api_secret="initial-example-secret",
        config_json={"room": "lobby"},
        max_concurrency=7,
    )


def assert_livekit_row(row, key, *, server="wss://room.example"):
    row.refresh_from_db()
    assert (row.server_url, row.agent_name) == (server, "dispatch")
    assert (row.config_json, row.max_concurrency) == ({"room": "lobby"}, 7)
    assert (row.get_api_key(), row.get_api_secret()) == (key, "initial-example-secret")


@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize(
    "values",
    [
        {"livekit_api_key": "rotated-example-key"},
        {"livekit_api_key": "rotated-example-key", "livekit_max_concurrency": 7},
        {
            "provider": "livekit",
            "livekit_url": "",
            "livekit_agent_name": "",
            "livekit_api_key": "rotated-example-key",
            "livekit_api_secret": "********",
        },
    ],
)
def test_reentry_off_livekit_save_keeps_server_and_dispatch_name(
    auth_client, agent, version, settings, method, values
):
    from simulate.services.voice_binding import Reason, Refused

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)
    # Not proven: the save takes the path kept from before bindings.
    assert resolve(agent, expected_provider="livekit") == Refused(Reason.AMBIGUOUS)
    url = (
        f"/simulate/agent-definitions/{agent.pk}/edit/"
        if method == "put"
        else OPERATIONS.format(agent.pk)
    )

    response = getattr(auth_client, method)(url, values, format="json")

    assert response.status_code == 200, response.content
    assert_livekit_row(row, "rotated-example-key")
    assert agent.versions.count() == 1
    assert ProviderCredentials.objects.filter(agent_version=version).count() == 1
    version.refresh_from_db()
    assert MARKER not in version.configuration_snapshot


@pytest.mark.parametrize("method", ["put", "patch"])
def test_reentry_off_livekit_full_form_save_resends_its_own_dispatch_name(
    auth_client, agent, version, settings, method
):
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)
    url = (
        f"/simulate/agent-definitions/{agent.pk}/edit/"
        if method == "put"
        else OPERATIONS.format(agent.pk)
    )

    # What the agent form sends for a LiveKit agent it displays unchanged.
    response = getattr(auth_client, method)(
        url,
        {
            "provider": "livekit",
            "livekit_url": "wss://room.example",
            "livekit_agent_name": "dispatch",
            "livekit_api_key": mask_key("initial-example-key"),
            "livekit_api_secret": "********",
            "livekit_max_concurrency": 7,
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert agent.versions.count() == 1
    assert_livekit_row(row, "initial-example-key")


@pytest.mark.parametrize(
    "values",
    [
        {"livekit_url": "wss://different.example"},
        {
            "livekit_url": "wss://different.example",
            "livekit_api_key": "typed-example-key",
        },
        {
            "livekit_url": "wss://different.example",
            "livekit_api_key": "initi...-key",
            "livekit_api_secret": "********",
        },
    ],
)
def test_reentry_off_livekit_server_change_needs_both_secrets(
    auth_client, agent, version, settings, values
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)
    row_before = ProviderCredentials.objects.filter(pk=row.pk).values().get()
    version_before = AgentVersion.objects.filter(pk=version.pk).values().get()

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.patch(OPERATIONS.format(agent.pk), values, format="json")

    assert response.status_code == 400
    assert response.json()["message"] == (
        "Enter the API key and secret again to change the server URL."
    )
    assert_no_binding_writes(queries)
    assert ProviderCredentials.objects.filter(pk=row.pk).values().get() == row_before
    assert AgentVersion.objects.filter(pk=version.pk).values().get() == version_before
    assert agent.versions.count() == 1


def test_reentry_off_livekit_server_change_with_both_secrets_saves_a_version(
    auth_client, agent, version, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)

    response = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {
            "livekit_url": "wss://different.example",
            "livekit_api_key": "moved-example-key",
            "livekit_api_secret": "moved-example-secret",
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    # The edited version and its row stay as they were.
    assert_livekit_row(row, "initial-example-key")
    child = agent.active_version
    assert child.pk != version.pk
    moved = ProviderCredentials.objects.get(agent_version=child)
    assert moved.pk != row.pk
    assert (moved.server_url, moved.agent_name) == (
        "wss://different.example",
        "dispatch",
    )
    assert (moved.get_api_key(), moved.get_api_secret()) == (
        "moved-example-key",
        "moved-example-secret",
    )


def test_reentry_off_livekit_version_copy_keeps_server_and_dispatch_name(
    auth_client, agent, version, settings
):
    from agentcc.services.credential_manager import mask_key

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)

    response = create_version(
        auth_client,
        agent,
        commit_message="Settings only",
        livekit_api_key=mask_key("initial-example-key"),
        livekit_api_secret="********",
    )

    assert response.status_code == 201, response.content
    child = agent.active_version
    assert child.pk != version.pk
    copied = ProviderCredentials.objects.get(agent_version=child)
    assert copied.pk != row.pk
    assert (copied.server_url, copied.agent_name) == ("wss://room.example", "dispatch")
    assert (copied.get_api_key(), copied.get_api_secret()) == (
        "initial-example-key",
        "initial-example-secret",
    )
    assert_livekit_row(row, "initial-example-key")


def test_reentry_off_livekit_patch_takes_back_the_fields_it_returns(
    auth_client, agent, version, settings
):
    # The agent form sends back every LiveKit field the last save returned.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)
    first = auth_client.patch(
        OPERATIONS.format(agent.pk), {"description": "Renamed"}, format="json"
    )
    assert first.status_code == 200, first.content
    body = first.json()
    names = [name for name in body if name.startswith("livekit_")]
    assert sorted(names) == [
        "livekit_agent_name",
        "livekit_api_key",
        "livekit_config_json",
        "livekit_max_concurrency",
        "livekit_url",
    ]
    resent = {name: body[name] for name in names}

    second = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {**resent, "livekit_api_secret": "********"},
        format="json",
    )

    assert second.status_code == 200, second.content
    assert agent.versions.count() == 1
    assert_livekit_row(row, "initial-example-key")
    assert second.json()["livekit_agent_name"] == "dispatch"


def livekit_state(agent, version, row):
    return (
        AgentDefinition.objects.filter(pk=agent.pk).values().get(),
        AgentVersion.objects.filter(pk=version.pk).values().get(),
        ProviderCredentials.objects.filter(pk=row.pk).values().get(),
        AgentVersion.objects.filter(agent_definition=agent).count(),
        ProviderCredentials.objects.filter(
            agent_version__agent_definition=agent
        ).count(),
    )


@pytest.mark.parametrize("credentials", ["omitted", "masked"])
def test_reentry_off_livekit_version_copy_refuses_a_new_dispatch_name(
    auth_client, agent, version, settings, credentials
):
    # The dispatch name is part of the destination. With re-entry off, a new
    # version that renames it on an unstamped row needs a fresh key and secret.
    from agentcc.services.credential_manager import mask_key
    from simulate.services.voice_binding import Reason, Refused

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    row = stale_livekit(agent, version)
    assert resolve(agent, expected_provider="livekit") == Refused(Reason.AMBIGUOUS)
    before = livekit_state(agent, version, row)
    values = {"commit_message": "Rename dispatch", "livekit_agent_name": "renamed"}
    if credentials == "masked":
        values.update(
            livekit_api_key=mask_key("initial-example-key"),
            livekit_api_secret="********",
        )

    response = create_version(auth_client, agent, **values)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credentials_need_reentry"
    assert livekit_state(agent, version, row) == before
    assert agent.active_version.pk == version.pk
    assert_livekit_row(row, "initial-example-key")
    assert MARKER not in agent.active_version.configuration_snapshot


def test_reentry_off_harness_change_refuses_a_new_livekit_dispatch_name(
    agent, version, settings
):
    # The same rule on the harness path, which carries a parent's own unstamped
    # key to a new version only when the destination stays the same.
    from simulate.services.agent_versions import manual_version
    from simulate.services.hosted_harness import HostedHarnessError

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    row = stale_livekit(agent, version)
    before = livekit_state(agent, version, row)

    with pytest.raises(HostedHarnessError) as refused:
        manual_version(agent, settings={"agent_name": "renamed"})

    assert refused.value.code == "credentials_need_reentry"
    assert livekit_state(agent, version, row) == before
    assert agent.active_version.pk == version.pk
    assert_livekit_row(row, "initial-example-key")


@pytest.mark.parametrize("enforced", [True, False])
def test_provider_sync_reads_a_null_workspace_agent_with_no_default_workspace(
    auth_client, agent, version, workspace, settings, monkeypatch, enforced
):
    from simulate.services import provider_profile
    from simulate.services.agent_versions import provider_sync

    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
    AgentDefinition.objects.filter(pk=agent.pk).update(workspace=None)
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(workspace=None)
    agent.refresh_from_db()
    version.refresh_from_db()
    # Bound while the workspace is the default one; then the organization has none.
    fresh(auth_client, agent)
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=False)
    version.refresh_from_db()

    calls = []

    def read(provider, *, assistant_id, api_key, modality):
        calls.append((provider, assistant_id, api_key))
        return {}

    monkeypatch.setattr(provider_profile, "read_profile", read)
    monkeypatch.setattr(provider_profile, "profile_digest", lambda profile: "same")
    monkeypatch.setattr(
        provider_profile, "profile_document", lambda *args, **kwargs: {}
    )

    synced = provider_sync(
        agent,
        version,
        {"provider": "vapi", "assistant_id": "assistant-a", "profile_digest": "same"},
    )

    assert synced.pk == version.pk
    assert calls == [("vapi", "assistant-a", "first-example-value")]
    assert agent.versions.count() == 1


def test_non_voice_provider_row_saves_and_copies_with_its_masked_key(
    auth_client, agent, version
):
    # Re-entry is enforced here. A provider outside voice storage keeps today's
    # save and version copy for the row it already has.
    from agentcc.services.credential_manager import mask_key

    AgentDefinition.objects.filter(pk=agent.pk).update(provider="others")
    agent.refresh_from_db()
    version.configuration_snapshot["provider"] = "others"
    version.save(update_fields=["configuration_snapshot"])
    row = ProviderCredentials.objects.create(
        agent_version=version, provider_type="vapi", api_key="legacy-example"
    )
    masked = mask_key("legacy-example")

    saved = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {"provider": "others", "api_key": masked, "description": "Edited"},
        format="json",
    )

    assert saved.status_code == 200, saved.content
    row.refresh_from_db()
    assert row.get_api_key() == "legacy-example"
    copied = create_version(auth_client, agent, provider="others", api_key=masked)
    assert copied.status_code == 201, copied.content
    child = agent.active_version
    assert child.pk != version.pk
    assert child.credentials.get_api_key() == "legacy-example"
    assert MARKER not in child.configuration_snapshot
    row.refresh_from_db()
    assert row.get_api_key() == "legacy-example"
