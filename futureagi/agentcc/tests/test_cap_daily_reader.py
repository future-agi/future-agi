"""GET /agentcc/caps/daily/?day=YYYY-MM-DD: what each daily model-spend cap
admitted, holds and refused on a UTC day, as exact integers.

The gateway holds the day's counters and is read once, at the existing
gateway-client seam; this view adds the org's configured levels, their limits in
micros (converted as the gateway does) and the refusals the request log
recorded. It reads only: no write reaches the gateway or the database.
"""

import json
import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import WorkspaceMembership
from agentcc.models import AgentccRequestLog
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.log_ingestion import ingest_request_logs
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

URL = "/agentcc/caps/daily/"
SPEND_URL = "/agentcc/spend-summary/"
ADMIN_TOKEN = secrets.token_hex(32)
SESSION_TOKEN = "cap-daily-console-session"
SEAM = "agentcc.services.cap_daily_reader.get_gateway_client"


def utc_day(offset=0):
    return (datetime.now(UTC) + timedelta(days=offset)).date()


DAY = utc_day(-2)
DAY_TEXT = DAY.isoformat()


def at(day, hour=0, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _tokens_and_no_network():
    def unreachable(*args, **kwargs):
        raise AssertionError("a test reached the real gateway client")

    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        patch("agentcc.services.gateway_client.GatewayClient._request", unreachable),
    ):
        yield


def gateway_answer(day=DAY_TEXT):
    activated = f"{day}T00:00:00Z"
    return {
        "day": day,
        "day_boundary": "UTC",
        "levels": [
            {
                "level": "agent:a1",
                "limit_micros": 1000000,
                "admitted_micros": 250000,
                "held_micros": 0,
                "activated_at": activated,
            },
            {
                "level": "key_id:k1",
                "limit_micros": 500000,
                "admitted_micros": 0,
                "held_micros": 120000,
                "activated_at": activated,
            },
            {
                "level": "agent:gone",
                "limit_micros": 777,
                "admitted_micros": 5,
                "held_micros": 0,
                "activated_at": activated,
            },
        ],
    }


@pytest.fixture
def gateway():
    """The gateway client seam, answering the fixture day's counters."""
    client = MagicMock()
    client.get_cap_daily.return_value = gateway_answer()
    with patch(SEAM, return_value=client):
        yield client


def save_config(org, budgets, *, active=True, version=1):
    config = AgentccOrgConfig(
        organization=org, version=version, is_active=active, budgets=budgets
    )
    config.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]  # runtime-only flag read by the workspace signal
    config.save()
    return config


def cap_budgets(**overrides):
    budgets = {
        "enabled": True,
        "admission_caps_enabled": True,
        "fail_mode": "closed",
        "no_max_tokens": "clamp",
        "policy_revision": 7,
        "agents": {
            "a1": {"limit": 1.0, "period": "daily"},
            "a2": {"limit": 0.0000025, "period": "daily"},
            "a3": {"limit": 1.234567, "period": "daily"},
            "a4": {"limit": 0.1234565, "period": "daily"},
        },
        "key_ids": {"k1": {"limit": 0.5, "period": "daily"}},
    }
    budgets.update(overrides)
    return budgets


@pytest.fixture
def config(organization):
    return save_config(organization, cap_budgets())


def refusal(org, level, when, *, code="org_budget_exceeded", request_id=None, **extra):
    return AgentccRequestLog.objects.create(
        organization=org,
        request_id=request_id or f"cap-{level}-{when.isoformat()}-{code}",
        started_at=when,
        status_code=429,
        is_error=True,
        metadata={
            "error_code": code,
            "budget_exceeded_level": level,
            "budget_period": "daily",
            "budget_action": "block",
        },
        **extra,
    )


def levels_of(response):
    return {row["level"]: row for row in response.json()["levels"]}


def get(client, day=DAY_TEXT, **extra):
    query = {} if day is None else {"day": day}
    query.update(extra)
    return client.get(URL, query)


