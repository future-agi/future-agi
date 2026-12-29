# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist product API: user-info fields, onboarding modes, waitlist endpoints.

Requests authenticate through /accounts/token/ so the auth class, the gate and the
request org resolve for real.
"""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistNotification,
    WaitlistRejectionReason,
    WaitlistSettings,
)
from accounts.models.workspace import Workspace
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    GatedOrg,
    gated_org,
    jwt_client,
    make_gated_org,
    reset_waitlist_settings_cache,
    waitlist_on,
)
from accounts.waitlist import services
from accounts.waitlist.post_link import parse_post_link
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

Kind = WaitlistNotification.Kind
GENERIC = "This post can't be used."
BUILD = {"building": "A voice agent", "stage": "production", "needed_by": "this_week"}


def _info(client: APIClient) -> dict:
    response = client.get("/accounts/user-info/")
    assert response.status_code == 200, response.data
    return response.data


def _onboard(client: APIClient, body: dict):
    with patch("accounts.views.user.track_mixpanel_event") as event:
        response = client.post("/accounts/onboarding/", body, format="json")
    return response, event


def _profiled(gated: GatedOrg) -> GatedOrg:
    """Role, goals and build step saved: ready to share a post."""
    client = jwt_client(gated.user, gated.organization)
    response, _ = _onboard(client, {"role": "ML Engineer", "goals": []})
    assert response.status_code == 200, response.data
    response, _ = _onboard(client, {"role": "ML Engineer", **BUILD})
    assert response.status_code == 200, response.data
    gated.entry.refresh_from_db()
    return gated


def _post(client: APIClient, url: str):
    return client.post("/accounts/waitlist/post/", {"url": url}, format="json")


def _add_ungated_org(user: User) -> tuple[Organization, Workspace]:
    org = Organization.objects.create(name=f"Invited {uuid4().hex[:6]}")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.ADMIN,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Invited workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, workspace


# ---------------------------------------------------------------------------
# user-info
# ---------------------------------------------------------------------------


class TestUserInfo:
    def test_return_visits_answer_the_same(self, gated_org):
        first = _info(jwt_client(gated_org.user, gated_org.organization))
        second = _info(jwt_client(gated_org.user, gated_org.organization))
        for data in (first, second):
            assert data["waitlist_status"] == "waitlisted"
            assert data["profiling_step"] == "role"
            assert data["org_setup_pending"] is False
            assert "waitlist_gated" not in data
            assert "waitlist_gated" not in (data.get("organization") or {})

    def test_profiling_steps(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        assert _onboard(client, {"role": "ML Engineer"})[0].status_code == 200
        assert _info(client)["profiling_step"] == "goals"
        assert (
            _onboard(client, {"role": "ML Engineer", "goals": []})[0].status_code == 200
        )
        assert _info(client)["profiling_step"] == "building"
        assert _onboard(client, {"role": "ML Engineer", **BUILD})[0].status_code == 200
        assert _info(client)["profiling_step"] == "done"

    def test_role_and_goals_answers_building(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        body = {"role": "ML Engineer", "goals": ["Evaluations"]}
        assert _onboard(client, body)[0].status_code == 200
        data = _info(client)
        assert data["profiling_step"] == "building"
        assert data["onboarding_completed"] is True

    def test_ungated_user_has_no_status(self, waitlist_on):
        gated = make_gated_org()
        org, _ = _add_ungated_org(gated.user)
        data = _info(jwt_client(gated.user, org))
        assert data["waitlist_status"] is None
        assert data["org_setup_pending"] is False

    def test_env_off_answers_null(self, db, settings):
        gated = make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = "US"
        data = _info(jwt_client(gated.user, gated.organization))
        assert data["waitlist_status"] is None
        assert data["org_setup_pending"] is None
        assert data["profiling_step"] == "role"

    def test_org_setup_pending_after_grant_until_team_step(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        assert _info(client)["org_setup_pending"] is False
        assert services.grant_entry(gated_org.entry, actor=None)
        data = _info(client)
        assert data["waitlist_status"] == "granted"
        assert data["org_setup_pending"] is True
        response = client.post("/accounts/team/users/", {"members": []}, format="json")
        assert response.status_code in (200, 201), response.data
        assert _info(client)["org_setup_pending"] is False

    def test_kill_switch_reads_granted_before_the_bulk_grant(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        WaitlistSettings.objects.update_or_create(pk=1, defaults={"enabled": False})
        reset_waitlist_settings_cache()
        data = _info(client)
        assert data["waitlist_status"] == "granted"
        assert data["org_setup_pending"] is True
        assert data["profiling_step"] == "role"

    def test_team_step_does_not_regate_an_org_released_mid_request(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        WaitlistSettings.objects.update_or_create(pk=1, defaults={"enabled": False})
        reset_waitlist_settings_cache()

        def grant_mid_request(**_kwargs):
            services.grant_entry(gated_org.entry, actor=None)

        with patch(
            "accounts.views.workspace_management.mixpanel_tracker.update_org_details",
            side_effect=grant_mid_request,
        ):
            response = client.post(
                "/accounts/team/users/",
                {"members": [], "org_name": "Renamed org"},
                format="json",
            )
        assert response.status_code in (200, 201), response.data
        org = Organization.objects.get(pk=gated_org.organization.pk)
        assert org.waitlist_gated is False
        assert org.display_name == "Renamed org"
        assert org.is_new is False

    def test_org_less_user_has_no_gate_value(self, waitlist_on):
        user = User.objects.create_user(
            email=f"orgless-{uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Org Less",
        )
        client = APIClient()
        login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200, login.data
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
        data = _info(client)
        assert data["requires_org_setup"] is True
        assert data["waitlist_status"] is None
        assert data["org_setup_pending"] is None
        assert data["profiling_step"] == "role"
        assert "waitlist_gated" not in str(data)

    @pytest.mark.parametrize(
        "role,goals,legacy",
        [
            ("ML Engineer", None, None),
            ("ML Engineer", [], None),
            ("ML Engineer", ["Evaluations"], None),
            ("", None, {"role": "PM", "goals": ["x"], "completed": True}),
            ("ML Engineer", None, {"completed": True}),
        ],
    )
    @pytest.mark.parametrize("gated", [True, False])
    def test_onboarding_completed_implies_profiling_done(
        self, waitlist_on, role, goals, legacy, gated
    ):
        setup = make_gated_org()
        user = setup.user
        user.role = role
        user.goals = goals
        if legacy is not None:
            user.config = {**(user.config or {}), "onboarding": legacy}
        user.save()
        org = setup.organization
        if not gated:
            org, _ = _add_ungated_org(user)
        data = _info(jwt_client(user, org))
        if data["onboarding_completed"]:
            assert data["profiling_step"] in {"building", "done"}


# ---------------------------------------------------------------------------
# Multi-org login
# ---------------------------------------------------------------------------


class TestLoginOrgPick:
    def test_login_selects_the_ungated_org(self, gated_org):
        org, workspace = _add_ungated_org(gated_org.user)
        client = APIClient()
        login = client.post(
            "/accounts/token/",
            {"email": gated_org.user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200
        gated_org.user.refresh_from_db()
        assert gated_org.user.config["currentOrganizationId"] == str(org.id)

        client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
        assert _info(client)["waitlist_status"] is None
        product = jwt_client(gated_org.user, org, workspace).get(
            "/model-hub/develops/get-datasets/"
        )
        assert product.status_code != 403 or product.data.get("code") != "waitlisted"
        gated = jwt_client(gated_org.user, gated_org.organization).get(
            "/model-hub/develops/get-datasets/"
        )
        assert gated.status_code == 403 and gated.data["code"] == "waitlisted"

    def test_env_off_login_keeps_the_first_membership(self, db, settings):
        setup = make_gated_org()
        _add_ungated_org(setup.user)
        settings.LAUNCH_WAITLIST_ENABLED = False
        client = APIClient()
        login = client.post(
            "/accounts/token/",
            {"email": setup.user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200
        setup.user.refresh_from_db()
        assert setup.user.config["currentOrganizationId"] == str(setup.organization.id)


# ---------------------------------------------------------------------------
# Onboarding
# ---------------------------------------------------------------------------


class TestOnboardingWaitlistMode:
    def test_role_only_save(self, gated_org):
        user = gated_org.user
        user.goals = ["Evaluations"]
        user.save(update_fields=["goals"])
        client = jwt_client(user, gated_org.organization)
        response, event = _onboard(client, {"role": "ML Engineer"})
        assert response.status_code == 200, response.data
        user.refresh_from_db()
        assert user.role == "ML Engineer"
        assert user.goals == ["Evaluations"]
        assert "onboarding_completed_at" not in (user.config or {})
        event.assert_not_called()

    def test_role_and_goals_needs_no_build_fields(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        response, event = _onboard(
            client, {"role": "ML Engineer", "goals": ["Evaluations"]}
        )
        assert response.status_code == 200, response.data
        assert event.call_count == 1
        gated_org.user.refresh_from_db()
        assert gated_org.user.config.get("onboarding_completed_at")

    def test_build_save_keeps_goals_and_queues_on_list_once(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        _onboard(client, {"role": "ML Engineer", "goals": ["Evaluations"]})
        gated_org.user.refresh_from_db()
        stamp = gated_org.user.config["onboarding_completed_at"]

        response, event = _onboard(client, {"role": "ML Engineer", **BUILD})
        assert response.status_code == 200, response.data
        event.assert_not_called()
        data = response.data["result"]["data"]
        assert data["goals"] == ["Evaluations"]
        assert data["building"] == "A voice agent"
        gated_org.user.refresh_from_db()
        assert gated_org.user.goals == ["Evaluations"]
        assert gated_org.user.config["onboarding_completed_at"] == stamp

        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.profiled_at is not None
        assert entry.fit_score == 6
        assert entry.stage == "production"
        assert (
            WaitlistNotification.objects.filter(entry=entry, kind=Kind.ON_LIST).count()
            == 1
        )

        again = {"role": "ML Engineer", **BUILD, "stage": "prototype"}
        assert _onboard(client, again)[0].status_code == 200
        entry.refresh_from_db()
        assert entry.fit_score == 4
        assert (
            WaitlistNotification.objects.filter(entry=entry, kind=Kind.ON_LIST).count()
            == 1
        )

    def test_get_prefills_build_fields(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        _onboard(client, {"role": "ML Engineer", **BUILD})
        result = client.get("/accounts/onboarding/").data["result"]
        assert result["building"] == "A voice agent"
        assert result["stage"] == "production"
        assert result["needed_by"] == "this_week"

    @pytest.mark.parametrize(
        "body,field",
        [
            ({**BUILD, "building": "   "}, "building"),
            ({**BUILD, "building": "x" * 201}, "building"),
            ({**BUILD, "stage": "launched"}, "stage"),
            ({**BUILD, "needed_by": "someday"}, "needed_by"),
            ({"building": "x", "stage": "production"}, "needed_by"),
        ],
    )
    def test_build_field_validation(self, gated_org, body, field):
        client = jwt_client(gated_org.user, gated_org.organization)
        response, _ = _onboard(client, {"role": "ML Engineer", **body})
        assert response.status_code == 400
        assert field in response.data["details"]

    def test_goals_without_role(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        response, _ = _onboard(client, {"goals": ["Evaluations"]})
        assert response.status_code == 400
        assert "role" in response.data["details"]

    def test_build_save_after_a_mid_step_grant(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        _onboard(client, {"role": "ML Engineer", "goals": []})
        services.grant_entry(gated_org.entry, actor=None)
        response, _ = _onboard(client, {"role": "ML Engineer", **BUILD})
        assert response.status_code == 200, response.data
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.building == "A voice agent"
        assert not WaitlistNotification.objects.filter(
            entry=entry, kind=Kind.ON_LIST
        ).exists()


class TestOnboardingStandardMode:
    @pytest.fixture
    def standard_client(self, db, settings):
        setup = make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        return jwt_client(setup.user, setup.organization)

    def test_role_alone_needs_goals(self, standard_client):
        response, _ = _onboard(standard_client, {"role": "ML Engineer"})
        assert response.status_code == 400
        assert response.data["details"]["goals"] == ["This field is required."]

    def test_build_fields_are_unknown(self, standard_client):
        response, _ = _onboard(standard_client, {"role": "ML Engineer", **BUILD})
        assert response.status_code == 400
        for field in BUILD:
            assert response.data["details"][field] == ["Unknown field."]

    def test_response_keys_unchanged(self, standard_client):
        response, _ = _onboard(
            standard_client, {"role": "ML Engineer", "goals": ["Evaluations"]}
        )
        assert response.status_code == 200
        assert set(response.data["result"]["data"]) == {"role", "goals"}
        result = standard_client.get("/accounts/onboarding/").data["result"]
        assert set(result) == {"role", "goals", "completed"}

    def test_user_without_entry_is_standard(self, waitlist_on):
        setup = make_gated_org()
        org, _ = _add_ungated_org(setup.user)
        client = jwt_client(setup.user, org)
        response, _ = _onboard(client, {"role": "ML Engineer"})
        assert response.status_code == 400
        assert response.data["details"]["goals"] == ["This field is required."]


# ---------------------------------------------------------------------------
# Waitlist endpoints
# ---------------------------------------------------------------------------


class TestPostLink:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (
                "https://x.com/Ana_Builds/status/123",
                "https://x.com/ana_builds/status/123",
            ),
            ("https://twitter.com/a/status/0042/", "https://x.com/a/status/42"),
            ("  https://x.com/a/status/9?s=20&t=x  ", "https://x.com/a/status/9"),
        ],
    )
    def test_valid(self, raw, expected):
        assert parse_post_link(raw)[0] == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "http://x.com/a/status/1",
            "https://x.com.evil.io/a/status/1",
            "https://X.com/a/status/1",
            "https://mobile.x.com/a/status/1",
            "https://x.com/a/status/1/photo/1",
            "https://x.com/abcdefghijklmnop/status/1",
            "https://x.com/a/status/12a",
            "https://user@x.com/a/status/1",
            "https://x.com:443/a/status/1",
            "https://x.com/a/status/1#frag",
            "https://x.com/a/status/0",
            "x.com/a/status/1",
        ],
    )
    def test_invalid(self, raw):
        assert parse_post_link(raw) is None


class TestWaitlistEndpoints:
    @pytest.mark.parametrize(
        "url,canonical",
        [
            (
                "https://x.com/Ana/status/1867902114573?s=20",
                "https://x.com/ana/status/1867902114573",
            ),
            (
                "https://twitter.com/ana/status/1867902114574/",
                "https://x.com/ana/status/1867902114574",
            ),
        ],
    )
    def test_valid_post_moves_to_priority_review(self, gated_org, url, canonical):
        gated = _profiled(gated_org)
        client = jwt_client(gated.user, gated.organization)
        response = _post(client, url)
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert result["status"] == "priority_review"
        assert result["post_url"] == canonical
        entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
        assert entry.post_url == canonical
        assert entry.status_version == 1
        rows = WaitlistNotification.objects.filter(entry=entry)
        assert rows.filter(kind=Kind.SLACK_PRIORITY).count() == 1
        assert rows.filter(kind=Kind.POST_RECEIVED).count() == 1

    @pytest.mark.parametrize(
        "url",
        [
            "http://x.com/a/status/1",
            "https://x.com.evil.io/a/status/1",
            "https://x.com/a/status/1/photo/1",
            "https://x.com/abcdefghijklmnop/status/1",
            "https://x.com/a/status/1a",
            "https://u@x.com/a/status/1",
            "https://x.com:443/a/status/1",
        ],
    )
    def test_malformed_post_gets_the_generic_error(self, gated_org, url):
        gated = _profiled(gated_org)
        response = _post(jwt_client(gated.user, gated.organization), url)
        assert response.status_code == 400
        assert response.data["code"] == "invalid"
        assert response.data["attr"] == "url"
        assert response.data["details"] == {"url": [GENERIC]}
        assert url not in str(response.data)

    def test_same_post_under_another_handle_is_taken(self, waitlist_on):
        first = _profiled(make_gated_org())
        second = _profiled(make_gated_org())
        ok = _post(
            jwt_client(first.user, first.organization), "https://x.com/a/status/77"
        )
        assert ok.status_code == 200
        taken = _post(
            jwt_client(second.user, second.organization), "https://x.com/b/status/077"
        )
        assert taken.status_code == 400
        assert taken.data["details"] == {"url": [GENERIC]}

    def test_post_not_allowed_before_profiling_or_in_review(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        early = _post(client, "https://x.com/a/status/5")
        assert early.status_code == 400
        assert early.data["code"] == "waitlist_post_not_allowed"
        _profiled(gated_org)
        assert _post(client, "https://x.com/a/status/5").status_code == 200
        again = _post(client, "https://x.com/a/status/6")
        assert again.status_code == 400
        assert again.data["code"] == "waitlist_post_not_allowed"
        assert again.data["details"]["url"] == ["You can't share a post right now."]

    def test_sixth_post_in_an_hour_is_throttled(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        for _ in range(5):
            assert _post(client, "nope").status_code == 400
        response = _post(client, "nope")
        assert response.status_code == 429
        assert response.data["code"] == "throttled"
        assert response.has_header("Retry-After")

    def test_unknown_fields_rejected(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        response = client.post(
            "/accounts/waitlist/post/",
            {"url": "https://x.com/a/status/1", "status": "granted"},
            format="json",
        )
        assert response.status_code == 400
        assert response.data["details"]["status"] == ["Unknown field."]

    def test_status_endpoint_full_state(self, gated_org):
        gated = _profiled(gated_org)
        WaitlistSettings.objects.update_or_create(
            pk=1, defaults={"book_call_url": "https://cal.example.com/team"}
        )
        reset_waitlist_settings_cache()
        client = jwt_client(gated.user, gated.organization)
        assert _post(client, "https://x.com/a/status/8").status_code == 200
        admin = User.objects.create_user(
            email=f"staff-{uuid4().hex[:6]}@futureagi.com", password="x" * 12
        )
        services.reject_entry(
            WaitlistEntry.objects.get(pk=gated.entry.pk),
            actor=admin,
            reason=WaitlistRejectionReason.OFF_TOPIC,
        )
        response = client.get("/accounts/waitlist/")
        assert response.status_code == 200
        assert response.data["result"] == {
            "status": "waitlisted",
            "post_url": "https://x.com/a/status/8",
            "rejection_reason": "off_topic",
            "call_url": "https://cal.example.com/team",
            "building": "A voice agent",
        }
        assert _post(client, "https://x.com/a/status/9").status_code == 200
        state = client.get("/accounts/waitlist/").data["result"]
        assert state["status"] == "priority_review"
        assert state["rejection_reason"] is None

    def test_call_url_null_when_empty(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        result = client.get("/accounts/waitlist/").data["result"]
        assert result["call_url"] is None
        assert result["post_url"] is None
        assert result["status"] == "waitlisted"

    def test_env_off_is_404(self, db, settings):
        setup = make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        client = jwt_client(setup.user, setup.organization)
        assert client.get("/accounts/waitlist/").status_code == 404
        assert _post(client, "https://x.com/a/status/1").status_code == 404

    def test_user_without_entry_is_404(self, waitlist_on):
        setup = make_gated_org()
        org, _ = _add_ungated_org(setup.user)
        setup.entry.delete()
        client = jwt_client(setup.user, org)
        assert client.get("/accounts/waitlist/").status_code == 404
