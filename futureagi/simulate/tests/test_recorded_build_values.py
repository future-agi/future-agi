"""A side row a build recorded yields its values only to the build the server made
from it: every other job, copy and reader gets none, at the one read of a version's
values, and with the switch off not even that build does."""

import ast
import asyncio
import copy
import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from rest_framework import status
from temporalio.exceptions import ApplicationError

from agentcc.services.credential_manager import mask_key
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.serializers.harness_job import CONNECTOR_ALIASES
from simulate.services import harness_agent_changes as agent_changes
from simulate.services.agent_definition import is_masked
from simulate.services.agent_versions import production_version
from simulate.services.harness_agent_versions import (
    RECORDED_AT_BUILD,
    change_credentials,
    connected_agent,
    create_agent_version,
    make_production,
    pinned_credential_values,
    record_version_at_build,
    recorded_build_digest,
    recorded_values_withheld,
    reused_agent_runtime,
    reused_agent_version,
    values_row,
    version_build_refusal,
    version_credential_names,
    version_values_for,
)
from simulate.services.harness_provider import _rerun_credentials_agent
from simulate.services.harness_versioning import nudges
from simulate.services.harness_versioning.backfill import effective_runtime
from simulate.services.harness_versioning.rebuild import wanted_agent_version
from simulate.services.harness_versioning.validation import can_validate
from simulate.services.harness_versioning.versions import pins_runs, record_authoring
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    load_ids,
    pin_ids,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    PlatformSecretResolver,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding_writer import plan_write, writer_source
from simulate.temporal.activities import hosted_harness_gateway as activities
from simulate.temporal.types.hosted_harness_gateway import HostedHarnessGatewayInput
from simulate.tests.harness_validation import settle_validations
from simulate.tests.test_build_from_agent import (
    FRESH_KEYS,
    KINDS,
    NUDGE,
    RUN_CHECK,
    SUPERSEDED_MESSAGE,
    _metadata,
    _model_version,
    _naming,
    _older_version,
    _owned_by,
    _passed_row,
    _preflight_of,
    _rows,
    _side_of,
)
from simulate.tests.test_build_from_agent import (
    hosted as hosted,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    PREFLIGHT_URL,
    _body,
    _job,
    _post,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_provision import _complete, _provision, _run
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

Trigger = HarnessAgentVersionRuntime.Trigger
Statuses = AgentVersion.StatusChoices
KEY = "val-vapi-1"
NAMES = KINDS["vapi"]["names"]
GITHUB = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "visibility": "public",
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_RECORD_VERSION_AT_BUILD = True


def _recorded_build(client, user, workspace):
    """An older Vapi version and the build that recorded it, as the server made it."""
    version = _model_version(user, workspace, "vapi")
    built = _job(_post(client, workspace, _naming(version)))
    return version, built


def _switched(settings, switch):
    settings.HARNESS_RECORD_VERSION_AT_BUILD = switch == "on"


def _reaching(job):
    """What the launch's resolver hands the job's sandbox; a refusal hands nothing."""
    try:
        return PlatformSecretResolver().resolve(job)
    except HostedHarnessError as refused:
        assert refused.code == "credential_unavailable", refused.code
        return {}


def _copied(built, *, idempotency_key=None, **changes):
    """A new job made from the recorded build's payload, as every job made from
    another one is: through ``create_hosted_job``."""
    payload = copy.deepcopy(built.payload)
    for name in ("job_id", "run_id"):
        payload.pop(name, None)
    for name, value in changes.items():
        payload[name] = value
    job, created = create_hosted_job(
        built.organization,
        payload,
        idempotency_key=idempotency_key or f"copy-{uuid.uuid4().hex}",
        workspace=built.workspace,
    )
    assert created
    return job


def _no_value_of_the_version(job):
    assert pinned_credential_values(job) == {}
    assert KEY not in _reaching(job).values()


# --- (i) at the resolver: only the build made from the record reads its values ----


@pytest.mark.parametrize("switch", ["on", "off"])
def test_the_build_made_from_the_record_alone_reads_its_values(
    client, settings, user, workspace, gates, switch
):
    version, built = _recorded_build(client, user, workspace)
    _switched(settings, switch)

    assert built.recorded_build_runtime_id == _side_of(version).id
    assert built.recorded_build_digest == recorded_build_digest(built.payload)
    assert built.payload["source"]["kind"] == "provider"
    expected = {"VAPI_API_KEY": KEY} if switch == "on" else {}
    assert pinned_credential_values(built) == expected
    assert _reaching(built) == expected


def _shaped(built, shape):
    """A job naming the recorded version that the server did not build from the row."""
    payload = copy.deepcopy(built.payload)
    agent = payload["agent"]
    if shape == "github":
        payload["source"] = dict(GITHUB)
    elif shape == "archive":
        payload["source"] = {
            "kind": "archive",
            "archive_artifact_id": str(uuid.uuid4()),
            "visibility": "public",
        }
    elif shape == "explicit_connector":
        agent["config"] = {**(agent.get("config") or {}), "assistant_id": "asst-x"}
    else:
        agent.update(connector="auto", config={})
        payload["metadata"].pop("agent_version_id", None)
    return _copied(
        built, source=payload["source"], agent=agent, metadata=payload["metadata"]
    )


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("stamped", [False, True], ids=["unmarked", "marked"])
@pytest.mark.parametrize(
    "shape", ["github", "archive", "explicit_connector", "definition_only"]
)
def test_a_job_of_another_shape_reads_no_value_of_a_recorded_row(
    client, settings, user, workspace, gates, shape, stamped, switch
):
    version, built = _recorded_build(client, user, workspace)
    job = _shaped(built, shape)
    fields = {"agent_version_id": version.id}
    if stamped:
        # The worst case: the job even carries the recorded build's own column.
        fields.update(
            recorded_build_runtime_id=built.recorded_build_runtime_id,
            recorded_build_digest=built.recorded_build_digest,
        )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(**fields)
    job.refresh_from_db()
    _switched(settings, switch)

    assert job.agent_version_id == version.id
    _no_value_of_the_version(job)


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("made_as", ["clone", "rerun", "child_run"])
def test_a_copy_of_the_recorded_build_carries_no_provenance_and_reads_none(
    client, settings, user, workspace, gates, made_as, switch
):
    version, built = _recorded_build(client, user, workspace)
    metadata = dict(built.payload.get("metadata") or {})
    if made_as != "clone":
        metadata.update(environment_job_id=str(built.id), simulation_only=True)
    if made_as == "rerun":
        metadata["rerun_of"] = str(built.id)
    job = _copied(built, metadata=metadata)
    # A run is linked to its environment and pinned to its version after it is made.
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        agent_version_id=version.id,
        environment_id=built.id if made_as != "clone" else None,
    )
    job.refresh_from_db()
    _switched(settings, switch)

    assert job.recorded_build_runtime_id is None
    assert job.recorded_build_digest is None
    # The same agent settings: only the column decides.
    assert recorded_build_digest(job.payload) == built.recorded_build_digest
    _no_value_of_the_version(job)


def test_a_copy_made_with_the_build_marked_in_its_payload_is_still_unmarked(
    client, user, workspace, gates
):
    version, built = _recorded_build(client, user, workspace)

    job = _copied(
        built,
        recorded_build_runtime=str(built.recorded_build_runtime_id),
        recorded_build_runtime_id=str(built.recorded_build_runtime_id),
        recorded_build_digest=built.recorded_build_digest,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        agent_version_id=version.id
    )
    job.refresh_from_db()

    assert job.recorded_build_runtime_id is None
    _no_value_of_the_version(job)


@pytest.mark.parametrize("change", ["none", "settings", "switch_off"])
def test_the_recorded_build_masks_its_own_key_and_no_other_environment_reads_it(
    client, settings, user, workspace, gates, change
):
    from simulate.services.harness_versioning.nudges import (
        _agent_secrets,
        redact_with_agent_values,
    )

    version, built = _recorded_build(client, user, workspace)
    if change == "settings":
        payload = copy.deepcopy(built.payload)
        agent = payload["agent"]
        agent["config"] = {**(agent.get("config") or {}), "assistant_id": "asst-x"}
        HostedHarnessJob.no_workspace_objects.filter(id=built.id).update(
            payload=payload
        )
        built.refresh_from_db()
    elif change == "switch_off":
        _switched(settings, "off")
    other = _copied(built)

    def masked(environment):
        secret_values = _agent_secrets(environment, [version.id])
        return {one for held in secret_values.values() for one in held}

    # The build's sandbox held the key, so its texts are masked of it whatever
    # changed since; a value read to mask stays in memory.
    assert KEY in masked(built)
    text = f"VAPI_API_KEY={KEY}"
    assert KEY not in redact_with_agent_values(built, [text], [version.id])[0]
    # An environment the server did not build from the row never held it.
    assert KEY not in masked(other)
    # Masking lends the key to no reader: the build itself reads it only as before.
    expected = {"VAPI_API_KEY": KEY} if change == "none" else {}
    assert pinned_credential_values(built) == expected


