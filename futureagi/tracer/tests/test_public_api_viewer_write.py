"""Public API writes follow the caller's workspace role, by key and by session.

A key and a browser session of the same person get the same answer: a
Workspace Viewer cannot change anything through ``/tracer/public/v1/``, and a
Workspace Member can. Making an organization Member a Viewer without sending
``workspace_access`` lowers the person's workspace roles to Workspace Viewer,
so a key made before the change stops writing at once. Sending
``workspace_access`` keeps the roles it names. Viewers can still make keys and
read with them.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.member_role_service import update_member_role
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests.personal_keys import session_client_for
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Dataset
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.monitor import UserAlertMonitor
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

BASE = "/tracer/public/v1/projects"
GENERATE_URL = "/accounts/key/generate_secret_key/"
ROLE_URL = "/accounts/organization/members/role/"

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# people, keys and traces
# ---------------------------------------------------------------------------


def _person(organization, workspace, org_level, ws_level):
    """A fresh person with one organization row and one workspace row."""
    person = User.objects.create_user(
        email=f"vw-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Viewer Write Person",
        organization=organization,
        organization_role=Level.to_org_string(org_level),
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=Level.to_org_string(org_level),
        level=org_level,
        is_active=True,
    )
    create_workspace_membership(
        workspace=workspace,
        user=person,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=membership,
        is_active=True,
    )
    return person


def _mint(person, organization, workspace, **body):
    """Make a key the way its owner does: a signed-in POST to the key route."""
    response = session_client_for(person, organization, workspace).post(
        GENERATE_URL,
        {"key_name": f"key {uuid.uuid4().hex[:8]}", **body},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=result["api_key"], HTTP_X_SECRET_KEY=result["secret_key"]
    )
    # The route helpers below give the key's person what the app itself needs
    # (a queue role), so only the workspace rule can refuse them.
    client.key_person = person
    row = OrgApiKey._base_manager.get(pk=result["key_id"])
    return SimpleNamespace(client=client, row=row)


def _trace(project, name="trace"):
    trace = Trace.no_workspace_objects.create(project=project, name=name)
    ObservationSpan.no_workspace_objects.create(
        id=uuid.uuid4().hex,
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now() - timedelta(minutes=10),
    )
    return trace


def _alive(trace):
    trace = Trace.all_objects.get(pk=trace.pk)
    spans = ObservationSpan.all_objects.filter(trace_id=trace.pk)
    return not trace.deleted and not any(span.deleted for span in spans)


def _tags(trace):
    return Trace.all_objects.get(pk=trace.pk).tags


def _bulk_delete(client, project, trace):
    return client.post(
        f"{BASE}/{project.id}/traces/delete",
        {"trace_ids": [str(trace.id)]},
        format="json",
    )


def _delete_with_slash(client, project, trace):
    return client.delete(f"{BASE}/{project.id}/traces/{trace.id}/")


def _delete_without_slash(client, project, trace):
    return client.delete(f"{BASE}/{project.id}/traces/{trace.id}")


def _tag(client, project, trace):
    return client.post(
        f"{BASE}/{project.id}/traces/tags/",
        {"trace_ids": [str(trace.id)], "add": ["reviewed"]},
        format="json",
    )


def _add_dataset_items(client, project, trace):
    dataset = Dataset.no_workspace_objects.create(
        name=f"Viewer Write {uuid.uuid4().hex[:8]}",
        organization=project.organization,
        workspace=project.workspace,
    )
    return client.post(
        f"{BASE}/{project.id}/datasets/{dataset.id}/items/",
        {"trace_ids": [str(trace.id)]},
        format="json",
    )


def _comment_create(client, project, trace):
    return client.post(
        f"{BASE}/{project.id}/comments/",
        {"trace_id": str(trace.id), "body": "A comment"},
        format="json",
    )


def _post_model_price(client, project, trace):
    return client.post(
        "/tracer/public/v1/model-prices/",
        {
            "model_name": "any-model",
            "input_price_per_million": 1.0,
            "output_price_per_million": 2.0,
        },
        format="json",
    )


def _post_score_config(client, project, trace):
    return client.post(
        "/tracer/public/v1/score-configs/",
        {"name": "any-label", "type": "thumbs_up_down"},
        format="json",
    )


def _read(client, project):
    return client.get(f"{BASE}/{project.id}/traces/")


def _start_export(client, project, trace):
    now = timezone.now()
    return client.post(
        f"{BASE}/{project.id}/exports/",
        {"from": (now - timedelta(days=1)).isoformat(), "to": now.isoformat()},
        format="json",
    )


def _pause_schedule(client, project, trace):
    from tracer.models.export_schedule import ExportSchedule

    schedule = ExportSchedule.objects.create(
        project=project,
        row_type="traces",
        interval="hourly",
        destination={},
        encrypted_credentials=b"sealed",
    )
    return client.post(
        f"{BASE}/{project.id}/export-schedules/{schedule.id}/pause/", format="json"
    )


def _resume_schedule(client, project, trace):
    from tracer.models.export_schedule import ExportSchedule

    schedule = ExportSchedule.objects.create(
        project=project,
        row_type="traces",
        interval="hourly",
        destination={},
        encrypted_credentials=b"sealed",
        enabled=False,
    )
    return client.post(
        f"{BASE}/{project.id}/export-schedules/{schedule.id}/resume/", format="json"
    )


def _schedule_states(project):
    from tracer.models.export_schedule import ExportSchedule

    schedules = ExportSchedule.objects.filter(project=project)
    return list(schedules.values_list("enabled", flat=True))


# A refused schedule route leaves the switch where its helper set it: on for
# pause, off for resume.
SCHEDULE_STATE_AFTER_REFUSAL = {
    "pause_export_schedule": [True],
    "resume_export_schedule": [False],
}


def _session_delete(client, project, trace):
    session_id = trace.session_id or uuid.uuid4()
    return client.post(
        f"{BASE}/{project.id}/threads/{session_id}/delete/",
        {"confirm": True},
        format="json",
    )


def _managed_queue(client, project):
    """A queue of ``project`` that the key's person manages."""
    from model_hub.models.annotation_queues import (
        AnnotationQueue,
        AnnotationQueueAnnotator,
    )
    from model_hub.models.choices import AnnotatorRole

    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Write route queue {uuid.uuid4().hex[:8]}",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )
    role = AnnotatorRole.MANAGER.value
    AnnotationQueueAnnotator.objects.create(
        queue=queue, user=client.key_person, role=role, roles=[role]
    )
    return queue


