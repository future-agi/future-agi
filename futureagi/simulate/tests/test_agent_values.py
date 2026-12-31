"""An agent's env values changed on its own page: a value removed, a value the test
environment makes itself refused at save and before any build or run, a missing
required value named, and the environments following production moved with a
values-only change."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.harness_agent_versions import (
    _flat_values,
    _own_provider_row,
    _row_values,
    _side_row,
    browser_gate,
    credential_set,
    missing_required_choices,
    values_gate,
    values_to_warn_of,
    version_credential_names,
)
from simulate.services.harness_versioning import hashing
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_agent_versions_api import AGENTS, NUDGE, _change
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import (
    _completed,
    _connect,
    _following,
    _pinned,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def production(agent):
    version = _connect(agent)
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return version


CONTRACT = "simulate.services.agent_contracts.stored_version_contract"
# The support agent's login, as its reading stored it on the test stack.
LOCAL_AUTH = {
    "runtime": {
        "interface": {
            "local_auth": {
                "server_environment": "AGENT_API_TOKEN",
                "template_variable": "agent_api_token",
            }
        }
    }
}


def _set(client, agent, **body):
    response = _change(client, agent, kind="credentials", **body)
    assert response.status_code in (200, 202), response.content
    return response.json()


def _names(version_id):
    return credential_set(_side_row(version_id, blob=True)).names()


def _passed(version_id):
    with patch(NUDGE):
        _preflight(AgentVersion.objects.get(id=version_id))


# --- removal ---------------------------------------------------------------------


def test_a_value_can_be_removed(auth_client, agent, production):
    first = _set(auth_client, agent, secret_values={"DB_URL": "pg://x", "KEEP": "k"})
    _passed(first["version"]["id"])

    second = _set(auth_client, agent, remove_names=["DB_URL"])

    assert second["created"] is True
    assert _names(second["version"]["id"]) == ["KEEP"]
    runtime = HarnessAgentVersionRuntime.objects.get(
        agent_version_id=second["version"]["id"]
    )
    assert runtime.diff["variables"]["removed"] == ["DB_URL"]
    assert runtime.trigger == HarnessAgentVersionRuntime.Trigger.CREDENTIALS


def test_removing_and_setting_in_one_change(auth_client, agent, production):
    first = _set(auth_client, agent, secret_values={"OLD": "o"})
    _passed(first["version"]["id"])

    second = _set(auth_client, agent, secret_values={"NEW": "n"}, remove_names=["OLD"])

    assert _names(second["version"]["id"]) == ["NEW"]


def test_removing_a_name_that_is_not_there_makes_no_version(
    auth_client, agent, production
):
    body = _set(auth_client, agent, remove_names=["NEVER_SET"])

    assert body["created"] is False
    assert body["version"]["id"] == str(production.id)


@pytest.mark.parametrize(
    "body",
    [
        {"remove_names": []},
        {"remove_names": ["1BAD"]},
        {"secret_values": {"A": "x"}, "remove_names": ["A"]},
    ],
)
def test_a_removal_the_form_cannot_take_is_refused(
    auth_client, agent, production, body
):
    response = _change(auth_client, agent, kind="credentials", **body)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_names_to_remove_belong_to_a_values_change_only(auth_client, agent, production):
    response = _change(auth_client, agent, kind="sync", remove_names=["A"])

    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.parametrize(
    "body, field",
    [
        (
            {"kind": "credentials", "secret_values": {"DB_URL": "pg://x"}},
            "from_version_id",
        ),
        ({"kind": "sync"}, "source_version_id"),
    ],
)
def test_a_change_from_a_named_version_takes_only_a_values_changes_fields(
    auth_client, agent, production, body, field
):
    named = str(production.id)
    extra = {"from_version_id": named} if field == "from_version_id" else {}

    response = _change(auth_client, agent, source_version_id=named, **body, **extra)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert field in response.json()["details"]
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_a_change_from_another_agents_version_is_not_found(
    auth_client, organization, workspace, agent, production
):
    other = AgentDefinition.objects.create(
        agent_name="billing",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    theirs = _connect(other)

    response = _change(
        auth_client,
        agent,
        kind="credentials",
        source_version_id=str(theirs.id),
        secret_values={"DB_URL": "pg://x"},
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == "version_not_found"
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def _retargeted(version, connector, kind=None):
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=version)
    runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": connector}
    runtime.source_kind = kind or runtime.source_kind
    runtime.save(update_fields=["agent_payload", "source_kind"])


Kind = HarnessAgentVersionRuntime.SourceKind


@pytest.mark.parametrize(
    "connector, kind, removable",
    [
        # Reached with its provider's keys; another provider's are its own values.
        ("livekit", Kind.GITHUB, {"VAPI_API_KEY", "RETELL_API_KEY"}),
        ("vapi", Kind.PROVIDER, set()),
        ("phone", Kind.PHONE, set()),
        ("http", Kind.GITHUB, set(hashing.PROVIDER_CREDENTIAL_ALIASES)),
        ("http", Kind.ARCHIVE, set(hashing.PROVIDER_CREDENTIAL_ALIASES)),
    ],
)
def test_only_the_keys_an_agent_is_reached_with_stay(
    auth_client, agent, production, connector, kind, removable
):
    _retargeted(production, connector, kind)
    aliases = sorted(hashing.PROVIDER_CREDENTIAL_ALIASES)
    HarnessAgentVersionRuntime.objects.filter(agent_version=production).update(
        credential_names=[*aliases, "DB_URL"]
    )

    page = auth_client.get(f"{AGENTS}{agent.id}/versions/{production.id}/values/")
    kept = {one["name"] for one in page.json()["names"] if one["provider_key"]}
    assert kept == set(aliases) - removable

    for alias in aliases:
        response = _change(auth_client, agent, kind="credentials", remove_names=[alias])
        if alias in removable:
            assert response.status_code != 422, response.content
        else:
            assert response.status_code == 422, response.content
            assert response.json()["code"] == "provider_key_not_removable"


def _held(version_id):
    runtime = _side_row(version_id, blob=True)
    values = version_values_of(runtime)
    return values, version_credential_names(runtime)


def version_values_of(runtime):
    return _flat_values(
        credential_set(runtime),
        _row_values(_own_provider_row(runtime.agent_version_id)),
    )


def test_a_code_agent_removes_a_provider_key_it_holds_and_adds_it_back(
    auth_client, agent, production
):
    keys = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    first = _set(auth_client, agent, secret_values={**keys, "DB_URL": "pg://x"})
    _passed(first["version"]["id"])

    second = _set(auth_client, agent, remove_names=["LIVEKIT_API_KEY"])
    _passed(second["version"]["id"])

    values, names = _held(second["version"]["id"])
    left = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_SECRET": "s", "DB_URL": "pg://x"}
    assert values == left
    assert set(names) == set(left)

    third = _set(auth_client, agent, secret_values={"LIVEKIT_API_KEY": "new"})

    values, names = _held(third["version"]["id"])
    assert values == {**left, "LIVEKIT_API_KEY": "new"}
    assert set(names) == {*left, "LIVEKIT_API_KEY"}
    # Held together by name: no provider row with only one of the three.
    assert _own_provider_row(third["version"]["id"]) is None


def test_a_provider_key_changed_while_held_by_name_has_one_value(
    auth_client, agent, production
):
    first = _set(auth_client, agent, secret_values={"VAPI_API_KEY": "one", "KEEP": "k"})
    _passed(first["version"]["id"])
    second = _set(auth_client, agent, remove_names=["VAPI_API_KEY"])
    _passed(second["version"]["id"])
    assert _held(second["version"]["id"]) == ({"KEEP": "k"}, ["KEEP"])

    third = _set(auth_client, agent, secret_values={"VAPI_API_KEY": "two"})

    assert _held(third["version"]["id"]) == (
        {"KEEP": "k", "VAPI_API_KEY": "two"},
        ["KEEP", "VAPI_API_KEY"],
    )


def test_keys_that_move_to_a_provider_row_leave_no_older_value_by_name(
    auth_client, agent, production
):
    keys = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    first = _set(auth_client, agent, secret_values={**keys, "KEEP": "k"})
    _passed(first["version"]["id"])
    second = _set(auth_client, agent, remove_names=["LIVEKIT_API_KEY"])
    _passed(second["version"]["id"])
    runtime = _side_row(second["version"]["id"], blob=True)
    assert set(credential_set(runtime).env) == {
        "LIVEKIT_URL",
        "LIVEKIT_API_SECRET",
        "KEEP",
    }
    # Reached through its provider from here on.
    _retargeted(AgentVersion.objects.get(id=second["version"]["id"]), "livekit")

    new = {"LIVEKIT_URL": "wss://y", "LIVEKIT_API_KEY": "l", "LIVEKIT_API_SECRET": "t"}
    third = _set(auth_client, agent, secret_values=new)

    runtime = _side_row(third["version"]["id"], blob=True)
    assert set(credential_set(runtime).env) == {"KEEP"}
    assert _held(third["version"]["id"])[0] == {**new, "KEEP": "k"}


def test_a_key_of_a_row_that_names_an_agent_stays(auth_client, agent, production):
    first = _set(auth_client, agent, secret_values={"VAPI_API_KEY": "one"})
    row = _own_provider_row(first["version"]["id"])
    row.assistant_id = "assistant"
    row.save(update_fields=["assistant_id"])
    _passed(first["version"]["id"])

    response = _change(
        auth_client, agent, kind="credentials", remove_names=["VAPI_API_KEY"]
    )

    assert response.status_code == 422, response.content
    assert response.json()["code"] == "provider_key_not_removable"


# --- an agent an environment made -----------------------------------------------------


@pytest.mark.parametrize(
    "body", [{"secret_values": {"DB_URL": "pg://x"}}, {"remove_names": ["DB_URL"]}]
)
def test_the_values_of_an_agent_an_environment_made_are_not_changed_here(
    auth_client, agent, production, body
):
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=production)
    runtime.agent_payload = {
        **(runtime.agent_payload or {}),
        "definition_owner": "environment",
    }
    runtime.save(update_fields=["agent_payload"])

    response = _change(auth_client, agent, kind="credentials", **body)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "managed_by_environment"
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


# --- a value the test environment makes itself -------------------------------------


@pytest.mark.parametrize("name", ["AGENT_API_TOKEN", "agent_api_token"])
def test_a_value_the_environment_makes_is_refused_at_save(
    auth_client, agent, production, name
):
    with patch(CONTRACT, return_value=LOCAL_AUTH):
        response = _change(
            auth_client, agent, kind="credentials", secret_values={name: "mine"}
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "value_made_by_environment"
    assert body["details"]["names"] == [name]
    assert "mine" not in response.content.decode()
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_a_value_the_environment_makes_can_always_be_removed(
    auth_client, agent, production
):
    # Saved before this rule, as on the test stack.
    first = _set(auth_client, agent, secret_values={"AGENT_API_TOKEN": "old"})
    _passed(first["version"]["id"])

    with patch(CONTRACT, return_value=LOCAL_AUTH):
        second = _set(auth_client, agent, remove_names=["AGENT_API_TOKEN"])

    # The same set as the first version, which was production: a new version, which
    # becomes production in place of the one with the token.
    made = second["version"]["id"]
    assert made not in (str(production.id), first["version"]["id"])
    _passed(made)
    assert AgentVersion.objects.get(id=made).status == "active"
    assert "AGENT_API_TOKEN" not in _names(made)


# --- a value the reading lists as required --------------------------------------------


def test_removing_a_required_value_is_allowed_and_named(auth_client, agent, production):
    first = _set(auth_client, agent, secret_values={"DB_URL": "pg://x", "KEEP": "k"})
    _passed(first["version"]["id"])
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=first["version"]["id"]
    ).update(required_variable_names=["DB_URL"])

    second = _set(auth_client, agent, remove_names=["DB_URL"])

    assert second["created"] is True
    assert second["missing_required_names"] == ["DB_URL"]


def test_a_change_with_every_required_value_names_none(auth_client, agent, production):
    body = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})

    assert body["missing_required_names"] == []


def test_a_value_production_has_and_a_version_lacks_is_named(
    auth_client, agent, production
):
    saved = {"DB_URL": "pg://x", "GIT_SHA": "a" * 40, "NODE_OPTIONS": "--no-warnings"}
    first = _set(auth_client, agent, secret_values=saved)
    _passed(first["version"]["id"])
    second = _set(auth_client, agent, remove_names=["GIT_SHA", "NODE_OPTIONS"])
    held, lacking = (
        HarnessAgentVersionRuntime.objects.get(agent_version_id=one["version"]["id"])
        for one in (first, second)
    )

    assert values_to_warn_of(lacking, held) == ["GIT_SHA", "NODE_OPTIONS"]


# --- the gate before a build, rebuild or run -------------------------------------------


def _runtime(version, **fields):
    HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(**fields)
    return HarnessAgentVersionRuntime.objects.get(agent_version=version)


def test_the_gate_refuses_a_value_the_environment_makes(agent, production):
    runtime = _runtime(production, credential_names=["AGENT_API_TOKEN", "DB_URL"])

    with patch(CONTRACT, return_value=LOCAL_AUTH):
        with pytest.raises(HostedHarnessError) as caught:
            values_gate(runtime)

    assert caught.value.code == "value_made_by_environment"
    assert caught.value.details == {"names": ["AGENT_API_TOKEN"]}


def test_the_gate_lets_a_missing_required_value_through_but_not_a_made_one(
    agent, production
):
    values_gate(
        _runtime(
            production,
            credential_names=["DB_URL"],
            required_variable_names=["DB_URL", "KEY"],
        )
    )
    runtime = _runtime(production, credential_names=["AGENT_API_TOKEN", "DB_URL"])

    with patch(CONTRACT, return_value=LOCAL_AUTH):
        with pytest.raises(HostedHarnessError) as caught:
            values_gate(runtime)

    assert caught.value.code == "value_made_by_environment"


def test_the_gate_lets_through_what_it_cannot_judge(agent, production):
    # No reading's list, no stored contract: the kit stays the last line.
    values_gate(_runtime(production, required_variable_names=None))
    values_gate(None)


# --- environments follow a values-only change -------------------------------------------


def _store_reading(version):
    from simulate.services.agent_setup import store_agent
    from simulate.tests.test_agent_setup_service import source_agent

    assert store_agent(
        agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
    )


def test_a_values_only_change_becomes_production_and_moves_followers(
    auth_client, agent, production
):
    _store_reading(production)
    following = _following(_completed(_environment(agent, 1), production))
    pinned = _pinned(_completed(_environment(agent, 2), production))

    body = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})
    _store_reading(AgentVersion.objects.get(id=body["version"]["id"]))
    _passed(body["version"]["id"])

    version = AgentVersion.objects.get(id=body["version"]["id"])
    production.refresh_from_db()
    following.refresh_from_db()
    pinned.refresh_from_db()
    assert version.status == "active"
    assert production.status == "archived"
    assert following.agent_version_id == version.id
    assert pinned.agent_version_id == production.id


def test_a_follower_busy_at_the_move_is_moved_once_free(auth_client, agent, production):
    from simulate.services.harness_versioning.rebuild import (
        retry_deferred_activations,
    )

    _store_reading(production)
    following = _following(_completed(_environment(agent, 1), production))
    HostedHarnessJob.no_workspace_objects.filter(id=following.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    body = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})
    _store_reading(AgentVersion.objects.get(id=body["version"]["id"]))
    _passed(body["version"]["id"])
    following.refresh_from_db()
    assert following.agent_version_id == production.id

    _completed(following, production)
    with patch(NUDGE):
        outcome = retry_deferred_activations(body["version"]["id"])

    assert outcome == {str(following.id): "activated"}
    following.refresh_from_db()
    assert str(following.agent_version_id) == body["version"]["id"]


def test_the_next_build_after_a_failed_one_takes_the_new_values(
    auth_client, agent, production
):
    # The rehearsal's case: a build failed on a value the agent then lost. The
    # failed environment is left as it is; pressing Build again builds the new
    # production version.
    from simulate.services.harness_provider import _connected_build_runtime

    _store_reading(production)
    environment = _following(_environment(agent, 1))
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.FAILED, agent_version=production
    )

    body = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})
    _store_reading(AgentVersion.objects.get(id=body["version"]["id"]))
    _passed(body["version"]["id"])

    runtime = _connected_build_runtime(
        agent.organization_id,
        agent.workspace,
        {"metadata": {"agent_definition_id": str(agent.id)}},
    )
    assert str(runtime.agent_version_id) == body["version"]["id"]
    environment.refresh_from_db()
    assert environment.agent_version_id == production.id


def test_two_values_changes_in_a_row_keep_the_first(auth_client, agent, production):
    _store_reading(production)
    first = _set(auth_client, agent, secret_values={"A": "1"})
    _passed(first["version"]["id"])

    second = _set(auth_client, agent, secret_values={"B": "2"})

    assert _names(second["version"]["id"]) == ["A", "B"]


def _values_production(client, agent, value):
    body = _set(client, agent, secret_values={"DB_URL": value})
    version_id = body["version"]["id"]
    _store_reading(AgentVersion.objects.get(id=version_id))
    _passed(version_id)
    return body


def _restore_earlier_value(client, agent, production, *, with_follower):
    _store_reading(production)
    following = (
        _following(_completed(_environment(agent, 1), production))
        if with_follower
        else None
    )
    earlier = _values_production(client, agent, "pg://b")
    _values_production(client, agent, "pg://c")

    with patch(NUDGE):
        again = _values_production(client, agent, "pg://b")

    assert again["created"] is True
    assert again["version"]["id"] != earlier["version"]["id"]
    return AgentVersion.objects.get(id=again["version"]["id"]), following


def test_restoring_an_earlier_value_makes_a_new_version_production(
    auth_client, agent, production
):
    version, _ = _restore_earlier_value(
        auth_client, agent, production, with_follower=False
    )

    assert version.status == "active"


def test_restoring_an_earlier_value_moves_the_followers_to_it(
    auth_client, agent, production
):
    version, following = _restore_earlier_value(
        auth_client, agent, production, with_follower=True
    )

    following.refresh_from_db()
    assert version.status == "active"
    assert following.agent_version_id == version.id


def test_a_follower_still_validating_stays_when_production_rolls_back(
    auth_client, agent, production
):
    from simulate.services.harness_agent_versions import promote_to_production
    from simulate.services.harness_versioning import validation

    _store_reading(production)
    following = _following(_completed(_environment(agent, 1), production))
    waiting = []

    def validating(caller, locked, version, **move):
        waiting.append(validation.agent_move(caller, locked, version, **move))
        return object()

    with patch.object(validation, "gate_agent_move", side_effect=validating):
        body = _values_production(auth_client, agent, "pg://b")
    following.refresh_from_db()
    assert following.agent_version_id == production.id
    assert len(waiting) == 1
    # Production goes back by hand while the follower's move still validates.
    with patch(NUDGE):
        promote_to_production(AgentVersion.objects.get(id=production.id))

    outcome = validation.complete_move(
        following,
        waiting[0],
        pair=(following.environment_version_id, following.suite_version_id),
    )

    following.refresh_from_db()
    assert outcome == "superseded"
    assert following.agent_version_id == production.id
    assert AgentVersion.objects.get(id=body["version"]["id"]).status == "archived"


def test_a_code_change_still_waits_to_be_made_production(
    auth_client, agent, production
):
    from simulate.services.harness_agent_changes import HeadResult

    _store_reading(production)
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        body = _change(auth_client, agent, kind="sync").json()
    version = AgentVersion.objects.get(id=body["version"]["id"])
    _store_reading(version)
    _passed(version.id)

    version.refresh_from_db()
    production.refresh_from_db()
    assert version.status == "draft"
    assert production.status == "active"


def test_a_values_change_on_an_old_production_is_only_offered(
    auth_client, agent, production
):
    _store_reading(production)
    body = _set(auth_client, agent, secret_values={"A": "1"})
    # Production moved meanwhile, to another version made from the same one.
    other = _set(auth_client, agent, secret_values={"Z": "9"})
    _passed(other["version"]["id"])

    _passed(body["version"]["id"])

    assert AgentVersion.objects.get(id=body["version"]["id"]).status != "active"
    assert AgentVersion.objects.get(id=other["version"]["id"]).status == "active"


# --- the gate at each entry point ------------------------------------------------------


def test_a_build_with_a_value_the_environment_makes_is_refused_before_any_job(
    auth_client, agent, production, workspace
):
    from simulate.tests.test_harness_provider import _v1_payload

    _runtime(production, credential_names=["AGENT_API_TOKEN", "DB_URL"])
    payload = _v1_payload()
    # A text agent's build: LiveKit names would make it a LiveKit one.
    payload["agent"]["secret_refs"] = {}
    payload["metadata"] = {"agent_definition_id": str(agent.id)}
    before = HostedHarnessJob.no_workspace_objects.count()

    with (
        patch(CONTRACT, return_value=LOCAL_AUTH),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch("simulate.services.harness_usage.require_harness_run_usage") as usage,
    ):
        response = auth_client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="values-gate-build",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 422, response.content
    assert response.json()["error"] == "value_made_by_environment"
    assert HostedHarnessJob.no_workspace_objects.count() == before
    start.assert_not_called()
    usage.assert_not_called()


def _build_with(auth_client, agent, workspace, key, *, source=None, **body):
    from simulate.tests.test_harness_provider import _v1_payload

    payload = _v1_payload()
    # A text agent's build: LiveKit names would make it a LiveKit one.
    payload["agent"]["secret_refs"] = {}
    payload["metadata"] = {"agent_definition_id": str(agent.id)}
    payload["source"] = {**payload["source"], **(source or {})}
    payload.update(body)
    with (
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch("simulate.services.harness_usage.require_harness_run_usage") as usage,
    ):
        response = auth_client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    return response, start, usage


@pytest.mark.parametrize("brought", ["nothing", "source", "request", "complete"])
def test_a_build_goes_ahead_whatever_required_value_is_missing(
    auth_client, agent, production, workspace, brought
):
    _runtime(
        production,
        credential_names=["DB_URL"],
        required_variable_names=["DB_URL" if brought == "complete" else "OPENAI_KEY"],
    )
    body = {
        "source": {"source": {"environment_values": {"OPENAI_KEY": "k"}}},
        "request": {"credential_values": {"OPENAI_KEY": "k"}},
    }.get(brought, {})

    response, _, usage = _build_with(
        auth_client, agent, workspace, f"values-{brought}", **body
    )

    assert "required_values_missing" not in response.content.decode()
    # Past the gate, the next thing a build asks is whether it may spend.
    usage.assert_called_once()


def _read_as(version, needs):
    """The document a reading stores for an agent: a browser agent is saved as a
    chat agent whose contract needs a browser."""
    from simulate.services.agent_setup import store_agent
    from simulate.tests.test_agent_setup_service import source_agent

    contract = {"modality": "chat", "environment_needs": needs}
    assert store_agent(
        agent_version_id=version.id,
        agent=source_agent(extension={"contract": contract}),
        sdk_version="0.2.3",
    )


@pytest.mark.parametrize("needs", [["browser"], []])
def test_a_build_of_a_browser_agent_is_refused_before_any_job(
    auth_client, agent, production, workspace, needs
):
    _read_as(production, needs)
    before = HostedHarnessJob.no_workspace_objects.count()

    response, start, usage = _build_with(
        auth_client, agent, workspace, f"browser-{len(needs)}"
    )

    if not needs:
        usage.assert_called_once()
        return
    assert response.status_code == 409, response.content
    body = response.json()
    assert body["error"] == "agent_type_unsupported"
    assert "browser sandbox" in body["message"].lower()
    assert body["environment_needs"] == ["browser"]
    assert HostedHarnessJob.no_workspace_objects.count() == before
    start.assert_not_called()
    usage.assert_not_called()


def test_the_browser_gate_lets_through_what_it_cannot_judge(agent, production):
    browser_gate(None, payload=None)
    # Not read yet, then read with a contract that needs no browser.
    browser_gate(_side_row(production.id), payload=None)
    _read_as(production, ["network"])
    browser_gate(_side_row(production.id), payload=None)


_BROWSER_RUNTIME_PAYLOADS = [
    pytest.param(
        {
            "metadata": {
                "surface_works_by": "page",
                "browser_viewport": {"width": 1280, "height": 800},
                "browser_local_world": True,
                "browser_read_only_writes": True,
            }
        },
        id="page-local-world",
    ),
    pytest.param(
        {
            "browser": {"allowed_sites": ["shop.example.com"]},
            "metadata": {"surface_works_by": "page", "browser_local_world": False},
        },
        id="page-allowed-sites",
    ),
    pytest.param(
        {
            "metadata": {
                "surface_works_by": "screen",
                "desktop_environment": {"width": 1280, "height": 800},
                "browser_local_world": False,
            }
        },
        id="screen-desktop-only",
    ),
]


@pytest.mark.parametrize("surface_patch", _BROWSER_RUNTIME_PAYLOADS)
def test_a_build_of_a_browser_agent_with_browser_sandbox_passes_gate(
    auth_client, agent, production, workspace, surface_patch
):
    from simulate.tests.test_harness_provider import _v1_payload

    _read_as(production, ["browser"])
    payload = _v1_payload()
    payload["agent"]["secret_refs"] = {}
    payload["artifacts"] = {"level": "traces-and-recordings"}
    payload["metadata"] = {
        "agent_definition_id": str(agent.id),
        **surface_patch.get("metadata", {}),
    }
    if "browser" in surface_patch:
        payload["browser"] = surface_patch["browser"]

    with (
        patch(
            "simulate.services.agent_contracts.stored_version_contract",
            return_value={"modality": "chat", "environment_needs": ["browser"]},
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        patch("simulate.services.harness_usage.require_harness_run_usage") as usage,
    ):
        response = auth_client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"browser-sandbox-{uuid.uuid4().hex}",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    body = response.content.decode()
    assert "agent_type_unsupported" not in body, body
    assert "browser_environment_required" not in body, body
    # Past both browser gates, the next thing a build asks is whether it may spend.
    usage.assert_called_once()


def test_browser_gate_detects_how_it_runs_and_case_insensitive_browser_need(
    agent, production
):
    from simulate.services.agent_setup import store_agent
    from simulate.tests.test_agent_setup_service import source_agent

    contract = {
        "modality": "chat",
        "how_it_runs": {"environment_needs": ["Browser"]},
    }
    assert store_agent(
        agent_version_id=production.id,
        agent=source_agent(extension={"contract": contract}),
        sdk_version="0.2.3",
    )
    with pytest.raises(HostedHarnessError) as refused:
        browser_gate(_side_row(production.id), payload={"metadata": {}})
    assert (refused.value.code, refused.value.status_code) == (
        "agent_type_unsupported",
        409,
    )
    browser_gate(
        _side_row(production.id),
        payload={"metadata": {"browser_local_world": True}},
    )


def _job_of(organization, workspace, version, state, *, surface_patch=None):
    from simulate.services.hosted_harness import create_hosted_job
    from simulate.tests.test_harness_provider import _v1_payload

    payload = _v1_payload(scenario_count=3)
    if surface_patch:
        payload = {
            **payload,
            **{k: v for k, v in surface_patch.items() if k != "metadata"},
            "metadata": {
                **(payload.get("metadata") or {}),
                **(surface_patch.get("metadata") or {}),
            },
        }
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=state,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        agent_version=version
    )
    job.refresh_from_db()
    return job


@pytest.mark.parametrize("surface_patch", _BROWSER_RUNTIME_PAYLOADS)
def test_approving_the_design_of_a_browser_agent_with_sandbox_starts_build(
    user, organization, workspace, production, surface_patch
):
    from types import SimpleNamespace

    from simulate.services.harness_design_review import (
        approve,
        create_design_review,
        review_revision,
        stored_review,
    )
    from simulate.tests.test_harness_design_review import CONTRACT

    job = _job_of(
        organization,
        workspace,
        production,
        HostedHarnessJob.State.RECEIVED,
        surface_patch=surface_patch,
    )
    create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    _read_as(production, ["browser"])
    revision = review_revision(stored_review(job))

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        approve(job, user=user, base_url="https://x.test", revision=revision)

    job.refresh_from_db()
    start.assert_called_once()
    assert job.state == HostedHarnessJob.State.QUEUED


def test_approving_browser_agent_in_page_mode_without_local_world_or_sites_is_refused(
    user, organization, workspace, production
):
    from types import SimpleNamespace

    from simulate.services.harness_design_review import (
        AWAITING_APPROVAL,
        approve,
        create_design_review,
        review_revision,
        stored_review,
    )
    from simulate.tests.test_harness_design_review import CONTRACT

    job = _job_of(
        organization,
        workspace,
        production,
        HostedHarnessJob.State.RECEIVED,
        surface_patch={
            "metadata": {
                "surface_works_by": "page",
                "browser_local_world": False,
            }
        },
    )
    create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    _read_as(production, ["browser"])
    revision = review_revision(stored_review(job))

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        pytest.raises(HostedHarnessError) as refused,
    ):
        approve(job, user=user, base_url="https://x.test", revision=revision)

    assert (refused.value.code, refused.value.status_code) == (
        "agent_type_unsupported",
        409,
    )
    start.assert_not_called()
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert stored_review(job)["status"] == AWAITING_APPROVAL


@pytest.mark.parametrize("surface_patch", _BROWSER_RUNTIME_PAYLOADS)
def test_retrying_a_failed_build_of_a_browser_agent_with_sandbox_starts_build(
    user, organization, workspace, production, surface_patch
):
    from django.utils import timezone

    from simulate.services.harness_build_retry import retry_failed_build

    job = _job_of(
        organization,
        workspace,
        production,
        HostedHarnessJob.State.FAILED,
        surface_patch=surface_patch,
    )
    job.current_stage = "failed"
    job.terminal_at = timezone.now()
    job.failure = {"domain": "agent", "code": "agent_type_unsupported"}
    job.save()
    _read_as(production, ["browser"])

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        retry_failed_build(job, user=user, base_url="https://x.test")

    job.refresh_from_db()
    start.assert_called_once()
    assert job.state == HostedHarnessJob.State.QUEUED


@pytest.mark.parametrize(
    "surface_patch,should_allow",
    [
        (None, False),
        (
            {"metadata": {"surface_works_by": "page", "browser_local_world": True}},
            True,
        ),
    ],
)
def test_resuming_a_browser_agent_build_respects_browser_sandbox(
    user, organization, workspace, production, surface_patch, should_allow
):
    from simulate.services.harness_build_retry import resume_build_with_inputs

    job = _job_of(
        organization,
        workspace,
        production,
        HostedHarnessJob.State.FAILED,
        surface_patch=surface_patch,
    )
    _read_as(production, ["browser"])

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch("simulate.services.harness_build_retry.fail_stale_reading") as fail_stale,
        patch("simulate.services.harness_build_retry._require_retryable_job"),
        patch("simulate.services.harness_build_retry._refuse_while_workflow_exits"),
        patch(
            "simulate.services.harness_build_inputs.validate_build_inputs",
            side_effect=RuntimeError("reached-input-validation"),
        ),
    ):
        if should_allow:
            with pytest.raises(RuntimeError, match="reached-input-validation"):
                resume_build_with_inputs(
                    job,
                    inputs={},
                    user=user,
                    base_url="https://x.test",
                )
            fail_stale.assert_called_once()
        else:
            with pytest.raises(HostedHarnessError) as refused:
                resume_build_with_inputs(
                    job,
                    inputs={},
                    user=user,
                    base_url="https://x.test",
                )
            assert (refused.value.code, refused.value.status_code) == (
                "agent_type_unsupported",
                409,
            )
            fail_stale.assert_not_called()


@pytest.mark.parametrize("needs", [["browser"], []])
def test_approving_the_design_of_a_browser_agent_starts_no_build(
    user, organization, workspace, production, needs
):
    from types import SimpleNamespace

    from simulate.services.harness_design_review import (
        AWAITING_APPROVAL,
        approve,
        create_design_review,
        review_revision,
        stored_review,
    )
    from simulate.tests.test_harness_design_review import CONTRACT

    job = _job_of(organization, workspace, production, HostedHarnessJob.State.RECEIVED)
    create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    # Read after the build was created, as a design reading stores it.
    _read_as(production, needs)
    revision = review_revision(stored_review(job))

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        if needs:
            with pytest.raises(HostedHarnessError) as refused:
                approve(job, user=user, base_url="https://x.test", revision=revision)
        else:
            approve(job, user=user, base_url="https://x.test", revision=revision)

    job.refresh_from_db()
    if not needs:
        start.assert_called_once()
        assert job.state == HostedHarnessJob.State.QUEUED
        return
    assert (refused.value.code, refused.value.status_code) == (
        "agent_type_unsupported",
        409,
    )
    start.assert_not_called()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert stored_review(job)["status"] == AWAITING_APPROVAL


@pytest.mark.parametrize("needs", [["browser"], []])
def test_retrying_a_failed_build_of_a_browser_agent_starts_no_build(
    user, organization, workspace, production, needs
):
    from django.utils import timezone

    from simulate.services.harness_build_retry import retry_failed_build

    job = _job_of(organization, workspace, production, HostedHarnessJob.State.FAILED)
    job.current_stage = "failed"
    job.terminal_at = timezone.now()
    job.failure = {"domain": "agent", "code": "agent_type_unsupported"}
    job.save()
    _read_as(production, needs)

    with (
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        if needs:
            with pytest.raises(HostedHarnessError) as refused:
                retry_failed_build(job, user=user, base_url="https://x.test")
        else:
            retry_failed_build(job, user=user, base_url="https://x.test")

    job.refresh_from_db()
    if not needs:
        start.assert_called_once()
        assert job.state == HostedHarnessJob.State.QUEUED
        return
    assert (refused.value.code, refused.value.status_code) == (
        "agent_type_unsupported",
        409,
    )
    start.assert_not_called()
    assert job.state == HostedHarnessJob.State.FAILED


def test_a_run_with_a_value_the_environment_makes_is_refused_and_reads_once(
    user, workspace, storage
):
    from simulate.services.hosted_harness import create_selected_harness_run
    from simulate.tests.test_harness_amend_archive import NAMES, _key
    from simulate.tests.test_harness_versioning_api import _versioned

    environment = _versioned(user, workspace, "values-gate-run", storage)
    # An environment from before versioning: its own references are the names its
    # runs carry, and one of them is the name the environment makes itself.
    payload = dict(environment.payload)
    refs = dict(payload["agent"]["secret_refs"])
    refs["AGENT_API_TOKEN"] = next(iter(refs.values()))
    payload["agent"] = {**payload["agent"], "secret_refs": refs}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    before = HostedHarnessJob.no_workspace_objects.count()

    with (
        patch(CONTRACT, return_value=LOCAL_AUTH) as contract,
        patch("simulate.services.hosted_harness._validate_unproved_pair") as validation,
        pytest.raises(HostedHarnessError) as caught,
    ):
        create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="values-gate-run",
        )

    assert caught.value.code == "value_made_by_environment"
    assert HostedHarnessJob.no_workspace_objects.count() == before
    # Read once, and refused before a validation could start.
    assert contract.call_count == 1
    validation.assert_not_called()


# --- the agent page's list of names ------------------------------------------------


def test_the_page_lists_names_never_values(auth_client, agent, production):
    body = _set(
        auth_client,
        agent,
        secret_values={"AGENT_API_TOKEN": "secret-one", "DB_URL": "secret-two"},
    )
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=body["version"]["id"]
    ).update(required_variable_names=["DB_URL", "KEY"])

    with patch(CONTRACT, return_value=LOCAL_AUTH):
        response = auth_client.get(
            f"{AGENTS}{agent.id}/versions/{body['version']['id']}/values/"
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert "secret-" not in response.content.decode()
    assert response.json() == {
        "names": [
            {
                "name": "AGENT_API_TOKEN",
                "required": False,
                "made_by_environment": True,
                "provider_key": False,
            },
            {
                "name": "DB_URL",
                "required": True,
                "made_by_environment": False,
                "provider_key": False,
            },
        ],
        "missing_required_names": ["KEY"],
        "required_choices": [],
        "missing_required_choices": [],
        "made_by_environment": ["AGENT_API_TOKEN", "agent_api_token"],
    }


def test_an_unknown_version_is_not_found(auth_client, agent, production):
    response = auth_client.get(
        f"{AGENTS}{agent.id}/versions/00000000-0000-0000-0000-000000000000/values/"
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_another_agents_version_is_not_found_through_this_one(
    auth_client, organization, workspace, agent, production
):
    other = AgentDefinition.objects.create(
        agent_name="billing",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    theirs = _connect(other)
    with patch(NUDGE):
        _preflight(theirs)
    HarnessAgentVersionRuntime.objects.filter(agent_version=theirs).update(
        credential_names=["THEIR_SECRET_NAME"]
    )
    own = auth_client.get(f"{AGENTS}{other.id}/versions/{theirs.id}/values/")
    assert "THEIR_SECRET_NAME" in own.content.decode()

    response = auth_client.get(f"{AGENTS}{agent.id}/versions/{theirs.id}/values/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "THEIR_SECRET_NAME" not in response.content.decode()


def test_an_agent_of_another_workspace_is_not_found_and_shows_nothing(
    auth_client, organization, user, agent, production
):
    from accounts.models.workspace import Workspace

    HarnessAgentVersionRuntime.objects.filter(agent_version=production).update(
        credential_names=["ELSEWHERE_NAME"]
    )
    url = f"{AGENTS}{agent.id}/versions/{production.id}/values/"
    assert "ELSEWHERE_NAME" in auth_client.get(url).content.decode()
    elsewhere = Workspace.objects.create(
        name=f"ws-{uuid.uuid4().hex[:6]}", organization=organization, created_by=user
    )
    AgentDefinition.objects.filter(id=agent.id).update(workspace=elsewhere)

    response = auth_client.get(url)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "ELSEWHERE_NAME" not in response.content.decode()


# --- names any one of which will do -------------------------------------------------

CHOICE = ["ALPHA_TOKEN", "BETA_TOKEN"]


def test_a_choice_none_of_whose_names_is_held_is_missing(agent, production):
    runtime = _runtime(
        production, credential_names=["DB_URL"], required_variable_choices=[CHOICE]
    )

    assert missing_required_choices(runtime) == [CHOICE]


def test_one_name_of_a_choice_meets_it(agent, production):
    runtime = _runtime(
        production,
        credential_names=["BETA_TOKEN"],
        required_variable_choices=[CHOICE],
    )

    assert missing_required_choices(runtime) == []


def test_a_version_with_no_choices_misses_none(agent, production):
    assert missing_required_choices(_runtime(production, credential_names=[])) == []


def test_the_page_lists_the_choices_and_the_missing_ones(
    auth_client, agent, production
):
    body = _set(auth_client, agent, secret_values={"DB_URL": "secret-two"})
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=body["version"]["id"]
    ).update(required_variable_choices=[CHOICE, ["SOLO_KEY"]])

    response = auth_client.get(
        f"{AGENTS}{agent.id}/versions/{body['version']['id']}/values/"
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["required_choices"] == [CHOICE]
    assert response.json()["missing_required_choices"] == [CHOICE]


def test_removing_the_last_name_of_a_choice_names_the_choice(
    auth_client, agent, production
):
    first = _set(auth_client, agent, secret_values={"BETA_TOKEN": "beta"})
    _passed(first["version"]["id"])
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=first["version"]["id"]
    ).update(required_variable_choices=[CHOICE])

    kept = _set(auth_client, agent, secret_values={"ALPHA_TOKEN": "alpha"})
    assert kept["missing_required_choices"] == []

    second = _set(auth_client, agent, remove_names=["ALPHA_TOKEN", "BETA_TOKEN"])

    assert second["missing_required_choices"] == [CHOICE]


def test_a_new_version_keeps_its_parents_choices(auth_client, agent, production):
    first = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=first["version"]["id"]
    ).update(required_variable_choices=[CHOICE])
    _passed(first["version"]["id"])

    second = _set(auth_client, agent, secret_values={"OTHER": "o"})

    assert HarnessAgentVersionRuntime.objects.get(
        agent_version_id=second["version"]["id"]
    ).required_variable_choices == [CHOICE]


def test_a_choice_a_required_name_covers_is_neither_listed_nor_missing(
    auth_client, agent, production
):
    body = _set(auth_client, agent, secret_values={"DB_URL": "pg://x"})
    HarnessAgentVersionRuntime.objects.filter(
        agent_version_id=body["version"]["id"]
    ).update(required_variable_names=["BETA_TOKEN"], required_variable_choices=[CHOICE])

    response = auth_client.get(
        f"{AGENTS}{agent.id}/versions/{body['version']['id']}/values/"
    )

    assert response.json()["required_choices"] == []
    assert response.json()["missing_required_choices"] == []
    assert response.json()["missing_required_names"] == ["BETA_TOKEN"]
