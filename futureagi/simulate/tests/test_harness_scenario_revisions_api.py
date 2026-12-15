"""A case's revisions are its distinct contents across saved suite versions."""

import pytest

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
