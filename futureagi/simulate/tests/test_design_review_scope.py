"""A design review only names agent versions of its own organization and workspace,
a client cannot send the design or build state the platform writes, and a job reads
only the stored archives written for it."""

import copy
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from simulate.models import (
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.agent_contracts import (
    _frozen_authoring_archive,
    store_version_contract,
)
from simulate.services.agent_reading_sandbox import read_version_contract
from simulate.services.harness_build_retry import retryable
from simulate.services.harness_design_review import (
    AGENT_VERSION_UNAVAILABLE,
    AWAITING_APPROVAL,
    READING,
    READING_FAILED,
    _write,
    approve,
    create_design_review,
    design_document,
    open_review_after_reading,
    stored_review,
)
from simulate.services.harness_versioning import archives, versions
from simulate.services.harness_versioning.backfill import backfill_environment
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_conversation import environment_authoring_revision
from simulate.services.hosted_harness_gateway import (
    AuthoringArchiveKept,
    _authoring_archive_for,
    rewrite_authoring_scenarios,
)
from simulate.tasks.harness_agent_versions import read_agent_for_design_review
from simulate.tests.test_harness_agent_creation import _body as _create_body
from simulate.tests.test_harness_agent_creation import _post as _create
from simulate.tests.test_harness_agent_creation import gates  # noqa: F401
from simulate.tests.test_harness_design_review import CONTRACT
from simulate.tests.test_harness_design_review_reading import client  # noqa: F401
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
)
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

# A version-1 record, as the sandbox's reading writes it beside the contract.
READ = {
    **copy.deepcopy(CONTRACT),
    "reading_inputs": {
        "version": 1,
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "commit_sha": "a" * 40,
        },
        "subfolder": "",
        "evals_sha256": hashlib.sha256(b"[]").hexdigest(),
        "generic_harness_v1": True,
    },
}
AUTHORING = "simulate.services.agent_reading_sandbox.require_harness_authoring"
CLOSE_CONNECTIONS = "simulate.tasks.harness_agent_versions.close_old_connections"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"
BUILD_AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
STORED_READING = "simulate.services.agent_contracts.stored_read_contract"
AUTHORED = archives.pack_archive(
    {"contract.json": b'{"agent": "other"}', "scenarios/one/scenario.json": b"{}"}
)
SEALED = archives.pack_archive({versions.SEALED_MANIFEST: b'{"digest": "other"}'})

run_reading = read_agent_for_design_review._original_func


@pytest.fixture
def other_workspace(user, organization):
    return Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _read_version(user, workspace, name, *, read=True):
    """An agent version in ``workspace``, its agent already read unless ``read`` is
    false."""
    version = _agent_version(_definition(user, workspace, name=name))
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=version.agent_definition,
        organization=version.organization,
        workspace=workspace,
        hash="sha256:" + "a" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
    )
    AgentVersionSetup.no_workspace_objects.create(
        agent_version=version, status=AgentVersionSetup.Status.STORED
    )
    if not read:
        return version
    assert store_version_contract(
        organization_id=version.organization_id,
        agent_version_id=version.id,
        contract=READ,
    )
    return version


def _job_naming(user, workspace, version, status):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=4),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    _write(
        job,
        {
            "status": status,
            "agent_version_id": str(version.id),
            "created_at": timezone.now().isoformat(),
        },
    )
    job.save(update_fields=["payload", "updated_at"])
    return job


