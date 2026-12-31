"""Support sessions can read native context runs but cannot start or share them."""

import json
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import transaction
from django.urls import include, path
from django.utils import timezone

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_r3 import (
    HubSkillNativeEvidence,
    HubSkillSpendReservation,
)
from model_hub.models.skills_hub_v12 import (
    HubSkillContextBinding,
    HubSkillContextCredential,
)
from model_hub.services.skills_hub.r3 import native_runs
from model_hub.services.skills_hub.v11.inventory import fingerprint
from model_hub.services.skills_hub.v11.suites import save_suite
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.versions import persist_immutable_version_locked
from model_hub.tests.skills_hub.r3_l04 import conftest as native_fixtures
from model_hub.tests.skills_hub.test_credentials_and_webhooks_support_session import (
    assert_support_session_refused,
    support_client,
)
from simulate.models.hosted_harness import HostedHarnessAttempt, HostedHarnessJob
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
native_configuration = native_fixtures.native_configuration
LINKED_SKILL_ID = str(uuid4())
STORED_ROWS = (
    HubSkillContextBinding.objects,
    HubSkillContextCredential.objects,
    HubSkillNativeEvidence.objects,
    HubSkillSpendReservation.objects,
    HostedHarnessJob.no_workspace_objects,
    HostedHarnessAttempt.no_workspace_objects,
)


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture(autouse=True)
def dispatch(settings, monkeypatch):
    """A configured runtime whose launch call is recorded instead of sent."""
    settings.SKILLS_NATIVE_RUNTIME_URL = "https://runtime.invalid"
    settings.SKILLS_NATIVE_CALLBACK_URL = "https://callback.invalid"
    settings.SKILLS_NATIVE_RUNTIME_NAME = "synthetic-runtime"
    launch = Mock()
    monkeypatch.setattr(native_runs, "_dispatch", launch)
    return launch


@pytest.fixture
def owner(user, workspace):
    return sign_in(user, workspace=workspace)


@pytest.fixture
def support(user, workspace):
    return support_client(user, workspace)


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="native-runs-member",
    )


@pytest.fixture
def viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="native-runs-viewer",
    )


@pytest.fixture
def context(organization, workspace, hub_actor):
    """Two published versions that both carry the skill the case expects."""
    skill = HubSkill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="native-context",
        description="Synthetic standing policy",
        kind="agent_context",
    )
    descriptor = {
        "schema": 1,
        "kind": "agent_context",
        "name": skill.name,
        "description": "Synthetic standing policy",
        "entrypoint": "AGENTS.md",
        "owned_paths": ["AGENTS.md"],
        "links": [{"skill_id": LINKED_SKILL_ID, "mount": "skills/refunds/"}],
    }
    for number in (1, 2):
        with transaction.atomic():
            persist_immutable_version_locked(
                skill=HubSkill.no_workspace_objects.select_for_update().get(
                    pk=skill.pk
                ),
                actor=hub_actor,
                files=[
                    {"path": "AGENTS.md", "content": f"Policy version {number}.\n"},
                    {
                        "path": "skills/refunds/SKILL.md",
                        "content": "---\nname: refunds\n---\n\nIssue the refund.\n",
                    },
                    {
                        "path": ".futureagi/context.json",
                        "content": json.dumps(descriptor),
                    },
                ],
                note="Synthetic fixture",
                parent_number=number - 1 or None,
                origin_number=number - 1 or None,
                description=descriptor["description"],
                frontmatter={},
                checks={
                    "summary": {"errors": 0, "warnings": 0, "infos": 0},
                    "items": [],
                },
                source={"type": "test"},
            )
    return skill


@pytest.fixture
def case_id(user, organization, workspace, context, native_configuration):
    """One reviewed case with every input a native run needs."""
    identity = str(uuid4())
    expectation = {"schema": 1, "skill_id": LINKED_SKILL_ID, "action": "issue_refund"}
    state = {native_configuration["state_schema"]: {"order": "synthetic"}}
    save_suite(
        principal=SkillPrincipal(
            SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
        ),
        skill_id=context.pk,
        revision=0,
        cases=[
            {
                "id": identity,
                "title": "Refund request",
                "source_group_id": "synthetic",
                "prompt": "Refund the synthetic order.",
                "fixtures": [
                    {
                        "id": str(uuid4()),
                        "name": native_runs.EXPECTATION_FIXTURE,
                        "text": json.dumps(expectation),
                    },
                    {"id": str(uuid4()), "name": "state", "text": json.dumps(state)},
                ],
                "expected_trigger": None,
                "checks": [
                    {
                        "id": str(uuid4()),
                        "kind": "contains",
                        "critical": True,
                        "config": {"text": "refund", "case_sensitive": False},
                    }
                ],
                "reviewed": True,
            }
        ],
    )
    return identity