@pytest.mark.parametrize(
    ("edit", "reads"),
    [
        ("config", False),
        ("connector", False),
        ("mode", False),
        ("call_direction", False),
        # Not an agent setting: the build still reads its values.
        ("metadata", True),
    ],
)
def test_the_recorded_build_reads_none_once_its_agent_settings_change(
    client, user, workspace, gates, edit, reads
):
    version, built = _recorded_build(client, user, workspace)
    payload = copy.deepcopy(built.payload)
    agent = payload["agent"]
    if edit == "config":
        agent["config"] = {**(agent.get("config") or {}), "assistant_id": "asst-x"}
    elif edit == "metadata":
        payload["metadata"]["name"] = "renamed"
    else:
        agent[edit] = f"{agent.get(edit)}-edited"
    HostedHarnessJob.no_workspace_objects.filter(id=built.id).update(payload=payload)
    built.refresh_from_db()

    assert built.recorded_build_runtime_id == _side_of(version).id
    if reads:
        assert _reaching(built) == {"VAPI_API_KEY": KEY}
    else:
        _no_value_of_the_version(built)


@pytest.mark.parametrize("change", ["removed", "false", "other_row"])
def test_the_recorded_build_reads_none_once_its_row_is_not_the_one_marked(
    client, user, workspace, gates, change
):
    version, built = _recorded_build(client, user, workspace)
    runtime = _side_of(version)
    if change == "other_row":
        # Marked as the build of another recorded row.
        other = _passed_row(_model_version(user, workspace, "vapi"))
        HostedHarnessJob.no_workspace_objects.filter(id=built.id).update(
            recorded_build_runtime_id=other.id
        )
    else:
        stored = dict(runtime.agent_payload)
        if change == "removed":
            stored.pop(RECORDED_AT_BUILD)
        else:
            stored[RECORDED_AT_BUILD] = False
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload=stored
        )
    built.refresh_from_db()

    _no_value_of_the_version(built)


@pytest.mark.parametrize("build", ["recorded", "connected"])
def test_the_provenance_cannot_be_set_at_the_top_of_the_request(
    client, user, workspace, gates, hosted, build
):
    decoy = _passed_row(_model_version(user, workspace, "vapi"))
    version = _model_version(user, workspace, "vapi") if build == "recorded" else hosted
    body = _naming(version)
    body.update(
        recorded_build_runtime=str(decoy.id),
        recorded_build_runtime_id=str(decoy.id),
        recorded_build_digest="sha256:" + "0" * 64,
    )

    response = _post(client, workspace, body)

    # The create view rejects fields it does not know.
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not HostedHarnessJob.no_workspace_objects.exists()


@pytest.mark.parametrize("build", ["recorded", "connected"])
def test_the_provenance_cannot_be_set_through_the_metadata(
    client, user, workspace, gates, hosted, build
):
    decoy = _passed_row(_model_version(user, workspace, "vapi"))
    version = _model_version(user, workspace, "vapi") if build == "recorded" else hosted
    body = _naming(version)
    forged = "sha256:" + "0" * 64
    provenance = {
        "recorded_build_runtime": str(decoy.id),
        "recorded_build_runtime_id": str(decoy.id),
        "recorded_build_digest": forged,
    }
    # The metadata keeps them in the payload; they never reach the columns.
    body["metadata"] = {**body["metadata"], **provenance}

    response = _post(client, workspace, body)

    job = _job(response)
    for name, value in provenance.items():
        assert job.payload["metadata"][name] == value
    assert job.recorded_build_runtime_id != decoy.id
    if build == "recorded":
        # Set by the server, from the row it recorded and the settings it built.
        assert job.recorded_build_runtime_id == _side_of(version).id
        assert job.recorded_build_digest == recorded_build_digest(job.payload)
        # The resolver reads the columns: the copies in the metadata change nothing.
        assert _reaching(job) == {"VAPI_API_KEY": KEY}
    else:
        assert job.recorded_build_runtime_id is None
        assert job.recorded_build_digest is None
    assert job.recorded_build_digest != forged


# --- the bind: a build of another shape is told so, and gets no key name ----------


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize(
    "shape", ["github", "archive", "explicit_connector", "definition_only"]
)
def test_a_build_of_another_shape_naming_a_recorded_version_gets_no_key(
    client, settings, user, workspace, gates, shape, switch
):
    version, built = _recorded_build(client, user, workspace)
    _switched(settings, switch)
    provider = {"kind": "provider", "visibility": "public"}
    if shape == "github":
        body = _body(source=dict(GITHUB), metadata=_metadata(version))
    elif shape == "archive":
        # An upload naming the version, as the create form sends one.
        archive = {"kind": "archive", "archive_artifact_id": str(uuid.uuid4())}
        body = _body(source=archive, metadata=_metadata(version))
    elif shape == "explicit_connector":
        # A body that passes validation: a connected Vapi assistant with its own key.
        body = _body(
            "vapi",
            mode="connect_only",
            config={"assistant_id": "asst-1"},
            values={"VAPI_API_KEY": "val-other"},
            source=provider,
            metadata=_metadata(version),
        )
    else:
        body = _body(
            source=provider,
            metadata={"agent_definition_id": str(version.agent_definition_id)},
        )

    response = _post(client, workspace, body)

    others = HostedHarnessJob.no_workspace_objects.exclude(id=built.id)
    if shape == "definition_only":
        # Names no version and no connector: refused before any bind runs.
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not others.exists()
        return
    # The named version's agent is bound and refuses a row a build recorded, as an
    # unchecked version while recording is on and as an unowned one while it is off.
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["error"] == "version_not_buildable", response.content
    reason = "unchecked" if switch == "on" else "unowned"
    assert response.json()["reason"] == reason, response.content
    # The creation is one transaction: refused at the bind, it leaves no job that
    # could carry a key name of the version or read its key.
    assert not others.exists()
    assert HostedHarnessJob.no_workspace_objects.count() == 1


def _needed_keys(version, connector):
    """The names ``connector`` needs that ``version``'s row holds, sorted."""
    held = set(version_credential_names(_side_of(version)))
    return sorted(set(CONNECTOR_ALIASES.get(connector, ())) & held)


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("kind", ["vapi", "retell", "livekit_bridge", "phone"])
def test_a_reused_agent_needing_keys_a_recorded_row_holds_is_refused_at_the_bind(
    client, settings, user, workspace, gates, kind, switch
):
    from simulate.services.harness_agent_versions import _bind_connected_agent

    version = _model_version(user, workspace, kind)
    built = _job(_post(client, workspace, _naming(version)))
    assert built.recorded_build_runtime_id == _side_of(version).id
    needed = _needed_keys(version, KINDS[kind]["connector"])
    # A Vapi, Retell or LiveKit row holds its connector's keys; a phone row none.
    assert bool(needed) == bool(KINDS[kind]["names"])
    _switched(settings, switch)
    job = _copied(built)
    job.refresh_from_db()
    before = (copy.deepcopy(job.payload), job.agent_version_id)

    # The bind a creation naming no agent reaches when its assistant is the agent's.
    def bind():
        return _bind_connected_agent(
            job, version.agent_definition, {"name": "reused"}, reused=True
        )

    if needed:
        # The row lends its keys only to the build made from it: refused, naming
        # the keys and never their values, and nothing is written to the job.
        with pytest.raises(HostedHarnessError) as refused:
            bind()
        assert refused.value.code == "provider_credentials_missing"
        assert refused.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert refused.value.details == {"names": needed}
        assert all(name in refused.value.message for name in needed)
        row = KINDS[kind]["row"]
        for field in ("api_key", "api_secret"):
            if row.get(field):
                assert row[field] not in str(refused.value.as_dict())
        job.refresh_from_db()
        assert (job.payload, job.agent_version_id) == before
        assert job.recorded_build_runtime_id is None
        return
    # A phone agent needs no key of the row: bound as before, with no key name.
    bound = bind()
    job.refresh_from_db()
    assert bound.id == version.id
    assert job.agent_version_id == version.id
    assert (job.payload.get("agent") or {}).get("secret_refs") == {}
    assert job.recorded_build_runtime_id is None
    assert pinned_credential_values(job) == {}


