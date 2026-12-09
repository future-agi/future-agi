"""
Tests for the spend-summary endpoint used by the gateway to seed
budget counters on startup.
"""

import json
import secrets
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey, AgentccRequestLog

# Generated per run: a published literal would now be refused (agentcc/admin_token.py).
ADMIN_TOKEN = secrets.token_hex(32)


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    """Ensure AGENTCC_ADMIN_TOKEN is set for permission checks."""
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
    ):
        yield


@pytest.fixture
def admin_client():
    """API client authenticated with the gateway admin token."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def request_logs(organization, workspace, now):
    """Create a set of request logs with known costs."""
    AgentccAPIKey.objects.create(
        organization=organization, gateway_key_id="key-1", name="build-service"
    )
    logs = []
    base = [
        {
            "model": "gpt-4o",
            "api_key_id": "key-old",
            "metadata": {"auth_key_name": "build-service"},
            "user_id": "alice",
            "cost": Decimal("10.50"),
        },
        {
            "model": "gpt-4o",
            "api_key_id": "key-1",
            "user_id": "alice",
            "cost": Decimal("5.25"),
        },
        {
            "model": "claude-3",
            "api_key_id": "key-2",
            "metadata": {"auth_key_name": "batch-service"},
            "user_id": "bob",
            "cost": Decimal("20.00"),
        },
        {
            "model": "gpt-4o",
            "api_key_id": "key-2",
            "metadata": {"auth_key_name": "batch-service"},
            "user_id": "bob",
            "cost": Decimal("4.25"),
        },
    ]
    for entry in base:
        logs.append(
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"req-{len(logs)}",
                started_at=now,
                status_code=200,
                # The gateway logs the key's name (its budget key) with its id.
                metadata={"auth_key_name": entry["api_key_id"]},
                **entry,
            )
        )
    return logs


@pytest.mark.integration
@pytest.mark.api
class TestSpendSummary:
    """Tests for GET /agentcc/spend-summary/."""

    def test_unauthenticated_returns_403(self, db):
        client = APIClient()
        response = client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_wrong_token_returns_403(self, db):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
        response = client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_empty_response(self, admin_client, db):
        response = admin_client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert data["result"]["orgs"] == {}

    def test_total_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        org_data = data["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(40.0, abs=0.01)

    def test_per_key_spend_uses_budget_names(
        self, admin_client, request_logs, organization
    ):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_key = data["result"]["orgs"][str(organization.id)]["per_key"]
        assert per_key == {"build-service": 15.75, "batch-service": 24.25}

    def test_per_key_spend_keeps_request_name_after_rename(
        self, admin_client, organization, workspace, now
    ):
        key = AgentccAPIKey.objects.create(
            organization=organization, gateway_key_id="key-1", name="build-service"
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-before-rename",
            api_key_id=key.gateway_key_id,
            metadata={"auth_key_name": key.name},
            model="gpt-4o",
            cost=Decimal("3.25"),
            started_at=now,
            status_code=200,
        )
        key.name = "renamed-service"
        key.save(update_fields=["name"])

        response = admin_client.get("/agentcc/spend-summary/?period=total")
        assert response.status_code == status.HTTP_200_OK
        org_data = response.json()["result"]["orgs"][str(organization.id)]
        assert org_data["per_key"] == {"build-service": 3.25}

    def test_per_key_spend_without_key_id(
        self, admin_client, organization, workspace, now
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-name-only",
            api_key_id="",
            metadata={"auth_key_name": "build-service"},
            model="gpt-4o",
            cost=Decimal("3.25"),
            started_at=now,
            status_code=200,
        )
        response = admin_client.get("/agentcc/spend-summary/?period=total")
        assert response.status_code == status.HTTP_200_OK
        org_data = response.json()["result"]["orgs"][str(organization.id)]
        assert org_data["per_key"] == {"build-service": 3.25}

    def test_per_user_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_user = data["result"]["orgs"][str(organization.id)]["per_user"]
        assert per_user["alice"] == pytest.approx(15.75, abs=0.01)
        assert per_user["bob"] == pytest.approx(24.25, abs=0.01)

    def test_per_model_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_model = data["result"]["orgs"][str(organization.id)]["per_model"]
        assert per_model["gpt-4o"] == pytest.approx(20.0, abs=0.01)
        assert per_model["claude-3"] == pytest.approx(20.0, abs=0.01)

    def test_period_param(self, admin_client, request_logs):
        for period in ["daily", "weekly", "monthly", "total"]:
            response = admin_client.get(f"/agentcc/spend-summary/?period={period}")
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            assert data["result"]["period"] == period
            assert "period_start" in data["result"]

    def test_default_period_is_monthly(self, admin_client, request_logs):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        assert data["result"]["period"] == "monthly"

    def test_multi_org_isolation(self, admin_client, request_logs, organization, db):
        """Logs from different orgs are separated."""
        from accounts.models.organization import Organization

        org2 = Organization.objects.create(name="Other Org")
        AgentccRequestLog.objects.create(
            organization=org2,
            request_id="req-other",
            api_key_id="key-1",  # Only the first org has a name for this ID.
            model="gpt-4o",
            cost=Decimal("99.00"),
            started_at=timezone.now(),
            status_code=200,
        )

        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        orgs = data["result"]["orgs"]

        assert orgs[str(organization.id)]["total_spend"] == pytest.approx(
            40.0, abs=0.01
        )
        assert orgs[str(org2.id)]["total_spend"] == pytest.approx(99.0, abs=0.01)
        assert orgs[str(org2.id)]["per_key"] == {}

    def test_zero_cost_logs_excluded(
        self, admin_client, organization, workspace, now, db
    ):
        """Logs with zero cost should not appear in the summary."""
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-free",
            model="gpt-4o",
            cost=Decimal("0"),
            started_at=now,
            status_code=200,
        )
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        assert data["result"]["orgs"] == {}

    def test_old_logs_excluded_by_period(
        self, admin_client, organization, workspace, db
    ):
        """Logs outside the current period are not counted."""
        from datetime import timedelta

        old_time = timezone.now() - timedelta(days=60)
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-old",
            model="gpt-4o",
            cost=Decimal("100.00"),
            started_at=old_time,
            status_code=200,
        )
        # daily period should exclude 60-day-old logs
        response = admin_client.get("/agentcc/spend-summary/?period=daily")
        data = response.json()
        assert data["result"]["orgs"] == {}


# One period of two organizations' requests and the summary the view writes
# for them, shared with the gateway's restart tests: the gateway seeds its
# budgets from this shape, so the two sides read one file.
RESTART_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway/internal/tenant/testdata/spend_summary_restart.json"
)


@pytest.mark.integration
@pytest.mark.api
class TestSpendSummaryBudgetLevels:
    """per_key by the key's name (the gateway's budget key), per_user with
    the key's owner (each user once per request), per_team and per_tag."""

    @staticmethod
    def _log(org, request_id, cost, metadata, **fields):
        return AgentccRequestLog.objects.create(
            organization=org,
            request_id=request_id,
            model=fields.pop("model", "gpt-4o"),
            cost=Decimal(str(cost)),
            started_at=timezone.now(),
            status_code=200,
            metadata=metadata,
            **fields,
        )

    @classmethod
    def _seed_restart_fixture(cls, organization):
        """The fixture's keys and requests, with its placeholders' orgs."""
        from accounts.models.organization import Organization
        from agentcc.models import AgentccAPIKey

        fixture = json.loads(RESTART_FIXTURE.read_text())
        other = Organization.objects.create(name="Restart Org B")
        orgs = {"<ORG_A>": organization, "<ORG_B>": other}
        keys = {}
        for k in fixture["keys"]:
            keys[k["gateway_key_id"]] = k
            AgentccAPIKey.no_workspace_objects.create(
                organization=orgs[k["org"]],
                gateway_key_id=k["gateway_key_id"],
                name=k["name"],
                owner=k["owner"],
                key_hash=secrets.token_hex(32),
                key_prefix="sk-agentcc-restart",
            )
        for r in fixture["requests"]:
            key = keys[r["key"]]
            metadata = {}
            if r["logged_key_fields"]:
                metadata = {
                    "auth_key_id": r["key"],
                    "auth_key_name": key["name"],
                    "auth_key_owner": key["owner"],
                }
            if r["team"]:
                metadata["key_team"] = r["team"]
            for name, value in r["tags"].items():
                metadata[f"tag:{name}"] = value
            cls._log(
                orgs[r["org"]], r["request_id"], r["cost"], metadata,
                model=r["model"], api_key_id=r["key"], user_id=r["user"],
            )
        return fixture, orgs

    def test_the_summary_is_what_the_gateway_counted(
        self, admin_client, organization, db
    ):
        fixture, orgs = self._seed_restart_fixture(organization)

        response = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert response.status_code == status.HTTP_200_OK
        got = response.json()["result"]["orgs"]
        for placeholder, expected in fixture["summary"]["orgs"].items():
            org = got[str(orgs[placeholder].id)]
            for field, value in expected.items():
                assert org[field] == pytest.approx(value, abs=0.001), (placeholder, field)

    def test_the_summary_read_page_by_page_is_what_the_gateway_counted(
        self, admin_client, organization, db
    ):
        # The gateway reads the summary a page at a time and merges the pages:
        # one org a page here, so each of the fixture's orgs is its own page.
        fixture, orgs = self._seed_restart_fixture(organization)

        got, cursor, pages = {}, None, 0
        while True:
            params = {"period": "monthly", "page_size": 1}
            if cursor:
                params["cursor"] = cursor
            response = admin_client.get("/agentcc/spend-summary/", params)
            assert response.status_code == status.HTTP_200_OK, response.content
            result = response.json()["result"]
            pages += 1
            assert len(result["orgs"]) <= 1
            assert not set(result["orgs"]) & set(got)
            got.update(result["orgs"])
            cursor = result["next_cursor"]
            if not cursor:
                break
            assert pages < 10
        assert pages == len(fixture["summary"]["orgs"])
        for placeholder, expected in fixture["summary"]["orgs"].items():
            org = got[str(orgs[placeholder].id)]
            for field, value in expected.items():
                assert org[field] == pytest.approx(value, abs=0.001), (
                    placeholder,
                    field,
                )

    def test_a_request_user_who_owns_the_key_is_counted_once(
        self, admin_client, organization, db
    ):
        self._log(organization, "own-1", 2, {"auth_key_name": "k", "auth_key_owner": "alice"}, user_id="alice")
        self._log(organization, "own-2", 3, {"auth_key_name": "k", "auth_key_owner": "alice"}, user_id="bob")
        org = admin_client.get("/agentcc/spend-summary/").json()["result"]["orgs"][str(organization.id)]
        assert org["per_user"] == {
            "alice": pytest.approx(5.0, abs=0.001),
            "bob": pytest.approx(3.0, abs=0.001),
        }

    def test_logs_without_a_team_or_tag_add_none(self, admin_client, request_logs, organization):
        org = admin_client.get("/agentcc/spend-summary/").json()["result"]["orgs"][
            str(organization.id)
        ]
        assert org["per_team"] == {}
        assert org["per_tag"] == {}

    def test_a_log_whose_metadata_is_not_an_object_counts_only_its_columns(
        self, admin_client, organization, db
    ):
        self._log(organization, "t-list", 2, ["not", "an", "object"], user_id="alice")
        self._log(organization, "t-tag", 1, {"tag:project": "atlas", "rbac_team": "ops"})
        org = admin_client.get("/agentcc/spend-summary/").json()["result"]["orgs"][
            str(organization.id)
        ]
        assert org["total_spend"] == pytest.approx(3.0, abs=0.001)
        assert org["per_user"] == {"alice": pytest.approx(2.0, abs=0.001)}
        assert org["per_tag"] == {"project:atlas": pytest.approx(1.0, abs=0.001)}
        assert org["per_team"] == {"ops": pytest.approx(1.0, abs=0.001)}

    def test_a_platform_funded_key_counts_in_no_level(self, admin_client, organization, db):
        # A key the platform pays for itself (billing: platform_funded, logged
        # as key_billing): the gateway's budgets never count its calls, so the
        # summary they are seeded from leaves them out of every level, even
        # under a name, user, team or tag that other calls count under.
        counted = {
            "auth_key_name": "svc",
            "auth_key_owner": "alice",
            "key_team": "eng",
            "tag:project": "atlas",
        }
        self._log(organization, "pf-counted", 2, counted, user_id="alice")
        self._log(
            organization, "pf-same-names", 7,
            {**counted, "key_billing": "platform_funded"}, user_id="alice",
        )
        self._log(
            organization, "pf-own-names", 5,
            {
                "auth_key_name": "hosted-run",
                "auth_key_owner": "platform",
                "key_billing": "platform_funded",
                "rbac_team": "ops",
                "tag:run": "r1",
            },
            user_id="bob", model="claude-3",
        )
        org = admin_client.get("/agentcc/spend-summary/").json()["result"]["orgs"][
            str(organization.id)
        ]
        assert org["total_spend"] == pytest.approx(2.0, abs=0.001)
        assert org["per_key"] == {"svc": pytest.approx(2.0, abs=0.001)}
        assert org["per_user"] == {"alice": pytest.approx(2.0, abs=0.001)}
        assert org["per_model"] == {"gpt-4o": pytest.approx(2.0, abs=0.001)}
        assert org["per_team"] == {"eng": pytest.approx(2.0, abs=0.001)}
        assert org["per_tag"] == {"project:atlas": pytest.approx(2.0, abs=0.001)}

    def test_an_org_whose_only_spend_is_platform_funded_is_not_listed(
        self, admin_client, organization, db
    ):
        self._log(
            organization, "pf-only", 4,
            {"auth_key_name": "hosted-run", "key_billing": "platform_funded"},
        )
        assert admin_client.get("/agentcc/spend-summary/").json()["result"]["orgs"] == {}

    def test_old_spend_is_outside_the_period(self, admin_client, organization, db):
        from datetime import timedelta

        log = self._log(
            organization, "t-old", 5,
            {"auth_key_name": "k", "key_team": "eng", "tag:project": "atlas"},
        )
        AgentccRequestLog.objects.filter(pk=log.pk).update(
            started_at=timezone.now() - timedelta(days=60)
        )
        response = admin_client.get("/agentcc/spend-summary/?period=daily")
        assert response.json()["result"]["orgs"] == {}


