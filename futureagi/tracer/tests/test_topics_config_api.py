"""The Topics settings API: GET and PUT /tracer/topics/config/.

Both need the topics entitlement (402 without it) and answer 404 while Topics
is off. A project that never saved settings reads the defaults; a PUT saves
what it sends and nothing else, and is refused with a 409 when it asks to turn
Topics on or change its state. Viewers read the settings but cannot save them,
and projects of another organization or workspace are not found.
"""

from __future__ import annotations

import importlib
import json
import math
import uuid

import pytest
from django.urls import path, resolve
from rest_framework import serializers, status
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.topics import (
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicReviewState,
    TopicTaxonomyVersion,
)
from tracer.serializers.topics import TopicConfigUpdateSerializer
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.tests.test_instant_eval_insights_roles import REFUSED, _signed_in
from tracer.views.topics import TopicConfigView
from tracer.views.topics.config import DID_LENS

pytestmark = pytest.mark.django_db

CONFIG = "/tracer/topics/config/"
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
REFUND_LENS = {
    "id": "refund-reason",
    "name": "Refund reason",
    "question": "Why did the user ask for a refund?",
    "mode": "list",
    "labels": ["Late", "Damaged", "Other"],
}


LIVE_LENS = {"enabled": True, "map_only": False, "sorting": None, "failed": False}


def builtin(lens_id, name):
    return {
        **LIVE_LENS,
        "id": lens_id,
        "name": name,
        "builtin": True,
        "question": "",
        "mode": "auto",
        "labels": [],
    }


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings):
    """Licensed, on a self-hosted install with Topics switched on."""
    enterprise("topics")
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_TAB = True
    return settings


def get(client, project):
    return client.get(CONFIG, {"project_id": str(project.id)})


def put(client, project, **body):
    return client.put(CONFIG, {"project_id": str(project.id), **body}, format="json")


def _elsewhere(organization, user):
    return Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _signed_in_without_workspace(organization, monkeypatch, *, role, level):
    """A real sign-in to the organization in which no workspace is resolved:
    none is asked for and none is picked for the user."""
    member = User.objects.create_user(
        email=f"no-workspace-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="No workspace",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    monkeypatch.setattr(
        APIKeyAuthentication,
        "_get_user_default_workspace",
        lambda self, user, organization, **kwargs: None,
    )
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    return client


