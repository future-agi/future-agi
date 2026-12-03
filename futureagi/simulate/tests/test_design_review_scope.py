"""A design review only names agent versions of its own organization and workspace,
and a client cannot send the design state the platform writes."""

import copy
import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from simulate.models import (
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.agent_contracts import store_version_contract
from simulate.services.agent_reading_sandbox import read_version_contract
from simulate.services.harness_design_review import (
    AWAITING_APPROVAL,
    READING,
    READING_FAILED,
    _write,
    design_document,
    open_review_after_reading,
    stored_review,
)
from simulate.services.hosted_harness import create_hosted_job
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

pytestmark = pytest.mark.django_db

READ = {**copy.deepcopy(CONTRACT), "reading_inputs": {"commit": "a" * 40}}
AUTHORING = "simulate.services.agent_reading_sandbox.require_harness_authoring"
CLOSE_CONNECTIONS = "simulate.tasks.harness_agent_versions.close_old_connections"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"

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
        assert job.failure["code"] == "agent_design_missing"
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
        assert job.failure["code"] == "agent_design_missing"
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