SUMMARY_URL = "/agentcc/spend-summary/"


def _spend_in(org, n, cost=Decimal("1.00"), **fields):
    """n requests of org this period, each of the given cost."""
    for i in range(n):
        AgentccRequestLog.objects.create(
            organization=org,
            request_id=f"page-{org.id}-{i}-{fields.get('model', 'm')}",
            model=fields.get("model", "gpt-4o"),
            api_key_id=fields.get("api_key_id", "key-p"),
            user_id=fields.get("user_id", "pat"),
            cost=cost,
            started_at=timezone.now(),
            status_code=200,
            metadata=fields.get("metadata", {"auth_key_name": "key-p"}),
        )


def _read_pages(client, period="monthly", page_size=2, limit=50):
    """Every page of the summary as the gateway reads it: (results, cursors)."""
    results, cursors, cursor = [], [], None
    while True:
        params = {"period": period, "page_size": page_size}
        if cursor:
            params["cursor"] = cursor
        response = client.get(SUMMARY_URL, params)
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        results.append(body["result"])
        cursor = body["result"]["next_cursor"]
        if not cursor:
            return results, cursors
        cursors.append(cursor)
        assert len(results) < limit, "the pages never end"


@pytest.fixture
def five_orgs(db):
    """Five organizations with spend this period: $1..$5, one request each
    dollar."""
    from accounts.models.organization import Organization

    orgs = []
    for i in range(5):
        org = Organization.objects.create(name=f"Paged Org {i}")
        _spend_in(org, i + 1)
        orgs.append(org)
    return orgs


