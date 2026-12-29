"""Workspace authorization tests for ``GET /sdk/api/v1/new-eval/`` polling.

Verifies that standalone SDK evaluation polling requires an authorized active
workspace, scopes lookups explicitly to the authenticated organization and
workspace rather than relying on thread-local manager context, and never
discloses evaluation status, inputs, reasons, values, or error-localizer
details to unauthorized callers.
"""

import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models import Organization, OrgApiKey, User, Workspace
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.error_localizer_model import (
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation
from model_hub.models.evaluation import StatusChoices as EvaluationStatus
from saml2_auth.models import SAMLMetadataModel
from sdk.views.evaluations import StandaloneEvalView_v2
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

POLL_URL = "/sdk/api/v1/new-eval/"
PASSWORD = "synthetic-poll-password-123"
MISSING_EVAL_ID = "00000000-0000-0000-0000-000000000000"

SECRET_INPUT = "synthetic-secret-input-9c41f"
SECRET_REASON = "synthetic-secret-reason-7a22e"
SECRET_VALUE = "synthetic-secret-value-5b83d"
SECRET_LOCALIZER = "synthetic-secret-localizer-3e19a"
ALL_SECRETS = (SECRET_INPUT, SECRET_REASON, SECRET_VALUE, SECRET_LOCALIZER)


@pytest.fixture(autouse=True)
def _clean_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@contextmanager
def _evaluation_queries():
    table = f'"{Evaluation._meta.db_table}"'
    seen: list[str] = []

    def record(execute, sql, params, many, context):
        if table in sql:
            seen.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield seen


def _org_user(organization, level, role, workspaces=()):
    member = User.objects.create_user(
        email=f"poll-ws-{uuid.uuid4().hex[:10]}@example.com",
        password=PASSWORD,
        name="Synthetic Poll User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=member,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return member


def _workspace(organization, creator, *, name: str, is_default: bool) -> Workspace:
    ws = Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )
    clear_workspace_context()
    return ws


def _api_key_client(organization, workspace, member) -> APIClient:
    key = OrgApiKey.objects.create(
        name=f"poll-key-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=member,
        api_key=f"poll-pub-{uuid.uuid4().hex[:12]}",
        secret_key=f"poll-sec-{uuid.uuid4().hex[:12]}",
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _saml_bearer_client(organization, member, *, workspace=None) -> APIClient:
    idp, _ = SAMLMetadataModel.no_workspace_objects.get_or_create(
        organization=organization,
        defaults={
            "id": str(uuid.uuid4()),
            "is_enabled": True,
            "identity_type": SAMLMetadataModel.IDENTITY_OKTA,
            "relay_state": str(uuid.uuid4()),
        },
    )
    token = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
    )
    bearer = generate_encrypted_message(
        {"user_id": str(member.pk), "id": str(token.pk)}
    )
    client = APIClient()
    headers = {"HTTP_AUTHORIZATION": f"Bearer {bearer}"}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.pk)
    client.credentials(**headers)
    return client


def _poll_http(client: APIClient, eval_id):
    try:
        return client.get(POLL_URL, {"eval_id": str(eval_id)})
    finally:
        clear_workspace_context()


def _template() -> EvalTemplate:
    template, _ = EvalTemplate.no_workspace_objects.get_or_create(
        eval_id=9877101,
        defaults={
            "name": "Synthetic Poll Scope Template",
            "description": "Synthetic template for standalone poll scope tests",
            "eval_tags": ["synthetic"],
            "config": {
                "eval_type_id": "SyntheticPollEval",
                "required_keys": ["input", "output"],
                "optional_keys": [],
            },
            "owner": "system",
            "organization": None,
            "workspace": None,
        },
    )
    return template


def _seed_evaluation(
    owner,
    organization,
    workspace,
    template,
    *,
    eval_status: str = EvaluationStatus.COMPLETED,
    deleted: bool = False,
) -> Evaluation:
    clear_workspace_context()
    localizer = ErrorLocalizerTask.no_workspace_objects.create(
        eval_template=template,
        organization=organization,
        workspace=workspace,
        status=ErrorLocalizerStatus.COMPLETED,
        error_analysis={"detail": SECRET_LOCALIZER},
        selected_input_key="input",
    )
    return Evaluation.no_workspace_objects.create(
        user=owner,
        organization=organization,
        workspace=workspace,
        eval_template=template,
        input_data={"input": SECRET_INPUT, "output": "ok"},
        eval_config={"params": {}},
        status=eval_status,
        reason=SECRET_REASON,
        runtime=1.25,
        model_name="turing_flash",
        output_type="score",
        value=SECRET_VALUE,
        error_localizer_enabled=True,
        error_localizer=localizer,
        deleted=deleted,
    )


