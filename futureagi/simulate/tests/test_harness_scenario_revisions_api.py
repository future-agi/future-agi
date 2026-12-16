"""A case's revisions are its distinct contents across saved suite versions."""

from unittest.mock import patch

import pytest
from django.db import connection

from simulate.models import HarnessSuiteMember, HostedHarnessScenario
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_versioning.versions import record_authoring
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_scenario_archive_api import _save
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _amend
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_record import _authoring, _environment
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db
BASE = "/simulate/api/harness-environments"
ACTIONS = "simulate.services.harness_scenario_actions"
LIFECYCLE = "simulate.services.harness_scenario_lifecycle.scenario_lifecycle"
SUITE_CASES = "simulate.services.harness_versioning.versions.suite_cases"


def test_revisions_by_digest(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "rv-digest")
    _amend(auth_client, environment, NAMES[0], "tests", "a second wording")
    _save(environment, user, key="first")
    # A save that leaves this case alone makes a third suite version with the same content.
    _amend(auth_client, environment, NAMES[1], "tests", "another case changed")
    _save(environment, user, key="second")

    response = auth_client.get(
        f"{BASE}/{environment.id}/scenarios/{_key(NAMES[0])}/revisions/"
    )

    assert response.status_code == 200, response.content
    revisions = response.json()["revisions"]
    assert [one["revision"] for one in revisions] == [2, 1]
    assert len(revisions[0]["suite_versions"]) == 2
    assert revisions[0]["changed_fields"] == ["tests"]
    assert response.json()["truncated"] is False


def test_mcp_scenario_tools_preserve_exact_keys(user, workspace, storage, auth_client):
    keys = ("refund requested", "refund%20requested")
    environment = _environment(user, workspace, "scenario-keys")
    record_authoring(environment, _authoring(names=keys), origin="authoring")
    environment.refresh_from_db()
    digests = {
        member.scenario_key: canonical_digest(member.content)
        for member in HarnessSuiteMember.objects.filter(
            suite_version=environment.suite_version
        )
    }
    assert set(digests) == set(keys)
    assert len(set(digests.values())) == 2
    scenarios = HostedHarnessScenario.objects.filter(job=environment)

    def call(tool, key):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": tool, "params": {"id": str(environment.id), "key": key}},
            format="json",
        )
        assert response.status_code == 200, response.content
        return response.data["result"]["data"]

    for key in keys:
        history = call("list_scenario_revisions", key)
        assert history["scenario_key"] == key
        assert [item["digest"] for item in history["revisions"]] == [digests[key]]
        assert call("archive_environment_scenario", key)["scenario_key"] == key
        archived = scenarios.filter(archived_at__isnull=False)
        assert list(archived.values_list("scenario_key", flat=True)) == [key]
        assert call("restore_environment_scenario", key)["scenario_key"] == key
        assert not archived.exists()


def _edits(auth_client, environment, user, start, count):
    """``count`` saves, each with a new wording of the first case: one new revision per save."""
    for at in range(start, start + count):
        _amend(auth_client, environment, NAMES[0], "tests", f"wording {at}")
        _save(environment, user, key=f"rv-edit-{at}")


def _get_revisions(auth_client, environment):
    """The revisions response, with every SQL statement the request ran."""
    statements: list[str] = []

    def record(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        response = auth_client.get(
            f"{BASE}/{environment.id}/scenarios/{_key(NAMES[0])}/revisions/"
        )
    assert response.status_code == 200, response.content
    return response.json(), statements


def test_revisions_limit_applies_before_lifecycles(
    user, workspace, storage, auth_client, monkeypatch
):
    environment = _built(user, workspace, "rv-limit")
    _edits(auth_client, environment, user, 1, 3)
    monkeypatch.setattr(f"{ACTIONS}.REVISIONS_MAX", 2)
    from simulate.services.harness_scenario_lifecycle import scenario_lifecycle
    from simulate.services.harness_versioning.versions import suite_cases

    with (
        patch(LIFECYCLE, wraps=scenario_lifecycle) as counted,
        patch(SUITE_CASES, wraps=suite_cases) as cases,
    ):
        body, statements = _get_revisions(auth_client, environment)

    # Four revisions, two returned: only those two have a lifecycle worked out.
    assert body["truncated"] is True
    assert [one["revision"] for one in body["revisions"]] == [4, 3]
    assert counted.call_count == 2
    assert all("lifecycle_on_default_environment" in one for one in body["revisions"])
    # Each lifecycle reads only this case of its suite version.
    assert cases.call_count == 2
    assert all(list(call.args[1]) == [_key(NAMES[0])] for call in cases.call_args_list)
    # Every read of suite members is narrowed to this one case, never the whole suite.
    table = f'"{HarnessSuiteMember._meta.db_table}"'
    member_reads = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and table in sql
    ]
    assert member_reads
    for sql in member_reads:
        where = sql.split(" WHERE ", 1)
        assert len(where) == 2 and '"scenario_key"' in where[1], sql


