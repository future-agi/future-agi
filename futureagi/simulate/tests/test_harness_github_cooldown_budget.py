"""Tests that retries during GitHub rate-limit cooldown do not spend workspace reads."""

from __future__ import annotations

import time
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache

from simulate.services.agent_connect import _check_source
from simulate.services.harness_github import GitHubResponse, _reset_key
from simulate.services.hosted_harness import HostedHarnessError


@pytest.mark.django_db
def test_public_github_retries_during_cooldown_do_not_spend_workspace_reads(settings):
    """Retries answered from GitHub's cached rate-limit cooldown must not consume the
    workspace's hourly GitHub read budget, so the scan still succeeds after cooldown."""
    settings.HARNESS_GITHUB_WORKSPACE_HOURLY_LIMIT = 2
    settings.HARNESS_GITHUB_ORG_HOURLY_LIMIT = 2
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    source = {
        "kind": "github",
        "repository": "octocat/hello-world",
        "visibility": "public",
    }
    reset_key = _reset_key(None)

    cache.clear()
    try:
        # Simulate an active GitHub anonymous rate-limit cooldown.
        cache.set(reset_key, time.time() + 120, 120)

        with (
            patch(
                "simulate.services.harness_github._workspace_installation",
                return_value=None,
            ),
            patch(
                "integrations.services.github_app.fallback_read_token",
                return_value=None,
            ),
        ):
            # Retry more times than the hourly limit while the cooldown is active.
            for _ in range(4):
                with pytest.raises(HostedHarnessError) as exc_info:
                    _check_source(org_id, ws_id, source)
                assert exc_info.value.code == "github_rate_limited"
                assert exc_info.value.status_code == 429

            # Clear the cooldown; the workspace budget must still allow the real read.
            cache.delete(reset_key)
            with patch(
                "simulate.services.harness_agent_changes.github_repository",
                return_value=GitHubResponse("ok", {"id": 42, "private": False}),
            ) as mock_repo:
                checked = _check_source(org_id, ws_id, source)

        assert checked["repository_id"] == 42
        mock_repo.assert_called_once()
    finally:
        cache.clear()


@pytest.mark.django_db
def test_workspace_installation_does_not_mint_token_on_cooldown_or_budget_refusal(
    settings,
):
    """When a workspace has an active GitHub App installation, neither a cached
    cooldown retry nor a workspace-budget refusal may mint an installation token."""
    settings.HARNESS_GITHUB_WORKSPACE_HOURLY_LIMIT = 1
    settings.HARNESS_GITHUB_ORG_HOURLY_LIMIT = 1
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    installation_id = "inst-42"
    source = {
        "kind": "github",
        "repository": "octocat/hello-world",
        "visibility": "public",
    }
    reset_key = _reset_key(installation_id)

    cache.clear()
    try:
        cache.set(reset_key, time.time() + 120, 120)

        with (
            patch(
                "simulate.services.harness_github._workspace_installation",
                return_value=installation_id,
            ),
            patch(
                "integrations.services.github_app.installation_token",
                return_value="ghs_test_token",
            ) as mock_mint,
            patch(
                "integrations.services.github_app.revoke_installation_token",
            ),
        ):
            # Cooldown retries must refuse before minting or spending workspace reads.
            for _ in range(3):
                with pytest.raises(HostedHarnessError) as exc_info:
                    _check_source(org_id, ws_id, source)
                assert exc_info.value.code == "github_rate_limited"
                assert exc_info.value.status_code == 429
            mock_mint.assert_not_called()

            # Once cooldown clears, the first real read mints a token and consumes the 1-read budget.
            cache.delete(reset_key)
            with patch(
                "simulate.services.harness_agent_changes.github_repository",
                return_value=GitHubResponse("ok", {"id": 99, "private": False}),
            ) as mock_repo:
                checked = _check_source(org_id, ws_id, source)
            assert checked["repository_id"] == 99
            assert mock_mint.call_count == 1
            mock_repo.assert_called_once()

            # A subsequent budget-refused retry must fail before minting a new token.
            with pytest.raises(HostedHarnessError) as budget_exc:
                _check_source(org_id, ws_id, source)
            assert budget_exc.value.status_code == 429
            assert mock_mint.call_count == 1
    finally:
        cache.clear()