def _assert_no_eval_disclosure(payload_text: str) -> None:
    for secret in ALL_SECRETS:
        assert secret not in payload_text
    for field in (
        "input_data",
        "eval_status",
        "error_localizer",
        '"reason"',
        '"value"',
    ):
        assert field not in payload_text


def test_owning_workspace_key_reads_completed_and_pending_evaluations(
    organization, user
):
    """An active W1 member with a W1-bound key reads W1 results within query limits."""
    w1 = _workspace(organization, user, name="poll-w1", is_default=False)
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    template = _template()
    completed = _seed_evaluation(w1_member, organization, w1, template)
    pending = _seed_evaluation(
        w1_member, organization, w1, template, eval_status=EvaluationStatus.PENDING
    )
    client = _api_key_client(organization, w1, w1_member)

    with _evaluation_queries() as completed_sql:
        resp = _poll_http(client, completed.id)

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp["Cache-Control"] == "private, no-store"
    assert len(completed_sql) == 2, completed_sql
    result = resp.json()["result"]
    assert result["eval_status"] == EvaluationStatus.COMPLETED
    assert result["result"]["input_data"] == {"input": SECRET_INPUT, "output": "ok"}
    assert result["result"]["reason"] == SECRET_REASON
    assert result["result"]["value"] == SECRET_VALUE
    assert result["result"]["error_localizer"] == {
        "error_analysis": {"detail": SECRET_LOCALIZER},
        "selected_input_key": "input",
    }

    with _evaluation_queries() as pending_sql:
        pending_resp = _poll_http(client, pending.id)

    assert pending_resp.status_code == status.HTTP_200_OK, pending_resp.content
    assert len(pending_sql) == 1, pending_sql
    assert pending_resp.json()["result"]["eval_status"] == EvaluationStatus.PENDING


@pytest.mark.parametrize(
    "eval_status",
    [EvaluationStatus.COMPLETED, EvaluationStatus.PENDING],
    ids=["completed", "pending"],
)
def test_saml_session_without_workspace_access_cannot_read_evaluation(
    organization, user, eval_status
):
    """A SAML-scoped org member with no workspace seat gets 403 with zero disclosure."""
    w1 = _workspace(organization, user, name="poll-saml-w1", is_default=False)
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    seatless_member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    evaluation = _seed_evaluation(
        w1_member, organization, w1, _template(), eval_status=eval_status
    )

    saml_client = _saml_bearer_client(organization, seatless_member)
    response = _poll_http(saml_client, evaluation.id)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    _assert_no_eval_disclosure(response.content.decode())


def test_sibling_workspace_key_cannot_read_evaluation(organization, user):
    """A valid W2-bound key in the same org cannot poll a W1 evaluation."""
    w1 = _workspace(organization, user, name="poll-sib-w1", is_default=False)
    w2 = _workspace(organization, user, name="poll-sib-w2", is_default=False)
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    w2_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w2,)
    )
    evaluation = _seed_evaluation(w1_member, organization, w1, _template())

    w2_client = _api_key_client(organization, w2, w2_member)
    denied = _poll_http(w2_client, evaluation.id)
    missing = _poll_http(w2_client, MISSING_EVAL_ID)

    assert denied.status_code == status.HTTP_400_BAD_REQUEST, denied.content
    assert denied["Cache-Control"] == "private, no-store"
    assert denied.json() == missing.json()
    _assert_no_eval_disclosure(denied.content.decode())


def test_saml_admin_without_default_workspace_requires_explicit_workspace():
    """An org Admin with a SAML session in an org lacking an active default workspace
    reaches ``_poll`` with ``request.workspace=None`` and must be refused until an
    authorized workspace is explicitly selected."""
    org = Organization.objects.create(name=f"NoDefaultOrg-{uuid.uuid4().hex[:8]}")
    saml_admin = _org_user(org, Level.ADMIN, OrganizationRoles.ADMIN)
    w1 = _workspace(org, saml_admin, name="poll-nodef-w1", is_default=False)
    w1_member = _org_user(org, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,))
    Workspace.no_workspace_objects.filter(organization=org, is_default=True).update(
        is_active=False
    )
    assert not Workspace.no_workspace_objects.filter(
        organization=org, is_default=True, is_active=True
    ).exists()
    evaluation = _seed_evaluation(w1_member, org, w1, _template())

    unscoped_client = _saml_bearer_client(org, saml_admin)
    refused = _poll_http(unscoped_client, evaluation.id)

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert refused["Cache-Control"] == "private, no-store"
    _assert_no_eval_disclosure(refused.content.decode())

    scoped_client = _saml_bearer_client(org, saml_admin, workspace=w1)
    allowed = _poll_http(scoped_client, evaluation.id)

    assert allowed.status_code == status.HTTP_200_OK, allowed.content
    assert allowed.json()["result"]["result"]["value"] == SECRET_VALUE


