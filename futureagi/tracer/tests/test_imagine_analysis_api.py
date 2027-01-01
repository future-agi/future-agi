import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc import ee_gating
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.imagine_analysis import ImagineAnalysis
from tracer.models.project import Project
from tracer.models.saved_view import SavedView
from tracer.models.trace import Trace


IMAGINE_ANALYSIS_PATH = "/tracer/imagine-analysis/"


@pytest.fixture(autouse=True)
def real_ee_check(monkeypatch):
    """Allow FALCON_AI through tfc.ee_gating; every other feature keeps the real gate.

    The test settings carry a placeholder license, which the gate refuses. A test
    of the gate itself puts the returned real check back.
    """
    real_check = ee_gating.check_ee_feature

    def _check(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == ee_gating.EEFeature.FALCON_AI.value:
            return None
        return real_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", _check)
    return real_check


def result(response):
    body = response.json()
    return body.get("result", body)


def create_trace(project, name="Imagine Trace"):
    return Trace.objects.create(
        project=project,
        name=name,
        input={"prompt": "synthetic input"},
        output={"response": "synthetic output"},
    )


def create_project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def create_imagine_saved_view(
    project, workspace, user, name="Imagine View", visibility="personal"
):
    return SavedView.no_workspace_objects.create(
        project=project,
        workspace=workspace,
        created_by=user,
        name=f"{name} {uuid.uuid4().hex[:8]}",
        tab_type="imagine",
        visibility=visibility,
        position=0,
        config={"widgets": [{"id": "summary", "dynamicAnalysis": True}]},
    )


@pytest.mark.django_db
def test_imagine_analysis_without_falcon_ai_entitlement_is_refused(
    auth_client,
    observe_project,
    workspace,
    user,
    monkeypatch,
    real_ee_check,
):
    monkeypatch.setattr(ee_gating, "check_ee_feature", real_ee_check)
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    workflow_calls = []
    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        lambda **kwargs: workflow_calls.append(kwargs),
    )

    response = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(saved_view.id),
            "trace_id": str(create_trace(observe_project).id),
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": "Summarize this trace."}],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert workflow_calls == []
    assert not ImagineAnalysis.no_workspace_objects.filter(
        saved_view=saved_view
    ).exists()


@pytest.mark.django_db
def test_imagine_analysis_trigger_poll_and_cached_result(
    auth_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    trace_id = str(create_trace(observe_project).id)
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-imagine-test"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    response = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(saved_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": "Summarize this trace."}],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    payload = result(response)
    assert len(payload["analyses"]) == 1
    assert payload["analyses"][0]["widget_id"] == "summary"
    assert payload["analyses"][0]["status"] == "running"

    analysis = ImagineAnalysis.no_workspace_objects.get(
        saved_view=saved_view,
        widget_id="summary",
        trace_id=trace_id,
    )
    assert analysis.project_id == observe_project.id
    assert analysis.organization_id == organization.id
    assert analysis.status == "running"
    assert analysis.workflow_id == "workflow-imagine-test"
    assert workflow_calls == [
        {
            "analysis_id": str(analysis.id),
            "trace_id": trace_id,
            "org_id": str(organization.id),
            "prompt": "Summarize this trace.",
            "project_id": str(observe_project.id),
        }
    ]

    poll_response = auth_client.get(
        IMAGINE_ANALYSIS_PATH,
        data={"saved_view_id": str(saved_view.id), "trace_id": trace_id},
    )
    assert poll_response.status_code == status.HTTP_200_OK
    poll_payload = result(poll_response)
    assert poll_payload["analyses"][0]["id"] == str(analysis.id)
    assert poll_payload["analyses"][0]["status"] == "running"

    analysis.status = "completed"
    analysis.content = "Trace summary content"
    analysis.save(update_fields=["status", "content", "updated_at"])
    workflow_calls.clear()

    cached_response = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(saved_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [
                {"widget_id": "summary", "prompt": "Summarize this trace again."}
            ],
        },
        format="json",
    )
    assert cached_response.status_code == status.HTTP_200_OK
    cached_payload = result(cached_response)
    assert cached_payload["analyses"][0]["status"] == "completed"
    assert cached_payload["analyses"][0]["content"] == "Trace summary content"
    assert workflow_calls == []


