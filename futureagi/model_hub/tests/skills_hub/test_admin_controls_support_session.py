"""Support sessions can read Skills admin controls but cannot change them."""

from uuid import uuid4

import pytest
from django.urls import include, path

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_r3 import HubSkillSpendPolicy
from model_hub.models.skills_hub_v11 import HubSkillLabelPolicyEvent
from model_hub.models.skills_hub_v12 import (
    HubSkillContextOperation,
    HubSkillContextQuarantine,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
SKILLS_URL = "/model-hub/skills/"
SPEND_URL = f"{SKILLS_URL}spend-policy/"


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture
def admin_user(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="skills-admin-controls",
    )


@pytest.fixture
def admin(admin_user, workspace):
    return sign_in(admin_user, workspace=workspace)


@pytest.fixture
def support(admin_user, workspace):
    access = start_sos_session(admin_user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )
    return client


def read(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.data
    return response.data["result"]


def put(client, url, body):
    return client.put(url, body, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid4()))


def change(client, url, body):
    response = put(client, url, body)
    assert response.status_code == 200, response.data
    return response.data["result"]


def stored_controls():
    """Every stored control and every record a change to one would write."""
    skills = HubSkill.no_workspace_objects.order_by("pk")
    records = (
        HubSkillLabelPolicyEvent,
        HubSkillSpendPolicy,
        HubSkillContextOperation,
        HubSkillContextQuarantine,
    )
    return [
        list(
            skills.values(
                "pk", "protected_label_names", "release_revision", "security_revision"
            )
        ),
        *(list(model.objects.order_by("pk").values()) for model in records),
    ]


def assert_support_session_refused(support, url, body):
    initial = stored_controls()
    response = put(support, url, body)
    assert response.status_code == 403, response.data
    assert response.data["code"] == "support_session"
    assert response.data["detail"] == RefusesSupportSession.message
    assert stored_controls() == initial


def test_support_session_cannot_change_label_protection(admin, support, hub_skill):
    url = f"{SKILLS_URL}{hub_skill.pk}/label-protection/"
    protect = {
        "protected_label_names": ["production"],
        "expected_release_revision": read(admin, url)["release_revision"],
    }
    assert_support_session_refused(support, url, protect)
    protected = change(admin, url, protect)
    assert protected["protected_label_names"] == ["production"]

    assert read(support, url) == protected
    unprotect = {
        "protected_label_names": [],
        "expected_release_revision": protected["release_revision"],
    }
    assert_support_session_refused(support, url, unprotect)

    assert change(admin, url, unprotect)["protected_label_names"] == []
    events = HubSkillLabelPolicyEvent.objects.filter(skill_id=hub_skill.pk)
    assert events.count() == 2


def test_support_session_cannot_change_spend_policy(admin, support):
    enable = {"revision": 0, "enabled": True, "period_limit_usd": "3.00000000"}
    assert read(support, SPEND_URL)["revision"] == 0
    assert_support_session_refused(support, SPEND_URL, enable)
    enabled = change(admin, SPEND_URL, enable)
    assert enabled["period_limit_usd"] == "3.00000000"

    saved = read(support, SPEND_URL)
    assert saved["revision"] == enabled["revision"]
    assert saved["period_limit_usd"] == "3.00000000"
    raised = {
        "revision": enabled["revision"],
        "enabled": True,
        "period_limit_usd": "500.00000000",
    }
    assert_support_session_refused(support, SPEND_URL, raised)

    assert change(admin, SPEND_URL, raised)["period_limit_usd"] == "500.00000000"


def test_support_session_cannot_change_version_quarantine(
    admin, support, hub_skill, publish_skill
):
    version = publish_skill(hub_skill).version
    url = f"{SKILLS_URL}version-safety/{version.pk}/"
    quarantine = {
        "revision": 0,
        "quarantined": True,
        "reason": "Synthetic investigation",
        "replacement_version_id": None,
    }
    assert read(support, url)["quarantined"] is False
    assert_support_session_refused(support, url, quarantine)
    quarantined = change(admin, url, quarantine)
    assert quarantined["quarantined"] is True

    assert read(support, url) == quarantined
    release = {
        **quarantine,
        "revision": quarantined["revision"],
        "quarantined": False,
        "reason": "Synthetic investigation closed",
    }
    assert_support_session_refused(support, url, release)

    assert change(admin, url, release)["quarantined"] is False
    events = HubSkillContextQuarantine.objects.filter(version_id=version.pk)
    assert events.count() == 2