# ─── Licence and switch ──────────────────────────────────────────────────────
@pytest.mark.parametrize("switched_on", [True, False])
def test_both_routes_need_the_topics_feature(
    auth_client, observe_project, topics_on, switched_on
):
    enterprise("instant_eval")
    topics_on.TOPICS_TAB = switched_on
    responses = [get(auth_client, observe_project), put(auth_client, observe_project)]
    for response in responses:
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert not TopicConfig.objects.exists()


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    assert get(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    saved = put(auth_client, observe_project, coverage_rate=0.5)
    assert saved.status_code == status.HTTP_404_NOT_FOUND
    assert not TopicConfig.objects.exists()


# ─── Reading ─────────────────────────────────────────────────────────────────
def test_a_project_without_settings_reads_the_defaults(auth_client, observe_project):
    response = get(auth_client, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["project_id"] == str(observe_project.id)
    assert result["enabled"] is False
    assert result["status"] == "off"
    assert result["redact_pii"] is False
    assert result["lenses"] == [
        builtin("want", "What users want"),
        builtin("short", "Where AI falls short"),
        builtin("feel", "How users feel"),
        DID_LENS,
    ]
    assert result["coverage_rate"] == 1.0
    assert result["readiness_s"] == 600
    assert result["scope_filters"] == []
    assert result["naming_language"] == ""
    assert result["coverage"]["sessions_total"] in (None, 0)
    assert result["coverage"]["sessions_sorted"] == 0
    assert result["coverage"]["last_sorted_at"] is None
    assert result["coverage"]["sorting"] is None
    assert result["credits"]["billed"] is False
    assert result["credits"]["per_1k_sessions"] is None
    assert result["credits"]["month_to_date"] is None
    assert result["taxonomy_versions"] == {}
    assert result["review_count"] == 0
    # Reading writes nothing.
    assert not TopicConfig.objects.exists()


def test_taxonomy_versions_and_review_count_come_from_the_project(
    auth_client, observe_project, organization, user
):
    for lens, version in (("want", 1), ("want", 2), ("short", 1)):
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens=lens, version=version
        )
    open_, ignored = TopicReviewState.OPEN, TopicReviewState.IGNORED
    for state in (open_, open_, ignored):
        TopicReviewItem.objects.create(
            project=observe_project, lens="want", proposed_name="Price", state=state
        )
    # Another project's rows are not counted.
    other = _elsewhere(organization, user)
    TopicTaxonomyVersion.objects.create(project=other, lens="feel", version=7)
    TopicReviewItem.objects.create(project=other, lens="want", proposed_name="Other")

    result = get(auth_client, observe_project).json()["result"]
    assert result["taxonomy_versions"] == {"want": 2, "short": 1}
    assert result["review_count"] == 2


# ─── Saving ──────────────────────────────────────────────────────────────────
def test_put_saves_the_settings_and_get_reads_them_back(
    auth_client, observe_project, user
):
    saved = put(
        auth_client,
        observe_project,
        lenses=[{"id": "want"}, {"id": "feel", "builtin": True}, REFUND_LENS],
        coverage_rate=0.25,
        readiness_s=900,
        scope_filters=[ERRORED],
        redact_pii=True,
        naming_language="es",
    )
    assert saved.status_code == status.HTTP_200_OK, saved.content
    result = saved.json()["result"]
    assert result["lenses"] == [
        builtin("want", "What users want"),
        builtin("feel", "How users feel"),
        {**REFUND_LENS, **LIVE_LENS, "builtin": False},
        DID_LENS,
    ]
    assert result["coverage_rate"] == 0.25
    assert result["readiness_s"] == 900
    assert result["redact_pii"] is True
    assert result["naming_language"] == "es"
    assert result["scope_filters"] == [ERRORED]
    # Saving settings does not turn Topics on.
    assert result["enabled"] is False and result["status"] == "off"
    assert get(auth_client, observe_project).json()["result"] == result

    config = TopicConfig.objects.get(project=observe_project)
    # Built-in lenses are stored by id, custom ones with their settings.
    assert config.lenses == ["want", "feel", {**REFUND_LENS, "enabled": True}]
    assert config.scope_filters == [ERRORED]
    assert config.created_by == user

    # What GET returns can be sent back as it is.
    again = put(auth_client, observe_project, lenses=result["lenses"])
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"] == result

    # So can what it returned before the built-in lenses were renamed, from a
    # page opened before then; GET reads the new names.
    want, feel, refund, _did = result["lenses"]
    former = put(
        auth_client,
        observe_project,
        lenses=[want, {**feel, "name": "How it feels"}, refund],
    )
    assert former.status_code == status.HTTP_200_OK, former.content
    assert former.json()["result"] == result


def test_fields_left_out_keep_their_value(auth_client, observe_project):
    put(auth_client, observe_project, coverage_rate=0.5, redact_pii=True)
    saved = put(auth_client, observe_project, readiness_s=120)
    assert saved.status_code == status.HTTP_200_OK, saved.content
    result = saved.json()["result"]
    assert result["coverage_rate"] == 0.5
    assert result["redact_pii"] is True
    assert result["readiness_s"] == 120
    assert TopicConfig.objects.filter(project=observe_project).count() == 1


@pytest.mark.parametrize("live", [False, True])
def test_settings_are_saved_only_from_a_json_body(auth_client, observe_project, live):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=live,
        status=TopicConfigStatus.LIVE if live else TopicConfigStatus.OFF,
        redact_pii=True,
    )
    refused = auth_client.put(
        CONFIG,
        {"project_id": str(observe_project.id), "readiness_s": 120},
        format="multipart",
    )
    assert refused.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    config = TopicConfig.objects.get(project=observe_project)
    assert config.redact_pii is True
    assert config.enabled is live
    assert config.readiness_s == 600

    # The same change as JSON leaves out what it leaves out.
    saved = put(auth_client, observe_project, readiness_s=120)
    assert saved.status_code == status.HTTP_200_OK, saved.content
    config.refresh_from_db()
    assert config.readiness_s == 120
    assert config.redact_pii is True
    assert config.enabled is live