@pytest.mark.django_db
class TestAnswer:
    def test_every_configured_level_and_the_gateways_counters(
        self, auth_client, organization, config, gateway
    ):
        response = get(auth_client)
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["day"] == DAY_TEXT
        assert body["enabled"] is True
        assert body["revision"] == 7
        assert set(body) == {"day", "enabled", "revision", "levels"}
        rows = levels_of(response)
        assert set(rows) == {
            "agent:a1",
            "agent:a2",
            "agent:a3",
            "agent:a4",
            "key_id:k1",
            "agent:gone",
        }
        assert rows["agent:a1"] == {
            "level": "agent:a1",
            "kind": "agent",
            "limit_micros": 1000000,
            "admitted_micros": 250000,
            "held_micros": 0,
            "activated_at": f"{DAY_TEXT}T00:00:00Z",
            "refusals": 0,
            "last_refusal_at": None,
        }
        assert rows["key_id:k1"]["kind"] == "key"
        assert rows["key_id:k1"]["held_micros"] == 120000
        assert rows["key_id:k1"]["limit_micros"] == 500000
        gateway.get_cap_daily.assert_called_once_with(str(organization.id), DAY_TEXT)

    def test_a_configured_level_without_a_bucket_is_zero(
        self, auth_client, config, gateway
    ):
        row = levels_of(get(auth_client))["agent:a2"]
        assert (row["admitted_micros"], row["held_micros"], row["refusals"]) == (
            0,
            0,
            0,
        )
        assert row["activated_at"] is None
        assert row["last_refusal_at"] is None

    def test_a_level_only_the_gateway_knows_has_no_limit(
        self, auth_client, config, gateway
    ):
        row = levels_of(get(auth_client))["agent:gone"]
        assert row["limit_micros"] is None
        assert row["kind"] == "agent"
        assert (row["admitted_micros"], row["held_micros"]) == (5, 0)

    def test_an_org_with_no_config_lists_only_the_gateways_levels(
        self, auth_client, gateway
    ):
        response = get(auth_client)
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["enabled"] is False
        assert body["revision"] == 0
        assert all(row["limit_micros"] is None for row in body["levels"])

    def test_the_active_config_decides_not_an_older_version(
        self, auth_client, organization, gateway
    ):
        save_config(
            organization,
            cap_budgets(agents={"old": {"limit": 9.0}}, key_ids={}),
            active=False,
            version=1,
        )
        save_config(organization, cap_budgets(), version=2)
        rows = levels_of(get(auth_client))
        assert "agent:old" not in rows
        assert "agent:a1" in rows

    def test_caps_switched_off_report_enabled_false(
        self, auth_client, organization, gateway
    ):
        save_config(organization, cap_budgets(admission_caps_enabled=False))
        body = get(auth_client).json()
        assert body["enabled"] is False
        assert "agent:a1" in levels_of(get(auth_client))

    def test_no_float_anywhere_in_the_answer(self, auth_client, config, gateway):
        response = get(auth_client)

        def refuse_float(text):
            raise AssertionError(f"float in the answer: {text}")

        json.loads(response.content, parse_float=refuse_float)


@pytest.mark.django_db
class TestLimitsInMicros:
    def test_limits_convert_the_way_the_gateway_does(
        self, auth_client, config, gateway
    ):
        rows = levels_of(get(auth_client))
        assert rows["agent:a1"]["limit_micros"] == 1000000
        assert rows["key_id:k1"]["limit_micros"] == 500000
        # 2.5 micros rounds half up, as billing.USDToMicros does.
        assert rows["agent:a2"]["limit_micros"] == 3
        assert rows["agent:a3"]["limit_micros"] == 1234567
        # A fractional value, rounded half up from 123456.5 micros.
        assert rows["agent:a4"]["limit_micros"] == 123457

    def test_a_zero_limit_is_unset_and_a_sub_micro_limit_is_not_a_cap(
        self, auth_client, organization, gateway
    ):
        save_config(
            organization,
            cap_budgets(
                agents={
                    "zero": {"limit": 0},
                    "tiny": {"limit": 0.0000001},
                },
                key_ids={},
            ),
        )
        rows = levels_of(get(auth_client))
        assert rows["agent:zero"]["limit_micros"] == 0
        assert rows["agent:tiny"]["limit_micros"] == 0


