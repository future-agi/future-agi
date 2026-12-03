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

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.harness_agent_versions import (
    RECORDED_AT_BUILD,
    connected_agent,
    create_agent_version,
    make_production,
    pinned_credential_values,
    record_version_at_build,
    recorded_build_digest,
    recorded_values_withheld,
    values_row,
    version_build_refusal,
    version_values_for,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    PlatformSecretResolver,
)
from simulate.temporal.activities import hosted_harness_gateway as activities
from simulate.temporal.types.hosted_harness_gateway import HostedHarnessGatewayInput
from simulate.tests.test_build_from_agent import (
    KINDS,
    RUN_CHECK,
    _metadata,
    _model_version,
    _naming,
    _owned_by,
    _passed_row,
    _preflight_of,
    _rows,
    _side_of,
)
from simulate.tests.test_build_from_agent import (
    hosted as hosted,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import _body, _job, _post
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)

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
@pytest.mark.parametrize("shape", ["github", "explicit_connector", "definition_only"])
def test_a_build_of_another_shape_naming_a_recorded_version_gets_no_key(
    client, settings, user, workspace, gates, shape, switch
):
    version, built = _recorded_build(client, user, workspace)
    _switched(settings, switch)
    provider = {"kind": "provider", "visibility": "public"}
    if shape == "github":
        body = _body(source=dict(GITHUB), metadata=_metadata(version))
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
    for job in others:
        refs = (job.payload.get("agent") or {}).get("secret_refs") or {}
        assert not set(refs) & NAMES
        assert job.recorded_build_runtime_id is None
        assert KEY not in _reaching(job).values()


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

    with patch.object(HostedHarnessGateway, "launch", launch):
        for job in (built, clone):
            with pytest.raises(ApplicationError):
                asyncio.run(
                    activities.launch_hosted_harness_job(_launch_input(str(job.id)))
                )

    assert resolved[built.id] == {"VAPI_API_KEY": KEY}
    assert resolved[clone.id] == "credential_unavailable"


# --- (iii) a version made from a recorded parent holds no provider value ----------


@pytest.mark.parametrize("side", ["agent", "environment"])
def test_a_version_made_from_a_recorded_parent_holds_no_provider_value(
    client, user, workspace, gates, side
):
    version, built = _recorded_build(client, user, workspace)

    child = create_agent_version(
        version.agent_definition,
        parent=version,
        env=built if side == "environment" else None,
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


def test_with_recording_off_a_recorded_version_is_refused_once_the_agent_connects(
    settings, user, workspace
):
    recorded = _model_version(user, workspace, "vapi")
    row = _passed_row(recorded)
    create_agent_version(
        recorded.agent_definition,
        parent=recorded,
        env=None,
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )
    assert connected_agent(recorded.agent_definition_id)

    settings.HARNESS_RECORD_VERSION_AT_BUILD = False
    assert version_build_refusal(recorded.agent_definition_id, row) == "unowned"
    settings.HARNESS_RECORD_VERSION_AT_BUILD = True
    assert version_build_refusal(recorded.agent_definition_id, row) is None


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
            AgentDefinition._base_manager.filter(
                id=version.agent_definition_id
            ).update(deleted=True)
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
# and an unrelated serializer's ``def get_credentials`` are not calls.
DECRYPTION = "get_credentials"
DECRYPTION_USE = re.compile(
    r"\.get_credentials\s*\("
    r"|[\"']get_credentials[\"']"
    r"|import[^\n]*\bget_credentials\b"
)
# Every function of the helper's own module that names one, and why it may.
HELPER_USES = {
    # The side row's decryption, under credential_set alone.
    "_decoded_set",
    # The primitives: credential_set decrypts through _decoded_set.
    "credential_set",
    # The one read, behind version_values_for.
    "_version_secret_parts",
    # Decrypts to test and keeps nothing.
    "credential_set_readable",
    # Reads the row's assistant id and agent name only.
    "version_provider_keys",
    # The row a version is made from; a recorded parent lends it nothing.
    "create_agent_version",
    # The record's own check, before any marker exists.
    "_recording",
    # The row's provider type only.
    "ensure_environment_agent",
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
    "ee/voice/tasks/call_log_tasks.py": (
        3,
        "call-log fetch with the agent's key; not a harness path",
    ),
    "ee/voice/temporal/activities/voice_small.py": (
        5,
        "legacy voice simulation of the Agents page; out of scope",
    ),
    "simulate/models/agent_definition.py": (1, "the row's masked display"),
    "simulate/serializers/agent_definition.py": (
        1,
        "Agents-page serializer of the version's row",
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
        18,
        "the resolvers themselves and the version row's own accessors",
    ),
    "simulate/services/agent_versions.py": (
        2,
        "provider sync of an Agents-page version from its parent",
    ),
    "simulate/services/harness_agent_versions.py": (
        5,
        "the helper: its one read, and the record's own check before any marker",
    ),
    "simulate/services/hosted_runner.py": (
        3,
        "legacy simulate runner; out of scope",
    ),
    "simulate/services/provider_profile.py": (
        2,
        "profile read; the harness launch skips it for a withheld row",
    ),
    "simulate/services/voice_binding.py": (1, "Agents-page voice binding"),
    "simulate/services/voice_binding_writer.py": (
        1,
        "writes the version's row, reads none",
    ),
    "simulate/temporal/activities/hosted_runner.py": (
        2,
        "legacy simulate runner activity; out of scope",
    ),
    "simulate/temporal/activities/test_execution.py": (
        2,
        "legacy test execution of the Agents page; out of scope",
    ),
    "simulate/temporal/activities/xl.py": (2, "legacy tool evaluation; out of scope"),
    "simulate/views/livekit_api.py": (3, "Agents-page LiveKit calls"),
    "simulate/views/run_test.py": (4, "legacy test runs of the Agents page"),
    "tracer/services/observability_providers.py": (
        1,
        "observability provider sync of the agent",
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
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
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