def test_a_deleted_config_starts_again_from_the_defaults(auth_client, observe_project):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want"],
        coverage_rate=0.3,
        redact_pii=True,
        deleted=True,
    )
    read = get(auth_client, observe_project).json()["result"]
    assert read["enabled"] is False and read["coverage_rate"] == 1.0

    saved = put(auth_client, observe_project, readiness_s=120)
    assert saved.status_code == status.HTTP_200_OK, saved.content
    result = saved.json()["result"]
    assert result["enabled"] is False and result["status"] == "off"
    assert result["redact_pii"] is False
    assert result["coverage_rate"] == 1.0
    assert result["readiness_s"] == 120
    config = TopicConfig._base_manager.get(project=observe_project)
    assert config.deleted is False and config.deleted_at is None
    assert config.enabled is False and config.lenses == []


def test_a_project_deleted_during_a_save_gets_no_settings(
    auth_client, observe_project, monkeypatch
):
    views = importlib.import_module("tracer.views.topics.config")
    found = views._project

    def deleted_once_found(request, project_id):
        project = found(request, project_id)
        Project._base_manager.filter(id=project_id).update(deleted=True)
        return project

    monkeypatch.setattr(views, "_project", deleted_once_found)
    saved = put(auth_client, observe_project, coverage_rate=0.5)
    assert saved.status_code == status.HTTP_404_NOT_FOUND
    assert not TopicConfig._base_manager.filter(project=observe_project).exists()