@pytest.mark.parametrize(
    "case",
    [
        "missing_workspace",
        "missing_org",
        "inactive_user",
        "revoked_org_membership",
        "deleted_workspace",
        "other_org_workspace",
        "unseated_member",
    ],
)
def test_poll_view_fails_closed_for_missing_or_unauthorized_request_scope(
    organization, user, case
):
    """Direct ``_poll`` calls refuse missing, stale, or unauthorized request scope
    even when ambient workspace context is unset or points at the owning workspace."""
    w1 = _workspace(organization, user, name="poll-direct-w1", is_default=False)
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    evaluation = _seed_evaluation(w1_member, organization, w1, _template())

    caller = w1_member
    req_org: object = organization
    req_ws: object = w1

    if case == "missing_workspace":
        req_ws = None
    elif case == "missing_org":
        req_org = None
        req_ws = None
        set_workspace_context(workspace=w1, organization=organization, user=w1_member)
    elif case == "inactive_user":
        User.objects.filter(pk=w1_member.pk).update(is_active=False)
    elif case == "revoked_org_membership":
        OrganizationMembership.no_workspace_objects.filter(
            user=w1_member, organization=organization
        ).update(is_active=False)
    elif case == "deleted_workspace":
        Workspace.no_workspace_objects.filter(pk=w1.pk).update(deleted=True)
    elif case == "other_org_workspace":
        other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:8]}")
        req_ws = _workspace(other_org, user, name="poll-other-ws", is_default=False)
    elif case == "unseated_member":
        caller = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)

    request = SimpleNamespace(
        user=caller,
        organization=req_org,
        workspace=req_ws,
        validated_query_data={"eval_id": evaluation.id},
    )
    response = StandaloneEvalView_v2()._poll(request)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    _assert_no_eval_disclosure(json.dumps(response.data, default=str))


def test_poll_view_ignores_poisoned_thread_workspace_context(organization, user):
    """``_poll`` scopes strictly to ``request.workspace`` even if thread-local
    workspace context points at a different workspace in the same organization."""
    w1 = _workspace(organization, user, name="poll-ctx-w1", is_default=False)
    w2 = _workspace(organization, user, name="poll-ctx-w2", is_default=False)
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    w2_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w2,)
    )
    evaluation = _seed_evaluation(w1_member, organization, w1, _template())

    set_workspace_context(workspace=w1, organization=organization, user=w1_member)
    request = SimpleNamespace(
        user=w2_member,
        organization=organization,
        workspace=w2,
        validated_query_data={"eval_id": evaluation.id},
    )
    response = StandaloneEvalView_v2()._poll(request)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    _assert_no_eval_disclosure(json.dumps(response.data, default=str))


def test_default_workspace_reads_legacy_unassigned_but_not_non_default_or_deleted(
    organization, user, workspace
):
    """Default workspace readers keep access to legacy workspace-less rows while
    non-default workspace rows and soft-deleted rows remain excluded."""
    w1 = _workspace(organization, user, name="poll-nondef-w1", is_default=False)
    default_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(workspace,)
    )
    w1_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, workspaces=(w1,)
    )
    template = _template()
    legacy_eval = _seed_evaluation(default_member, organization, None, template)
    w1_eval = _seed_evaluation(w1_member, organization, w1, template)
    deleted_eval = _seed_evaluation(
        default_member, organization, workspace, template, deleted=True
    )

    default_client = _api_key_client(organization, workspace, default_member)

    legacy_resp = _poll_http(default_client, legacy_eval.id)
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.content
    assert legacy_resp.json()["result"]["result"]["value"] == SECRET_VALUE

    for blocked in (w1_eval, deleted_eval):
        resp = _poll_http(default_client, blocked.id)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        _assert_no_eval_disclosure(resp.content.decode())