@pytest.mark.django_db
class TestRefusals:
    @pytest.fixture
    def logs(self, organization):
        other = Organization.objects.create(name="Cap Daily Other Org")
        first, last = at(DAY, 0, 0, 0), at(DAY, 23, 59, 59)
        refusal(organization, "agent:a1", first)
        refusal(organization, "agent:a1", at(DAY, 10, 30), request_id="mid")
        refusal(organization, "agent:a1", last)
        # Outside the UTC day by one second either side.
        refusal(organization, "agent:a1", first - timedelta(seconds=1), request_id="b")
        refusal(organization, "agent:a1", last + timedelta(seconds=1), request_id="a")
        # Other error codes at the same level never count.
        refusal(organization, "agent:a1", at(DAY, 9), code="rate_limit_exceeded")
        refusal(organization, "agent:a1", at(DAY, 9, 1), code="guardrail_blocked")
        # Another level's refusal is that level's.
        refusal(organization, "key_id:k1", at(DAY, 12))
        # Another org's rows never count.
        refusal(other, "agent:a1", at(DAY, 11), request_id="other-1")
        refusal(other, "key_id:k1", at(DAY, 11), request_id="other-2")
        # A deleted row never counts.
        gone = refusal(organization, "agent:a1", at(DAY, 8), request_id="deleted")
        AgentccRequestLog.no_workspace_objects.filter(pk=gone.pk).update(deleted=True)
        return last

    def test_counts_this_orgs_refusals_at_each_level_that_day(
        self, auth_client, config, gateway, logs
    ):
        rows = levels_of(get(auth_client))
        assert rows["agent:a1"]["refusals"] == 3
        assert rows["agent:a1"]["last_refusal_at"] == f"{DAY_TEXT}T23:59:59Z"
        assert rows["key_id:k1"]["refusals"] == 1
        assert rows["key_id:k1"]["last_refusal_at"] == f"{DAY_TEXT}T12:00:00Z"
        assert rows["agent:a2"]["refusals"] == 0
        assert rows["agent:a2"]["last_refusal_at"] is None

    def test_other_error_codes_alone_count_nothing(
        self, auth_client, organization, config, gateway
    ):
        refusal(organization, "agent:a1", at(DAY, 9), code="rate_limit_exceeded")
        refusal(organization, "agent:a1", at(DAY, 9, 1), code="budget_exceeded")
        assert levels_of(get(auth_client))["agent:a1"]["refusals"] == 0

    def test_refusals_ingested_from_the_gateway_are_counted(
        self, auth_client, organization, config, gateway
    ):
        def entry(request_id, when, code, level):
            return {
                "request_id": request_id,
                "timestamp": when.isoformat(),
                "status_code": 429,
                "is_error": True,
                "error_code": code,
                "metadata": {
                    "org_id": str(organization.id),
                    "budget_exceeded_level": level,
                },
            }

        assert (
            ingest_request_logs(
                [
                    entry("ing-1", at(DAY, 9), "org_budget_exceeded", "agent:a1"),
                    entry("ing-2", at(DAY, 15, 30), "org_budget_exceeded", "agent:a1"),
                    entry("ing-3", at(DAY, 11), "budget_exceeded", "agent:a1"),
                    entry("ing-4", at(DAY, 12), "rate_limit_exceeded", "agent:a1"),
                ]
            )
            == 4
        )
        rows = levels_of(get(auth_client))
        assert rows["agent:a1"]["refusals"] == 2
        assert rows["agent:a1"]["last_refusal_at"] == f"{DAY_TEXT}T15:30:00Z"
        stored = dict(
            AgentccRequestLog.no_workspace_objects.values_list(
                "request_id", "metadata__error_code"
            )
        )
        assert stored == {
            "ing-1": "org_budget_exceeded",
            "ing-2": "org_budget_exceeded",
            "ing-3": "budget_exceeded",
            "ing-4": None,
        }

    def test_one_aggregate_query_whatever_the_number_of_levels(
        self, auth_client, organization, gateway, logs
    ):
        few = cap_budgets(agents={"a1": {"limit": 1.0}}, key_ids={})
        save_config(organization, few)
        with CaptureQueriesContext(connection) as small:
            assert get(auth_client).status_code == status.HTTP_200_OK
        many = cap_budgets(
            agents={f"agent{i}": {"limit": 1.0} for i in range(30)},
            key_ids={f"key{i}": {"limit": 1.0} for i in range(30)},
        )
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization).update(
            budgets=many
        )
        with CaptureQueriesContext(connection) as large:
            assert get(auth_client).status_code == status.HTTP_200_OK
        assert len(large) == len(small)
        logs_sql = [
            q for q in large.captured_queries if "agentcc_request_log" in q["sql"]
        ]
        assert len(logs_sql) == 1