class TestReviewNamingAnotherWorkspacesAgent:
    def test_the_design_page_names_only_an_agent_of_the_jobs_workspace(
        self, user, workspace, other_workspace, storage
    ):
        own = _read_version(user, workspace, "Own agent")
        other = _read_version(user, other_workspace, "Other agent")
        shown = _job_naming(user, workspace, own, AWAITING_APPROVAL)
        hidden = _job_naming(user, workspace, other, AWAITING_APPROVAL)

        assert design_document(shown)["brief"]["agent"]["name"] == "Own agent"
        assert design_document(hidden)["brief"]["agent"] is None

    def test_a_reading_of_the_jobs_own_agent_opens_its_design(
        self, user, workspace, storage
    ):
        own = _read_version(user, workspace, "Own agent")
        job = _job_naming(user, workspace, own, READING)

        assert open_review_after_reading(str(job.id)) == "opened"

        job.refresh_from_db()
        assert stored_review(job)["status"] == AWAITING_APPROVAL

    def test_a_reading_of_another_workspaces_agent_opens_no_design(
        self, user, workspace, other_workspace, storage
    ):
        other = _read_version(user, other_workspace, "Other agent")
        job = _job_naming(user, workspace, other, READING)

        assert open_review_after_reading(str(job.id)) == "failed"

        job.refresh_from_db()
        review = stored_review(job)
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == AGENT_VERSION_UNAVAILABLE
        assert job.failure["retryable"] is False
        assert "Build again" not in job.failure["message"]
        assert review["status"] == READING_FAILED
        assert "proposal" not in review
        assert "reviewed_contract_key" not in review

    def test_a_reading_for_the_job_does_not_read_another_workspaces_agent(
        self, user, workspace, other_workspace, storage
    ):
        other = _read_version(user, other_workspace, "Other agent")
        job = _job_naming(user, workspace, other, READING)

        with patch(AUTHORING) as authoring:
            scoped = read_version_contract(other.id, environment_id=job.id)
            unscoped = read_version_contract(other.id)

        assert (scoped.status, scoped.code) == ("skipped", "not_found")
        assert (unscoped.status, unscoped.code) == ("skipped", "already_stored")
        authoring.assert_not_called()

    def test_the_reading_task_leaves_another_workspaces_agent_unread(
        self, user, workspace, other_workspace, storage
    ):
        other = _read_version(user, other_workspace, "Other agent", read=False)
        job = _job_naming(user, workspace, other, READING)

        with (
            patch(CLOSE_CONNECTIONS),
            patch(ACTIVITY_INFO, return_value=None),
            patch(AUTHORING) as authoring,
        ):
            outcome = run_reading(str(job.id))

        assert outcome == "failed"
        authoring.assert_not_called()
        job.refresh_from_db()
        assert job.failure["code"] == AGENT_VERSION_UNAVAILABLE
        assert job.failure["retryable"] is False
        assert "proposal" not in stored_review(job)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (
            "design_edits",
            {
                "status": "approved",
                "proposal_digest": "d" * 64,
                "edits": [{"op": "remove", "section": "tools", "index": 0}],
            },
        ),
        ("suggested_evals", ["tone"]),
    ],
)
def test_a_client_cannot_send_design_state_the_platform_writes(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    settings,
    key,
    value,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"

    response = _create(
        client, workspace, _create_body(metadata={"name": "x", key: value})
    )

    assert response.status_code == 400
    assert b"metadata contains reserved execution-control keys" in response.content
    assert not HostedHarnessJob.no_workspace_objects.filter(
        workspace=workspace
    ).exists()
    gates.start.assert_not_called()


# --- another organization ------------------------------------------------------------


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Other Organization")


@pytest.fixture
def other_member(other_organization):
    return User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Member",
        organization=other_organization,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.fixture
def other_organization_workspace(other_organization, other_member):
    return Workspace.objects.create(
        name="Other Organization Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_member,
    )


@pytest.fixture
def other_build(other_organization, other_organization_workspace):
    """A build of the other organization, whose archives are stored under its id."""
    job, _ = create_hosted_job(
        other_organization,
        _v1_payload(scenario_count=4),
        idempotency_key=uuid.uuid4().hex,
        workspace=other_organization_workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    return job


@pytest.fixture
def other_version(other_member, other_organization_workspace, storage):
    return _read_version(
        other_member, other_organization_workspace, "Other organization agent"
    )


def _other_keys(build):
    prefix = f"{build.organization_id}/{build.id}"
    return {
        "authoring_object_key": f"harness-authoring/{prefix}/{'a' * 64}.tar.gz",
        "sealed_bundle_object_key": f"harness-sealed/{prefix}/{'b' * 64}.tar.gz",
    }


def _job_with_metadata(user, workspace, **metadata):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=4),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    payload = dict(job.payload)
    payload["metadata"] = {**(payload.get("metadata") or {}), **metadata}
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
    job.refresh_from_db()
    return job


@pytest.mark.parametrize(
    "key",
    [
        "authoring_object_key",
        "sealed_bundle_object_key",
        "authoring_revision",
        "assembly",
        "seeded_contract",
        "build_agent_version_id",
        "default_pairs",
        "default_pair_sealed",
    ],
)
def test_a_job_cannot_name_another_organizations_build_state_at_creation(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    settings,
    other_build,
    other_version,
    key,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"
    keys = _other_keys(other_build)
    value = {
        **keys,
        "authoring_revision": "sha256:" + "c" * 64,
        "assembly": {"outcome": "hit", "archive_key": keys["authoring_object_key"]},
        "seeded_contract": True,
        "build_agent_version_id": str(other_version.id),
        "default_pairs": {
            f"{uuid.uuid4()}:{uuid.uuid4()}": {
                "key": keys["authoring_object_key"],
                "sealed_key": keys["sealed_bundle_object_key"],
                "revision": "r",
                "sealed": True,
            }
        },
        "default_pair_sealed": False,
    }[key]

    response = _create(
        client, workspace, _create_body(metadata={"name": "x", key: value})
    )

    assert response.status_code == 400
    assert b"metadata contains reserved execution-control keys" in response.content
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    gates.start.assert_not_called()


class TestArchivesOfAnotherOrganization:
    def test_no_reader_follows_a_key_under_another_organizations_build(
        self, user, workspace, storage, other_build
    ):
        keys = _other_keys(other_build)
        storage.objects[keys["authoring_object_key"]] = AUTHORED
        storage.objects[keys["sealed_bundle_object_key"]] = SEALED
        job = _job_with_metadata(user, workspace, **keys)
        metadata = job.payload["metadata"]

        assert archives.own_authoring_key(job) == ""
        assert archives.own_sealed_key(job, metadata) == ""
        assert _frozen_authoring_archive(job) is None
        assert environment_authoring_revision(job) == ""
        assert versions._sealed(job, archives.split_authoring({}), metadata) == {}
        assert backfill_environment(job.id).outcome == "no_archive"
        with pytest.raises(HostedHarnessError) as unread:
            _authoring_archive_for(job)
        assert unread.value.code == "authoring_artifacts_not_found"
        with pytest.raises(AuthoringArchiveKept):
            rewrite_authoring_scenarios(
                job, [{"scenario_key": "one", "instruction": "call about a refund"}]
            )
        job.refresh_from_db()
        kept = job.payload["metadata"]["authoring_object_key"]
        assert kept == keys["authoring_object_key"]

    def test_the_jobs_own_archive_is_still_read(self, user, workspace, storage):
        job = _job_with_metadata(user, workspace)
        own = f"harness-authoring/{job.organization_id}/{job.id}/{'d' * 64}.tar.gz"
        payload = dict(job.payload)
        payload["metadata"] = {**payload["metadata"], "authoring_object_key": own}
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
        job.refresh_from_db()
        storage.objects[own] = AUTHORED

        assert archives.own_authoring_key(job) == own
        assert _frozen_authoring_archive(job) == AUTHORED
        assert _authoring_archive_for(job) == AUTHORED

    def test_a_kept_pair_under_another_organizations_build_is_not_replayed(
        self, user, workspace, storage, settings, other_build
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        keys = _other_keys(other_build)
        storage.objects[keys["authoring_object_key"]] = AUTHORED
        environment_version = SimpleNamespace(id=uuid.uuid4())
        suite_version = SimpleNamespace(id=uuid.uuid4())
        name = f"{environment_version.id}:{suite_version.id}"
        job = _job_with_metadata(user, workspace)
        metadata = {
            "default_pairs": {
                name: {
                    "key": keys["authoring_object_key"],
                    "revision": "r",
                    "sealed": True,
                }
            }
        }

        with (
            patch.object(versions, "_default_runtime", return_value=None),
            pytest.raises(HostedHarnessError) as refused,
        ):
            versions.pair_archive(
                job, metadata, environment_version, suite_version, "environment"
            )

        assert refused.value.code == "rollback_unavailable"

    def test_a_kept_pair_of_the_job_drops_another_organizations_bundle(
        self, user, workspace, storage, other_build
    ):
        keys = _other_keys(other_build)
        storage.objects[keys["sealed_bundle_object_key"]] = SEALED
        job = _job_with_metadata(user, workspace)
        own = f"harness-authoring/{job.organization_id}/{job.id}/{'d' * 64}.tar.gz"
        storage.objects[own] = AUTHORED
        environment_version = SimpleNamespace(id=uuid.uuid4())
        suite_version = SimpleNamespace(id=uuid.uuid4())
        name = f"{environment_version.id}:{suite_version.id}"
        metadata = {
            "default_pairs": {
                name: {
                    "key": own,
                    "sealed_key": keys["sealed_bundle_object_key"],
                    "revision": "r",
                    "sealed": True,
                }
            }
        }

        pair = versions.pair_archive(
            job, metadata, environment_version, suite_version, "environment"
        )

        assert (pair.key, pair.sealed, pair.sealed_key) == (own, True, "")


def test_a_run_reads_its_environments_keys_and_nothing_else():
    organization_id, environment_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run = SimpleNamespace(
        id=run_id, organization_id=organization_id, environment_id=environment_id
    )
    other = uuid.uuid4()
    roots = archives.AUTHORING_KEY_ROOTS

    def own(key):
        return archives.own_key(run, key, roots) == key

    assert own(f"harness-authoring/{organization_id}/{environment_id}/x.tar.gz")
    assert own(f"harness-assembled/{organization_id}/{environment_id}/x.tar.gz")
    assert own(f"harness-authoring/{organization_id}/{run_id}/pin/x.tar.gz")
    assert own(f"harness-authoring/{organization_id}/{environment_id}.tar.gz")
    assert not own(f"harness-authoring/{other}/{environment_id}/x.tar.gz")
    assert not own(f"harness-authoring/{organization_id}/{other}/x.tar.gz")
    assert not own(f"harness-sealed/{organization_id}/{environment_id}/x.tar.gz")
    assert not own(f"harness-authoring/{organization_id}/{environment_id}/../x")
    assert not own(f"harness-authoring/{organization_id}/{environment_id}//x")
    assert not own("harness/environments/authored.tar.gz")


class TestAgentOfAnotherOrganization:
    def test_a_reading_of_another_organizations_agent_fails_for_good(
        self, user, workspace, other_version
    ):
        job = _job_naming(user, workspace, other_version, READING)

        assert open_review_after_reading(str(job.id)) == "failed"

        job.refresh_from_db()
        assert (job.failure["code"], job.failure["retryable"]) == (
            AGENT_VERSION_UNAVAILABLE,
            False,
        )
        assert "proposal" not in stored_review(job)
        assert retryable(job) is False

    def test_the_design_page_does_not_read_another_organizations_agent(
        self, user, workspace, other_version
    ):
        job = _job_naming(user, workspace, other_version, AWAITING_APPROVAL)
        _write(
            job,
            {
                **stored_review(job),
                "source_contract_key": "agent-contracts/elsewhere.json",
                "source_reading": "earlier",
            },
        )
        job.save(update_fields=["payload", "updated_at"])

        with patch(STORED_READING) as reading:
            document = design_document(job)

        assert document["agent_changed"] is False
        assert document["brief"]["agent"] is None
        reading.assert_not_called()

    def test_a_design_naming_another_organizations_agent_is_not_approved(
        self, user, workspace, storage, other_version
    ):
        job, _ = create_hosted_job(
            user.organization,
            _v1_payload(scenario_count=6),
            idempotency_key=uuid.uuid4().hex,
            workspace=workspace,
            state=HostedHarnessJob.State.RECEIVED,
        )
        create_design_review(
            job, SimpleNamespace(agent_version_id=other_version.id), READ
        )

        with (
            patch(BUILD_AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            approve(
                job,
                user=user,
                base_url="https://platform.example.com",
                revision=design_document(job)["revision"],
            )

        assert refused.value.code == AGENT_VERSION_UNAVAILABLE
        start.assert_not_called()
        job.refresh_from_db()
        assert stored_review(job)["status"] == AWAITING_APPROVAL