# --- a build reusing an agent on its shared key, whose production row was recorded --

# The kinds a build reaches over HTTP on the agent's shared key. A build of an
# ordinary row (``..._no_build_recorded_is_not_refused``) runs on the version's own
# settings, whose LiveKit URL these tests do not pin, so it covers Vapi and Retell.
REUSED_KINDS = ["vapi", "retell", "livekit_bridge"]
LENT_KINDS = ["vapi", "retell"]


def _later_keys(kind):
    """Every key of ``kind``'s row, typed afresh."""
    return FRESH_KEYS.get(kind) or dict.fromkeys(
        sorted(KINDS[kind]["names"]), f"val-{kind}-2"
    )


def _reused_after_the_record(
    client, user, workspace, kind, *, recorded=True, owned=True
):
    """A version of ``kind`` a build recorded, its agent connected since by a later
    version that is not production yet: a build on the agent's assistant finds the
    agent and reuses it on the recorded version. With ``recorded`` False the row's
    marker is taken off, as for a row no build recorded; with ``owned`` False no
    later version is made, so the agent has no owner and is not found."""
    version = _model_version(user, workspace, kind)
    built = _job(_post(client, workspace, _naming(version)))
    runtime = _side_of(version)
    assert built.recorded_build_runtime_id == runtime.id
    later = None
    if owned:
        later = create_agent_version(
            version.agent_definition,
            parent=version,
            env=None,
            secret_values=_later_keys(kind),
            trigger=Trigger.CREDENTIALS,
            activate=False,
        )
    if not recorded:
        stored = dict(runtime.agent_payload)
        stored.pop(RECORDED_AT_BUILD)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload=stored
        )
    version.refresh_from_db()
    # The state the build starts from: the agent is connected (when ``owned``), so
    # it is found on its assistant, and its production is still the version a build
    # recorded.
    assert connected_agent(version.agent_definition_id) == owned
    assert version.status == Statuses.ACTIVE
    if later is not None:
        later.refresh_from_db()
        assert later.status != Statuses.ACTIVE
    return version


def _reusing(kind):
    """A build naming no agent, on the assistant (or LiveKit agent name and URL) of
    ``kind``'s agent and typing keys of its own, as the create form sends one."""
    if kind == "livekit_bridge":
        row = KINDS[kind]["row"]
        return _body(
            "livekit",
            mode="connect_only",
            config={
                "agent_name": row["agent_name"],
                "target_system_prompt": "You are the front desk.",
                "livekit_url": row["server_url"],
            },
            values={
                "LIVEKIT_API_KEY": "lk-key-typed",
                "LIVEKIT_API_SECRET": "lk-secret-typed",
            },
            source=None,
        )
    target = "assistant_id" if kind == "vapi" else "agent_id"
    return _body(
        KINDS[kind]["connector"],
        mode="connect_only",
        config={target: KINDS[kind]["agent"]["assistant_id"]},
        values=dict.fromkeys(KINDS[kind]["names"], f"val-{kind}-typed"),
        source=None,
    )


def _create_preflight(client, workspace, body):
    return client.post(
        PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )


@pytest.mark.parametrize("kind", REUSED_KINDS)
def test_a_build_reusing_an_agent_on_a_recorded_production_row_is_refused_up_front(
    client, user, workspace, gates, kind
):
    version = _reused_after_the_record(client, user, workspace, kind)
    needed = _needed_keys(version, KINDS[kind]["connector"])
    assert needed == sorted(KINDS[kind]["names"])
    jobs = HostedHarnessJob.no_workspace_objects.count()

    # The bind's own refusal answers the same 422, so the bind must never be
    # reached: the creation refuses before its transaction starts.
    with patch(
        "simulate.services.harness_agent_versions._bind_connected_agent",
        side_effect=AssertionError("the creation reached the bind"),
    ) as bind:
        response = _post(client, workspace, _reusing(kind))

    # The row lends its keys only to the build made from it, so this run could
    # never reach its target: refused, naming the keys, and no job is made.
    bind.assert_not_called()
    refused_with = response.status_code
    assert refused_with == status.HTTP_422_UNPROCESSABLE_ENTITY, response.content
    refusal = response.json()
    assert refusal["error"] == "provider_credentials_missing"
    assert refusal["names"] == needed
    assert "Agents page" in refusal["message"]
    assert HostedHarnessJob.no_workspace_objects.count() == jobs


@pytest.mark.parametrize("kind", REUSED_KINDS)
def test_the_create_preflight_of_that_build_is_not_ready_and_names_the_keys(
    client, user, workspace, gates, kind
):
    version = _reused_after_the_record(client, user, workspace, kind)

    response = _create_preflight(client, workspace, _reusing(kind))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["ready_to_submit"] is False
    assert body["state"] == "failed"
    [check] = [one for one in body["checks"] if one["id"] == "credentials"]
    assert check["status"] == "failed"
    assert check["label"] == "Provider key"
    assert check["missing"] == _needed_keys(version, KINDS[kind]["connector"])
    assert "Agents page" in check["detail"]


@pytest.mark.parametrize("kind", LENT_KINDS)
def test_a_build_reusing_an_agent_on_a_row_no_build_recorded_is_not_refused(
    client, user, workspace, gates, kind
):
    version = _reused_after_the_record(client, user, workspace, kind, recorded=False)

    preflight = _create_preflight(client, workspace, _reusing(kind))
    response = _post(client, workspace, _reusing(kind))

    # An ordinary row is lent to the agent's builds: no provider-key check fails,
    # and the build is made on the agent's version with the row's key name.
    assert preflight.status_code == status.HTTP_200_OK, preflight.content
    assert all(one["id"] != "credentials" for one in preflight.json()["checks"])
    assert response.json().get("error") != "provider_credentials_missing"
    job = _job(response)
    assert job.agent_version_id == version.id
    assert set(job.payload["agent"]["secret_refs"]) == KINDS[kind]["names"]


@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "names_version"])
@pytest.mark.parametrize("kind", REUSED_KINDS)
@pytest.mark.parametrize("owned", [True, False], ids=["owned", "unowned"])
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
def test_the_reused_lookup_answers_as_before_and_refuses_only_a_recorded_rows_keys(
    client, user, workspace, gates, recorded, owned, kind, named
):
    from simulate.services.harness_agent_versions import _shared_key, provider_agent

    version = _reused_after_the_record(
        client, user, workspace, kind, recorded=recorded, owned=owned
    )
    payload = _reusing(kind)
    if named:
        payload["metadata"] = {"agent_version_id": str(version.id)}
    organization_id = version.agent_definition.organization_id
    runtime = _side_of(version)
    # Only an agent with an owner is found on its key, and then on this version.
    found = provider_agent(
        organization_id, workspace.id, _shared_key(payload), lock=False
    )
    assert (found is not None) == owned
    if found is not None:
        assert found.id == version.agent_definition_id
    # The lookup's answer before it was split: the production row when it builds
    # from here, else None.
    before = (
        runtime
        if found is not None and version_build_refusal(found.id, runtime) is None
        else None
    )
    # Not empty: an owned agent's unrecorded row builds, a recorded one does not.
    assert (before is not None) == (owned and not recorded)

    answered = reused_agent_runtime(organization_id, workspace.id, payload)
    buildable, refusal = reused_agent_version(organization_id, workspace.id, payload)

    assert getattr(answered, "id", None) == getattr(before, "id", None)
    assert getattr(buildable, "id", None) == getattr(before, "id", None)
    needed = _needed_keys(version, KINDS[kind]["connector"])
    assert needed
    refused = owned and recorded and not named
    assert (refusal is not None) == refused
    if refusal is not None:
        assert refusal.code == "provider_credentials_missing"
        assert refusal.details == {"names": needed}


# --- an environment pinned to the version before a build recorded it ---------------


def _github_environment_of(client, workspace, version):
    """An environment a GitHub build made naming ``version``, accepted before any
    build recorded it, then built and versioned: pinned to the version with no row."""
    environment = _job(_post(client, workspace, _body(source=dict(GITHUB))))
    payload = copy.deepcopy(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata.pop("agent_definition_owner", None)
    metadata["agent_definition_id"] = str(version.agent_definition_id)
    metadata["agent_version_id"] = str(version.id)
    metadata["build_agent_version_id"] = str(version.id)
    payload["metadata"] = metadata
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        agent_version_id=version.id,
        payload=payload,
    )
    environment.refresh_from_db()
    # A voice agent's build: provisioning leaves its type as it is.
    _provision(environment, modality="voice")
    _complete(environment)
    record_authoring(environment, _authoring(), origin="authoring")
    environment.refresh_from_db()
    return environment


