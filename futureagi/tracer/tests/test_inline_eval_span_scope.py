"""Inline SDK evals write results only onto spans the caller owns.

The SDK new-eval request accepts any span id, since a span is usually
ingested after its eval, and answers a missing span and one of another
organization alike. The inline eval handoff and the scheduled worker that
writes the eval result and its config onto the span check the span. Only the
evaluator run, analytics and workflow dispatch are replaced; the ORM rows are
real.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
)
from tracer.models.custom_eval_config import (
    CustomEvalConfig,
    InlineEval,
    InLineEvalStatus,
)
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils.inline_evals import (
    process_in_line_evals,
    span_in_scope,
    trigger_inline_eval,
)

pytestmark = pytest.mark.django_db

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"
EVAL_NAME = "sdk-groundedness"
TEMPLATE_CONFIG = {
    "eval_type_id": "InlineScopeEval",
    "required_keys": ["input", "output"],
    "optional_keys": [],
    "output": "Pass/Fail",
}
EVAL_RESULT = {
    "data": {"input": "What is the capital?", "output": "Paris"},
    "failure": False,
    "reason": "grounded",
    "runtime": 0.1,
    "model": None,
    "metrics": [],
    "metadata": {},
    "output": "Pass/Fail",
    "value": "Passed",
}


@pytest.fixture(autouse=True)
def disable_external_mirrors(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")


@dataclass
class ScopedSpan:
    organization: Organization
    workspace: Workspace
    project: Project
    span: ObservationSpan


def _span(project, trace, prefix):
    return ObservationSpan.no_workspace_objects.create(
        id=f"{prefix}_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="sdk span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=2),
    )


def _scoped_span(organization, workspace, prefix):
    suffix = uuid.uuid4().hex[:8]
    project = Project.no_workspace_objects.create(
        name=f"{prefix} project {suffix}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    trace = Trace.no_workspace_objects.create(
        project=project, name=f"{prefix} trace {suffix}"
    )
    return ScopedSpan(organization, workspace, project, _span(project, trace, prefix))


@pytest.fixture
def other_org(user):
    """A second organization with a project and span of its own."""
    organization = Organization.objects.create(
        name=f"Second Org {uuid.uuid4().hex[:8]}"
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return _scoped_span(organization, workspace, "second")


@pytest.fixture
def sibling_workspace(user, organization):
    """Another, non-default workspace of the caller's own organization."""
    workspace = Workspace.no_workspace_objects.create(
        name=f"Sibling Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return _scoped_span(organization, workspace, "sibling")


@pytest.fixture
def own_span(project, trace):
    return _span(project, trace, "own")


@pytest.fixture
def member_from_other_org(organization, other_org):
    """A member of the caller's organization whose legacy
    ``user.organization`` is the second organization."""
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Second Org Member",
        organization=other_org.organization,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return member


@pytest.fixture
def unassigned_span(organization):
    """A span in a project of the caller's organization with no workspace."""
    unassigned = _scoped_span(organization, None, "unassigned")
    # The request-context signal fills the workspace on create.
    Project.all_objects.filter(pk=unassigned.project.pk).update(workspace=None)
    return unassigned


def _loaded(span):
    """The span as the handoff and the worker read it."""
    queryset = ObservationSpan.no_workspace_objects.select_related(
        "project", "project__workspace", "trace", "trace__project"
    )
    return queryset.get(pk=span.pk)


@pytest.fixture
def crossed_span(project, other_org):
    """A span in the caller's own project whose trace is in a project of
    another organization, as older rows linked by trace id alone can be."""
    return _span(project, other_org.span.trace, "crossed")


@pytest.fixture
def sdk_template(user):
    """A global system template, as the SDK endpoint resolves by name."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"Inline Scope Template {uuid.uuid4().hex[:8]}",
        description="inline eval span checks",
        owner=OwnerChoices.SYSTEM.value,
        config=TEMPLATE_CONFIG,
    )
    # The request-context signal fills organization and workspace on create.
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    return template


def _user_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"inline-scope-{uuid.uuid4().hex[:8]}",
        description="organization template",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        config=TEMPLATE_CONFIG,
    )


def _post_trace_eval(client, template, span_id, *, is_async=False):
    return client.post(
        NEW_EVAL_URL,
        {
            "eval_name": template.name,
            "inputs": {"input": "What is the capital?", "output": "Paris"},
            "span_id": span_id,
            "custom_eval_name": EVAL_NAME,
            "trace_eval": True,
            "is_async": is_async,
        },
        format="json",
    )


def _evaluation(user, organization, workspace, template, span_id):
    return Evaluation.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=template,
        status=StatusChoices.COMPLETED,
        value="Passed",
        reason="grounded",
        output_bool=True,
        trace_data={"span_id": span_id, "custom_eval_name": EVAL_NAME},
    )


def _pending_inline_eval(evaluation, span_id):
    return InlineEval.no_workspace_objects.create(
        organization=evaluation.organization,
        workspace=evaluation.workspace,
        span_id=span_id,
        custom_eval_name=EVAL_NAME,
        evaluation=evaluation,
    )


def _run_worker():
    # The scheduled worker runs without a request's workspace context.
    clear_workspace_context()
    process_in_line_evals._original_func()


def _assert_nothing_written_to(project, span_id):
    assert not EvalLogger.all_objects.filter(observation_span_id=span_id).exists()
    assert not CustomEvalConfig.all_objects.filter(project=project).exists()


def _assert_nothing_written(inline_eval, project, span_id):
    inline_eval = InlineEval.no_workspace_objects.get(pk=inline_eval.pk)
    assert inline_eval.status == InLineEvalStatus.FAILED
    _assert_nothing_written_to(project, span_id)


def _without_eval_ids(body):
    """The response with each evaluation's own id taken out."""
    for entry in body["result"]:
        for evaluation in entry["evaluations"]:
            eval_id = evaluation.pop("eval_id")
            assert eval_id
    return body


# -- the SDK new-eval request ---------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestNewEvalSpanCheck:
    def test_other_org_span_is_answered_like_a_missing_span(
        self, auth_client, sdk_template, other_org
    ):
        missing_id = f"missing_{uuid.uuid4().hex[:16]}"
        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            other = _post_trace_eval(auth_client, sdk_template, other_org.span.id)
            missing = _post_trace_eval(auth_client, sdk_template, missing_id)

        assert other.status_code == status.HTTP_200_OK, other.json()
        assert missing.status_code == other.status_code
        # Each answer carries only its own evaluation's id; nothing else, such
        # as an inline eval id, differs between the two.
        assert _without_eval_ids(other.json()) == _without_eval_ids(missing.json())

        assert not InlineEval.no_workspace_objects.filter(
            span_id=other_org.span.id
        ).exists()
        pending = InlineEval.no_workspace_objects.get(span_id=missing_id)
        assert pending.status == InLineEvalStatus.PENDING

        _run_worker()

        _assert_nothing_written_to(other_org.project, other_org.span.id)

    def test_other_org_span_gets_no_inline_eval_from_the_async_run(
        self, auth_client, sdk_template, other_org
    ):
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        with (
            patch("tfc.temporal.evaluations.start_evaluation_workflow"),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_trace_eval(
                auth_client, sdk_template, other_org.span.id, is_async=True
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        [entry] = response.json()["result"]
        [queued] = entry["evaluations"]

        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
        ):
            outcome = _run_single_evaluation_sync(queued["eval_id"])

        assert outcome["status"] == StatusChoices.COMPLETED
        assert not InlineEval.no_workspace_objects.filter(
            span_id=other_org.span.id
        ).exists()

        _run_worker()

        _assert_nothing_written_to(other_org.project, other_org.span.id)

    def test_span_in_another_workspace_of_the_org_gets_no_inline_eval(
        self, auth_client, sdk_template, sibling_workspace
    ):
        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_trace_eval(
                auth_client, sdk_template, sibling_workspace.span.id
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not InlineEval.no_workspace_objects.filter(
            span_id=sibling_workspace.span.id
        ).exists()

        _run_worker()

        _assert_nothing_written_to(sibling_workspace.project, sibling_workspace.span.id)

    def test_own_span_gets_the_eval_result_end_to_end(
        self, auth_client, sdk_template, project, trace, own_span
    ):
        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_trace_eval(auth_client, sdk_template, own_span.id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        inline_eval = InlineEval.no_workspace_objects.get(span_id=own_span.id)
        assert inline_eval.organization_id == project.organization_id

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        result = EvalLogger.objects.get(observation_span_id=own_span.id)
        config = CustomEvalConfig.objects.get(pk=result.custom_eval_config_id)
        assert (config.name, config.project_id) == (EVAL_NAME, project.id)
        assert config.eval_template_id == sdk_template.id
        assert result.trace_id == trace.id

    @pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
    def test_fail_verdict_is_a_completed_run_not_an_error(
        self, auth_client, sdk_template, own_span, is_async
    ):
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        fail_result = {**EVAL_RESULT, "failure": True, "value": "Failed"}
        with (
            patch("sdk.utils.evaluations._run_eval", return_value=fail_result),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
            patch("tfc.temporal.evaluations.start_evaluation_workflow"),
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
        ):
            response = _post_trace_eval(
                auth_client, sdk_template, own_span.id, is_async=is_async
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            if is_async:
                [entry] = response.json()["result"]
                [queued] = entry["evaluations"]
                _run_single_evaluation_sync(queued["eval_id"])

        evaluation = Evaluation.no_workspace_objects.get(
            trace_data__span_id=own_span.id
        )
        assert evaluation.status == StatusChoices.COMPLETED
        assert evaluation.error_message is None

        _run_worker()

        result = EvalLogger.objects.get(observation_span_id=own_span.id)
        assert result.error is False
        assert result.output_bool is False

    def test_member_from_another_org_acts_for_the_request_organization(
        self,
        auth_client,
        member_from_other_org,
        sdk_template,
        organization,
        workspace,
        own_span,
        other_org,
    ):
        """The sync path stores the request's organization and workspace, not
        the member's legacy ``user.organization``."""
        # The same client, still sent for the caller's workspace, as the member.
        auth_client.force_authenticate(user=member_from_other_org)
        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            own = _post_trace_eval(auth_client, sdk_template, own_span.id)
            second = _post_trace_eval(auth_client, sdk_template, other_org.span.id)

        assert own.status_code == status.HTTP_200_OK, own.json()
        assert second.status_code == status.HTTP_200_OK, second.json()
        evaluations = Evaluation.no_workspace_objects.filter(
            user=member_from_other_org, eval_template=sdk_template
        )
        assert evaluations.count() == 2
        for evaluation in evaluations:
            assert evaluation.organization_id == organization.id
            assert evaluation.workspace_id == workspace.id
        inline_eval = InlineEval.no_workspace_objects.get(span_id=own_span.id)
        assert inline_eval.organization_id == organization.id
        assert inline_eval.workspace_id == workspace.id
        assert not InlineEval.no_workspace_objects.filter(
            span_id=other_org.span.id
        ).exists()

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert EvalLogger.objects.filter(observation_span_id=own_span.id).count() == 1
        _assert_nothing_written_to(other_org.project, other_org.span.id)


# -- the inline eval handoff ----------------------------------------------------


def test_handoff_skips_a_span_of_another_org(
    user, organization, workspace, sdk_template, other_org
):
    evaluation = _evaluation(
        user, organization, workspace, sdk_template, other_org.span.id
    )

    trigger_inline_eval(evaluation)

    assert not InlineEval.no_workspace_objects.filter(evaluation=evaluation).exists()


def test_handoff_waits_for_a_span_not_ingested_yet(
    user, organization, workspace, sdk_template
):
    span_id = f"later_{uuid.uuid4().hex[:16]}"
    evaluation = _evaluation(user, organization, workspace, sdk_template, span_id)

    trigger_inline_eval(evaluation)

    inline_eval = InlineEval.no_workspace_objects.get(evaluation=evaluation)
    assert inline_eval.span_id == span_id
    assert inline_eval.status == InLineEvalStatus.PENDING


# -- the scheduled worker -------------------------------------------------------


def test_pending_inline_eval_on_other_org_span_fails_and_writes_nothing(
    user, organization, workspace, sdk_template, other_org
):
    evaluation = _evaluation(
        user, organization, workspace, sdk_template, other_org.span.id
    )
    inline_eval = _pending_inline_eval(evaluation, other_org.span.id)

    _run_worker()

    _assert_nothing_written(inline_eval, other_org.project, other_org.span.id)


def test_pending_inline_eval_on_other_workspace_span_fails_and_writes_nothing(
    user, organization, workspace, sdk_template, sibling_workspace
):
    span_id = sibling_workspace.span.id
    evaluation = _evaluation(user, organization, workspace, sdk_template, span_id)
    inline_eval = _pending_inline_eval(evaluation, span_id)

    _run_worker()

    _assert_nothing_written(inline_eval, sibling_workspace.project, span_id)


def test_template_of_another_org_is_not_attached_to_the_project(
    user, organization, workspace, project, own_span, other_org
):
    """A config made by the worker is run again later by eval tasks and
    re-runs in the span's project, so its template must be one that project
    can use."""
    other_template = _user_template(other_org.organization, other_org.workspace)
    evaluation = _evaluation(user, organization, workspace, other_template, own_span.id)
    inline_eval = _pending_inline_eval(evaluation, own_span.id)

    _run_worker()

    _assert_nothing_written(inline_eval, project, own_span.id)


def test_template_of_the_own_org_is_attached_to_the_project(
    user, organization, workspace, project, own_span
):
    own_template = _user_template(organization, workspace)
    evaluation = _evaluation(user, organization, workspace, own_template, own_span.id)
    inline_eval = _pending_inline_eval(evaluation, own_span.id)

    _run_worker()

    inline_eval.refresh_from_db()
    assert inline_eval.status == InLineEvalStatus.COMPLETED
    config = CustomEvalConfig.objects.get(project=project, name=EVAL_NAME)
    assert config.eval_template_id == own_template.id
    assert EvalLogger.objects.filter(observation_span_id=own_span.id).count() == 1


# -- which spans count as the caller's ------------------------------------------


def test_project_without_workspace_is_in_the_default_workspace(
    organization, workspace, unassigned_span
):
    span = _loaded(unassigned_span.span)
    assert span.project.workspace_id is None
    assert workspace.is_default

    assert span_in_scope(span, organization.id, workspace)
    assert span_in_scope(span, organization.id)


def test_project_without_workspace_is_outside_a_non_default_workspace(
    organization, unassigned_span, sibling_workspace
):
    span = _loaded(unassigned_span.span)
    assert span.project.workspace_id is None
    assert not sibling_workspace.workspace.is_default

    assert not span_in_scope(span, organization.id, sibling_workspace.workspace)


def test_default_workspace_of_another_org_holds_none_of_the_org_spans(
    organization, own_span, other_org
):
    span = _loaded(own_span)
    assert other_org.workspace.is_default

    assert span_in_scope(span, organization.id)
    assert not span_in_scope(span, organization.id, other_org.workspace)


def test_handoff_skips_an_own_span_whose_trace_is_in_another_org(
    user, organization, workspace, sdk_template, crossed_span
):
    span = _loaded(crossed_span)
    assert span.project.organization_id == organization.id
    assert span.trace.project.organization_id != organization.id
    assert not span_in_scope(span, organization.id, workspace)
    evaluation = _evaluation(
        user, organization, workspace, sdk_template, crossed_span.id
    )

    trigger_inline_eval(evaluation)

    assert not InlineEval.no_workspace_objects.filter(evaluation=evaluation).exists()


def test_worker_fails_an_own_span_whose_trace_is_in_another_org(
    user, organization, workspace, sdk_template, project, trace, crossed_span, other_org
):
    evaluation = _evaluation(
        user, organization, workspace, sdk_template, crossed_span.id
    )
    inline_eval = _pending_inline_eval(evaluation, crossed_span.id)

    _run_worker()

    _assert_nothing_written(inline_eval, project, crossed_span.id)
    _assert_nothing_written_to(other_org.project, other_org.span.id)
    assert not EvalLogger.all_objects.filter(
        trace_id__in=[trace.id, crossed_span.trace_id]
    ).exists()


def test_span_whose_trace_moved_to_another_project_of_the_org_completes(
    user, organization, workspace, sdk_template, project, trace
):
    """A trace moved to another project of the same organization (a trace
    PATCH can change its project) keeps its spans' inline evals."""
    moved_span = _span(project, trace, "moved")
    second_project = _scoped_span(organization, workspace, "moved-to").project
    Trace.no_workspace_objects.filter(pk=trace.pk).update(project=second_project)
    span = _loaded(moved_span)
    assert span.project_id == project.id
    assert span.trace.project_id == second_project.id
    assert span_in_scope(span, organization.id, workspace)
    evaluation = _evaluation(user, organization, workspace, sdk_template, span.id)

    trigger_inline_eval(evaluation)
    _run_worker()

    inline_eval = InlineEval.no_workspace_objects.get(evaluation=evaluation)
    assert inline_eval.status == InLineEvalStatus.COMPLETED
    result = EvalLogger.objects.get(observation_span_id=span.id)
    assert result.trace_id == trace.id
    config = CustomEvalConfig.objects.get(pk=result.custom_eval_config_id)
    assert config.project_id == project.id


def test_worker_writes_to_a_project_without_workspace_for_the_default_workspace(
    user, organization, workspace, sdk_template, unassigned_span
):
    span_id = unassigned_span.span.id
    evaluation = _evaluation(user, organization, workspace, sdk_template, span_id)
    trigger_inline_eval(evaluation)

    _run_worker()

    inline_eval = InlineEval.no_workspace_objects.get(evaluation=evaluation)
    assert inline_eval.status == InLineEvalStatus.COMPLETED
    assert EvalLogger.objects.filter(observation_span_id=span_id).count() == 1


# -- workspace-less API keys after a UI workspace switch ------------------------


def _span_with_id(project, trace, span_id):
    return ObservationSpan.no_workspace_objects.create(
        id=span_id,
        project=project,
        trace=trace,
        name="sdk span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=2),
    )


def _api_key(organization, *, key_type="system", user=None, workspace=None):
    with restored_workspace_context(workspace=workspace):
        return OrgApiKey.no_workspace_objects.create(
            name=f"inline-scope-{key_type}-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            type=key_type,
            user=user,
        )


def _set_ui_workspace(user, organization, workspace):
    config = dict(user.config or {})
    org_workspace_map = dict(config.get("orgWorkspaceMap") or {})
    org_workspace_map[str(organization.id)] = str(workspace.id)
    config["orgWorkspaceMap"] = org_workspace_map
    user.config = config
    user.save(update_fields=["config"])


def _api_key_client(key, *, workspace_header=None):
    client = APIClient()
    credentials = {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
    }
    if workspace_header is not None:
        credentials["HTTP_X_WORKSPACE_ID"] = str(workspace_header.id)
    client.credentials(**credentials)
    return client


def _post_with_api_key(
    key, template, span_id, *, is_async=False, workspace_header=None
):
    client = _api_key_client(key, workspace_header=workspace_header)
    clear_workspace_context()
    try:
        return _post_trace_eval(client, template, span_id, is_async=is_async)
    finally:
        clear_workspace_context()


def _poll_with_api_key(key, eval_id):
    client = _api_key_client(key)
    clear_workspace_context()
    try:
        return client.get(NEW_EVAL_URL, {"eval_id": str(eval_id)})
    finally:
        clear_workspace_context()


def _org_user(organization, *, level, role):
    org_user = User.objects.create_user(
        email=f"inline-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Org User",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=org_user,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    return org_user, membership


def _grant_workspace(user, membership, workspace, *, level, role):
    return WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        role=role,
        level=level,
        is_active=True,
    )


@pytest.mark.integration
@pytest.mark.api
class TestUnpinnedApiKeyInlineEvals:
    def test_workspace_less_system_key_records_span_workspace_after_ui_switch(
        self,
        user,
        organization,
        workspace,
        project,
        trace,
        own_span,
        sibling_workspace,
        sdk_template,
    ):
        _set_ui_workspace(user, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="system")
        assert key.workspace_id is None

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, own_span.id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        eval_id = response.json()["result"][0]["evaluations"][0]["eval_id"]
        evaluation = Evaluation.no_workspace_objects.get(pk=eval_id)
        assert evaluation.workspace_id == sibling_workspace.workspace.id
        assert evaluation.trace_data["workspace_unpinned"] is True

        inline_eval = InlineEval.no_workspace_objects.get(evaluation=evaluation)
        assert inline_eval.workspace_id == workspace.id

        poll = _poll_with_api_key(key, eval_id)
        assert poll.status_code == status.HTTP_200_OK, poll.json()
        assert poll.json()["result"]["eval_status"] == StatusChoices.COMPLETED

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert inline_eval.workspace_id == workspace.id
        result = EvalLogger.objects.get(observation_span_id=own_span.id)
        config = CustomEvalConfig.objects.get(pk=result.custom_eval_config_id)
        assert (config.name, config.project_id) == (EVAL_NAME, project.id)
        assert result.trace_id == trace.id

    def test_workspace_less_system_key_async_records_span_workspace_after_ui_switch(
        self,
        user,
        organization,
        workspace,
        own_span,
        sibling_workspace,
        sdk_template,
    ):
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        _set_ui_workspace(user, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="system")
        assert key.workspace_id is None

        with (
            patch("tfc.temporal.evaluations.start_evaluation_workflow"),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(
                key,
                sdk_template,
                own_span.id,
                is_async=True,
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        [entry] = response.json()["result"]
        [queued] = entry["evaluations"]

        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
        ):
            outcome = _run_single_evaluation_sync(queued["eval_id"])

        assert outcome["status"] == StatusChoices.COMPLETED
        inline_eval = InlineEval.no_workspace_objects.get(span_id=own_span.id)
        assert inline_eval.workspace_id == workspace.id

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert inline_eval.workspace_id == workspace.id
        assert EvalLogger.objects.filter(observation_span_id=own_span.id).count() == 1

    def test_workspace_less_system_key_waits_for_late_span_then_records_span_workspace(
        self,
        user,
        organization,
        workspace,
        project,
        trace,
        sibling_workspace,
        sdk_template,
    ):
        _set_ui_workspace(user, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="system")
        late_span_id = f"late_{uuid.uuid4().hex[:16]}"

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, late_span_id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        inline_eval = InlineEval.no_workspace_objects.get(span_id=late_span_id)
        assert inline_eval.status == InLineEvalStatus.PENDING
        assert inline_eval.workspace_id is None

        _span_with_id(project, trace, late_span_id)
        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert inline_eval.workspace_id == workspace.id
        assert EvalLogger.objects.filter(observation_span_id=late_span_id).count() == 1

    def test_workspace_less_key_member_with_write_access_on_span_workspace_succeeds(
        self,
        organization,
        workspace,
        own_span,
        sibling_workspace,
        sdk_template,
    ):
        member, membership = _org_user(
            organization, level=Level.MEMBER, role=OrganizationRoles.MEMBER
        )
        _grant_workspace(
            member,
            membership,
            workspace,
            level=Level.WORKSPACE_MEMBER,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        _grant_workspace(
            member,
            membership,
            sibling_workspace.workspace,
            level=Level.WORKSPACE_MEMBER,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        _set_ui_workspace(member, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="user", user=member)
        assert key.workspace_id is None

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, own_span.id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        inline_eval = InlineEval.no_workspace_objects.get(span_id=own_span.id)
        assert inline_eval.workspace_id == workspace.id

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert EvalLogger.objects.filter(observation_span_id=own_span.id).count() == 1

    @pytest.mark.parametrize("w1_access", ["none", "viewer"])
    def test_workspace_less_key_member_without_write_access_is_denied(
        self,
        organization,
        workspace,
        project,
        trace,
        own_span,
        sibling_workspace,
        sdk_template,
        w1_access,
    ):
        member, membership = _org_user(
            organization, level=Level.MEMBER, role=OrganizationRoles.MEMBER
        )
        _grant_workspace(
            member,
            membership,
            sibling_workspace.workspace,
            level=Level.WORKSPACE_MEMBER,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        if w1_access == "viewer":
            _grant_workspace(
                member,
                membership,
                workspace,
                level=Level.WORKSPACE_VIEWER,
                role=OrganizationRoles.WORKSPACE_VIEWER,
            )
        _set_ui_workspace(member, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="user", user=member)
        late_span_id = f"denied_{uuid.uuid4().hex[:16]}"

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            existing = _post_with_api_key(key, sdk_template, own_span.id)
            late = _post_with_api_key(key, sdk_template, late_span_id)

        assert existing.status_code == status.HTTP_200_OK, existing.json()
        assert late.status_code == status.HTTP_200_OK, late.json()
        assert not InlineEval.no_workspace_objects.filter(span_id=own_span.id).exists()
        pending = InlineEval.no_workspace_objects.get(span_id=late_span_id)
        assert pending.workspace_id is None

        _span_with_id(project, trace, late_span_id)
        _run_worker()

        _assert_nothing_written(pending, project, late_span_id)
        pending.refresh_from_db()
        assert pending.workspace_id is None
        _assert_nothing_written_to(project, own_span.id)

    def test_workspace_less_key_demoted_caller_denied_when_late_span_arrives(
        self,
        organization,
        project,
        trace,
        sibling_workspace,
        sdk_template,
    ):
        admin, membership = _org_user(
            organization, level=Level.ADMIN, role=OrganizationRoles.ADMIN
        )
        _grant_workspace(
            admin,
            membership,
            sibling_workspace.workspace,
            level=Level.WORKSPACE_MEMBER,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        _set_ui_workspace(admin, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="user", user=admin)
        late_span_id = f"demoted_{uuid.uuid4().hex[:16]}"

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, late_span_id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        pending = InlineEval.no_workspace_objects.get(span_id=late_span_id)
        assert pending.workspace_id is None

        membership.level = Level.MEMBER
        membership.role = OrganizationRoles.MEMBER
        membership.save(update_fields=["level", "role"])

        _span_with_id(project, trace, late_span_id)
        _run_worker()

        _assert_nothing_written(pending, project, late_span_id)

    def test_workspace_bound_key_stays_scoped_to_its_workspace(
        self,
        user,
        organization,
        project,
        own_span,
        sibling_workspace,
        sdk_template,
    ):
        key = _api_key(
            organization,
            key_type="user",
            user=user,
            workspace=sibling_workspace.workspace,
        )
        assert key.workspace_id == sibling_workspace.workspace.id

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, own_span.id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not InlineEval.no_workspace_objects.filter(span_id=own_span.id).exists()

        _run_worker()

        _assert_nothing_written_to(project, own_span.id)

    def test_workspace_less_system_key_with_explicit_workspace_header_stays_scoped(
        self,
        user,
        organization,
        project,
        own_span,
        sibling_workspace,
        sdk_template,
    ):
        key = _api_key(organization, key_type="system")
        assert key.workspace_id is None

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(
                key,
                sdk_template,
                own_span.id,
                workspace_header=sibling_workspace.workspace,
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not InlineEval.no_workspace_objects.filter(span_id=own_span.id).exists()

        _run_worker()

        _assert_nothing_written_to(project, own_span.id)

    def test_workspace_less_system_key_still_blocks_other_org_span(
        self,
        user,
        organization,
        sibling_workspace,
        sdk_template,
        other_org,
    ):
        _set_ui_workspace(user, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="system")
        missing_id = f"missing_{uuid.uuid4().hex[:16]}"

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            other = _post_with_api_key(key, sdk_template, other_org.span.id)
            missing = _post_with_api_key(key, sdk_template, missing_id)

        assert other.status_code == status.HTTP_200_OK, other.json()
        assert missing.status_code == other.status_code
        assert _without_eval_ids(other.json()) == _without_eval_ids(missing.json())
        assert not InlineEval.no_workspace_objects.filter(
            span_id=other_org.span.id
        ).exists()

        _run_worker()

        _assert_nothing_written_to(other_org.project, other_org.span.id)

    def test_workspace_less_system_key_attaches_to_unassigned_project(
        self,
        user,
        organization,
        sibling_workspace,
        sdk_template,
        unassigned_span,
    ):
        _set_ui_workspace(user, organization, sibling_workspace.workspace)
        key = _api_key(organization, key_type="system")
        span_id = unassigned_span.span.id

        with (
            patch("sdk.utils.evaluations._run_eval", return_value=EVAL_RESULT),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = _post_with_api_key(key, sdk_template, span_id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        inline_eval = InlineEval.no_workspace_objects.get(span_id=span_id)
        assert inline_eval.workspace_id is None

        _run_worker()

        inline_eval.refresh_from_db()
        assert inline_eval.status == InLineEvalStatus.COMPLETED
        assert EvalLogger.objects.filter(observation_span_id=span_id).count() == 1