@pytest.mark.django_db
def test_imagine_analysis_trigger_failure_persists_failed_status(
    auth_client,
    observe_project,
    workspace,
    user,
    monkeypatch,
):
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    trace_id = str(create_trace(observe_project).id)

    def fail_start_imagine_analysis(**_kwargs):
        raise RuntimeError("temporal unavailable in test")

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fail_start_imagine_analysis,
    )

    response = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(saved_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "risk", "prompt": "Find risks."}],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    payload = result(response)
    assert payload["analyses"][0]["status"] == "failed"
    analysis = ImagineAnalysis.no_workspace_objects.get(
        saved_view=saved_view,
        widget_id="risk",
        trace_id=trace_id,
    )
    assert analysis.status == "failed"
    assert "temporal unavailable in test" in analysis.error


@pytest.mark.django_db
def test_imagine_analysis_routes_hide_out_of_scope_saved_views_and_results(
    auth_client,
    organization,
    user,
    workspace,
):
    trace_id = str(uuid.uuid4())
    other_workspace = Workspace.no_workspace_objects.create(
        name="Imagine Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_workspace_project = Project.no_workspace_objects.create(
        name="Imagine Other Workspace Project",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_workspace_saved_view = create_imagine_saved_view(
        other_workspace_project,
        other_workspace,
        user,
        name="Other Workspace Imagine",
    )

    other_organization = Organization.objects.create(name="Imagine Other Org")
    other_user = User.objects.create_user(
        email="imagine-other@example.com",
        password="testpassword123",
        name="Imagine Other User",
        organization=other_organization,
        organization_role=OrganizationRoles.OWNER,
    )
    other_org_workspace = Workspace.no_workspace_objects.create(
        name="Imagine Other Org Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    other_org_project = Project.no_workspace_objects.create(
        name="Imagine Other Org Project",
        organization=other_organization,
        workspace=other_org_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_org_saved_view = create_imagine_saved_view(
        other_org_project,
        other_org_workspace,
        other_user,
        name="Other Org Imagine",
    )

    for saved_view, project, org in (
        (other_workspace_saved_view, other_workspace_project, organization),
        (other_org_saved_view, other_org_project, other_organization),
    ):
        analysis = ImagineAnalysis.no_workspace_objects.create(
            saved_view=saved_view,
            project=project,
            organization=org,
            widget_id="summary",
            trace_id=trace_id,
            prompt="hidden prompt",
            content="hidden content",
            status="completed",
        )

        poll_response = auth_client.get(
            IMAGINE_ANALYSIS_PATH,
            data={"saved_view_id": str(saved_view.id), "trace_id": trace_id},
        )
        assert poll_response.status_code == status.HTTP_404_NOT_FOUND

        trigger_response = auth_client.post(
            IMAGINE_ANALYSIS_PATH,
            data={
                "saved_view_id": str(saved_view.id),
                "trace_id": trace_id,
                "project_id": str(project.id),
                "widgets": [{"widget_id": "summary", "prompt": "try rerun"}],
            },
            format="json",
        )
        assert trigger_response.status_code == status.HTTP_404_NOT_FOUND

        analysis.refresh_from_db()
        assert analysis.status == "completed"
        assert analysis.content == "hidden content"


@pytest.fixture
def workspace_member(organization, workspace):
    """A second member of the same workspace as ``user``."""
    member = User.objects.create_user(
        email=f"imagine-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Imagine Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    return member


@pytest.fixture
def member_client(workspace_member, workspace):
    """Authenticated client for the second member of the workspace."""
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=workspace_member)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db
def test_imagine_analysis_personal_results_visible_only_to_creator(
    auth_client,
    member_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    trace_id = str(create_trace(observe_project).id)
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-imagine-test"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    personal_view = create_imagine_saved_view(
        observe_project, workspace, user, name="Creator Personal Imagine"
    )
    shared_view = create_imagine_saved_view(
        observe_project,
        workspace,
        user,
        name="Creator Shared Imagine",
        visibility="project",
    )
    analyses = {}
    for saved_view, content in (
        (personal_view, "personal content"),
        (shared_view, "shared content"),
    ):
        analyses[saved_view.id] = ImagineAnalysis.no_workspace_objects.create(
            saved_view=saved_view,
            project=observe_project,
            organization=organization,
            widget_id="summary",
            trace_id=trace_id,
            prompt="creator prompt",
            content=content,
            status="completed",
        )

    def poll(client, saved_view):
        return client.get(
            IMAGINE_ANALYSIS_PATH,
            data={"saved_view_id": str(saved_view.id), "trace_id": trace_id},
        )

    def trigger(client, saved_view, widget_id="summary"):
        return client.post(
            IMAGINE_ANALYSIS_PATH,
            data={
                "saved_view_id": str(saved_view.id),
                "trace_id": trace_id,
                "project_id": str(observe_project.id),
                "widgets": [{"widget_id": widget_id, "prompt": "member prompt"}],
            },
            format="json",
        )

    # The second member reads results of the shared view.
    shared_poll = poll(member_client, shared_view)
    assert shared_poll.status_code == status.HTTP_200_OK
    assert [a["content"] for a in result(shared_poll)["analyses"]] == ["shared content"]
    shared_trigger = trigger(member_client, shared_view)
    assert shared_trigger.status_code == status.HTTP_200_OK
    assert result(shared_trigger)["analyses"][0]["content"] == "shared content"

    # The same member cannot read or re-run the creator's personal results.
    member_poll = poll(member_client, personal_view)
    assert member_poll.status_code == status.HTTP_404_NOT_FOUND
    member_rerun = trigger(member_client, personal_view)
    assert member_rerun.status_code == status.HTTP_404_NOT_FOUND
    member_new_widget = trigger(member_client, personal_view, widget_id="risk")
    assert member_new_widget.status_code == status.HTTP_404_NOT_FOUND
    assert workflow_calls == []

    personal_analysis = analyses[personal_view.id]
    personal_analysis.refresh_from_db()
    assert personal_analysis.status == "completed"
    assert personal_analysis.content == "personal content"
    assert personal_analysis.prompt == "creator prompt"
    assert not ImagineAnalysis.no_workspace_objects.filter(
        saved_view=personal_view, widget_id="risk"
    ).exists()

    # The creator still reads both personal and shared results.
    for saved_view, content in (
        (personal_view, "personal content"),
        (shared_view, "shared content"),
    ):
        creator_poll = poll(auth_client, saved_view)
        assert creator_poll.status_code == status.HTTP_200_OK
        assert result(creator_poll)["analyses"][0]["content"] == content
        creator_trigger = trigger(auth_client, saved_view)
        assert creator_trigger.status_code == status.HTTP_200_OK
        assert result(creator_trigger)["analyses"][0]["content"] == content
    assert workflow_calls == []


@pytest.mark.django_db
def test_imagine_analysis_member_personal_results_hidden_from_other_members(
    auth_client,
    member_client,
    workspace_member,
    observe_project,
    workspace,
    organization,
):
    trace_id = str(create_trace(observe_project).id)
    member_view = create_imagine_saved_view(
        observe_project, workspace, workspace_member, name="Member Personal Imagine"
    )
    ImagineAnalysis.no_workspace_objects.create(
        saved_view=member_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=trace_id,
        prompt="member prompt",
        content="member content",
        status="completed",
    )
    query = {"saved_view_id": str(member_view.id), "trace_id": trace_id}

    member_poll = member_client.get(IMAGINE_ANALYSIS_PATH, data=query)
    assert member_poll.status_code == status.HTTP_200_OK
    assert result(member_poll)["analyses"][0]["content"] == "member content"

    other_poll = auth_client.get(IMAGINE_ANALYSIS_PATH, data=query)
    assert other_poll.status_code == status.HTTP_404_NOT_FOUND


@pytest.fixture
def workflow_calls(monkeypatch):
    calls = []

    def fake_start_imagine_analysis(**kwargs):
        calls.append(kwargs)
        return "workflow-imagine-test"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )
    return calls


def post_trigger(client, saved_view, trace_id):
    return client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(saved_view.id),
            "trace_id": trace_id,
            "project_id": str(saved_view.project_id),
            "widgets": [{"widget_id": "summary", "prompt": "Summarize this trace."}],
        },
        format="json",
    )