@pytest.fixture
def evidence(user, organization, workspace, context, native_configuration):
    """A finished private run owned by the user support signs in as."""
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=str(uuid4()),
        request_digest="sha256:" + "a" * 64,
        schema_version="test-only",
        payload={},
        seed=0,
        scenario_count=2,
        artifact_level="none",
        max_artifact_bytes=0,
        deadline_at=timezone.now() + timedelta(minutes=5),
        state="completed",
    )
    return HubSkillNativeEvidence.objects.create(
        organization=organization,
        workspace=workspace,
        skill=context,
        owner=user,
        simulation_job=job,
        candidate_digest="sha256:" + "b" * 64,
        execution_fingerprint="sha256:" + "c" * 64,
        configuration={
            "schema": 1,
            "digest": fingerprint(native_configuration),
            "native": native_configuration,
        },
        planned_matrix=[],
        payload_expires_at=timezone.now() + timedelta(days=1),
    )


def native_url(context_id, suffix):
    return f"/model-hub/skills/contexts/{context_id}/native/{suffix}"


def start(client, context, body):
    return client.post(
        native_url(context.pk, "runs/"),
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )


def share(client, context, evidence_id):
    return client.post(
        native_url(context.pk, f"runs/{evidence_id}/share/"),
        {"acknowledge_snapshot_sharing": True},
        format="json",
    )


def prepare_plan(client, context, case_id, configuration):
    """Register and configure the application as ``client``; return a plan body."""
    created = client.post(
        native_url(context.pk, "targets/"), {"version": 2}, format="json"
    )
    assert created.status_code == 201, created.data
    target = created.data["result"]
    qualified = client.put(
        native_url(context.pk, f"targets/{target['binding_id']}/"),
        {"revision": target["revision"], "configuration": configuration},
        format="json",
    )
    assert qualified.status_code == 200, qualified.data
    target = qualified.data["result"]
    assert target["qualified"] is True
    return {
        "binding_id": target["binding_id"],
        "binding_revision": target["revision"],
        "candidate_version": 2,
        "baselines": {"reference": 1},
        "case_ids": [case_id],
        "repetitions": 1,
    }


def run_body(client, context, plan):
    """Preview ``plan`` as ``client`` and accept exactly what it returned."""
    preview = client.post(native_url(context.pk, "preview/"), plan, format="json")
    assert preview.status_code == 200, preview.data
    assert preview.data["result"]["reproducible"] is True, preview.data
    return {
        **plan,
        "execution_fingerprint": preview.data["result"]["execution_fingerprint"],
        "acknowledge_spend": True,
    }


def stored_rows():
    return [list(rows.order_by("pk").values()) for rows in STORED_ROWS]


def write_every_route(client, context_id):
    """An empty body to each guarded write, with ids that match nothing."""
    return [
        client.post(native_url(context_id, "targets/"), {}, format="json"),
        client.put(native_url(context_id, f"targets/{uuid4()}/"), {}, format="json"),
        client.post(native_url(context_id, "runs/"), {}, format="json"),
        client.post(
            native_url(context_id, f"runs/{uuid4()}/share/"), {}, format="json"
        ),
    ]


def test_support_session_cannot_register_or_configure_an_application(
    owner, support, context, native_configuration
):
    targets_url = native_url(context.pk, "targets/")
    initial_rows = stored_rows()
    refused = support.post(targets_url, {"version": 2}, format="json")
    assert_support_session_refused(refused)
    assert stored_rows() == initial_rows

    created = owner.post(targets_url, {"version": 2}, format="json")
    assert created.status_code == 201, created.data
    target_url = f"{targets_url}{created.data['result']['binding_id']}/"
    body = {"revision": 1, "configuration": native_configuration}
    registered_rows = stored_rows()
    refused = support.put(target_url, body, format="json")
    assert_support_session_refused(refused)
    assert stored_rows() == registered_rows

    configured = owner.put(target_url, body, format="json")
    assert configured.status_code == 200, configured.data
    assert configured.data["result"]["revision"] == 2