def _queue_add_items(client, project, trace):
    queue = _managed_queue(client, project)
    return client.post(
        f"{BASE}/{project.id}/annotation-queues/{queue.id}/items/",
        {"items": [{"object_type": "trace", "object_id": str(trace.id)}]},
        format="json",
    )


def _queue_complete_item(client, project, trace):
    # The person manages the queue and has scored the item on its required
    # label, so the app's own complete checks would pass.
    from model_hub.models.annotation_queues import AnnotationQueueLabel, QueueItem
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score

    queue = _managed_queue(client, project)
    label = AnnotationsLabels.objects.create(
        name=f"Write route label {uuid.uuid4().hex[:8]}",
        type="thumbs_up_down",
        settings={},
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )
    AnnotationQueueLabel.objects.create(
        queue=queue, label=label, order=0, required=True
    )
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type="trace",
        trace=trace,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
    )
    Score.objects.create(
        source_type="trace",
        trace=trace,
        label=label,
        annotator=client.key_person,
        value={"value": "up"},
        score_source="human",
        queue_item=item,
        organization=project.organization,
        workspace=project.workspace,
    )
    return client.post(
        f"{BASE}/{project.id}/annotation-queues/{queue.id}/items/{item.id}/complete/"
    )


def _eval_task(project, **fields):
    from tracer.models.eval_task import EvalTask

    return EvalTask.objects.create(project=project, name="Viewer Write", **fields)


def _pause_eval_task(client, project, trace):
    task = _eval_task(project, status="running")
    return client.post(
        f"{BASE}/{project.id}/eval-tasks/{task.id}/pause/", {}, format="json"
    )


def _resume_eval_task(client, project, trace):
    task = _eval_task(project, status="paused")
    return client.post(
        f"{BASE}/{project.id}/eval-tasks/{task.id}/resume/", {}, format="json"
    )


def _create_eval_task(client, project, trace):
    from tracer.tests.eval_task_factories import make_config, make_template

    template = make_template(
        organization=project.organization, workspace=project.workspace
    )
    config = make_config(project=project, template=template, name="Viewer Write")
    return client.post(
        f"{BASE}/{project.id}/eval-tasks/",
        {
            "name": "Viewer Write",
            "eval_config_ids": [str(config.id)],
            "sampling_rate": 100.0,
            "run_type": "continuous",
        },
        format="json",
    )


def _project_monitor(project, is_mute):
    return UserAlertMonitor.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        name=f"Viewer Write {uuid.uuid4().hex[:8]}",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=10.0,
        alert_frequency=15,
        is_mute=is_mute,
    )


def _monitor_mute(client, project, trace):
    monitor = _project_monitor(project, is_mute=False)
    return client.post(
        f"{BASE}/{project.id}/monitors/{monitor.id}/mute/", {}, format="json"
    )


def _monitor_unmute(client, project, trace):
    monitor = _project_monitor(project, is_mute=True)
    return client.post(
        f"{BASE}/{project.id}/monitors/{monitor.id}/unmute/", {}, format="json"
    )