def assert_refused(response, saved_view, workflow_calls):
    # Refused at the trace check, after the saved view itself was accepted.
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "Trace not found" in str(response.json())
    assert workflow_calls == []
    analyses = ImagineAnalysis.no_workspace_objects.filter(saved_view=saved_view)
    assert not analyses.exists()


@pytest.mark.django_db
def test_imagine_analysis_refuses_trace_from_another_project(
    auth_client,
    observe_project,
    organization,
    workspace,
    user,
    workflow_calls,
):
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    other_project = create_project(organization, workspace, "Imagine Sibling Project")
    other_trace = create_trace(other_project)

    response = post_trigger(auth_client, saved_view, str(other_trace.id))
    assert_refused(response, saved_view, workflow_calls)

    response = post_trigger(auth_client, saved_view, str(uuid.uuid4()))
    assert_refused(response, saved_view, workflow_calls)

    response = post_trigger(auth_client, saved_view, "not-a-trace-id")
    assert_refused(response, saved_view, workflow_calls)


@pytest.mark.django_db
def test_imagine_analysis_poll_hides_rows_for_trace_from_another_project(
    auth_client,
    observe_project,
    organization,
    workspace,
    user,
):
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    other_project = create_project(organization, workspace, "Imagine Poll Sibling")
    other_trace = create_trace(other_project)
    ImagineAnalysis.no_workspace_objects.create(
        saved_view=saved_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=str(other_trace.id),
        prompt="earlier prompt",
        content="earlier content",
        status="completed",
    )

    response = auth_client.get(
        IMAGINE_ANALYSIS_PATH,
        data={"saved_view_id": str(saved_view.id), "trace_id": str(other_trace.id)},
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "Trace not found" in str(response.json())
    assert "earlier content" not in str(response.json())


@pytest.mark.django_db
def test_imagine_analysis_refuses_trace_from_another_workspace(
    auth_client,
    observe_project,
    organization,
    workspace,
    user,
    workflow_calls,
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Imagine Second Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = create_project(
        organization, other_workspace, "Imagine Second Workspace Project"
    )
    other_trace = create_trace(other_project)

    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    response = post_trigger(auth_client, saved_view, str(other_trace.id))
    assert_refused(response, saved_view, workflow_calls)

    # A view kept in the caller's workspace but pointing at a project of the
    # other workspace still does not reach that project's traces.
    crossed_view = create_imagine_saved_view(other_project, workspace, user)
    response = post_trigger(auth_client, crossed_view, str(other_trace.id))
    assert_refused(response, crossed_view, workflow_calls)


@pytest.mark.django_db
def test_imagine_analysis_starts_for_trace_in_view_project(
    auth_client,
    observe_project,
    workspace,
    user,
    workflow_calls,
):
    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    trace = create_trace(observe_project)

    response = post_trigger(auth_client, saved_view, str(trace.id))

    assert response.status_code == status.HTTP_200_OK
    assert result(response)["analyses"][0]["status"] == "running"
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["trace_id"] == str(trace.id)
    assert workflow_calls[0]["project_id"] == str(observe_project.id)


@pytest.fixture
def workspace_viewer(organization, workspace):
    """A workspace Viewer in the same workspace as ``user``."""
    viewer = User.objects.create_user(
        email=f"imagine-viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Imagine Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=viewer,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=viewer,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    return viewer


@pytest.fixture
def viewer_client(workspace_viewer, workspace):
    """Authenticated client for a workspace Viewer."""
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=workspace_viewer)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db
def test_imagine_analysis_post_forbidden_for_workspace_viewer(
    viewer_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    shared_view = SavedView.no_workspace_objects.create(
        project=observe_project,
        workspace=workspace,
        created_by=user,
        name=f"Shared Viewer Imagine {uuid.uuid4().hex[:8]}",
        tab_type="imagine",
        visibility="project",
        position=0,
        config={
            "widgets": [
                {
                    "id": "summary",
                    "dynamicAnalysis": {"prompt": "Summarize this trace."},
                }
            ]
        },
    )
    trace_id = str(create_trace(observe_project).id)
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-should-not-start"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    trigger_response = viewer_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(shared_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": "Summarize this trace."}],
        },
        format="json",
    )
    assert trigger_response.status_code == status.HTTP_403_FORBIDDEN
    assert workflow_calls == []
    assert not ImagineAnalysis.no_workspace_objects.filter(
        saved_view=shared_view, trace_id=trace_id
    ).exists()

    ImagineAnalysis.no_workspace_objects.create(
        saved_view=shared_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=trace_id,
        prompt="Summarize this trace.",
        content="Shared summary content",
        status="completed",
    )
    poll_response = viewer_client.get(
        IMAGINE_ANALYSIS_PATH,
        data={"saved_view_id": str(shared_view.id), "trace_id": trace_id},
    )
    assert poll_response.status_code == status.HTTP_200_OK
    assert result(poll_response)["analyses"][0]["content"] == "Shared summary content"