def test_a_filter_postgres_cannot_keep_is_refused(auth_client, observe_project):
    # Postgres keeps no null character in a JSON value.
    nul = {**ERRORED["filter_config"], "filter_value": "ERR\x00OR"}
    refused = put(
        auth_client,
        observe_project,
        scope_filters=[{"column_id": "status", "filter_config": nul}],
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert not TopicConfig._base_manager.exists()


def test_a_number_postgres_cannot_keep_is_refused(auth_client, observe_project):
    # An exponent too large for a float reads as an infinite number.
    raw = json.dumps(
        {"project_id": str(observe_project.id), "scope_filters": [ERRORED]}
    ).replace('"ERROR"', "1e999")
    sent = json.loads(raw)["scope_filters"][0]["filter_config"]["filter_value"]
    assert math.isinf(sent)
    refused = auth_client.put(CONFIG, data=raw, content_type="application/json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert not TopicConfig._base_manager.exists()

    nested = {**ERRORED["filter_config"], "filter_value": {"at": [float("inf")]}}
    with pytest.raises(serializers.ValidationError):
        TopicConfigUpdateSerializer().validate_scope_filters(
            [{"column_id": "status", "filter_config": nested}]
        )


@pytest.mark.parametrize(
    "body",
    [
        {"enabled": True},
        {"enabled": True, "coverage_rate": 0.1},
        {"status": "live"},
        {"status": "previewing", "readiness_s": 120},
    ],
)
def test_put_cannot_turn_topics_on_or_change_its_state(
    auth_client, observe_project, body
):
    # Before any settings were saved, a refusal creates nothing.
    refused = put(auth_client, observe_project, **body)
    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["code"] == "topics_enable_unavailable"
    assert not TopicConfig.objects.exists()

    put(auth_client, observe_project, coverage_rate=0.5, readiness_s=600)
    refused = put(auth_client, observe_project, **body)
    assert refused.status_code == status.HTTP_409_CONFLICT
    config = TopicConfig.objects.get(project=observe_project)
    assert config.enabled is False
    assert config.status == TopicConfigStatus.OFF
    assert config.coverage_rate == 0.5 and config.readiness_s == 600


def test_put_cannot_turn_topics_off(auth_client, observe_project):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        coverage_rate=0.5,
    )
    # Refused with or without a state change, and nothing is saved.
    for body in ({"enabled": False}, {"enabled": False, "status": "off"}):
        refused = put(auth_client, observe_project, coverage_rate=0.1, **body)
        assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
        assert refused.json()["code"] == "topics_enable_unavailable"
    config = TopicConfig.objects.get(project=observe_project)
    assert config.enabled is True
    assert config.status == TopicConfigStatus.LIVE
    assert config.coverage_rate == 0.5


def test_put_sending_the_current_state_back_is_not_a_change(
    auth_client, observe_project
):
    saved = put(
        auth_client, observe_project, enabled=False, status="off", coverage_rate=0.4
    )
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert saved.json()["result"]["coverage_rate"] == 0.4


@pytest.mark.parametrize(
    "body",
    [
        {"coverage_rate": 1.5},
        {"coverage_rate": -0.1},
        {"readiness_s": 10},
        {"readiness_s": 10**6},
        {"lenses": []},
        {"lenses": [{"id": "want"}, {"id": "want"}]},
        {"lenses": [{"id": "want", "builtin": False}]},
        {"lenses": [{"id": "want", "name": "Wants", "question": "What?"}]},
        {"lenses": [{"id": "want", "mode": "list", "labels": ["Price"]}]},
        {"lenses": [{**REFUND_LENS, "builtin": True}]},
        {"lenses": [{**REFUND_LENS, "id": "Refund Reason"}]},
        {"lenses": [{**REFUND_LENS, "question": ""}]},
        {"lenses": [{**REFUND_LENS, "name": " "}]},
        {"lenses": [{**REFUND_LENS, "mode": "pick"}]},
        {"lenses": [{**REFUND_LENS, "labels": []}]},
        {"lenses": [{**REFUND_LENS, "labels": ["Late", "Late"]}]},
        {"lenses": [{**REFUND_LENS, "mode": "auto"}]},
        {"scope_filters": [{"column_id": "status"}]},
        {"redact_pii": "sometimes"},
    ],
)
def test_put_refuses_invalid_settings(auth_client, observe_project, body):
    response = put(auth_client, observe_project, **body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, (body, response.content)
    assert not TopicConfig.objects.exists()


def test_a_custom_lens_in_auto_mode_names_its_own_topics(auth_client, observe_project):
    lens = {
        "id": "tone",
        "name": "Tone",
        "question": "How did the user sound?",
        "mode": "auto",
    }
    saved = put(auth_client, observe_project, lenses=[lens])
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert saved.json()["result"]["lenses"] == [
        {**lens, **LIVE_LENS, "builtin": False, "labels": []},
        DID_LENS,
    ]


# ─── Roles and scope ─────────────────────────────────────────────────────────
def test_a_viewer_reads_the_settings_but_cannot_save_them(
    organization, workspace, observe_project
):
    viewer = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )
    read = get(viewer, observe_project)
    assert read.status_code == status.HTTP_200_OK, read.content
    refused = put(viewer, observe_project, coverage_rate=0.5)
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(refused.data)
    assert not TopicConfig.objects.exists()

    member = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    saved = put(member, observe_project, coverage_rate=0.5)
    assert saved.status_code == status.HTTP_200_OK, saved.content


def test_without_a_workspace_only_admins_read_across_the_organization(
    organization, observe_project, monkeypatch
):
    member = _signed_in_without_workspace(
        organization, monkeypatch, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    # Authentication denies a member with no active workspace before dispatch.
    assert get(member, observe_project).status_code == status.HTTP_403_FORBIDDEN

    admin = _signed_in_without_workspace(
        organization, monkeypatch, role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    read = get(admin, observe_project)
    assert read.status_code == status.HTTP_200_OK, read.content
    assert read.json()["result"]["project_id"] == str(observe_project.id)


def test_projects_of_another_organization_or_workspace_are_not_found(
    auth_client, organization, user
):
    elsewhere_org = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere_org):
        hidden = _elsewhere(org, user)
        assert get(auth_client, hidden).status_code == status.HTTP_404_NOT_FOUND
        saved = put(auth_client, hidden, coverage_rate=0.5)
        assert saved.status_code == status.HTTP_404_NOT_FOUND
    assert not TopicConfig.objects.exists()


def test_without_a_workspace_only_an_admin_reads_the_settings(
    monkeypatch, organization, observe_project, user
):
    client = _topics.without_workspace(
        monkeypatch, organization, _topics.member(organization)
    )
    assert get(client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    put(client, observe_project, coverage_rate=0.5)
    assert not TopicConfig.objects.exists()
    owner = _topics.without_workspace(monkeypatch, organization, user)
    assert get(owner, observe_project).status_code == status.HTTP_200_OK


# ─── Contract ────────────────────────────────────────────────────────────────
def test_the_routes_are_served_and_documented():
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    # The tracer routes serve it, so the generated contracts list it.
    assert resolve(CONFIG).func.view_class is TopicConfigView
    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Topics contract", default_version="v1"),
        patterns=[path(CONFIG.lstrip("/"), TopicConfigView.as_view())],
    ).get_schema(public=True)
    base = schema.get("basePath", "").rstrip("/")
    paths = {base + key: value for key, value in schema["paths"].items()}
    config = paths[CONFIG]
    assert {"get", "put"} <= set(config)
    assert "project_id" in [p["name"] for p in config["get"]["parameters"]]
    assert {"200", "402", "404"} <= set(config["get"]["responses"])
    assert {"200", "400", "402", "403", "404", "409"} <= set(config["put"]["responses"])


def test_basic_mode_is_an_explicit_persistent_policy(auth_client, observe_project):
    assert get(auth_client, observe_project).json()["result"]["reading_mode"] == "basic"
    put(auth_client, observe_project, coverage_rate=0.5)
    assert TopicConfig.objects.get(project=observe_project).basic_only is True
    put(auth_client, observe_project, reading_mode="model")
    assert TopicConfig.objects.get(project=observe_project).basic_only is False
    # Sessions read basic while no model answered leave the choice as it is.
    TopicConfig.objects.filter(project=observe_project).update(reading_mode="basic")
    read = get(auth_client, observe_project).json()["result"]
    assert (read["reading_mode"], read["basic_only"]) == ("basic", False)
    put(auth_client, observe_project, reading_mode="basic")
    assert TopicConfig.objects.get(project=observe_project).basic_only is True
    bad = put(auth_client, observe_project, reading_mode="unknown")
    assert bad.status_code == 400
    assert TopicConfig.objects.get(project=observe_project).basic_only is True


def test_switching_basic_to_ai_defaults_to_the_project_credit_cap(
    auth_client, observe_project
):
    saved = put(auth_client, observe_project, reading_mode="model")

    assert saved.status_code == status.HTTP_200_OK, saved.content
    config = TopicConfig.objects.get(project=observe_project)
    assert config.basic_only is False
    assert config.credit_cap == 5000


def test_switching_basic_to_ai_honors_an_explicit_organization_limit(
    auth_client, observe_project
):
    saved = put(auth_client, observe_project, reading_mode="model", credit_cap=None)

    assert saved.status_code == status.HTTP_200_OK, saved.content
    config = TopicConfig.objects.get(project=observe_project)
    assert config.basic_only is False
    assert config.credit_cap is None