@pytest.mark.parametrize("switch", ["on", "off"])
def test_an_environment_pinned_before_the_record_keeps_running_its_own_agent(
    client, settings, user, workspace, gates, storage, switch
):
    version = _model_version(user, workspace, "vapi")
    environment = _github_environment_of(client, workspace, version)
    # The state before any record: pinned to the version, which has no side row.
    assert environment.agent_version_id == version.id
    assert environment.environment_version_id is not None
    assert environment.suite_version_id is not None
    assert not HarnessAgentVersionRuntime._base_manager.filter(
        agent_version_id=version.id
    ).exists()
    own = copy.deepcopy(environment.payload)

    built = _job(_post(client, workspace, _naming(version)))
    _switched(settings, switch)

    assert built.recorded_build_runtime_id == _side_of(version).id
    environment.refresh_from_db()
    assert environment.recorded_build_runtime_id is None
    # The recorded row is no row for this environment: no facts of it are loaded,
    # its chat runs the environment's own agent and no check certifies it here.
    assert load_ids(environment, pin_ids(environment))[3] is None
    assert wanted_agent_version(environment, None) is None
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    assert not can_validate(environment, version.id)
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    # The watcher, the nudges and the agent's changes read its own GitHub source.
    assert agent_changes._facts(environment).source_kind == "github"
    assert nudges._effective(environment, version).source_kind == "github"
    watched = agent_changes._parent_github_source(
        environment, version, GITHUB["repository"]
    )
    assert watched["repository"] == GITHUB["repository"]

    run = _run(environment)

    # The Run keeps the environment's own source, agent settings and refs.
    assert run.agent_version_id == version.id
    assert run.payload["source"] == own["source"]
    assert run.payload["agent"] == own["agent"]
    refs = run.payload["agent"].get("secret_refs") or {}
    assert not set(refs) & NAMES
    assert KEY not in _reaching(run).values()


@pytest.mark.parametrize("switch", ["on", "off"])
def test_an_environment_pinned_before_the_record_changes_its_own_agent(
    client, settings, user, workspace, gates, storage, switch
):
    version = _model_version(user, workspace, "vapi")
    environment = _github_environment_of(client, workspace, version)
    built = _job(_post(client, workspace, _naming(version)))
    assert built.recorded_build_runtime_id == _side_of(version).id
    _switched(settings, switch)
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    environment.refresh_from_db()
    # What the environment ran before the record: its own agent, never saved.
    own = effective_runtime(environment, None, version=version)

    # A change of the environment's values, as its credentials form sends one.
    child = change_credentials(
        environment, secret_values={"BOOKING_TOKEN": "val-booking-1"}
    )

    # Made from the environment's own source, agent settings and refs, with the
    # value typed for it: none of the recorded row, and no link to it.
    runtime = _side_of(child)
    assert runtime.source_kind == own.source_kind == "github"
    assert runtime.source == own.source
    connector = (own.agent_payload or {}).get("connector")
    assert runtime.agent_payload.get("connector") == connector
    assert runtime.parent_id is None
    assert RECORDED_AT_BUILD not in runtime.agent_payload
    assert set(runtime.credential_fingerprints) == {"BOOKING_TOKEN"}
    assert version_values_for(runtime, child.id, job=None) == {
        "BOOKING_TOKEN": "val-booking-1"
    }
    assert _held_keys(version) == []
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True

    # Its check passes and, once its pair is validated, it becomes the environment's
    # default, as before the record.
    with patch(NUDGE):
        result = _preflight(child)
        settle_validations(environment)

    assert result.status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
    environment.refresh_from_db()
    assert environment.agent_version_id == child.id


@pytest.mark.parametrize("certify", [False, True], ids=["certify_off", "certify_on"])
@pytest.mark.parametrize("switch", ["on", "off"])
def test_a_rerun_with_changed_values_where_the_record_is_not_lent_makes_no_version(
    client, settings, user, workspace, gates, storage, switch, certify
):
    version = _model_version(user, workspace, "vapi")
    environment = _github_environment_of(client, workspace, version)
    run = _run(environment)
    built = _job(_post(client, workspace, _naming(version)))
    assert built.recorded_build_runtime_id == _side_of(version).id
    _switched(settings, switch)
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = certify
    environment.refresh_from_db()
    run.refresh_from_db()
    # The run and the environment's default are pinned to the version, whose row a
    # build recorded since: not lent to this environment.
    assert pins_runs(environment)
    assert run.agent_version_id == environment.agent_version_id == version.id
    assert environment.recorded_build_runtime_id is None
    before = _versions_of(version)

    # A rerun of the run with a changed value, as the rerun form sends one.
    made = _rerun_credentials_agent(
        environment, run, {"BOOKING_TOKEN": "val-booking-2"}
    )

    # As before the record: neither the run's pin nor the default has a side row
    # here, so no version is made and the values are stored as they were.
    assert made is None
    assert _versions_of(version) == before
    assert _held_keys(version) == []


@pytest.mark.parametrize("kind", ["vapi", "livekit_bridge"])
def test_a_voice_change_where_the_record_is_not_lent_names_the_keys_to_type(
    client, user, workspace, gates, kind
):
    version = _model_version(user, workspace, kind)
    built = _job(_post(client, workspace, _naming(version)))
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    # Another environment pinned to the version: not the build made from its row.
    other = _copied(built)
    HostedHarnessJob.no_workspace_objects.filter(id=other.id).update(
        agent_version_id=version.id
    )
    other.refresh_from_db()
    assert other.recorded_build_runtime_id is None
    before = _versions_of(version)

    # A change of its values that types no provider key.
    with pytest.raises(HostedHarnessError) as refused:
        create_agent_version(
            version.agent_definition,
            parent=version,
            env=other,
            secret_values={"BOOKING_TOKEN": "val-booking-1"},
            trigger=Trigger.CREDENTIALS,
            activate=False,
        )

    # Never a voice version without its keys: refused, naming the keys to type.
    assert refused.value.code == "credentials_need_reentry"
    assert refused.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert refused.value.details == {"names": sorted(KINDS[kind]["names"])}
    assert _versions_of(version) == before
    assert _held_keys(version) == []


# --- (ii) the real path: submit, then the launch activity, then the resolver -------


def _launch_input(job_id):
    return HostedHarnessGatewayInput(
        job_id=job_id,
        endpoint_base_url="https://example.test",
        max_infrastructure_attempts=2,
        initial_backoff_seconds=1,
        max_backoff_seconds=2,
    )


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_the_recorded_build_reads_its_values_at_launch_and_its_copy_does_not(
    client, user, workspace, gates
):
    version, built = _recorded_build(client, user, workspace)
    clone = _copied(built)
    HostedHarnessJob.no_workspace_objects.filter(id=clone.id).update(
        agent_version_id=version.id
    )
    resolved = {}

    def launch(gateway, job, *, endpoint_base_url):
        # The launch's own read, on the row the activity loaded; then it stops.
        try:
            resolved[job.id] = PlatformSecretResolver().resolve(job)
        except HostedHarnessError as refused:
            resolved[job.id] = refused.code
        raise HostedHarnessError("launch_stopped", "Stopped after the read")

    # The real constructor runs on a stand-in provider: CI configures no sandbox, and
    # no sandbox is made before the read.
    with (
        patch(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            return_value=object(),
        ),
        patch.object(HostedHarnessGateway, "launch", launch),
    ):
        for job in (built, clone):
            with pytest.raises(ApplicationError) as stopped:
                asyncio.run(
                    activities.launch_hosted_harness_job(_launch_input(str(job.id)))
                )
            # Stopped by the read above, never refused before it.
            assert stopped.value.type == "launch_stopped"

    assert resolved[built.id] == {"VAPI_API_KEY": KEY}
    assert resolved[clone.id] == "credential_unavailable"


# --- (iii) a version made from a recorded parent holds no provider value ----------


def _versions_of(version):
    return set(
        AgentVersion._base_manager.filter(
            agent_definition_id=version.agent_definition_id
        ).values_list("id", flat=True)
    )


def _held_keys(version):
    """Every provider key a provider row of ``version``'s agent holds, but its own."""
    return [
        (row.api_key, row.api_secret, row.server_url)
        for row in ProviderCredentials.objects.filter(
            agent_version__agent_definition_id=version.agent_definition_id
        ).exclude(agent_version_id=version.id)
        if row.api_key or row.api_secret or row.server_url
    ]