@pytest.mark.django_db
def test_imagine_analysis_shared_view_runs_a_teammates_prompt(
    member_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    saved_prompt = "Summarize latency and tool calls."
    shared_view = SavedView.no_workspace_objects.create(
        project=observe_project,
        workspace=workspace,
        created_by=user,
        name=f"Shared Team Prompt {uuid.uuid4().hex[:8]}",
        tab_type="imagine",
        visibility="project",
        position=0,
        config={
            "widgets": [
                {
                    "id": "summary",
                    "dynamicAnalysis": {"prompt": saved_prompt},
                }
            ]
        },
    )
    trace_id = str(create_trace(observe_project).id)
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-imagine-shared"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    # A teammate who can write runs a prompt of their own for a widget of the
    # view, the prompt saved in the view, and a widget the view does not list.
    runs = [
        ("summary", "Different prompt."),
        ("summary", saved_prompt),
        ("other_widget", "Different prompt."),
    ]
    for widget_id, prompt in runs:
        response = member_client.post(
            IMAGINE_ANALYSIS_PATH,
            data={
                "saved_view_id": str(shared_view.id),
                "trace_id": trace_id,
                "project_id": str(observe_project.id),
                "widgets": [{"widget_id": widget_id, "prompt": prompt}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert result(response)["analyses"][0]["status"] == "running"
        assert workflow_calls[-1]["prompt"] == prompt
        analysis = ImagineAnalysis.no_workspace_objects.get(
            saved_view=shared_view, widget_id=widget_id, trace_id=trace_id
        )
        assert analysis.prompt == prompt
    assert len(workflow_calls) == len(runs)


@pytest.mark.django_db
def test_imagine_analysis_rerun_replaces_mismatched_prompt_result(
    auth_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    saved_prompt = "Summarize errors for this trace."
    shared_view = SavedView.no_workspace_objects.create(
        project=observe_project,
        workspace=workspace,
        created_by=user,
        name=f"Shared Rerun Imagine {uuid.uuid4().hex[:8]}",
        tab_type="imagine",
        visibility="project",
        position=0,
        config={
            "widgets": [
                {
                    "id": "summary",
                    "dynamicAnalysis": {"prompt": saved_prompt},
                }
            ]
        },
    )
    trace_id = str(create_trace(observe_project).id)
    analysis = ImagineAnalysis.no_workspace_objects.create(
        saved_view=shared_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=trace_id,
        prompt="Old mismatched prompt.",
        content="Stale result",
        status="completed",
    )
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-imagine-rerun"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    response = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(shared_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": saved_prompt}],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    assert result(response)["analyses"][0]["status"] == "running"
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["prompt"] == saved_prompt
    analysis.refresh_from_db()
    assert analysis.prompt == saved_prompt
    assert analysis.status == "running"
    assert analysis.content is None


@pytest.mark.django_db
def test_imagine_analysis_rerun_restarts_completed_row(
    auth_client,
    observe_project,
    workspace,
    user,
    organization,
    monkeypatch,
):
    saved_prompt = "Summarize errors for this trace."
    shared_view = SavedView.no_workspace_objects.create(
        project=observe_project,
        workspace=workspace,
        created_by=user,
        name=f"Shared Explicit Rerun {uuid.uuid4().hex[:8]}",
        tab_type="imagine",
        visibility="project",
        position=0,
        config={
            "widgets": [
                {
                    "id": "summary",
                    "dynamicAnalysis": {"prompt": saved_prompt},
                }
            ]
        },
    )
    trace_id = str(create_trace(observe_project).id)
    analysis = ImagineAnalysis.no_workspace_objects.create(
        saved_view=shared_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=trace_id,
        prompt=saved_prompt,
        content="Cached completed result",
        status="completed",
    )
    workflow_calls = []

    def fake_start_imagine_analysis(**kwargs):
        workflow_calls.append(kwargs)
        return "workflow-imagine-explicit-rerun"

    monkeypatch.setattr(
        "tfc.temporal.imagine.client.start_imagine_analysis",
        fake_start_imagine_analysis,
    )

    # Without rerun=True, completed content matching the prompt is still cached.
    cached_resp = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(shared_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": saved_prompt}],
        },
        format="json",
    )
    assert cached_resp.status_code == status.HTTP_200_OK
    assert result(cached_resp)["analyses"][0]["status"] == "completed"
    assert result(cached_resp)["analyses"][0]["content"] == "Cached completed result"
    assert workflow_calls == []

    # With rerun=True, the completed row resets and starts a new workflow.
    rerun_resp = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(shared_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": saved_prompt}],
            "rerun": True,
        },
        format="json",
    )
    assert rerun_resp.status_code == status.HTTP_200_OK
    item = result(rerun_resp)["analyses"][0]
    assert item["id"] == str(analysis.id)
    assert item["status"] == "running"
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["prompt"] == saved_prompt
    analysis.refresh_from_db()
    assert analysis.status == "running"
    assert analysis.content is None
    assert analysis.workflow_id == "workflow-imagine-explicit-rerun"

    # A second rerun while the fresh workflow is already running does not spawn another.
    second_resp = auth_client.post(
        IMAGINE_ANALYSIS_PATH,
        data={
            "saved_view_id": str(shared_view.id),
            "trace_id": trace_id,
            "project_id": str(observe_project.id),
            "widgets": [{"widget_id": "summary", "prompt": saved_prompt}],
            "rerun": True,
        },
        format="json",
    )
    assert second_resp.status_code == status.HTTP_200_OK
    assert result(second_resp)["analyses"][0]["status"] == "running"
    assert len(workflow_calls) == 1


@pytest.mark.django_db
def test_imagine_analysis_allows_collector_ingested_trace_in_authorized_project(
    auth_client,
    observe_project,
    workspace,
    user,
    workflow_calls,
    monkeypatch,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    collector_trace_id = str(uuid.uuid4())
    lookup_calls = []

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)

    def fake_live_span_counts(project_id, trace_ids, **_kwargs):
        lookup_calls.append((str(project_id), list(trace_ids)))
        return {collector_trace_id: 2}

    monkeypatch.setattr(collector_tombstones, "live_span_counts", fake_live_span_counts)

    trigger_response = post_trigger(auth_client, saved_view, collector_trace_id)
    assert trigger_response.status_code == status.HTTP_200_OK
    assert result(trigger_response)["analyses"][0]["status"] == "running"
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["trace_id"] == collector_trace_id
    assert workflow_calls[0]["project_id"] == str(observe_project.id)

    poll_response = auth_client.get(
        IMAGINE_ANALYSIS_PATH,
        data={"saved_view_id": str(saved_view.id), "trace_id": collector_trace_id},
    )
    assert poll_response.status_code == status.HTTP_200_OK
    assert result(poll_response)["analyses"][0]["status"] == "running"
    assert lookup_calls == [
        (str(observe_project.id), [collector_trace_id]),
        (str(observe_project.id), [collector_trace_id]),
    ]


@pytest.mark.django_db
def test_imagine_analysis_refuses_tombstoned_and_cross_workspace_collector_traces(
    auth_client,
    observe_project,
    organization,
    workspace,
    user,
    workflow_calls,
    monkeypatch,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    tombstoned_trace_id = str(uuid.uuid4())
    lookup_calls = []

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)

    def fake_live_span_counts(project_id, trace_ids, **_kwargs):
        lookup_calls.append((str(project_id), list(trace_ids)))
        return {}

    monkeypatch.setattr(collector_tombstones, "live_span_counts", fake_live_span_counts)

    response = post_trigger(auth_client, saved_view, tombstoned_trace_id)
    assert_refused(response, saved_view, workflow_calls)
    assert lookup_calls == [(str(observe_project.id), [tombstoned_trace_id])]

    lookup_calls.clear()
    other_workspace = Workspace.no_workspace_objects.create(
        name="Imagine Collector Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = create_project(
        organization, other_workspace, "Imagine Collector Other Project"
    )
    crossed_view = create_imagine_saved_view(other_project, workspace, user)
    crossed_response = post_trigger(auth_client, crossed_view, str(uuid.uuid4()))
    assert_refused(crossed_response, crossed_view, workflow_calls)
    assert lookup_calls == []


@pytest.mark.django_db
def test_imagine_usage_event_names_project_workspace_and_survives_lookup_errors(
    observe_project, organization, workspace, user, monkeypatch
):
    from tfc.temporal.imagine.activities import _emit_imagine_analysis_usage

    saved_view = create_imagine_saved_view(observe_project, workspace, user)
    analysis = ImagineAnalysis.no_workspace_objects.create(
        saved_view=saved_view,
        project=observe_project,
        organization=organization,
        widget_id="summary",
        trace_id=str(uuid.uuid4()),
        prompt="Summarize this trace.",
        status="completed",
    )
    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    _emit_imagine_analysis_usage(
        org_id=str(organization.id),
        analysis_id=str(analysis.id),
        attempt=1,
        event_id=str(uuid.uuid4()),
        model_used="gemini-2.5-flash",
        gateway_cost_usd=0.01,
        input_tokens=100,
        output_tokens=20,
    )
    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == str(workspace.id)

    _emit_imagine_analysis_usage(
        org_id=str(organization.id),
        analysis_id="",
        attempt=1,
        event_id=str(uuid.uuid4()),
        model_used="gemini-2.5-flash",
        gateway_cost_usd=0.01,
        input_tokens=100,
        output_tokens=20,
    )
    assert len(emitted) == 2
    assert emitted[1].properties["workspace_id"] == ""

    def _boom(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(ImagineAnalysis.no_workspace_objects, "filter", _boom)
    _emit_imagine_analysis_usage(
        org_id=str(organization.id),
        analysis_id=str(analysis.id),
        attempt=1,
        event_id=str(uuid.uuid4()),
        model_used="gemini-2.5-flash",
        gateway_cost_usd=0.01,
        input_tokens=100,
        output_tokens=20,
    )
    assert len(emitted) == 3
    assert emitted[2].properties["workspace_id"] == ""
