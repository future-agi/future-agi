import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from simulate.models import AgentFixRun
from simulate.pydantic_schemas.agent_fix import (
    LaunchScenario,
    LaunchSuggested,
    Surface,
)
from simulate.tests.test_agent_fix_held_back_split import (  # noqa: F401 - fixtures
    CASE_KEYS,
    _source_run,
    env_18,
    storage,
    temporal,
    versioning_on,
)
from simulate.views.agent_fix import _expand_non_browser_suggested_targets

BASE = "/simulate/api/agent-fix-runs"


def _make_launch_options(keys: list[str]) -> SimpleNamespace:
    scenarios = [
        LaunchScenario(
            key=key,
            name=f"Scenario {key}",
            passed=False,
            failing_sub_goals=["shared_goal"],
        )
        for key in keys
    ]
    return SimpleNamespace(
        scenarios=scenarios,
        suggested=LaunchSuggested(
            target_scenario_keys=list(keys),
            protected_scenario_keys=[],
            surfaces=[Surface.PROMPT],
            budget_credits=500,
            max_minutes=30,
        ),
        held_back_scenario_keys=keys[:4],
    )


def test_non_browser_suggested_targets_reattach_hidden_held_back_cases():
    all_keys = [f"case-{i:02d}" for i in range(12)]
    hidden_keys = set(all_keys[:4])
    visible_keys = all_keys[4:]
    options = _make_launch_options(all_keys)
    fake_run = SimpleNamespace(id="run-1", environment=object())

    with (
        patch("simulate.views.agent_fix.launch_options", return_value=options),
        patch("simulate.views.agent_fix.run_held_back", return_value=hidden_keys),
    ):
        # Exact visible suggested targets expand back to all 12 suggested targets.
        expanded = _expand_non_browser_suggested_targets(fake_run, visible_keys, [])
        assert expanded == all_keys

        # A caller-chosen strict subset of visible targets is preserved as-is.
        subset = visible_keys[:2]
        assert _expand_non_browser_suggested_targets(fake_run, subset, []) == subset

        # Explicit target outside visible_suggested (e.g. a hidden key) is not altered.
        explicit_hidden = [all_keys[0]]
        assert (
            _expand_non_browser_suggested_targets(fake_run, explicit_hidden, [])
            == explicit_hidden
        )

        # Any protected key is never re-added as a target.
        expanded_with_protected = _expand_non_browser_suggested_targets(
            fake_run, visible_keys, [all_keys[0]]
        )
        assert all_keys[0] not in expanded_with_protected
        assert len(expanded_with_protected) == 11


@pytest.mark.django_db
def test_non_browser_api_key_launch_matches_browser_split_without_leaking_held_back(
    user, workspace, auth_client, request
):
    environment = request.getfixturevalue("env_18")
    failing_12 = CASE_KEYS[:12]
    browser_source = _source_run(
        environment, failing_keys=failing_12, key="browser-12-failing"
    )
    api_source = _source_run(environment, failing_keys=failing_12, key="api-12-failing")

    key = OrgApiKey.objects.create(
        name="Epoch CLI Key",
        type="user",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=user.organization,
        workspace=workspace,
    )
    api_client = APIClient()
    api_client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )

    browser_client = auth_client

    with patch("simulate.views.agent_fix.check_ee_feature"):
        with patch("simulate.views.agent_fix.is_browser_session", return_value=True):
            browser_opts = browser_client.get(
                f"{BASE}/launch-options/",
                {"source_run_id": str(browser_source.test_execution_id)},
            )
            assert browser_opts.status_code == 200, browser_opts.data
            browser_suggested = browser_opts.data["suggested"]["target_scenario_keys"]
            assert len(browser_suggested) == 12

            browser_created = browser_client.post(
                f"{BASE}/",
                {
                    "source_run_id": str(browser_source.test_execution_id),
                    "target_scenario_keys": browser_suggested,
                    "protected_scenario_keys": [],
                    "surfaces": ["prompt"],
                    "budget_credits": 500,
                    "max_minutes": 30,
                },
                format="json",
            )
            assert browser_created.status_code == 201, browser_created.data

        # Finish the browser-launched run so the same environment admits a second run.
        AgentFixRun.no_workspace_objects.filter(id=browser_created.data["id"]).update(
            state=AgentFixRun.State.FAILED
        )

        api_opts = api_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(api_source.test_execution_id)},
        )
        assert api_opts.status_code == 200, api_opts.data
        api_suggested = api_opts.data["suggested"]["target_scenario_keys"]
        assert len(api_suggested) == 8

        api_created = api_client.post(
            f"{BASE}/",
            {
                "source_run_id": str(api_source.test_execution_id),
                "target_scenario_keys": api_suggested,
                "protected_scenario_keys": [],
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
            },
            format="json",
        )
        assert api_created.status_code == 201, api_created.data

    browser_run = AgentFixRun.no_workspace_objects.get(id=browser_created.data["id"])
    api_run = AgentFixRun.no_workspace_objects.get(id=api_created.data["id"])

    assert len(browser_run.request["target_scenario_keys"]) == 12
    assert len(browser_run.request["held_back_scenario_keys"]) == 4
    assert browser_run.request["variations_pending"] is False

    assert len(api_run.request["target_scenario_keys"]) == 12
    assert set(api_run.request["target_scenario_keys"]) == set(
        browser_run.request["target_scenario_keys"]
    )
    assert len(api_run.request["held_back_scenario_keys"]) == 4
    assert set(api_run.request["held_back_scenario_keys"]) == set(
        browser_run.request["held_back_scenario_keys"]
    )
    assert api_run.request["variations_pending"] is False

    # No held-back scenario key may leak in API-key launch-options or launch responses.
    api_opts_blob = json.dumps(api_opts.data, default=str)
    api_created_blob = json.dumps(api_created.data, default=str)
    for hidden_key in api_run.request["held_back_scenario_keys"]:
        assert hidden_key not in api_opts_blob
        assert hidden_key not in api_created_blob