@pytest.mark.integration
@pytest.mark.api
class TestSpendSummaryPaging:
    """The gateway seeds its budgets from the summary a page at a time:
    page_size orgs a page, the next page by result.next_cursor ("" on the
    last); an org is on exactly one page and every page is of one period."""

    def test_two_orgs_a_page_over_five_orgs_is_three_pages_with_each_org_once(
        self, admin_client, five_orgs
    ):
        from accounts.models.organization import Organization

        # Orgs without spend this period are on no page, as they are in no
        # unpaged summary: one whose requests cost nothing, one whose only
        # spend is platform-funded.
        free = Organization.objects.create(name="Paged Free Org")
        _spend_in(free, 2, cost=Decimal("0"))
        funded = Organization.objects.create(name="Paged Funded Org")
        _spend_in(
            funded, 2, metadata={"auth_key_name": "k", "key_billing": "platform_funded"}
        )
        results, cursors = _read_pages(admin_client, page_size=2)
        assert [len(r["orgs"]) for r in results] == [2, 2, 1]
        assert results[-1]["next_cursor"] == ""
        assert all(r["next_cursor"] for r in results[:-1])
        assert len(set(cursors)) == len(cursors)
        seen = [org_id for r in results for org_id in r["orgs"]]
        assert sorted(seen) == sorted(str(o.id) for o in five_orgs)
        assert len(seen) == len(set(seen))
        # The pages run in organization id order.
        assert seen == sorted(seen, key=uuid.UUID)
        for i, org in enumerate(five_orgs):
            spend = next(
                r["orgs"][str(org.id)] for r in results if str(org.id) in r["orgs"]
            )
            assert spend["total_spend"] == pytest.approx(float(i + 1), abs=0.001)

    def test_a_page_as_large_as_every_org_is_the_only_page(
        self, admin_client, five_orgs
    ):
        results, _ = _read_pages(admin_client, page_size=5)
        assert len(results) == 1
        assert results[0]["next_cursor"] == ""
        assert len(results[0]["orgs"]) == 5

    def test_every_page_has_the_same_period_and_period_start(
        self, admin_client, five_orgs
    ):
        for period in ("daily", "weekly", "monthly", "total"):
            results, _ = _read_pages(admin_client, period=period, page_size=2)
            assert len(results) == 3, period
            assert {r["period"] for r in results} == {period}
            unpaged = admin_client.get(SUMMARY_URL, {"period": period}).json()["result"]
            assert {r["period_start"] for r in results} == {unpaged["period_start"]}

    def test_an_orgs_rows_are_never_split_across_pages(self, admin_client, db):
        # Each org has several keys, users, models, teams and tags: one page
        # carries all of an org's rows, so the pages merged are the unpaged
        # summary exactly.
        from accounts.models.organization import Organization

        for i in range(3):
            org = Organization.objects.create(name=f"Wide Org {i}")
            for j in range(3):
                _spend_in(
                    org,
                    2,
                    cost=Decimal(f"{j + 1}.25"),
                    model=f"model-{j}",
                    api_key_id=f"key-{j}",
                    user_id=f"user-{j}",
                    metadata={
                        "auth_key_name": f"key-{j}",
                        "key_team": f"team-{j}",
                        f"tag:t{j}": f"v{j}",
                    },
                )
        unpaged = admin_client.get(SUMMARY_URL).json()["result"]["orgs"]
        for page_size in (1, 2):
            results, _ = _read_pages(admin_client, page_size=page_size)
            merged = {}
            for r in results:
                assert len(r["orgs"]) <= page_size
                assert not set(r["orgs"]) & set(merged)
                merged.update(r["orgs"])
            assert merged == unpaged

    def test_a_tampered_cursor_is_refused(self, admin_client, five_orgs):
        first = admin_client.get(SUMMARY_URL, {"page_size": 2}).json()["result"]
        cursor = first["next_cursor"]
        assert cursor
        flipped = cursor[:-1] + ("A" if cursor[-1] != "A" else "B")
        for bad in (flipped, cursor + "x", "x" + cursor, "not-a-cursor"):
            response = admin_client.get(SUMMARY_URL, {"page_size": 2, "cursor": bad})
            assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
            assert "orgs" not in json.dumps(response.json().get("result", ""))

    def test_a_cursor_from_another_period_is_refused(self, admin_client, five_orgs):
        cursor = admin_client.get(
            SUMMARY_URL, {"period": "monthly", "page_size": 2}
        ).json()["result"]["next_cursor"]
        assert cursor
        for period in ("daily", "weekly", "total"):
            response = admin_client.get(
                SUMMARY_URL, {"period": period, "page_size": 2, "cursor": cursor}
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, period
        # Unnamed, the period is monthly: the cursor's own period.
        response = admin_client.get(SUMMARY_URL, {"page_size": 2, "cursor": cursor})
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_a_cursor_from_an_earlier_period_start_is_refused(
        self, admin_client, five_orgs
    ):
        from datetime import timedelta

        from agentcc.views import spend_summary

        real = spend_summary._period_start
        cursor = admin_client.get(
            SUMMARY_URL, {"period": "daily", "page_size": 2}
        ).json()["result"]["next_cursor"]
        assert cursor
        # The day has turned since the cursor was given: it is of another day.
        with patch.object(
            spend_summary, "_period_start", lambda p: real(p) + timedelta(days=1)
        ):
            response = admin_client.get(
                SUMMARY_URL, {"period": "daily", "page_size": 2, "cursor": cursor}
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_page_size_out_of_range_is_refused(self, admin_client, five_orgs):
        for bad in ("0", "-1", "1001", "100000", "two", "1.5"):
            response = admin_client.get(SUMMARY_URL, {"page_size": bad})
            assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
        for good in ("1", "1000"):
            response = admin_client.get(SUMMARY_URL, {"page_size": good})
            assert response.status_code == status.HTTP_200_OK, (good, response.content)
            assert "next_cursor" in response.json()["result"]

    def test_a_cursor_without_a_page_size_is_refused(self, admin_client, five_orgs):
        cursor = admin_client.get(SUMMARY_URL, {"page_size": 2}).json()["result"][
            "next_cursor"
        ]
        assert cursor
        response = admin_client.get(SUMMARY_URL, {"cursor": cursor})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_page_costs_the_same_queries_however_many_orgs_follow(
        self, admin_client, db
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.models.organization import Organization

        def first_page_queries():
            with CaptureQueriesContext(connection) as ctx:
                response = admin_client.get(SUMMARY_URL, {"page_size": 2})
            assert response.status_code == status.HTTP_200_OK, response.content
            assert len(response.json()["result"]["orgs"]) == 2
            return [q["sql"] for q in ctx.captured_queries]

        for i in range(3):
            _spend_in(Organization.objects.create(name=f"Few Org {i}"), 1)
        few = first_page_queries()
        for i in range(12):
            _spend_in(Organization.objects.create(name=f"Many Org {i}"), 1)
        many = first_page_queries()
        assert len(many) == len(few)
        assert not any("OFFSET" in sql.upper() for sql in many)
        # One keyset query picks the page's orgs (in id order, one more than
        # the page to tell whether a page follows); every other query reads
        # only those orgs' rows.
        keyset = [sql for sql in many if "LIMIT 3" in sql.upper()]
        assert len(keyset) == 1
        assert "ORDER BY" in keyset[0].upper()
        for sql in many:
            if sql is keyset[0]:
                continue
            assert '"organization_id" IN (' in sql or "ANY(" in sql, sql


@pytest.mark.integration
@pytest.mark.api
class TestSpendSummaryPagingGuards:
    """What paging leaves as it was: the unpaged answer, and who may read."""

    def test_an_unpaged_response_is_unchanged(self, admin_client, organization, db):
        from rest_framework.renderers import JSONRenderer

        _spend_in(organization, 3, cost=Decimal("2.50"))
        response = admin_client.get(SUMMARY_URL, {"period": "monthly"})
        assert response.status_code == status.HTTP_200_OK
        period_start = response.json()["result"]["period_start"]
        expected = {
            "status": True,
            "result": {
                "period": "monthly",
                "period_start": period_start,
                "orgs": {
                    str(organization.id): {
                        "total_spend": 7.5,
                        "per_key": {"key-p": 7.5},
                        "per_user": {"pat": 7.5},
                        "per_model": {"gpt-4o": 7.5},
                        "per_team": {},
                        "per_tag": {},
                    }
                },
            },
        }
        assert response.content == JSONRenderer().render(expected)
        assert "next_cursor" not in response.json()["result"]

    def test_an_unpaged_response_has_every_org_the_pages_have(
        self, admin_client, five_orgs
    ):
        unpaged = admin_client.get(SUMMARY_URL).json()["result"]
        assert set(unpaged) == {"period", "period_start", "orgs"}
        results, _ = _read_pages(admin_client, page_size=2)
        merged = {k: v for r in results for k, v in r["orgs"].items()}
        assert merged == unpaged["orgs"]

    def test_an_unauthenticated_paged_call_is_refused_the_same_way(self, five_orgs):
        unpaged = APIClient().get(SUMMARY_URL)
        paged = APIClient().get(SUMMARY_URL, {"page_size": 2})
        assert unpaged.status_code == status.HTTP_403_FORBIDDEN
        assert paged.status_code == unpaged.status_code
        assert paged.content == unpaged.content

        wrong = APIClient()
        wrong.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
        assert wrong.get(SUMMARY_URL, {"page_size": 2}).status_code == (
            status.HTTP_403_FORBIDDEN
        )

    def test_an_unauthenticated_call_with_a_cursor_is_refused_the_same_way(
        self, admin_client, five_orgs
    ):
        cursor = admin_client.get(SUMMARY_URL, {"page_size": 2}).json()["result"][
            "next_cursor"
        ]
        assert cursor
        unpaged = APIClient().get(SUMMARY_URL)
        paged = APIClient().get(SUMMARY_URL, {"page_size": 2, "cursor": cursor})
        assert paged.status_code == status.HTTP_403_FORBIDDEN
        assert paged.content == unpaged.content

    def test_a_console_session_pages_only_its_own_organization(
        self, auth_client, organization, five_orgs
    ):
        results, _ = _read_pages(auth_client, page_size=2)
        assert len(results) == 1
        assert list(results[0]["orgs"]) == [str(organization.id)]
        assert results[0]["next_cursor"] == ""
        assert results[0]["orgs"][str(organization.id)]["total_spend"] == 0.0

    def test_a_console_session_cannot_read_on_with_the_gateways_cursor(
        self, admin_client, auth_client, organization, five_orgs
    ):
        cursor = admin_client.get(SUMMARY_URL, {"page_size": 2}).json()["result"][
            "next_cursor"
        ]
        assert cursor
        response = auth_client.get(SUMMARY_URL, {"page_size": 2, "cursor": cursor})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert str(five_orgs[0].id) not in response.content.decode()