def test_support_session_cannot_start_a_native_run(
    owner,
    support,
    context,
    case_id,
    native_configuration,
    workspace_spend_policy,
    dispatch,
    django_capture_on_commit_callbacks,
):
    plan = prepare_plan(owner, context, case_id, native_configuration)
    body = run_body(owner, context, plan)
    initial_rows = stored_rows()

    with django_capture_on_commit_callbacks(execute=True):
        refused = start(support, context, body)
    assert_support_session_refused(refused)
    assert stored_rows() == initial_rows
    dispatch.assert_not_called()

    with django_capture_on_commit_callbacks(execute=True):
        accepted = start(owner, context, body)
    assert accepted.status_code == 202, accepted.data
    dispatch.assert_called_once()


def test_support_session_cannot_share_a_native_run(owner, support, context, evidence):
    initial_rows = stored_rows()
    assert_support_session_refused(share(support, context, evidence.pk))
    assert stored_rows() == initial_rows
    evidence.refresh_from_db()
    assert evidence.visibility == "private"
    assert evidence.shared_at is None

    shared = share(owner, context, evidence.pk)
    assert shared.status_code == 200, shared.data
    evidence.refresh_from_db()
    assert evidence.visibility == "workspace"


def test_support_session_is_refused_before_the_context_lookup(owner, support):
    unknown_context = uuid4()
    for response in write_every_route(support, unknown_context):
        assert_support_session_refused(response)
    for response in write_every_route(owner, unknown_context):
        assert response.status_code == 404, response.data


def test_support_session_can_read_and_preview_native_runs(
    owner, support, context, case_id, evidence, native_configuration, monkeypatch
):
    plan = prepare_plan(owner, context, case_id, native_configuration)
    monkeypatch.setattr(
        native_runs,
        "runtime_configuration",
        lambda **_kwargs: {"configuration": native_configuration},
    )
    initial_rows = stored_rows()

    targets = support.get(native_url(context.pk, "targets/"))
    assert targets.status_code == 200, targets.data
    target_rows = targets.data["result"]["targets"]
    assert [row["binding_id"] for row in target_rows] == [plan["binding_id"]]
    runtime = support.get(native_url(context.pk, "runtime-configuration/"))
    assert runtime.status_code == 200, runtime.data
    runs = support.get(native_url(context.pk, "runs/"))
    assert runs.status_code == 200, runs.data
    assert [row["id"] for row in runs.data["result"]["results"]] == [str(evidence.pk)]
    run = support.get(native_url(context.pk, f"runs/{evidence.pk}/"))
    assert run.status_code == 200, run.data
    assert run.data["result"]["visibility"] == "private"
    run_body(support, context, plan)

    assert stored_rows() == initial_rows


def test_workspace_member_can_configure_start_and_share_a_native_run(
    member,
    workspace,
    context,
    case_id,
    native_configuration,
    workspace_spend_policy,
    dispatch,
    django_capture_on_commit_callbacks,
):
    client = sign_in(member, workspace=workspace)
    plan = prepare_plan(client, context, case_id, native_configuration)
    body = run_body(client, context, plan)

    with django_capture_on_commit_callbacks(execute=True):
        accepted = start(client, context, body)
    assert accepted.status_code == 202, accepted.data
    dispatch.assert_called_once()
    evidence = HubSkillNativeEvidence.objects.get(
        pk=accepted.data["result"]["evidence_id"]
    )
    assert evidence.owner_id == member.pk
    assert evidence.visibility == "private"

    shared = share(client, context, evidence.pk)
    assert shared.status_code == 200, shared.data
    assert shared.data["result"]["visibility"] == "workspace"


@pytest.mark.parametrize("client_for", [sign_in, support_client])
def test_viewer_keeps_the_workspace_write_refusal(
    viewer, workspace, context, client_for
):
    client = client_for(viewer, workspace=workspace)
    initial_rows = stored_rows()
    for response in write_every_route(client, context.pk):
        assert response.status_code == 403, response.data
        assert response.data["detail"] == WORKSPACE_WRITE_DENIED
        assert response.data["code"] != "support_session"
    assert stored_rows() == initial_rows
