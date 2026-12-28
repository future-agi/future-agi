"""The answer of GET /agentcc/analytics/cost-breakdown/?group_by=api_key_id over real rows.

``api_contracts/gateway/fixtures/cost-by-api-key.json`` is this answer. The page's test
(``frontend/src/sections/gateway/analytics/CostAnalytics.byKey.test.jsx``) draws it and follows its
links. After a change of the answer, write the file again:
``WRITE_COST_BY_API_KEY=1 pytest <this file>``.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentcc.models import AgentccAPIKey, AgentccRequestLog

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "api_contracts/gateway/fixtures/cost-by-api-key.json"
)
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
URL = "/agentcc/analytics/cost-breakdown/"


def _ask(client, **params):
    response = client.get(
        URL,
        {
            "group_by": "api_key_id",
            "start": (NOW - timedelta(hours=1)).isoformat(),
            "end": NOW.isoformat(),
            **params,
        },
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.fixture
def requests_of_four_keys(organization):
    """A key that was rotated and kept its name, another one, one that is no longer known,
    and requests without a key."""
    for key_id, prefix, name in [
        ("key_before", "sk-agentcc-aaaa", "Shop chat"),
        ("key_after", "sk-agentcc-bbbb", "Shop chat"),
        ("key_bot", "sk-agentcc-cccc", "Support bot"),
    ]:
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id=key_id,
            key_prefix=prefix,
            name=name,
        )
    for key_id, cost, count in [
        ("key_before", "0.40", 2),
        ("key_after", "0.30", 1),
        ("key_bot", "0.05", 3),
        ("key_gone", "0.02", 1),
        ("", "0.01", 1),
    ]:
        for _ in range(count):
            AgentccRequestLog.no_workspace_objects.create(
                organization=organization,
                model="gpt-6-luna",
                provider="openai",
                status_code=200,
                total_tokens=100,
                cost=cost,
                api_key_id=key_id,
                started_at=NOW - timedelta(minutes=5),
            )


@pytest.mark.django_db
def test_each_key_comes_with_its_id(auth_client, requests_of_four_keys):
    answer = _ask(auth_client)
    if os.environ.get("WRITE_COST_BY_API_KEY") == "1":
        FIXTURE.write_text(json.dumps(answer, indent=2) + "\n")
    assert answer == json.loads(FIXTURE.read_text())
    assert [
        (row["name"], row["api_key_id"], row["key_prefix"], row["request_count"])
        for row in answer["breakdown"]
    ] == [
        ("Shop chat", "key_before", "sk-agentcc-aaaa", 2),
        ("Shop chat", "key_after", "sk-agentcc-bbbb", 1),
        ("Support bot", "key_bot", "sk-agentcc-cccc", 3),
        ("key_gone", "key_gone", "", 1),
        ("unknown", "", "", 1),
    ]


@pytest.mark.django_db
def test_the_rest_is_no_single_key(auth_client, requests_of_four_keys):
    rest = _ask(auth_client, top_n=2)["breakdown"][-1]
    assert (rest["name"], rest["api_key_id"], rest["key_prefix"]) == ("Other", "", "")
    # Only a group of keys has a key.
    assert "api_key_id" not in _ask(auth_client, group_by="model")["breakdown"][0]
