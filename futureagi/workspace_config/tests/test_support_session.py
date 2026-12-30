"""Support sessions can read workspace settings plans but not change them."""

from __future__ import annotations

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.run_prompt import PromptTemplate
from tfc.tests.sign_in import SignedInClient, sign_in
from workspace_config.models import ConfigPlan, ManagedSetting
from workspace_config.types import PlanOrigin, PlanStatus

pytestmark = [pytest.mark.django_db, pytest.mark.api]

STATE_URL = "/workspace-config/state/"
PLANS_URL = "/workspace-config/plans/"
PROMPT_NAME = "support-greeting"


def _file_body() -> dict:
    return {
        "origin": "file",
        "document": {
            "version": 1,
            "prompts": {
                PROMPT_NAME: {
                    "description": "First reply on a support chat",
                    "model": "gpt-4o-mini",
                    "configuration": {"temperature": 0.2, "max_tokens": 400},
                    "messages": [
                        {"role": "system", "content": "You are a support agent."},
                        {"role": "user", "content": "{{question}}"},
                    ],
                }
            },
        },
    }


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _create_plan(client) -> str:
    response = client.post(PLANS_URL, _file_body(), format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return response.json()["ref"]


def _apply_plan(client, ref: str) -> None:
    response = client.post(f"{PLANS_URL}{ref}/apply/", {}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["status"] == PlanStatus.APPLIED


def _plans(workspace):
    return ConfigPlan.no_workspace_objects.filter(workspace=workspace)


def _managed_settings(workspace):
    return ManagedSetting.no_workspace_objects.filter(workspace=workspace)


def _prompts(workspace):
    return PromptTemplate.no_workspace_objects.filter(
        workspace=workspace, name=PROMPT_NAME
    )


def test_support_session_reads_state_and_plans(user, workspace):
    ref = _create_plan(sign_in(user, workspace=workspace))
    support = _support_client(user, workspace)

    state = support.get(STATE_URL)
    listed = support.get(PLANS_URL)
    detail = support.get(f"{PLANS_URL}{ref}/")

    assert state.status_code == status.HTTP_200_OK, state.content
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [plan["ref"] for plan in listed.json()["results"]] == [ref]
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["ref"] == ref


def test_support_session_cannot_create_file_plan(user, workspace):
    refused = _support_client(user, workspace).post(
        PLANS_URL, _file_body(), format="json"
    )
    _assert_support_refused(refused)
    assert not _plans(workspace).exists()

    _create_plan(sign_in(user, workspace=workspace))
    assert _plans(workspace).count() == 1


def test_support_session_cannot_create_promote_plan(user, workspace):
    production = Workspace.no_workspace_objects.create(
        name="production",
        organization=workspace.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    source_client = sign_in(user, workspace=workspace)
    _apply_plan(source_client, _create_plan(source_client))
    body = {"origin": "promote", "source_workspace_id": str(workspace.id)}

    refused = _support_client(user, production).post(PLANS_URL, body, format="json")
    _assert_support_refused(refused)
    assert not _plans(production).exists()

    allowed = sign_in(user, workspace=production).post(PLANS_URL, body, format="json")
    assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
    assert _plans(production).get().origin == PlanOrigin.PROMOTE


def test_support_session_cannot_apply_plan(user, workspace):
    own = sign_in(user, workspace=workspace)
    ref = _create_plan(own)

    refused = _support_client(user, workspace).post(
        f"{PLANS_URL}{ref}/apply/", {}, format="json"
    )
    _assert_support_refused(refused)
    plan = _plans(workspace).get()
    assert plan.status == PlanStatus.PENDING
    assert plan.applied_by_id is None
    assert not _managed_settings(workspace).exists()
    assert not _prompts(workspace).exists()

    _apply_plan(own, ref)
    assert _managed_settings(workspace).count() == 1
    assert _prompts(workspace).count() == 1


def test_support_session_cannot_create_rollback_plan(user, workspace):
    own = sign_in(user, workspace=workspace)
    ref = _create_plan(own)
    _apply_plan(own, ref)
    path = f"{PLANS_URL}{ref}/rollback/"

    refused = _support_client(user, workspace).post(path, {}, format="json")
    _assert_support_refused(refused)
    assert _plans(workspace).get().origin == PlanOrigin.FILE

    allowed = own.post(path, {}, format="json")
    assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
    assert _plans(workspace).filter(origin=PlanOrigin.ROLLBACK).count() == 1