def test_an_environment_version_made_from_a_recorded_parent_holds_no_provider_value(
    client, user, workspace, gates
):
    version, built = _recorded_build(client, user, workspace)

    child = create_agent_version(
        version.agent_definition,
        parent=version,
        env=built,
        prompt="Book rooms politely.",
        trigger=Trigger.PROMPT,
        activate=False,
    )

    runtime = _side_of(child)
    assert RECORDED_AT_BUILD not in runtime.agent_payload
    assert runtime.credential_fingerprints == {}
    # Not withheld: the child is an ordinary row, and it holds nothing.
    assert version_values_for(runtime, child.id, job=None) == {}
    row = ProviderCredentials.objects.filter(agent_version=child).first()
    assert row is None or not (row.api_key or row.api_secret or row.server_url)


def test_a_change_of_the_agent_from_a_recorded_parent_without_its_key_is_refused(
    client, user, workspace, gates
):
    version, _built = _recorded_build(client, user, workspace)
    before = _versions_of(version)

    with pytest.raises(HostedHarnessError) as refused:
        create_agent_version(
            version.agent_definition,
            parent=version,
            env=None,
            prompt="Book rooms politely.",
            trigger=Trigger.PROMPT,
            activate=False,
        )

    # Never a version without the key, and never one holding the recorded key.
    assert refused.value.code == "credentials_need_reentry"
    assert refused.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert refused.value.details == {"names": ["VAPI_API_KEY"]}
    assert _versions_of(version) == before
    assert _held_keys(version) == []
    assert not connected_agent(version.agent_definition_id)


# The masks an Agents-page form sends back for a stored key: the generic one, the
# per-key one it shows (``mask_key``), and one padded with blanks, which the voice
# writer strips before it reads a mask.
MASKS = {
    "generic": lambda value: "********",
    "per_key": mask_key,
    "padded": lambda value: f"  {mask_key(value)} ",
}
MASKED_VALUES = {
    "vapi": lambda mask: {"VAPI_API_KEY": mask(KINDS["vapi"]["row"]["api_key"])},
    "livekit_bridge": lambda mask: {
        "LIVEKIT_URL": KINDS["livekit_bridge"]["row"]["server_url"],
        "LIVEKIT_API_KEY": mask(KINDS["livekit_bridge"]["row"]["api_key"]),
        "LIVEKIT_API_SECRET": mask(KINDS["livekit_bridge"]["row"]["api_secret"]),
    },
}


@pytest.mark.parametrize("side", ["agent", "environment"])
@pytest.mark.parametrize("mask", list(MASKS))
@pytest.mark.parametrize("kind", list(MASKED_VALUES))
def test_a_masked_key_never_carries_a_recorded_parents_key(
    auth_client, client, user, workspace, gates, kind, mask, side
):
    version = _model_version(user, workspace, kind)
    built = _job(_post(client, workspace, _naming(version)))
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    secret_values = MASKED_VALUES[kind](MASKS[mask])
    keys = {name: value for name, value in secret_values.items() if "URL" not in name}
    assert keys and all(is_masked(value.strip()) for value in keys.values())
    before = _versions_of(version)

    if side == "agent":
        # The Agents page's credentials change, sent back with the key masked.
        response = auth_client.post(
            f"/simulate/agent-definitions/{version.agent_definition_id}"
            "/versions/change/",
            {"kind": "credentials", "secret_values": secret_values},
            format="json",
        )
        refused_with = response.status_code
        assert refused_with == status.HTTP_422_UNPROCESSABLE_ENTITY, response.content
        assert response.json()["code"] == "credentials_need_reentry"
    else:
        with pytest.raises(HostedHarnessError) as refused:
            create_agent_version(
                version.agent_definition,
                parent=version,
                env=built,
                secret_values=secret_values,
                trigger=Trigger.CREDENTIALS,
                activate=False,
            )
        assert refused.value.code == "credentials_need_reentry"
        assert refused.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # No version holds the recorded key: none is made, and no row copies it.
    assert _versions_of(version) == before
    assert _held_keys(version) == []
    assert not connected_agent(version.agent_definition_id)