def _automation_rule(client, project, enabled):
    """A rule on a queue of ``project`` that the key's person manages."""
    from model_hub.models.annotation_queues import AutomationRule

    return AutomationRule.no_workspace_objects.create(
        name=f"Viewer Write {uuid.uuid4().hex[:8]}",
        destination="queue",
        queue=_managed_queue(client, project),
        project=project,
        organization=project.organization,
        source_type="trace",
        conditions={"filter": [], "scope": {"project_id": str(project.id)}},
        enabled=enabled,
    )


def _enable_automation_rule(client, project, trace):
    rule = _automation_rule(client, project, enabled=False)
    return client.post(
        f"{BASE}/{project.id}/automation-rules/{rule.id}/enable/", {}, format="json"
    )


def _disable_automation_rule(client, project, trace):
    rule = _automation_rule(client, project, enabled=True)
    return client.post(
        f"{BASE}/{project.id}/automation-rules/{rule.id}/disable/", {}, format="json"
    )


# Every public/v1 write route: the bulk POST, the session POST and DELETE on
# the trace detail route, with and without the trailing slash, the bulk tag
# POST, the dataset items POST, the comment POST, the export start, the
# export schedule and eval task pause and resume, the eval task create POST,
# the model-prices POST, the score-configs POST, the two annotation queue
# POSTs, the monitor mute and unmute POSTs and the automation rule enable and
# disable POSTs (tracer/urls.py).
WRITE_ROUTES = {
    "post_model_price": _post_model_price,
    "post_score_config": _post_score_config,
    "bulk_delete": _bulk_delete,
    "comment_create": _comment_create,
    "dataset_items": _add_dataset_items,
    "session_delete": _session_delete,
    "delete_with_slash": _delete_with_slash,
    "delete_without_slash": _delete_without_slash,
    "monitor_mute": _monitor_mute,
    "monitor_unmute": _monitor_unmute,
    "start_export": _start_export,
    "pause_export_schedule": _pause_schedule,
    "resume_export_schedule": _resume_schedule,
    "tag": _tag,
    "queue_add_items": _queue_add_items,
    "queue_complete_item": _queue_complete_item,
    "pause_eval_task": _pause_eval_task,
    "resume_eval_task": _resume_eval_task,
    "create_eval_task": _create_eval_task,
    "enable_automation_rule": _enable_automation_rule,
    "disable_automation_rule": _disable_automation_rule,
}


def _demote(owner, organization, person, org_level, **workspace_access):
    """Change ``person``'s organization level through the role service."""
    set_workspace_context(organization=organization, user=owner)
    return update_member_role(
        organization=organization,
        actor=owner,
        target_user_id=person.id,
        org_level=org_level,
        **workspace_access,
    )


def _workspace_level(person, workspace):
    return WorkspaceMembership._base_manager.get(user=person, workspace=workspace).level


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Viewer Write {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def member(organization, workspace, user):
    return _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)


@pytest.fixture
def viewer(organization, workspace, user):
    """A Viewer of the organization and of the project's workspace."""
    return _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)


@pytest.fixture(autouse=True)
def stub_query(monkeypatch):
    """Reads are checked for access, not ClickHouse: answer every list."""
    import tracer.views.public_query as public_query

    monkeypatch.setattr(
        public_query,
        "list_resource",
        lambda *a, **k: SimpleNamespace(data=[], next_cursor=None, has_more=False),
    )


# ---------------------------------------------------------------------------
# a Member made a Viewer stops writing, by key and by session
# ---------------------------------------------------------------------------


