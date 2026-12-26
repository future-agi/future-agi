"""The answer of GET /agentcc/account-pools/analytics/ over real rows.

``api_contracts/gateway/fixtures/account-pools-analytics.json`` is this answer. The page's test
(``frontend/src/sections/gateway/providers/AccountPoolsAnalyticsTab.answer.test.jsx``) draws it, so
neither side can use a name that the other does not have. After a change of the answer, write the
file again: ``WRITE_ACCOUNT_POOLS_ANALYTICS=1 pytest <this file>``.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.serializers.account_pools import AccountPoolsAnalyticsResponseSerializer
from tfc.constants.levels import Level

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "api_contracts/gateway/fixtures/account-pools-analytics.json"
)
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
URL = "/agentcc/account-pools/analytics/"
POOLS = {
    "acct-claude": {
        "label": "Team Claude",
        "provider": "anthropic-oauth",
        "scope": "workspace_pool",
        "owner_user_id": "",
    },
    "acct-codex": {
        "label": "Team Codex",
        "provider": "openai-codex",
        "scope": "workspace_pool",
        "owner_user_id": "",
    },
}


@pytest.fixture
def requests_of_a_team(organization, user):
    """Two shared accounts: the sign-in of one is refused, the other works."""
    mina = User.objects.create_user(
        id=UUID("00000000-0000-4000-8000-0000000000a1"),
        email="mina@example.com",
        password="not-a-real-password",
        name="Mina Park",
        organization=organization,
    )
    OrganizationMembership.objects.create(
        user=mina, organization=organization, level=Level.MEMBER
    )
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id="gw_key_backend",
        key_prefix="sk-agentcc-ab12",
        name="Backend key",
    )
    rows = [
        # account, model, person, key, status, tokens, cached, cost, minutes ago
        ("acct-claude", "claude-sonnet-5-6", mina.id, "", 401, 0, None, 0, 50),
        ("acct-claude", "claude-sonnet-5-6", mina.id, "", 401, 0, None, 0, 40),
        ("acct-codex", "gpt-6-luna", mina.id, "", 200, 1_000, 400, "0.02", 30),
        ("acct-codex", "gpt-6-luna", "", "gw_key_backend", 200, 3_000, 600, "0.06", 20),
    ]
    for index, row in enumerate(rows):
        account, model, person, key, code, tokens, cached, cost, minutes = row
        AgentccRequestLog.no_workspace_objects.create(
            id=UUID(f"00000000-0000-4000-8000-00000000000{index}"),
            organization=organization,
            model=model,
            provider=POOLS[account]["provider"],
            status_code=code,
            is_error=code >= 400,
            latency_ms=100 * (index + 1),
            total_tokens=tokens,
            cached_tokens=cached,
            cost=cost,
            user_id=str(person),
            api_key_id=key,
            started_at=NOW - timedelta(minutes=minutes),
            metadata={
                "account_pool_id": account,
                "account_pool_scope": "workspace_pool",
            },
        )


def _ask(client, **params):
    with (
        patch(
            "agentcc.views.account_pool_analytics.timezone.now",
            return_value=NOW,
        ),
        patch(
            "agentcc.views.account_pool_analytics._fetch_pool_meta",
            return_value=POOLS,
        ),
    ):
        response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


@pytest.mark.django_db
def test_the_answer_is_the_one_the_page_is_tested_with(auth_client, requests_of_a_team):
    answer = _ask(auth_client, range="7d", scope="all")
    AccountPoolsAnalyticsResponseSerializer(data=answer).is_valid(raise_exception=True)
    if os.environ.get("WRITE_ACCOUNT_POOLS_ANALYTICS") == "1":
        FIXTURE.write_text(json.dumps(answer, indent=2) + "\n")
    assert answer == json.loads(FIXTURE.read_text())

    claude = next(
        row for row in answer["by_account"] if row["account_pool_id"] == "acct-claude"
    )
    assert (claude["error_count"], claude["error_rate_pct"]) == (2, 100.0)
    assert claude["last_used_at"] == "2026-12-26T11:20:00Z"
    codex = next(
        row for row in answer["by_account"] if row["account_pool_id"] == "acct-codex"
    )
    assert (codex["tokens"], codex["cached_tokens"]) == (4_000, 1_000)
    assert answer["summary"]["cached_tokens"] == 1_000
    assert answer["summary"]["active_accounts"] == 2
    mina = next(row for row in answer["by_user"] if row["name"] == "Mina Park")
    assert (mina["error_count"], mina["account_count"]) == (2, 2)


@pytest.mark.django_db
def test_the_workspace_filter_keeps_shared_accounts(auth_client, requests_of_a_team):
    everything = _ask(auth_client, range="7d", scope="all")
    shared = _ask(auth_client, range="7d", scope="workspace")
    assert shared["summary"] == everything["summary"]
    personal = _ask(auth_client, range="7d", scope="personal")
    assert personal["summary"]["total_requests"] == 0