def test_a_version_made_from_a_recorded_parent_keeps_what_is_typed_for_it(
    client, user, workspace, gates
):
    version, _built = _recorded_build(client, user, workspace)

    child = create_agent_version(
        version.agent_definition,
        parent=version,
        env=None,
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    assert set(_side_of(child).credential_fingerprints) == {"VAPI_API_KEY"}
    assert version_values_for(_side_of(child), child.id, job=None) == {
        "VAPI_API_KEY": "val-vapi-2"
    }


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
@pytest.mark.parametrize("kind", list(MASKED_VALUES))
def test_a_blank_key_from_the_built_environment_never_carries_the_recorded_key(
    client, user, workspace, gates, kind, blank
):
    version = _model_version(user, workspace, kind)
    built = _job(_post(client, workspace, _naming(version)))
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    keys = sorted(name for name in KINDS[kind]["names"] if "URL" not in name)

    # Not a mask, so not refused up front: the voice copy must still leave the
    # parent's key out, as a blank value types nothing.
    child = create_agent_version(
        version.agent_definition,
        parent=version,
        env=built,
        secret_values=dict.fromkeys(keys, blank),
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    assert _held_keys(version) == []
    assert version_values_for(_side_of(child), child.id, job=None) == {}


def test_a_deleted_recorded_row_lends_a_version_made_from_it_no_key(
    client, user, workspace, gates
):
    version, _built = _recorded_build(client, user, workspace)
    HarnessAgentVersionRuntime._base_manager.filter(id=_side_of(version).id).update(
        deleted=True
    )
    before = _versions_of(version)

    for secret_values in ({}, {"VAPI_API_KEY": "********"}):
        with pytest.raises(HostedHarnessError) as refused:
            create_agent_version(
                version.agent_definition,
                parent=version,
                env=None,
                secret_values=secret_values,
                trigger=Trigger.CREDENTIALS,
                activate=False,
            )
        # As with the row live: never a version without the key, or with the
        # recorded one.
        assert refused.value.code == "credentials_need_reentry"
        assert refused.value.details == {"names": ["VAPI_API_KEY"]}

    assert _versions_of(version) == before
    assert _held_keys(version) == []


def test_an_upload_after_a_recorded_build_makes_a_code_version_without_its_key(
    client, user, workspace, gates
):
    version, _built = _recorded_build(client, user, workspace)
    upload = {"kind": "archive", "archive_artifact_id": str(uuid.uuid4())}

    # An upload carries no provider key: not refused for one it does not type.
    child = create_agent_version(
        version.agent_definition,
        parent=version,
        env=None,
        source=upload,
        trigger=Trigger.UPLOAD,
        activate=False,
    )

    runtime = _side_of(child)
    assert runtime.source_kind == "archive"
    assert runtime.credential_fingerprints == {}
    assert version_values_for(runtime, child.id, job=None) == {}
    assert _held_keys(version) == []


# The older new-version form, sent after a build recorded the version it copies:
# with no key, or with the key masked as the form shows it.
OLDER_FORM_KEYS = {
    "vapi": lambda mask: {"api_key": mask(KINDS["vapi"]["row"]["api_key"])},
    "livekit_bridge": lambda mask: {
        "livekit_api_key": mask(KINDS["livekit_bridge"]["row"]["api_key"]),
        "livekit_api_secret": mask(KINDS["livekit_bridge"]["row"]["api_secret"]),
    },
}
# The same form typing every key afresh: the values of ``FRESH_KEYS``.
OLDER_FORM_FRESH = {
    "vapi": {"api_key": FRESH_KEYS["vapi"]["VAPI_API_KEY"]},
    "livekit_bridge": {
        "livekit_url": FRESH_KEYS["livekit_bridge"]["LIVEKIT_URL"],
        "livekit_api_key": FRESH_KEYS["livekit_bridge"]["LIVEKIT_API_KEY"],
        "livekit_api_secret": FRESH_KEYS["livekit_bridge"]["LIVEKIT_API_SECRET"],
    },
}
MANUAL = {"kind": "manual", "prompt": "Greet callers warmly."}


@pytest.mark.parametrize("sent", ["none", "generic", "per_key"])
@pytest.mark.parametrize("kind", list(OLDER_FORM_KEYS))
def test_the_older_form_copies_no_key_of_a_recorded_version(
    auth_client, client, user, workspace, gates, kind, sent
):
    # Made on the new-version form, so its row is a proven binding: a copy with no
    # key would inherit it.
    version = _older_version(auth_client, user, workspace, kind, "older")
    _job(_post(client, workspace, _naming(version)))
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    agent_id = version.agent_definition_id
    keys = {} if sent == "none" else OLDER_FORM_KEYS[kind](MASKS[sent])
    before = _versions_of(version)

    created = auth_client.post(
        f"/simulate/agent-definitions/{agent_id}/versions/create/",
        {"commit_message": "after the build", **keys},
        format="json",
    )

    # A copy may hold none of the recorded version's keys, and would then be the
    # agent's active version without one: refused, naming the keys to type.
    refused_with = created.status_code
    assert refused_with == status.HTTP_400_BAD_REQUEST, created.content
    assert created.json()["code"] == "credentials_need_reentry"
    assert created.json()["details"] == {"names": sorted(KINDS[kind]["names"])}
    assert _versions_of(version) == before
    version.refresh_from_db()
    assert version.status == Statuses.ACTIVE
    assert _held_keys(version) == []
    assert not connected_agent(agent_id)

    # A change of the agent typing no key starts from the recorded version, and is
    # refused as well: the agent never becomes connected without its keys.
    changed = auth_client.post(
        f"/simulate/agent-definitions/{agent_id}/versions/change/",
        MANUAL,
        format="json",
    )

    refused_with = changed.status_code
    assert refused_with == status.HTTP_422_UNPROCESSABLE_ENTITY, changed.content
    assert changed.json()["code"] == "credentials_need_reentry"
    assert _versions_of(version) == before
    assert _held_keys(version) == []
    assert not connected_agent(agent_id)
    # The recorded version's row is still the agent's only side row, and the
    # version still builds.
    rows = _rows(agent_id)
    assert list(rows.values_list("agent_version_id", flat=True)) == [version.id]
    preflight = _preflight_of(auth_client, version)
    assert preflight["ok"] is True, preflight
    assert preflight["checks"][0]["message"] == f"v{version.version_number} is ready"


def _older_form_copy_then_build(auth_client, client, user, workspace, kind, *, built):
    """An older version made on the new-version form, built first when ``built``,
    then copied on the older form with every key typed, and the copy built."""
    version = _older_version(auth_client, user, workspace, kind, "older")
    if built:
        _job(_post(client, workspace, _naming(version)))
        assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    agent_id = version.agent_definition_id

    created = auth_client.post(
        f"/simulate/agent-definitions/{agent_id}/versions/create/",
        {"commit_message": "after the build", **OLDER_FORM_FRESH[kind]},
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    copied = AgentVersion.no_workspace_objects.get(id=created.json()["version"]["id"])
    response = _post(client, workspace, _naming(copied))
    job = _job(response)
    runtime = _side_of(copied)
    copied.refresh_from_db()
    return {
        "created": created.status_code,
        "status": copied.status,
        "version_number": copied.version_number,
        "built": response.status_code,
        "recorded": runtime.agent_payload.get(RECORDED_AT_BUILD),
        "built_from": job.recorded_build_runtime_id == runtime.id,
        "names": sorted(runtime.credential_fingerprints or {}),
        "values": pinned_credential_values(job),
        "preflight": _preflight_of(auth_client, copied)["checks"][0],
        "connected": connected_agent(agent_id),
    }


@pytest.mark.parametrize("kind", list(OLDER_FORM_FRESH))
def test_the_older_form_typing_the_keys_after_a_recorded_build_builds_again(
    auth_client, client, user, workspace, gates, kind
):
    outcomes = [
        _older_form_copy_then_build(
            auth_client, client, user, workspace, kind, built=built
        )
        for built in (True, False)
    ]

    # Build, then a copy on the older form typing every key, then build again: as
    # on an agent never built, the copy is made, active, recorded by its build with
    # the keys typed for it, and ready.
    assert outcomes[0] == outcomes[1]
    made = outcomes[0]
    assert made["created"] == status.HTTP_201_CREATED
    assert made["status"] == Statuses.ACTIVE
    assert made["built"] == status.HTTP_202_ACCEPTED
    assert made["recorded"] is True
    assert made["built_from"] is True
    assert made["names"] == sorted(KINDS[kind]["names"])
    assert made["values"] == FRESH_KEYS[kind]
    assert made["preflight"]["message"] == f"v{made['version_number']} is ready"
    assert made["connected"] is False


def _recorded_with_a_sibling(client, user, workspace, kind):
    """A recorded version whose provider row names its agent as well (the shape
    migration 0076 left), and a later version of the agent with no provider row of
    its own, now its production: a copy of it finds the recorded version's row."""
    version = _model_version(user, workspace, kind)
    _job(_post(client, workspace, _naming(version)))
    assert _side_of(version).agent_payload[RECORDED_AT_BUILD] is True
    definition = version.agent_definition
    ProviderCredentials._base_manager.filter(agent_version_id=version.id).update(
        agent_definition_id=definition.id
    )
    sibling = definition.create_version(
        description="Greet callers.", commit_message="v2", status="active"
    )
    AgentVersion._base_manager.filter(id=version.id).update(status=Statuses.ARCHIVED)
    # The state the copy starts from: no row of the sibling's own, a voice label on
    # it, and the agent's legacy row owned by the recorded version.
    assert not ProviderCredentials._base_manager.filter(
        agent_version_id=sibling.id
    ).exists()
    label = KINDS[kind]["agent"]["provider"]
    assert sibling.configuration_snapshot["provider"] == label
    legacy = ProviderCredentials._base_manager.get(agent_definition_id=definition.id)
    assert legacy.agent_version_id == version.id
    assert production_version(definition) == sibling
    return version, sibling


@pytest.mark.parametrize("route", ["create", "change"])
@pytest.mark.parametrize("mask", ["generic", "per_key"])
@pytest.mark.parametrize("kind", list(OLDER_FORM_KEYS))
def test_a_mask_on_a_sibling_never_copies_the_recorded_versions_row(
    auth_client, client, user, workspace, gates, kind, mask, route
):
    version, sibling = _recorded_with_a_sibling(client, user, workspace, kind)
    agent_id = version.agent_definition_id
    before = _versions_of(version)

    if route == "create":
        # The older new-version form, copying the sibling with the key masked.
        response = auth_client.post(
            f"/simulate/agent-definitions/{agent_id}/versions/create/",
            {
                "commit_message": "from the sibling",
                "source_version_id": str(sibling.id),
                **OLDER_FORM_KEYS[kind](MASKS[mask]),
            },
            format="json",
        )
        # The mask stood for the recorded version's key, which a copy never holds:
        # refused, naming every key the row holds to type, rather than made
        # without them.
        refused_with = response.status_code
        assert refused_with == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "credentials_need_reentry"
        assert response.json()["details"] == {"names": sorted(KINDS[kind]["names"])}
    else:
        # The Agents page's credentials change from the sibling, the key masked.
        response = auth_client.post(
            f"/simulate/agent-definitions/{agent_id}/versions/change/",
            {"kind": "credentials", "secret_values": MASKED_VALUES[kind](MASKS[mask])},
            format="json",
        )
        refused_with = response.status_code
        assert refused_with == status.HTTP_422_UNPROCESSABLE_ENTITY, response.content
        assert response.json()["code"] == "credentials_need_reentry"

    # No version is made on either route, and no other version's row holds a key
    # of the recorded row.
    assert _versions_of(version) == before
    assert _held_keys(version) == []
    assert not connected_agent(agent_id)


@pytest.mark.parametrize("kind", list(OLDER_FORM_KEYS))
def test_a_sibling_copied_with_no_key_never_drops_the_recorded_versions_keys(
    auth_client, client, user, workspace, gates, kind
):
    version, sibling = _recorded_with_a_sibling(client, user, workspace, kind)
    agent_id = version.agent_definition_id
    before = _versions_of(version)

    # The older new-version form, copying the sibling with no key at all: the row
    # it reads is not a proven binding, so the copy's plan carries nothing of it.
    response = auth_client.post(
        f"/simulate/agent-definitions/{agent_id}/versions/create/",
        {"commit_message": "from the sibling", "source_version_id": str(sibling.id)},
        format="json",
    )

    # Made, the copy would be the agent's active version without the keys the row
    # it reads holds: refused, naming them, and the sibling stays production.
    refused_with = response.status_code
    assert refused_with == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "credentials_need_reentry"
    assert response.json()["details"] == {"names": sorted(KINDS[kind]["names"])}
    assert _versions_of(version) == before
    sibling.refresh_from_db()
    assert sibling.status == Statuses.ACTIVE
    assert _held_keys(version) == []
    assert not connected_agent(agent_id)


@pytest.mark.parametrize("kind", list(OLDER_FORM_KEYS))
def test_a_masked_copy_never_takes_a_recorded_versions_row_as_its_base(
    client, user, workspace, gates, kind
):
    version, sibling = _recorded_with_a_sibling(client, user, workspace, kind)
    definition = AgentDefinition.no_workspace_objects.get(
        id=version.agent_definition_id
    )
    keys = OLDER_FORM_KEYS[kind](MASKS["generic"])

    # The writer's own plan, with no later guard: the sibling's copy finds the
    # recorded version's row through the agent and must not take it as its base.
    source = writer_source(definition, sibling.pk, workspace=workspace)
    assert source.row is not None
    assert source.row.agent_version_id == version.id
    label = sibling.configuration_snapshot["provider"]
    plan = plan_write(
        source, ProviderCredentialsInput.from_request(keys, keys, label), copying=True
    )

    assert plan.legacy_base is None
    assert not (plan.row_values or {}).get("api_key")
    assert not (plan.row_values or {}).get("api_secret")


# --- (v) kept from round 1: production, the switch and the refusal order ----------


def test_a_recorded_row_is_no_production_for_the_agents_first_checked_version(
    user, workspace
):
    recorded = _model_version(user, workspace, "vapi")
    _passed_row(recorded)
    child = create_agent_version(
        recorded.agent_definition,
        parent=recorded,
        env=None,
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    assert make_production(child, only_if_none=True) == "promoted"

    recorded.refresh_from_db()
    child.refresh_from_db()
    assert child.status == Statuses.ACTIVE
    assert recorded.status == Statuses.ARCHIVED
    # A production the agent checked itself is still kept.
    later = create_agent_version(
        recorded.agent_definition,
        parent=child,
        env=None,
        prompt="Book rooms politely.",
        trigger=Trigger.PROMPT,
        activate=False,
    )
    assert make_production(later, only_if_none=True) == "has_production"


def test_a_checked_production_without_the_marker_key_is_kept(user, workspace):
    production = _model_version(user, workspace, "vapi")
    row = _passed_row(production)
    # An ordinary checked row: the marker key is absent, not false.
    stored = {
        name: value
        for name, value in (row.agent_payload or {}).items()
        if name != RECORDED_AT_BUILD
    }
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=row.id).update(
        agent_payload=stored
    )
    later = create_agent_version(
        production.agent_definition,
        parent=production,
        env=None,
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    assert make_production(later, only_if_none=True) == "has_production"

    production.refresh_from_db()
    later.refresh_from_db()
    assert production.status == Statuses.ACTIVE
    assert later.status != Statuses.ACTIVE


def test_a_deleted_recorded_row_still_withholds_the_versions_own_key(
    client, user, workspace, gates
):
    version, built = _recorded_build(client, user, workspace)
    HarnessAgentVersionRuntime._base_manager.filter(id=_side_of(version).id).update(
        deleted=True
    )

    # With no live side row a reader falls back to the version's own provider row,
    # which a deleted row recorded at build time still withholds.
    assert values_row(built.organization_id, version.id) is None
    assert version_values_for(None, version.id, job=None) == {}
    assert version_values_for(None, version.id, job=built) == {}
    assert recorded_values_withheld(built, version.id)


def test_a_job_not_built_from_a_recorded_row_reads_no_provider_profile_with_it(
    client, user, workspace, gates
):
    from simulate.services import hosted_harness_gateway as gateway

    version, built = _recorded_build(client, user, workspace)
    other = _copied(built)
    HostedHarnessJob.no_workspace_objects.filter(id=other.id).update(
        agent_version_id=version.id
    )
    other.refresh_from_db()

    with (
        patch("simulate.services.provider_profile.profile_for_version") as read,
        patch.object(gateway, "_provider_profile_bytes", return_value=b"{}") as seed,
    ):
        gateway._read_connected_profile(other)
        assert gateway._seed_profile_for(other) is None
        read.assert_not_called()
        seed.assert_not_called()

        # The build made from the row reads it as before.
        gateway._read_connected_profile(built)
        assert gateway._seed_profile_for(built) == b"{}"
    read.assert_called_once()
    seed.assert_called_once()


def test_a_version_read_through_a_recorded_versions_row_gets_no_profile_with_it(
    client, user, workspace, gates
):
    from simulate.services import hosted_harness_gateway as gateway

    version, built = _recorded_build(client, user, workspace)
    definition = version.agent_definition
    sibling = definition.create_version(
        description="Greet callers.", commit_message="v2"
    )
    other = _copied(built)
    HostedHarnessJob.no_workspace_objects.filter(id=other.id).update(
        agent_version_id=sibling.id
    )
    other.refresh_from_db()
    # No row of its own and no legacy row of the agent: nothing to withhold.
    assert not gateway._profile_withheld(other, sibling)

    # The shape 0076 left: the recorded version's row names the agent too, so the
    # sibling's profile would be read with that row's key.
    ProviderCredentials._base_manager.filter(agent_version_id=version.id).update(
        agent_definition_id=definition.id
    )

    assert gateway._profile_withheld(other, sibling)
    # The build made from the recorded row still reads its own version's profile.
    assert not gateway._profile_withheld(built, version)


@pytest.mark.parametrize("owner", ["connected", "environment"])
@pytest.mark.parametrize("switch", ["on", "off"])
def test_a_recorded_version_is_refused_once_its_agent_has_an_owner(
    settings, user, workspace, owner, switch
):
    recorded = _model_version(user, workspace, "vapi")
    row = _passed_row(recorded)
    assert version_build_refusal(recorded.agent_definition_id, row) is None
    _owner_given(recorded, owner)
    _switched(settings, switch)

    # As the stamp refuses the build (``stamp_recorded_build``), whatever the switch.
    assert version_build_refusal(recorded.agent_definition_id, row) == "unowned"


@pytest.mark.parametrize("owner", ["connected", "environment"])
@pytest.mark.parametrize("switch", ["on", "off"])
def test_the_preflight_names_why_a_recorded_version_of_an_owned_agent_is_refused(
    auth_client, settings, user, workspace, owner, switch
):
    recorded = _model_version(user, workspace, "vapi")
    _passed_row(recorded)
    _owner_given(recorded, owner)
    _switched(settings, switch)

    preflight = _preflight_of(auth_client, recorded)

    # The agent has an owner now: never told to connect it, whatever the switch.
    assert preflight["ok"] is False
    assert preflight["checks"][0] == {
        "name": "version",
        "status": "blocked",
        "message": SUPERSEDED_MESSAGE,
    }


def _owner_given(version, owner):
    """A later version of ``version``'s agent, which gives the agent an owner."""
    later = create_agent_version(
        version.agent_definition,
        parent=version,
        env=None,
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )
    if owner == "environment":
        _owned_by(later, "environment")
    return later


@pytest.mark.parametrize("owner", ["connected", "environment"])
def test_a_version_of_an_agent_with_an_owner_is_never_recorded(
    auth_client, client, user, workspace, gates, owner
):
    version = _model_version(user, workspace, "vapi")
    _owner_given(version, owner)
    rows = _rows(version.agent_definition_id).count()

    preflight = _preflight_of(auth_client, version)
    with patch(RUN_CHECK) as check:
        built = _post(client, workspace, _naming(version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unchecked"
    check.assert_not_called()
    assert _rows(version.agent_definition_id).count() == rows
    assert not HarnessAgentVersionRuntime._base_manager.filter(
        agent_version_id=version.id
    ).exists()
    assert preflight["ok"] is False


@pytest.mark.parametrize("race", ["connected", "agent_deleted", "version_deleted"])
def test_a_check_raced_by_a_change_of_the_agent_saves_no_row(user, workspace, race):
    version = _model_version(user, workspace, "vapi")

    def check(*args, **kwargs):
        if race == "connected":
            _owner_given(version, "connected")
        elif race == "agent_deleted":
            AgentDefinition._base_manager.filter(id=version.agent_definition_id).update(
                deleted=True
            )
        else:
            AgentVersion._base_manager.filter(id=version.id).update(deleted=True)
        return True, {"checks": [], "missing": [], "invalid": [], "error": None}

    with patch(RUN_CHECK, side_effect=check):
        recorded = record_version_at_build(
            user.organization_id, workspace.id, _metadata(version), user
        )

    assert recorded is None
    assert not HarnessAgentVersionRuntime._base_manager.filter(
        agent_version_id=version.id
    ).exists()


# --- (iv) no code outside the helper names its value-read primitives ------------
# What these tests check: no module but the helper's names the helper's primitives
# or calls a side row's decryption, and every other reader of a version's provider
# key is a known site. Readers through a ProviderCredentials query are not covered.

FUTUREAGI = Path(__file__).resolve().parents[2]
HELPER_MODULE = FUTUREAGI / "simulate" / "services" / "harness_agent_versions.py"
FORBIDDEN = ("_own_provider_row", "credential_set", "_decoded_set", "_row_values")
# The bare name, so a call, an import (aliased or not) and a getattr string all show.
FORBIDDEN_NAME = re.compile(
    r"(?<![A-Za-z0-9_])(" + "|".join(FORBIDDEN) + r")(?![A-Za-z0-9_])"
)
# A side row's decryption, called or named as a string. Its definition on the model
# and unrelated provider-credential serializer methods are not calls.
DECRYPTION = "get_credentials"
DECRYPTION_USE = re.compile(
    r"(?<!AgentccProviderCredentialSerializer\(\))\.get_credentials\s*\("
    r"|[\"']get_credentials[\"']"
    r"|import[^\n]*\bget_credentials\b"
)
# These names overlap with the primitives above but are unrelated reads. Keep
# the scanner strict everywhere else while allowing the local row comparison
# helper and the self-hosted Bedrock credential probe.
ALLOWED_EXTERNAL_VALUE_READ_LINES = {
    "ee/evals/llm/agent_evaluator/evaluator.py": {
        "return boto3.Session().get_credentials() is not None",
    },
    "model_hub/services/experiment_carry_over.py": {
        "def _row_values(item, unread):",
        "and _row_values(earlier_row, unread)",
        "== _row_values(link.version_item, unread)",
    },
}
# Every function of the helper's own module that names one, and why it may.
HELPER_USES = {
    # The side row's decryption, under credential_set alone.
    "_decoded_set",
    # The primitives: credential_set decrypts through _decoded_set.
    "credential_set",
    # Endpoint move/clear in agent_definition.py; never returns values to a build.
    "endpoint_credential_set",
    # The one read, behind version_values_for.
    "_version_secret_parts",
    # Decrypts to test and keeps nothing.
    "credential_set_readable",
    # Reads the row's assistant id and agent name only.
    "version_provider_keys",
    "store_endpoint_key",
    # The row a version is made from; a recorded parent lends it nothing.
    "create_agent_version",
    # The record's own check, before any marker exists.
    "_recording",
    # The row's provider type only.
    "ensure_environment_agent",
    "version_credential_names",
    "chat_endpoint_adaptation_key",
}
_SKIPPED_DIRS = {"tests", "__pycache__", "node_modules", "site-packages", "venv"}
# Another read of a version's own provider key: the resolvers by name, the version's
# row through its accessor (or getattr), and a row's key decryption. A model manager's
# own ``get_api_key`` reads a model provider's key, not a version's, and is left out.
VALUE_READER = re.compile(
    r"resolve_api_(?:key|secret)_for_version"
    r"|version\.credentials(?:_legacy)?(?![A-Za-z0-9_])"
    r"|getattr\([^,]+,\s*[\"']credentials(?:_legacy)?[\"']"
    r"|(?<!manager)\.get_api_(?:key|secret)\("
)
# Every module with such a read, the number of lines that have one, and why. A new
# line in any module fails here until it is weighed and listed. None of these is
# gated by a row's marker: the Agents-page and legacy simulation readers are out of
# the recorded-build rule's scope, unchanged from before it.
VALUE_READERS = {
    "agentic_eval/core_evals/llm_services/inference_logger.py": (
        1,
        "a commented-out line of the logger's own key",
    ),
    "agentic_eval/core_evals/run_prompt/litellm_models.py": (
        1,
        "model provider key lookup on LiteLLMModelManager, not an agent version row",
    ),
    "ee/voice/tasks/call_log_tasks.py": (
        3,
        "call-log fetch with the agent's key; not a harness path",
    ),
    "ee/voice/temporal/activities/customer_credentials.py": (
        5,
        "legacy voice simulation customer credential lookup; out of scope",
    ),
    "ee/voice/temporal/activities/voice_small.py": (
        5,
        "legacy voice simulation of the Agents page; out of scope",
    ),
    "model_hub/services/model_route.py": (
        1,
        "docstring mention of LiteLLMModelManager.get_api_key, not a version row",
    ),
    "simulate/models/agent_definition.py": (1, "the row's masked display"),
    "simulate/serializers/agent_definition.py": (
        2,
        "Agents-page serializer of the version's row",
    ),
    "simulate/serializers/requests/agent_definition.py": (
        1,
        "Agents-page request validation of the version's row",
    ),
    "simulate/serializers/response/agent_definition.py": (
        1,
        "Agents-page response of the version's row",
    ),
    "simulate/serializers/response/agent_version.py": (
        2,
        "Agents-page response of the version's key, masked",
    ),
    "simulate/serializers/run_test.py": (2, "legacy test-run serializer"),
    "simulate/services/agent_definition.py": (
        23,
        "the resolvers themselves and the version row's own accessors; also"
        " resolve_vapi_configuration_for_version, read only by the tracer's Vapi"
        " observability import of the agent's own calls",
    ),
    "simulate/services/agent_versions.py": (
        4,
        "provider sync of an Agents-page version from its parent",
    ),
    "simulate/services/harness_agent_versions.py": (
        5,
        "the helper: its one read, and the record's own check before any marker",
    ),
    "simulate/services/hosted_runner.py": (
        5,
        "legacy simulate runner; out of scope (one line is _chat_target_credentials'"
        " docstring; that function returns None, so no chat target reads a row)",
    ),
    "simulate/services/live_listen.py": (
        2,
        "live-listen LiveKit token minting; not a harness path",
    ),
    "simulate/services/provider_profile.py": (
        2,
        "profile read; the harness launch skips it for a withheld row",
    ),
    "simulate/services/voice_binding.py": (1, "Agents-page voice binding"),
    "simulate/services/voice_binding_writer.py": (
        1,
        "writes the version's row; plan_write decrypts a parent's stored key to check"
        " a mask against it, and a copy carries that key into the child's row"
        " (through voice_binding.read_secret, which this scan does not see). So"
        " create_agent_version refuses a mask from a recorded parent before planning"
        " and blanks every key not typed afresh, and the older new-version form"
        " refuses a copy that would keep one (withhold_recorded_source_keys). Both"
        " also judge by the owner of the row the copy reads, and a masked copy never"
        " takes as its base a row another, recorded version owns (_recorded_owner)",
    ),
    "simulate/temporal/activities/hosted_runner.py": (
        3,
        "legacy simulate runner activity; out of scope",
    ),
    "simulate/temporal/activities/xl.py": (2, "legacy tool evaluation; out of scope"),
    "simulate/views/livekit_api.py": (3, "Agents-page LiveKit calls"),
    "simulate/views/run_test.py": (2, "legacy test runs of the Agents page"),
    "tracer/services/observability_providers.py": (
        3,
        "observability provider sync of the agent; _binding_stamped reads the"
        " version's row only for its owner's marker and decrypts nothing",
    ),
    "tracer/utils/vapi_recording.py": (2, "call recordings of the agent"),
}


def _source_files():
    for path in sorted(FUTUREAGI.rglob("*.py")):
        relative = path.relative_to(FUTUREAGI).parts
        if any(part in _SKIPPED_DIRS or part.startswith(".") for part in relative):
            continue
        # Test modules live under ``tests``; a module named ``test_*`` elsewhere is
        # production code (a test execution's activity, service or model).
        if path.name == "conftest.py":
            continue
        yield path


def _named(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.alias):
        return node.name
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def test_no_code_outside_the_helper_names_a_value_read():
    found = []
    for path in _source_files():
        if path == HELPER_MODULE:
            continue
        relative = path.relative_to(FUTUREAGI).as_posix()
        allowed_lines = ALLOWED_EXTERNAL_VALUE_READ_LINES.get(relative, set())
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            if line.strip() in allowed_lines:
                continue
            if FORBIDDEN_NAME.search(line) or DECRYPTION_USE.search(line):
                found.append(f"{path.relative_to(FUTUREAGI)}:{number}: {line.strip()}")

    assert found == []


def test_the_helper_module_names_a_value_read_only_where_allowed():
    tree = ast.parse(HELPER_MODULE.read_text(encoding="utf-8"))
    users = set()
    for top in tree.body:
        named = {_named(node) for node in ast.walk(top)} & {*FORBIDDEN, DECRYPTION}
        if not named:
            continue
        assert isinstance(top, ast.FunctionDef), ast.dump(top)[:200]
        users.add(top.name)

    assert users == HELPER_USES


def test_every_other_reader_of_a_versions_provider_key_is_known():
    found = {}
    for path in _source_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = sum(1 for line in text.splitlines() if VALUE_READER.search(line))
        if lines:
            found[path.relative_to(FUTUREAGI).as_posix()] = lines

    assert found == {path: lines for path, (lines, _why) in VALUE_READERS.items()}