def test_revisions_query_count_does_not_grow_past_the_limit(
    user, workspace, storage, auth_client, monkeypatch
):
    environment = _built(user, workspace, "rv-queries")
    monkeypatch.setattr(f"{ACTIONS}.REVISIONS_MAX", 2)
    _edits(auth_client, environment, user, 1, 3)
    at_four, before = _get_revisions(auth_client, environment)
    _edits(auth_client, environment, user, 4, 2)
    at_six, after = _get_revisions(auth_client, environment)

    assert (at_four["truncated"], at_six["truncated"]) == (True, True)
    assert [one["revision"] for one in at_six["revisions"]] == [6, 5]
    # Older revisions past the limit cost no lifecycle reads.
    assert len(after) <= len(before), (len(before), len(after))


def test_mcp_archive_slash_key_does_not_archive_basename_scenario(
    user, workspace, storage, auth_client
):
    environment = _environment(user, workspace, "scenario-slash-mcp")
    record_authoring(environment, _authoring(names=("refund",)), origin="authoring")
    environment.refresh_from_db()

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "archive_environment_scenario",
            "params": {"id": str(environment.id), "key": "billing/refund"},
        },
        format="json",
    )

    assert response.status_code in (400, 404), response.content
    assert response.data["status"] is False
    scenario = HostedHarnessScenario.objects.get(job=environment, scenario_key="refund")
    assert scenario.archived_at is None


def test_archive_slash_key_matches_only_exact_scenario(user, workspace, storage):
    from simulate.services.harness_scenario_actions import (
        archive_scenario,
        archive_scenarios,
        restore_scenario,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    environment = _environment(user, workspace, "scenario-slash-exact")
    record_authoring(
        environment,
        _authoring(names=("refund", "billing-refund")),
        origin="authoring",
    )
    environment.refresh_from_db()
    updated_rows = HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key="billing-refund"
    ).update(scenario_key="billing/refund")
    updated_members = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version=environment.suite_version, scenario_key="billing-refund"
    ).update(scenario_key="billing/refund")
    assert (updated_rows, updated_members) == (1, 1)

    with pytest.raises(HostedHarnessError) as missing:
        archive_scenario(environment, "other/refund", reason="duplicate", user=user)
    assert missing.value.status_code == 404
    assert missing.value.code == "scenario_not_found"

    bulk = archive_scenarios(
        environment, ["other/refund"], reason="duplicate", user=user
    )
    assert bulk["archived"] == []
    assert [(one["scenario_key"], one["code"]) for one in bulk["skipped"]] == [
        ("other/refund", "scenario_not_found")
    ]
    scenarios = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    assert not scenarios.filter(archived_at__isnull=False).exists()

    archived = archive_scenario(
        environment, "billing/refund", reason="duplicate", user=user
    )
    assert archived["scenario_key"] == "billing/refund"
    archived_rows = scenarios.filter(archived_at__isnull=False)
    assert list(archived_rows.values_list("scenario_key", flat=True)) == [
        "billing/refund"
    ]
    assert scenarios.get(scenario_key="refund").archived_at is None

    restored = restore_scenario(environment, "billing/refund", user=user)
    assert restored["scenario_key"] == "billing/refund"
    assert not archived_rows.exists()
