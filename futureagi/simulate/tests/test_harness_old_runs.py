"""What a run of an earlier agent version keeps once the agent's source changes."""

import pytest

from simulate.models import (
    AgentVersion,
    CallExecution,
    HarnessAssembledBundle,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.models import TestExecution as Execution
from simulate.services.hosted_harness import create_selected_harness_run
from simulate.tests.harness_validation import prove_pair, settle_validations
from simulate.tests.test_harness_agent_versions import (
    _a1,
    _create,
    _environment,
    _preflight,
    _side,
)
from simulate.tests.test_harness_agent_versions import (
    scheduled as scheduled,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_run_compare import _trials
from simulate.tests.test_harness_versioning_assembly import _sealed_authoring
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    # A changed source becomes the default once its bundle is prepared.
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"


def _run(environment, key):
    prove_pair(environment)
    run, created = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key=key
    )
    assert created
    run.refresh_from_db()
    return run


def _built_from(source):
    """The edit that has ``_environment`` build from ``source``."""

    def edit(payload):
        payload["source"] = dict(source)

    return edit


GITHUB_BEFORE = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": "2" * 40,
    "visibility": "public",
}
GITHUB_AFTER = {**GITHUB_BEFORE, "commit_sha": "3" * 40}
UPLOAD_BEFORE = {
    "kind": "archive",
    "archive_artifact_id": "11111111-1111-4111-8111-111111111111",
    "visibility": "public",
}
UPLOAD_AFTER = {
    **UPLOAD_BEFORE,
    "archive_artifact_id": "22222222-2222-4222-8222-222222222222",
}


def _columns(row):
    return {
        field.attname: getattr(row, field.attname)
        for field in row._meta.concrete_fields
        if field.attname != "updated_at"
    }


class TestOldRunsAfterASourceChange:
    """A changed source makes a new version; a run of the version before it keeps
    the source, agent and result it ran with."""

    def _stored(self, run):
        """A run, its calls with their results, its bundle and the agent version it
        ran, as they are stored."""
        run.refresh_from_db()
        execution = run.test_execution
        execution.refresh_from_db()
        version = AgentVersion.no_workspace_objects.get(id=run.agent_version_id)
        return {
            "run": _columns(run),
            "execution": _columns(execution),
            "calls": [
                _columns(call)
                for call in CallExecution.no_workspace_objects.filter(
                    test_execution=execution
                ).order_by("id")
            ],
            "allocations": [
                _columns(one)
                for one in HostedHarnessExecution._base_manager.filter(
                    job=run
                ).order_by("id")
            ],
            "bundle": _columns(
                HarnessAssembledBundle._base_manager.get(id=run.assembled_bundle_id)
            ),
            "version": _columns(version),
            "agent": _columns(_side(version)),
        }

    def _shown(self, client, run):
        """The run, its results page and its version as the API shows them."""
        read = client.get(f"/simulate/api/harness-jobs/{run.id}/")
        assert read.status_code == 200, read.content
        job = read.json()
        # When the row was last written, not what is in it.
        job["status"].pop("updated_at")
        results = client.get(
            f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
        )
        assert results.status_code == 200, results.content
        versions = client.get(
            f"/simulate/api/harness-environments/{run.environment_id}/versions/"
        )
        assert versions.status_code == 200, versions.content
        [version] = [
            one
            for one in versions.json()["agent"]
            if one["id"] == str(run.agent_version_id)
        ]
        # Whether it is still the one in use, not what it is.
        for moved in ("is_default", "discardable"):
            version.pop(moved)
        return job, results.json(), version

    @pytest.mark.parametrize("own_set", [False, True], ids=["first", "own_set"])
    @pytest.mark.parametrize(
        "before, after, trigger",
        [
            (GITHUB_BEFORE, GITHUB_AFTER, "push"),
            (UPLOAD_BEFORE, UPLOAD_AFTER, "upload"),
        ],
        ids=["github", "upload"],
    )
    def test_an_old_run_reads_as_it_ran(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        before,
        after,
        trigger,
        own_set,
    ):
        environment = _environment(
            user,
            workspace,
            f"ar-old-run-{trigger}-{own_set}",
            storage,
            body=_sealed_authoring(),
            edit=_built_from(before),
        )
        if own_set:
            # The version before the change has its own credentials, so its runs take
            # their source from the version and not from the environment.
            rotated = _create(
                _a1(environment),
                environment,
                secret_values={"OPENAI_API_KEY": "val-openai-new"},
            )
            assert _preflight(rotated).status == "passed"
            settle_validations()
            environment.refresh_from_db()
            assert environment.agent_version_id == rotated.id
        first = _a1(environment)
        old = _run(environment, "old")
        assert old.payload["source"] == before
        HostedHarnessJob.no_workspace_objects.filter(id=old.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        Execution.objects.filter(id=old.test_execution_id).update(
            status=Execution.ExecutionStatus.COMPLETED
        )
        _trials(old, [(_key(NAMES[0]), True)])
        stored = self._stored(old)
        shown = self._shown(auth_client, old)
        assert shown[0]["job"]["source"] == before

        second = _create(first, environment, source=after, trigger=trigger)
        assert _preflight(second).status == "passed"
        settle_validations()

        # The change is real: a new version, now the default, which new runs take.
        environment.refresh_from_db()
        assert environment.agent_version_id == second.id != first.id
        assert second.version_number == first.version_number + 1
        new = _run(environment, "new")
        assert new.agent_version_id == second.id
        assert new.payload["source"] == after

        assert self._stored(old) == stored
        assert self._shown(auth_client, old) == shown