def other_org_user():
    other = Organization.objects.create(name="Cap Daily Org B")
    member = User.objects.create_user(
        email=f"cap-b-{secrets.token_hex(4)}@futureagi.com",
        password="testpassword123",
        name="Org B Member",
        organization=other,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=other,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return other, member


def org_user(org, workspace, role, level):
    """A person of ``org`` with this role, seated in ``workspace``."""
    person = User.objects.create_user(
        email=f"cap-{secrets.token_hex(4)}@futureagi.com",
        password="testpassword123",
        name="Cap Daily Person",
        organization=org,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=org,
        defaults={"role": role, "level": level, "is_active": True},
    )
    seat = min(level, Level.WORKSPACE_ADMIN)
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=workspace,
        defaults={
            "role": Level.to_ws_role(seat),
            "level": seat,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return person


def key_client(owner, org, workspace):
    """A caller with an API key of ``workspace``, or of the whole organization."""
    key = OrgApiKey.no_workspace_objects.create(
        name="cap-daily-key",
        organization=org,
        type="user",
        user=owner,
        api_key=f"cap-key-{secrets.token_hex(8)}",
        secret_key=f"cap-secret-{secrets.token_hex(8)}",
    )
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=workspace)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def session_client(member, org):
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {SESSION_TOKEN}",
        HTTP_X_ORGANIZATION_ID=str(org.id),
    )

    def fake_decode(token, **_):
        if token != SESSION_TOKEN:
            raise ValueError("not the fixture token")
        return member, token, None

    return client, patch(
        "accounts.authentication.decode_token", side_effect=fake_decode
    )