class TestDemotedMember:
    def test_key_refused_after_owner_demoted_to_viewer(
        self, member, user, organization, workspace, project
    ):
        key = _mint(member, organization, workspace)
        first, second = _trace(project, "first"), _trace(project, "second")
        assert (
            _delete_with_slash(key.client, project, first).status_code
            == status.HTTP_204_NO_CONTENT
        )

        _demote(user, organization, member, Level.VIEWER)

        response = _delete_with_slash(key.client, project, second)
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _alive(second)
        assert _read(key.client, project).status_code == status.HTTP_200_OK

    def test_session_refused_after_demoted_to_viewer(
        self, member, user, organization, workspace, project
    ):
        session = session_client_for(member, organization, workspace)
        trace = _trace(project)

        _demote(user, organization, member, Level.VIEWER)

        response = _bulk_delete(session, project, trace)
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _alive(trace)
        assert _read(session, project).status_code == status.HTTP_200_OK

    @pytest.mark.parametrize("route", sorted(WRITE_ROUTES))
    def test_demoted_key_refused_on_every_write_route(
        self, member, user, organization, workspace, project, route
    ):
        key = _mint(member, organization, workspace)
        trace = _trace(project)
        tags = _tags(trace)

        _demote(user, organization, member, Level.VIEWER)

        response = WRITE_ROUTES[route](key.client, project, trace)
        assert response.status_code == status.HTTP_403_FORBIDDEN, (
            route,
            response.content,
        )
        assert _alive(trace)
        assert _tags(trace) == tags
        if route in SCHEDULE_STATE_AFTER_REFUSAL:
            assert _schedule_states(project) == SCHEDULE_STATE_AFTER_REFUSAL[route]

    def test_settings_page_default_demotion_payload_refuses_key_and_session(
        self, member, user, organization, workspace, project
    ):
        # The exact body the Members page sends when an admin makes a Member a
        # Viewer and keeps the form's defaults (AllActionForm.jsx, edit role).
        key = _mint(member, organization, workspace)
        session = session_client_for(member, organization, workspace)
        by_key, by_session = _trace(project, "key"), _trace(project, "session")

        response = session_client_for(user, organization, workspace).post(
            ROLE_URL,
            {
                "user_id": str(member.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content

        assert _workspace_level(member, workspace) == Level.WORKSPACE_VIEWER
        refused_key = _delete_with_slash(key.client, project, by_key)
        refused_session = _delete_with_slash(session, project, by_session)
        assert refused_key.status_code == status.HTTP_403_FORBIDDEN
        assert refused_session.status_code == status.HTTP_403_FORBIDDEN
        assert _alive(by_key)
        assert _alive(by_session)
        assert _read(key.client, project).status_code == status.HTTP_200_OK
        assert _read(session, project).status_code == status.HTTP_200_OK

    def test_explicit_workspace_member_grant_keeps_both_writing(
        self, member, user, organization, workspace, project
    ):
        key = _mint(member, organization, workspace)
        session = session_client_for(member, organization, workspace)
        by_key, by_session = _trace(project, "key"), _trace(project, "session")

        _demote(
            user,
            organization,
            member,
            Level.VIEWER,
            workspace_access=[
                {"workspace_id": workspace.id, "level": Level.WORKSPACE_MEMBER}
            ],
            workspace_access_provided=True,
        )

        assert _workspace_level(member, workspace) == Level.WORKSPACE_MEMBER
        assert (
            _delete_with_slash(key.client, project, by_key).status_code
            == status.HTTP_204_NO_CONTENT
        )
        assert (
            _delete_with_slash(session, project, by_session).status_code
            == status.HTTP_204_NO_CONTENT
        )
        assert not _alive(by_key)
        assert not _alive(by_session)


# ---------------------------------------------------------------------------
# what stays as it was
# ---------------------------------------------------------------------------


class TestUnchanged:
    def test_member_key_still_deletes(self, member, organization, workspace, project):
        key = _mint(member, organization, workspace)
        single, bulk = _trace(project, "single"), _trace(project, "bulk")

        assert (
            _delete_with_slash(key.client, project, single).status_code
            == status.HTTP_204_NO_CONTENT
        )
        response = _bulk_delete(key.client, project, bulk)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["deleted"] == [str(bulk.id)]
        assert not _alive(single)
        assert not _alive(bulk)

    def test_read_scope_key_still_refused(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        trace = _trace(project)

        response = _bulk_delete(key.client, project, trace)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _alive(trace)

    @pytest.mark.parametrize("route", sorted(WRITE_ROUTES))
    def test_viewer_key_refused_on_every_write_route(
        self, viewer, organization, workspace, project, route
    ):
        key = _mint(viewer, organization, workspace)
        trace = _trace(project)
        tags = _tags(trace)

        response = WRITE_ROUTES[route](key.client, project, trace)

        assert response.status_code == status.HTTP_403_FORBIDDEN, (
            route,
            response.content,
        )
        assert _alive(trace)
        assert _tags(trace) == tags
        if route in SCHEDULE_STATE_AFTER_REFUSAL:
            assert _schedule_states(project) == SCHEDULE_STATE_AFTER_REFUSAL[route]

    def test_viewer_key_can_still_read(self, viewer, organization, workspace, project):
        key = _mint(viewer, organization, workspace)

        assert _read(key.client, project).status_code == status.HTTP_200_OK

    def test_viewer_can_still_make_a_key(self, viewer, organization, workspace):
        key = _mint(viewer, organization, workspace)

        assert key.row.user_id == viewer.id
        assert key.row.enabled

    def test_member_key_pinned_to_a_workspace_they_only_view_is_refused(
        self, organization, workspace, project
    ):
        person = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_VIEWER)
        key = _mint(person, organization, workspace, workspace_id=str(workspace.id))
        assert key.row.workspace_id == workspace.id
        trace = _trace(project)

        response = _bulk_delete(key.client, project, trace)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _alive(trace)
