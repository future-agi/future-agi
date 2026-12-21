from unittest.mock import patch

import pytest

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from simulate.services import harness_agent_versions as versions
from simulate.services.harness_versioning.hashing import credential_fingerprint
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_agent_versions import _a1, _environment, _side
from simulate.tests.test_harness_versioning_backfill import storage  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def environment(user, workspace, settings, storage):  # noqa: F811
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    env = _environment(user, workspace, "compare", storage)
    runtime = _side(_a1(env))
    runtime.credential_fingerprints = {
        "SAME": credential_fingerprint(env.organization_id, "private-same"),
        "CHANGED": credential_fingerprint(env.organization_id, "private-old"),
    }
    runtime.save(update_fields=["credential_fingerprints"])
    return env


def _compare(environment, workspace, values, client_for=_member_client):
    return client_for(environment.organization, workspace).post(
        f"/simulate/api/harness-environments/{environment.id}/secrets/compare/",
        {"values": values},
        format="json",
    )


def test_compare_reports_new_unchanged_different(environment, workspace):
    response = _compare(
        environment,
        workspace,
        {"SAME": "private-same", "CHANGED": "private-new", "NEW": "private-added"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "SAME": "unchanged",
        "CHANGED": "different",
        "NEW": "new",
    }


def test_service_returns_typed_names_and_statuses(environment):
    result = versions.compare_credentials(
        environment=environment,
        secret_values={
            "SAME": "private-same",
            "CHANGED": "private-new",
            "NEW": "added",
        },
    )
    assert isinstance(result, versions.CredentialComparison)
    assert result.statuses == {
        "SAME": "unchanged",
        "CHANGED": "different",
        "NEW": "new",
    }
    assert set(vars(result)) == {"statuses"}


def test_service_accepts_empty_values(environment):
    result = versions.compare_credentials(environment=environment, secret_values={})
    assert result.statuses == {}


def test_service_without_a_version_reports_new(environment):
    environment.agent_version_id = None
    result = versions.compare_credentials(
        environment=environment, secret_values={"TOKEN": "sample"}
    )
    assert result.statuses == {"TOKEN": "new"}


def test_compare_never_echoes_values(environment, workspace):
    secret_values = {"SAME": "private-same", "NEW": "private-added"}
    response = _compare(environment, workspace, secret_values)
    assert response.status_code == 200
    assert not any(
        secret_value.encode() in response.content
        for secret_value in secret_values.values()
    )
    assert b"fingerprint" not in response.content


def test_compare_other_workspace_404(environment, workspace, user):
    from accounts.models.workspace import Workspace

    other = Workspace.objects.create(
        name="Other", organization=environment.organization, created_by=user
    )
    response = _compare(environment, other, {"SAME": "private-same"})
    assert response.status_code == 404


def test_compare_viewer_denied(environment, workspace):
    assert (
        _compare(
            environment, workspace, {"SAME": "private-same"}, _viewer_client
        ).status_code
        == 403
    )


def test_version_not_runnable_lists_changed_names(environment):
    with patch.object(versions, "changed_set_runnable", return_value=False):
        with pytest.raises(HostedHarnessError) as error:
            versions.change_credentials(
                environment, secret_values={"NEW": "private-new"}
            )
    assert error.value.code == "version_not_runnable"
    assert error.value.as_dict()["detail"] == {
        "names_added": ["NEW"],
    }


@pytest.mark.parametrize("status", ["pending", "passed"])
def test_compare_uses_latest_outstanding_credentials(environment, workspace, status):
    original = environment.agent_version_id
    with patch.object(versions, "_schedule_preflight"):
        versions.change_credentials(
            environment, secret_values={"OPENAI_API_KEY": "private-first"}
        )
        latest = versions.change_credentials(
            environment, secret_values={"OPENAI_API_KEY": "private-latest"}
        )
    runtime = _side(latest)
    runtime.preflight_status = status
    runtime.preflight_report = {
        "activation": [
            {"environment_id": str(environment.id), "outcome": "environment_busy"}
        ]
    }
    runtime.save(update_fields=["preflight_status", "preflight_report"])
    environment.refresh_from_db()
    assert environment.agent_version_id == original
    response = _compare(environment, workspace, {"OPENAI_API_KEY": "private-latest"})
    assert response.status_code == 200
    assert response.json() == {"OPENAI_API_KEY": "unchanged"}
    assert b"private-latest" not in response.content


def test_compare_uses_outstanding_source_version(environment, workspace):
    parent = _a1(environment)
    with patch.object(versions, "_schedule_preflight"):
        latest = versions.create_agent_version(
            parent.agent_definition,
            parent=parent,
            env=environment,
            source={
                "kind": "github",
                "repository": "https://github.com/example/agent",
                "commit_sha": "b" * 40,
            },
            secret_values={"OPENAI_API_KEY": "private-source"},
            trigger="push",
        )
    assert latest.id != parent.id
    response = _compare(environment, workspace, {"OPENAI_API_KEY": "private-source"})
    assert response.status_code == 200
    assert response.json() == {"OPENAI_API_KEY": "unchanged"}


def test_compare_ignores_failed_outstanding_request(environment, workspace):
    with patch.object(versions, "_schedule_preflight"):
        latest = versions.change_credentials(
            environment, secret_values={"OPENAI_API_KEY": "private-failed"}
        )
    runtime = _side(latest)
    runtime.preflight_status = "failed"
    runtime.save(update_fields=["preflight_status"])
    response = _compare(environment, workspace, {"SAME": "private-same"})
    assert response.status_code == 200
    assert response.json() == {"SAME": "unchanged"}


def test_secret_compare_is_throttled(environment, workspace):
    from django.core.cache import cache

    from simulate.throttles import HarnessSecretCompareThrottle

    # One user for both calls: the throttle budget is per user.
    client = _member_client(environment.organization, workspace)
    cache.clear()
    try:
        with patch.object(HarnessSecretCompareThrottle, "rate", "1/min"):
            assert (
                _compare(
                    environment, workspace, {"NEW": "private"}, lambda *_: client
                ).status_code
                == 200
            )
            response = _compare(
                environment, workspace, {"NEW": "private"}, lambda *_: client
            )
        assert response.status_code == 429
        assert "Retry-After" in response
        assert b"private" not in response.content
    finally:
        cache.clear()