@pytest.mark.django_db
class TestAccess:
    def test_an_unauthenticated_call_is_refused_as_spend_summary_refuses(
        self, db, gateway
    ):
        client = APIClient()
        spend = client.get(SPEND_URL)
        response = get(client)
        assert spend.status_code == status.HTTP_403_FORBIDDEN
        assert response.status_code == spend.status_code
        gateway.get_cap_daily.assert_not_called()

    def test_a_wrong_token_is_refused_as_spend_summary_refuses(self, db, gateway):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
        spend = client.get(SPEND_URL)
        response = get(client)
        assert response.status_code == spend.status_code == status.HTTP_403_FORBIDDEN
        gateway.get_cap_daily.assert_not_called()

    def test_a_member_of_org_b_cannot_read_org_a(self, organization, config, gateway):
        _, member_b = other_org_user()
        client, decode = session_client(member_b, organization)
        with decode:
            spend = client.get(SPEND_URL)
            response = get(client)
        assert spend.status_code >= 400
        assert response.status_code == spend.status_code
        assert "agent:a1" not in response.content.decode()
        gateway.get_cap_daily.assert_not_called()

    @pytest.mark.parametrize(
        ("role", "level"),
        [
            (OrganizationRoles.OWNER, Level.OWNER),
            (OrganizationRoles.ADMIN, Level.ADMIN),
        ],
        ids=["owner", "admin"],
    )
    def test_an_owner_or_admin_reads_only_their_own_org(
        self, workspace, organization, config, gateway, role, level
    ):
        client, decode = session_client(
            org_user(organization, workspace, role, level), organization
        )
        with decode:
            response = get(client)
        assert response.status_code == status.HTTP_200_OK, response.content
        gateway.get_cap_daily.assert_called_once_with(str(organization.id), DAY_TEXT)

    @pytest.mark.parametrize(
        ("role", "level"),
        [
            (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
            (OrganizationRoles.MEMBER, Level.MEMBER),
            (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
        ],
        ids=["workspace-admin", "member", "viewer"],
    )
    def test_the_whole_orgs_counters_need_an_owner_or_admin(
        self, workspace, organization, config, gateway, role, level
    ):
        client, decode = session_client(
            org_user(organization, workspace, role, level), organization
        )
        with decode:
            response = get(client)
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "agent:a1" not in response.content.decode()
        gateway.get_cap_daily.assert_not_called()

    def test_a_workspaces_key_reads_no_organization_counters(
        self, user, workspace, organization, config, gateway
    ):
        response = get(key_client(user, organization, workspace))
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "agent:a1" not in response.content.decode()
        gateway.get_cap_daily.assert_not_called()

    def test_an_owners_organization_key_reads_the_counters(
        self, user, workspace, organization, config, gateway
    ):
        response = get(key_client(user, organization, None))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert "agent:a1" in levels_of(response)
        gateway.get_cap_daily.assert_called_once_with(str(organization.id), DAY_TEXT)

    def test_the_admin_token_names_the_org_it_reads(
        self, organization, config, gateway
    ):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
        with patch("accounts.authentication.decode_token") as decode:
            missing = get(client)
            named = get(client, organization_id=str(organization.id))
        decode.assert_not_called()
        assert missing.status_code == status.HTTP_400_BAD_REQUEST
        assert named.status_code == status.HTTP_200_OK, named.content
        assert "agent:a1" in levels_of(named)


@pytest.mark.django_db
class TestGatewayUnavailable:
    @pytest.mark.parametrize(
        "error",
        [
            GatewayClientError("Cannot connect to gateway"),
            GatewayClientError("Gateway returned 503.", status_code=503),
            GatewayClientError("Gateway returned 404.", 404, "not_found"),
            GatewayClientError("Gateway returned 401.", status_code=401),
        ],
        ids=["unreachable", "503", "old-gateway-404", "401"],
    )
    def test_is_503_and_never_zeros(self, auth_client, config, error):
        client = MagicMock()
        client.get_cap_daily.side_effect = error
        with patch(SEAM, return_value=client):
            response = get(auth_client)
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        body = response.json()
        assert body.get("code") == "cap_state_unavailable"
        assert "levels" not in body
        assert "admitted_micros" not in response.content.decode()

    def test_a_malformed_gateway_answer_is_503_too(self, auth_client, config):
        for bad in (
            {},
            {"day": DAY_TEXT, "levels": "x"},
            {
                "day": DAY_TEXT,
                "levels": [{"level": "agent:a1", "admitted_micros": 1.5}],
            },
            {
                "day": DAY_TEXT,
                "levels": [
                    {
                        "level": "agent:a1",
                        "limit_micros": 1,
                        "admitted_micros": "250000",
                        "held_micros": 0,
                        "activated_at": None,
                    }
                ],
            },
            {"day": "2000-01-01", "levels": []},
        ):
            client = MagicMock()
            client.get_cap_daily.return_value = bad
            with patch(SEAM, return_value=client):
                response = get(auth_client)
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, bad
            assert response.json().get("code") == "cap_state_unavailable"

    def test_the_gateway_is_not_asked_about_an_invalid_day(self, auth_client, gateway):
        assert get(auth_client, day="nope").status_code == status.HTTP_400_BAD_REQUEST
        gateway.get_cap_daily.assert_not_called()


@pytest.mark.django_db
class TestDayValidation:
    @pytest.mark.parametrize(
        "day",
        [
            None,
            "",
            "2026-1-1",
            "20261027",
            "yesterday",
            "2026-02-30",
            utc_day(0).isoformat() + "T00:00:00Z",
            utc_day(-8).isoformat(),
            utc_day(1).isoformat(),
            "2999-01-01",
        ],
        ids=[
            "missing",
            "empty",
            "short",
            "compact",
            "words",
            "not-a-date",
            "timestamp",
            "eight-days-back",
            "tomorrow",
            "far-future",
        ],
    )
    def test_is_a_400_invalid_day(self, auth_client, config, gateway, day):
        response = get(auth_client, day=day)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json().get("code") == "invalid_day"
        gateway.get_cap_daily.assert_not_called()

    def test_today_and_seven_days_back_are_readable(self, auth_client, config, gateway):
        for offset in (0, -7):
            day = utc_day(offset).isoformat()
            gateway.get_cap_daily.return_value = gateway_answer(day)
            response = get(auth_client, day=day)
            assert response.status_code == status.HTTP_200_OK, response.content
            assert response.json()["day"] == day

    def test_an_unknown_query_field_is_refused(self, auth_client, config, gateway):
        response = get(auth_client, flag="1")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        gateway.get_cap_daily.assert_not_called()
