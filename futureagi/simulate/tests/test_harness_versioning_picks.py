import io
import re
import uuid
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.models import RestrictedError
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Workspace
from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HarnessTaskSplit,
    HostedHarnessJob,
)
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning.read import (
    run_version_labels,
    suite_member_page,
)
from simulate.services.harness_versioning.run_warnings import (
    preview_run,
    run_warnings,
)
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
    execution_manifest_for_job,
    job_pins,
    resolve_run_pins,
)
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_locked_versions import _needs_production
from simulate.tests.test_harness_versioning_api import _versioned
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
    _legacy,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
ONLY_IN_S1 = _key(NAMES[1])


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _environment(user, workspace, key, storage):
    """Backfilled to A1/E1/S1, then edited to S2 (one scenario): A1/E1/S2 are the
    defaults."""
    return _versioned(user, workspace, key, storage)


def _suite(environment, number):
    return HarnessSuiteVersion.no_workspace_objects.get(
        job=environment, version_number=number
    )


def _runtime(agent_version_id):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=agent_version_id
    )


def _ready(environment, agent_version_id, environment_version, suite_version):
    from tfc.utils import storage_client

    runtime = _runtime(agent_version_id)
    object_key = f"harness-bundles/{uuid.uuid4().hex}.tar.gz"
    # A ready bundle's archive is stored; readiness reads it before a run.
    storage_client._client.objects[object_key] = archives.pack_archive({})
    row, _ = HarnessAssembledBundle._base_manager.update_or_create(
        job_id=environment.id,
        assembly_key=assembly.bundle_key(runtime, environment_version, suite_version),
        defaults={
            "organization_id": environment.organization_id,
            "agent_version_id": agent_version_id,
            "environment_version_id": environment_version.id,
            "suite_version_id": suite_version.id,
            "state": HarnessAssembledBundle.State.READY,
            "object_key": object_key,
        },
    )
    return row


def _second_agent(environment, *, preflight_status="passed", side_row=True):
    """A2 of the environment's agent definition, with a side row like A1's."""
    a1 = AgentVersion.no_workspace_objects.get(id=environment.agent_version_id)
    a2 = _agent_version(a1.agent_definition, description="prompt v2")
    if side_row:
        runtime = _runtime(a1.id)
        runtime.pk = None
        runtime.id = uuid.uuid4()
        runtime.agent_version = a2
        runtime.hash = "sha256:" + "2" * 64
        runtime.prompt_hash = "sha256:" + "3" * 64
        runtime.preflight_status = preflight_status
        runtime.parent = None
        runtime.save()
    return a2


def _older_environment(environment, built_with):
    """E1 recorded as built with ``built_with`` once an edit made E2 the default, and
    cached with the default agent and suite."""
    e1 = environment.environment_version
    record_authoring(
        environment,
        _authoring(names=NAMES[:1], contract={"agent": "other", "tools": []}),
        origin="authoring",
    )
    environment.refresh_from_db()
    HarnessEnvironmentVersion._base_manager.filter(id=e1.id).update(
        agent_version=built_with
    )
    e1.refresh_from_db()
    _ready(environment, environment.agent_version_id, e1, environment.suite_version)
    return e1


def _create(environment, picks=None, keys=None, key="r", **kwargs):
    run, created = create_selected_harness_run(
        environment,
        scenario_keys=keys or [_key(NAMES[0])],
        trials=1,
        idempotency_key=key,
        picks=picks,
        **kwargs,
    )
    assert created
    run.refresh_from_db()
    return run


def _refusal(environment, picks, keys=None):
    with pytest.raises(HostedHarnessError) as caught:
        create_selected_harness_run(
            environment,
            scenario_keys=keys or [_key(NAMES[0])],
            trials=1,
            idempotency_key="refused",
            picks=picks,
        )
    assert caught.value.status_code == 422
    return caught.value


def _refused(environment, picks, keys=None):
    return _refusal(environment, picks, keys).code


def _writes(queries):
    return [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


def _mark(row, state):
    HarnessAssembledBundle._base_manager.filter(id=row.id).update(state=state)


def _pins(job):
    return (job.agent_version_id, job.environment_version_id, job.suite_version_id)


def _proved(environment, suite=None, keys=()):
    """A validation of the pair (the defaults, or ``suite`` on them) that proved ``keys``,
    so a run sends those cases."""
    from simulate.tests.harness_validation import prove_pair

    prove_pair(environment, environment.environment_version, suite, keys=list(keys))


TRAIN = [_key(NAMES[0])]
TEST = [_key(name) for name in NAMES[1:]]


def _lock(environment, label, *, locked=True):
    """A locked version of the environment's default pair, as a lock writes it: with
    its roster, the default suite's scenarios of TRAIN in train and the others in
    test."""
    now = timezone.now()
    locked_version = HarnessLockedVersion.no_workspace_objects.create(
        environment=environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        label=label,
        locked_at=now,
        unlocked_at=None if locked else now,
        train_count=len(TRAIN),
        test_count=len(TEST),
    )
    HarnessLockedVersionMember.no_workspace_objects.bulk_create(
        [
            HarnessLockedVersionMember(
                locked_version=locked_version,
                scenario_id=scenario_id,
                split="train" if scenario_key in TRAIN else "test",
            )
            for scenario_id, scenario_key in HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=environment.suite_version_id
            ).values_list("scenario_id", "scenario_key")
        ]
    )
    return locked_version


def _unlock(locked_version):
    HarnessLockedVersion.no_workspace_objects.filter(id=locked_version.id).update(
        unlocked_at=timezone.now()
    )


def _locked(user, workspace, key, storage, *, locked=True):
    """Every scenario of NAMES in the default suite and scorable, and the default pair
    locked as 2026.11.1: the first scenario in train, the others in test."""
    environment = _environment(user, workspace, key, storage)
    # A rebuild, not a user edit: the base environment already retired a key
    # NAMES reuses, which only a user origin refuses.
    record_authoring(environment, _authoring(names=NAMES), origin="authoring")
    environment.refresh_from_db()
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).order_by("number")
    )
    assert [member.scenario_key for member in members] == [*TRAIN, *TEST]
    for member in members:
        HarnessSuiteMember.no_workspace_objects.filter(id=member.id).update(
            content={**(member.content or {}), "sub_goals": [{"name": "refunded"}]}
        )
    locked_version = _lock(environment, "2026.11.1", locked=locked)
    HarnessTaskSplit.no_workspace_objects.bulk_create(
        [
            HarnessTaskSplit(
                scenario_id=member.scenario_id,
                split="train" if index == 0 else "test",
                first_locked_version=locked_version,
            )
            for index, member in enumerate(members)
        ]
    )
    return environment, locked_version


def _split_run(environment, split, keys=(), key="split", **kwargs):
    run, created = create_selected_harness_run(
        environment,
        scenario_keys=list(keys),
        trials=1,
        idempotency_key=key,
        split=split,
        **kwargs,
    )
    run.refresh_from_db()
    return run, created


def _split_refusal(environment, split, keys=()):
    with pytest.raises(HostedHarnessError) as caught:
        _split_run(environment, split, keys, key="refused")
    assert caught.value.status_code == 422
    return caught.value


def _rerun_saved(user, workspace, source, settings):
    from simulate.services.harness_provider import HostedHarnessProvider

    HostedHarnessJob.no_workspace_objects.filter(id=source.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        result = HostedHarnessProvider().rerun_saved(
            str(source.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={},
        )
    return HostedHarnessJob.no_workspace_objects.get(id=result["job"]["job_id"])


def _post_run(auth_client, environment, body, key="api", path=None):
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        return auth_client.post(
            path or f"{BASE}/{environment.id}/run/",
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )


class TestNoPicks:
    def test_empty_picks_create_the_run_exactly_as_none(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-none", storage)

        before = _create(environment, None, key="a")
        after = _create(environment, VersionPicks(), key="b")

        assert _pins(after) == _pins(before) == _pins(environment)
        assert after.assembled_bundle_id == before.assembled_bundle_id
        for name in ("version_pins", "assembly", "scenario_edits"):
            assert after.payload["metadata"].get(name) == before.payload[
                "metadata"
            ].get(name)
        assert after.payload["agent"] == before.payload["agent"]
        assert after.payload["metadata"]["assembly"]["defaults"] is True

    def test_picking_the_defaults_is_the_same_as_no_picks(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-default", storage)

        run = _create(
            environment,
            VersionPicks(*_pins(environment)),
        )

        assert _pins(run) == _pins(environment)
        assert run.payload["metadata"]["assembly"]["defaults"] is True

    def test_the_202_adds_versions_and_warnings_only(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-202", storage)
        _proved(environment, keys=[_key(NAMES[0])])

        response = _post_run(
            auth_client, environment, {"scenario_ids": [_key(NAMES[0])], "trials": 1}
        )

        assert response.status_code == 202, response.content
        body = response.json()
        assert set(body) == {
            "environment_id",
            "job_id",
            "run_id",
            "run_test_id",
            "test_execution_id",
            "scenario_count",
            "trials",
            "total_calls",
            "state",
            "stage",
            "versions",
            "warnings",
            "selection",
            "max_credits",
        }
        assert body["versions"] == {
            "agent": {"id": str(environment.agent_version_id), "label": "v1"},
            "environment": {
                "id": str(environment.environment_version_id),
                "label": "v1",
            },
            "suite": {"id": str(environment.suite_version_id), "label": "v2"},
            "split": None,
            "locked_version": None,
        }
        # Its only case is proved, so nothing is warned about the suite.
        assert body["warnings"] == []

    def test_with_versioning_off_the_202_has_no_versions(
        self, auth_client, user, workspace, storage, settings
    ):
        environment = _environment(user, workspace, "pk-202-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        response = _post_run(
            auth_client, environment, {"scenario_ids": [_key(NAMES[0])], "trials": 1}
        )

        assert response.status_code == 202, response.content
        assert response.json()["versions"] == {
            "agent": None,
            "environment": None,
            "suite": None,
            "split": None,
            "locked_version": None,
        }
        assert response.json()["warnings"] == []

    def test_the_legacy_runs_endpoint_still_runs_without_picks(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-legacy", storage)

        response = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1},
            path=f"/simulate/api/harness-jobs/{environment.id}/runs/",
        )

        assert response.status_code == 202, response.content
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job_id"])
        assert _pins(run) == _pins(environment)


class TestNotPickable:
    def test_any_pick_with_versioning_off(self, user, workspace, storage, settings):
        environment = _environment(user, workspace, "pk-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        code = _refused(
            environment, VersionPicks(suite_version_id=_suite(environment, 1).id)
        )

        assert code == "version_not_pickable"

    def test_any_pick_on_an_unversioned_environment(self, user, workspace, storage):
        environment = _legacy(user, workspace, "pk-unversioned", storage)

        code = _refused(environment, VersionPicks(suite_version_id=uuid.uuid4()))

        assert code == "version_not_pickable"

    def test_another_environments_version(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-foreign-e", storage)
        other = _environment(user, workspace, "pk-foreign-e2", storage)

        for picks in (
            VersionPicks(environment_version_id=other.environment_version_id),
            VersionPicks(suite_version_id=_suite(other, 1).id),
            VersionPicks(suite_version_id=uuid.uuid4()),
        ):
            assert _refused(environment, picks) == "version_not_pickable"

    @pytest.mark.parametrize("state", ["draft", "discarded", "deleted"])
    def test_a_suite_that_is_not_active(self, user, workspace, storage, state):
        environment = _environment(user, workspace, f"pk-s-{state}", storage)
        s1 = _suite(environment, 1)
        change = {"deleted": True} if state == "deleted" else {"status": state}
        HarnessSuiteVersion._base_manager.filter(id=s1.id).update(**change)

        code = _refused(environment, VersionPicks(suite_version_id=s1.id))

        assert code == "version_not_pickable"

    def test_an_agent_of_another_definition(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-a-def", storage)
        stray = _agent_version(_definition(user, workspace, name="Neighbour"))

        code = _refused(environment, VersionPicks(agent_version_id=stray.id))

        assert code == "version_not_pickable"

    def test_a_soft_deleted_agent(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-a-gone", storage)
        a2 = _second_agent(environment)
        AgentVersion.all_objects.filter(id=a2.id).update(deleted=True)

        code = _refused(environment, VersionPicks(agent_version_id=a2.id))

        assert code == "version_not_pickable"

    @pytest.mark.parametrize("status", ["pending", "failed", "discarded"])
    def test_an_agent_whose_preflight_has_not_passed(
        self, user, workspace, storage, status
    ):
        environment = _environment(user, workspace, f"pk-a-{status}", storage)
        a2 = _second_agent(environment, preflight_status=status)

        code = _refused(environment, VersionPicks(agent_version_id=a2.id))

        assert code == "version_not_pickable"

    def test_another_agent_version_with_a_bundle_is_picked(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-a-other", storage)
        a2 = _second_agent(environment)
        _ready(
            environment,
            a2.id,
            environment.environment_version,
            environment.suite_version,
        )

        pins = resolve_run_pins(environment, picks=VersionPicks(agent_version_id=a2.id))
        run = _create(environment, VersionPicks(agent_version_id=a2.id))

        assert (pins.agent_version.id, pins.cached) == (a2.id, True)
        assert run.agent_version_id == a2.id
        assert run.test_execution.agent_version_id == a2.id

    @pytest.mark.parametrize("side_row", [False, True])
    def test_an_older_agent_version_without_its_own_set_is_not_pickable(
        self, user, workspace, storage, settings, side_row
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, f"pk-a-old-{side_row}", storage)
        a2 = _second_agent(environment, preflight_status="legacy", side_row=side_row)

        refusal = _refusal(environment, VersionPicks(agent_version_id=a2.id))

        assert (refusal.code, refusal.message, refusal.details) == (
            "version_not_pickable",
            "This older agent version can't be run on its own",
            {"piece": "agent"},
        )

    def test_every_refused_agent_pick_reads_the_same(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-a-same", storage)
        stray = _agent_version(_definition(user, workspace, name="Neighbour"))
        a2 = _second_agent(environment, preflight_status="failed")

        refusals = [
            _refusal(environment, VersionPicks(agent_version_id=agent_id)).as_dict()
            for agent_id in (stray.id, a2.id, uuid.uuid4())
        ]

        assert (
            refusals
            == [
                {
                    "error": "version_not_pickable",
                    "message": "This agent version can't be picked for this environment",
                    "retryable": False,
                    "piece": "agent",
                }
            ]
            * 3
        )

    def test_the_refusal_names_the_piece(
        self, auth_client, user, workspace, storage, settings
    ):
        environment = _environment(user, workspace, "pk-piece", storage)

        response = _post_run(
            auth_client,
            environment,
            {
                "scenario_ids": [_key(NAMES[0])],
                "trials": 1,
                "suite_version_id": str(uuid.uuid4()),
            },
        )
        not_runnable = _refusal(
            environment,
            VersionPicks(suite_version_id=_suite(environment, 1).id),
            [ONLY_IN_S1],
        )
        settings.HARNESS_VERSIONING_ENABLED = False
        whole = _refusal(
            environment, VersionPicks(suite_version_id=_suite(environment, 1).id)
        )

        assert response.status_code == 422
        assert response.json() == {
            "error": "version_not_pickable",
            "message": "This suite version can't be picked for this environment",
            "retryable": False,
            "piece": "suite",
        }
        assert set(not_runnable.as_dict()) == {"error", "message", "retryable"}
        assert whole.as_dict() == {
            "error": "version_not_pickable",
            "message": "Versions can't be picked for this environment",
            "retryable": False,
            "piece": None,
        }

    def test_nothing_is_written_when_a_pick_is_refused(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-no-write", storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).count()
        bundles = HarnessAssembledBundle._base_manager.count()

        _refused(environment, VersionPicks(suite_version_id=_suite(environment, 1).id))

        assert (
            HostedHarnessJob.no_workspace_objects.filter(
                environment=environment
            ).count()
            == runs
        )
        assert HarnessAssembledBundle._base_manager.count() == bundles


class TestPickedRun:
    def test_a_cached_older_suite_runs_with_its_own_scenarios(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-s1", storage)
        s1 = _suite(environment, 1)
        row = _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )

        run = _create(environment, VersionPicks(suite_version_id=s1.id), [ONLY_IN_S1])

        assert _pins(run) == (
            environment.agent_version_id,
            environment.environment_version_id,
            s1.id,
        )
        assert run.assembled_bundle_id == row.id
        metadata = run.payload["metadata"]
        assert metadata["version_pins"]["suite_version_id"] == str(s1.id)
        assert metadata["version_pins"]["suite_hash"] == s1.hash
        assert metadata["assembly"]["cached"] is True
        assert metadata["assembly"]["defaults"] is False
        assert metadata["selected_scenario_keys"] == [ONLY_IN_S1]
        assert [entry["scenario_key"] for entry in execution_manifest_for_job(run)] == [
            ONLY_IN_S1
        ]

    def test_the_defaults_suite_does_not_have_the_older_scenario(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-s2", storage)

        with pytest.raises(HostedHarnessError) as caught:
            _create(environment, None, [ONLY_IN_S1])

        assert caught.value.code == "scenario_selection_unknown"
        assert caught.value.message == (
            f"{ONLY_IN_S1} is not in this environment's current scenarios; select"
            " from those it has now"
        )

    def test_a_key_outside_the_picked_suite_names_that_suite(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-s1-unknown", storage)
        s1 = _suite(environment, 1)
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )

        with pytest.raises(HostedHarnessError) as caught:
            _create(environment, VersionPicks(suite_version_id=s1.id), ["nowhere"])

        assert caught.value.code == "scenario_selection_unknown"
        assert caught.value.message == (
            "nowhere is not in scenario version v1; select from the scenarios that"
            " version has"
        )

    def test_a_cached_older_environment_runs_with_its_own_outputs(
        self, user, workspace, storage
    ):
        from simulate.services.hosted_harness_conversation import (
            _CHECKPOINT_STAGE_KINDS,
        )

        environment = _environment(user, workspace, "pk-e1", storage)
        e1 = environment.environment_version
        record_authoring(
            environment,
            _authoring(names=NAMES[:1], contract={"agent": "other", "tools": []}),
            origin="authoring",
        )
        environment.refresh_from_db()
        assert environment.environment_version_id != e1.id
        _ready(environment, environment.agent_version_id, e1, environment.suite_version)

        run = _create(environment, VersionPicks(environment_version_id=e1.id))

        assert _pins(run) == (
            environment.agent_version_id,
            e1.id,
            environment.suite_version_id,
        )
        metadata = run.payload["metadata"]
        assert metadata["version_pins"]["environment_hash"] == e1.hash
        assert metadata["assembly"]["defaults"] is False
        pinned = [
            output
            for output in (e1.documents or {}).get("stage_outputs") or []
            if output.get("kind") in _CHECKPOINT_STAGE_KINDS
        ]
        assert pinned
        for output in pinned:
            assert output in run.stage_outputs

    def test_picking_the_current_agent_pins_it(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-a1", storage)
        s1 = _suite(environment, 1)
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )

        run = _create(
            environment,
            VersionPicks(
                agent_version_id=environment.agent_version_id, suite_version_id=s1.id
            ),
            [ONLY_IN_S1],
        )

        assert _pins(run) == (
            environment.agent_version_id,
            environment.environment_version_id,
            s1.id,
        )
        assert run.test_execution.agent_version_id == environment.agent_version_id
        assert run.payload["metadata"]["version_pins"]["agent_hash"] == (
            _runtime(environment.agent_version_id).hash
        )

    def test_an_uncached_pick_is_refused_while_building_is_off(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-miss-off", storage)

        refusal = _refusal(
            environment,
            VersionPicks(suite_version_id=_suite(environment, 1).id),
            [ONLY_IN_S1],
        )

        assert refusal.code == "version_not_runnable"
        assert refusal.message == (
            "These versions haven't been run together yet and building them is"
            " turned off"
        )

    def test_a_pick_of_an_agent_never_assembled_is_refused_as_such(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-miss-noside", storage)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).delete()

        refusal = _refusal(
            environment,
            VersionPicks(suite_version_id=_suite(environment, 1).id),
            [ONLY_IN_S1],
        )

        assert refusal.code == "version_not_runnable"
        assert refusal.message == "These versions can't be run together yet"

    def test_an_uncached_pick_is_built_when_building_is_on(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-miss-on", storage)
        s1 = _suite(environment, 1)
        _proved(environment, s1, [ONLY_IN_S1])

        run = _create(environment, VersionPicks(suite_version_id=s1.id), [ONLY_IN_S1])

        assert run.suite_version_id == s1.id
        assert run.payload["metadata"]["assembly"]["cached"] is False
        row = HarnessAssembledBundle.no_workspace_objects.get(
            id=run.assembled_bundle_id
        )
        assert row.state == "pending"

    def test_the_202_names_the_picked_versions_and_the_miss(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-miss-202", storage)
        s1 = _suite(environment, 1)
        _proved(environment, s1, [ONLY_IN_S1])

        response = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [ONLY_IN_S1], "trials": 1, "suite_version_id": str(s1.id)},
        )

        assert response.status_code == 202, response.content
        body = response.json()
        assert body["versions"]["suite"] == {"id": str(s1.id), "label": "v1"}
        assert [one["code"] for one in body["warnings"]] == [
            "suite_partly_proved",
            "bundle_cache_miss",
        ]

    def test_a_refused_pick_is_a_422_from_the_run_endpoint(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-422", storage)

        response = _post_run(
            auth_client,
            environment,
            {
                "scenario_ids": [ONLY_IN_S1],
                "trials": 1,
                "suite_version_id": str(_suite(environment, 1).id),
            },
        )

        assert response.status_code == 422
        assert response.json()["error"] == "version_not_runnable"

    def test_picks_win_over_a_reruns_pins(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-rerun", storage)
        source = _create(environment, None, key="source")
        s1 = _suite(environment, 1)
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )

        run = _create(
            environment,
            VersionPicks(suite_version_id=s1.id),
            [ONLY_IN_S1],
            key="rerun",
            rerun_of=source,
        )

        assert _pins(run) == (
            source.agent_version_id,
            source.environment_version_id,
            s1.id,
        )
        assert run.payload["metadata"]["rerun_of"] == str(source.id)

    def test_a_pick_on_a_rerun_of_a_picked_run_keeps_its_other_pins(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-rerun-kept", storage)
        a1 = AgentVersion.no_workspace_objects.get(id=environment.agent_version_id)
        s1 = _suite(environment, 1)
        _ready(environment, a1.id, environment.environment_version, s1)
        source = _create(
            environment, VersionPicks(suite_version_id=s1.id), key="source"
        )
        payload = dict(source.payload)
        payload["agent"] = {**payload["agent"], "marker": "the source's agent"}
        HostedHarnessJob.no_workspace_objects.filter(id=source.id).update(
            payload=payload
        )
        source.refresh_from_db()
        # E2 becomes the default, so the source's E1 and S1 are both off the defaults.
        e1 = _older_environment(environment, a1)
        assert environment.environment_version_id != e1.id

        run = _create(
            environment,
            VersionPicks(suite_version_id=environment.suite_version_id),
            key="rerun",
            rerun_of=source,
        )

        assert _pins(run) == (a1.id, e1.id, environment.suite_version_id)
        assert run.payload["metadata"]["rerun_of"] == str(source.id)
        # The same agent as the source, so its agent config is carried over.
        assert run.payload["agent"] == source.payload["agent"]
        assert run.payload["agent"] != environment.payload["agent"]

    def test_the_202_warns_of_an_agent_the_environment_was_not_built_with(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-202-differs", storage)
        e1 = _older_environment(environment, _second_agent(environment))

        response = _post_run(
            auth_client,
            environment,
            {
                "scenario_ids": [_key(NAMES[0])],
                "trials": 1,
                "environment_version_id": str(e1.id),
            },
        )

        assert response.status_code == 202, response.content
        assert {
            "code": "agent_differs",
            "message": (
                "Agent v1 differs from the agent that environment v1 was built with"
            ),
            "piece": "agent",
        } in response.json()["warnings"]


class TestIdempotentRepeat:
    def test_the_same_pins_return_the_run_and_write_nothing(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-idem-same", storage)
        _proved(environment, _suite(environment, 1), [ONLY_IN_S1])
        picks = VersionPicks(suite_version_id=_suite(environment, 1).id)
        run = _create(environment, picks, [ONLY_IN_S1], key="same")
        row = HarnessAssembledBundle._base_manager.get(id=run.assembled_bundle_id)
        _mark(row, "failed")

        with CaptureQueriesContext(connection) as queries:
            again, created = create_selected_harness_run(
                environment,
                scenario_keys=[ONLY_IN_S1],
                trials=1,
                idempotency_key="same",
                picks=picks,
            )

        assert created is False
        assert again.id == run.id
        assert _writes(queries) == []
        row.refresh_from_db()
        assert row.state == "failed"

    @pytest.mark.parametrize("deleted_before", [False, True])
    def test_a_soft_deleted_agent_pin_still_replays(
        self, user, workspace, storage, deleted_before
    ):
        environment = _environment(user, workspace, "pk-idem-deleted", storage)

        def delete_agent():
            AgentVersion._base_manager.filter(id=environment.agent_version_id).update(
                deleted=True
            )

        if deleted_before:
            delete_agent()
        run = _create(environment, None, key="same")
        if not deleted_before:
            delete_agent()

        again, created = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="same",
        )

        assert created is False
        assert again.id == run.id

    def test_the_same_key_for_other_scenarios_is_still_a_conflict(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-idem-keys", storage)
        _create(environment, None, key="same")

        with pytest.raises(HostedHarnessError) as caught:
            create_selected_harness_run(
                environment,
                scenario_keys=[_key(NAMES[0])],
                trials=2,
                idempotency_key="same",
            )

        assert caught.value.code == "idempotency_conflict"
        assert caught.value.status_code == 409

    def test_the_same_key_for_other_pins_is_refused_without_writing(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-idem-other", storage)
        _proved(environment, keys=[_key(NAMES[0])])
        body = {"scenario_ids": [_key(NAMES[0])], "trials": 1}
        first = _post_run(auth_client, environment, body, key="same")
        assert first.status_code == 202, first.content
        runs = HostedHarnessJob.no_workspace_objects.count()
        bundles = HarnessAssembledBundle._base_manager.count()

        with CaptureQueriesContext(connection) as queries:
            response = _post_run(
                auth_client,
                environment,
                {**body, "suite_version_id": str(_suite(environment, 1).id)},
                key="same",
            )

        assert response.status_code == 409
        assert response.json() == {
            "error": "idempotency_key_reused",
            "message": "This idempotency key was used for a different request; use a fresh key.",
            "retryable": False,
        }
        assert HostedHarnessJob.no_workspace_objects.count() == runs
        assert HarnessAssembledBundle._base_manager.count() == bundles
        assert not [sql for sql in _writes(queries) if "harness" in sql.lower()]

    def test_a_repeated_202_reads_as_the_run_recorded_it(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-idem-202", storage)
        s1 = _suite(environment, 1)
        _proved(environment, s1, [ONLY_IN_S1])
        body = {
            "scenario_ids": [ONLY_IN_S1],
            "trials": 1,
            "suite_version_id": str(s1.id),
        }
        first = _post_run(auth_client, environment, body, key="same")
        assert first.status_code == 202, first.content
        run = HostedHarnessJob.no_workspace_objects.get(id=first.json()["job_id"])
        # The run prepared its bundle, and S1 has since become the default suite.
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            suite_version=s1
        )
        environment.refresh_from_db()

        again = _post_run(auth_client, environment, body, key="same")

        assert again.status_code == 202, again.content
        assert again.json()["job_id"] == str(run.id)
        assert again.json()["warnings"] == first.json()["warnings"]
        assert first.json()["warnings"][-1]["code"] == "bundle_cache_miss"
        assert job_pins(environment, run).defaults is False


class TestWarnings:
    def _warnings(self, environment, picks=None):
        return run_warnings(environment, resolve_run_pins(environment, picks=picks))

    def test_a_proved_default_pair_has_no_warnings(self, user, workspace, storage):
        from simulate.tests.harness_validation import prove_pair

        environment = _environment(user, workspace, "pk-w-none", storage)
        prove_pair(environment)

        assert self._warnings(environment) == []

    def test_an_unproved_suite(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-w-unproved", storage)
        HarnessSuiteValidation.no_workspace_objects.create(
            suite_version=environment.suite_version,
            environment_version=environment.environment_version,
            status="partial",
            proved_at=timezone.now(),
        )

        assert self._warnings(environment) == [
            {
                "code": "suite_unproved",
                "message": "Suite v2 hasn't been proved against environment v1",
                "piece": "suite",
            }
        ]

    def test_a_partly_proved_suite_says_how_each_case_stands(
        self, user, workspace, storage
    ):
        from simulate.models import HarnessSuiteMember

        environment = _environment(user, workspace, "pk-w-partly", storage)
        keys = sorted(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=environment.suite_version
            ).values_list("scenario_key", flat=True)
        )
        kept = {
            "format": 2,
            "proved": False,
            "kept_as_written": True,
            "blocked_reason": "solution_assumed",
        }
        HarnessSuiteValidation.no_workspace_objects.create(
            suite_version=environment.suite_version,
            environment_version=environment.environment_version,
            status="partial",
            proved_at=timezone.now(),
            proofs={keys[0]: kept},
        )

        assert self._warnings(environment) == [
            {
                "code": "suite_partly_proved",
                "message": "Suite v2 on environment v1: 0 proved, 1 kept as written,"
                f" {len(keys) - 1} not proved",
                "piece": "suite",
            }
        ]

    def test_the_checks_a_run_will_not_measure_are_named_before_it_starts(
        self, user, workspace, storage
    ):
        from simulate.models import HarnessSuiteMember

        environment = _environment(user, workspace, "pk-w-unmeasured", storage)
        keys = sorted(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=environment.suite_version
            ).values_list("scenario_key", flat=True)
        )
        # The agent runs `post_reply` itself, so validation could only assume it and excused both checks.
        kept = {
            "format": 2,
            "proved": False,
            "kept_as_written": True,
            "blocked_reason": "solution_assumed",
            "assumed": ["post_reply"],
            "excused": ["reply_posted", "thread_holds_reply"],
            "evidence": {
                "reply_posted": ["tool_calls"],
                "thread_holds_reply": ["world_state"],
            },
        }
        validation = HarnessSuiteValidation.no_workspace_objects.create(
            suite_version=environment.suite_version,
            environment_version=environment.environment_version,
            status="partial",
            proved_at=timezone.now(),
            proofs={keys[0]: kept},
        )

        (warning,) = [
            one
            for one in self._warnings(environment)
            if one["code"] == "checks_not_measured"
        ]

        # Only the check the run cannot grade is named, with the tool that left it unconfirmed and its scenario.
        assert warning["piece"] == "suite"
        assert warning["scenario_keys"] == [keys[0]]
        assert "thread_holds_reply" in warning["message"]
        assert "post_reply" in warning["message"]
        assert "reply_posted" not in warning["message"]

        # Once every excused check reads the agent's calls alone, the run grades them all: nothing to warn about.
        kept["evidence"]["thread_holds_reply"] = ["tool_calls"]
        validation.proofs = {keys[0]: kept}
        validation.save(update_fields=["proofs"])

        assert "checks_not_measured" not in {
            one["code"] for one in self._warnings(environment)
        }

    def test_checks_not_measured_warns_when_calls_are_not_seen(
        self, user, workspace, storage, monkeypatch
    ):
        from simulate.models import HarnessSuiteMember
        from simulate.services import harness_scenario_lifecycle

        environment = _environment(user, workspace, "pk-w-calls-unseen", storage)
        keys = sorted(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=environment.suite_version
            ).values_list("scenario_key", flat=True)
        )
        kept = {
            "format": 2,
            "proved": False,
            "kept_as_written": True,
            "blocked_reason": "solution_assumed",
            "assumed": ["post_reply"],
            "excused": ["reply_posted", "thread_holds_reply"],
            "evidence": {
                "reply_posted": ["tool_calls"],
                "thread_holds_reply": ["world_state"],
            },
        }
        HarnessSuiteValidation.no_workspace_objects.create(
            suite_version=environment.suite_version,
            environment_version=environment.environment_version,
            status="partial",
            proved_at=timezone.now(),
            proofs={keys[0]: kept},
        )

        # The pair's readiness reads the agent's tool calls as not shared with the run.
        monkeypatch.setattr(
            harness_scenario_lifecycle, "uncaptured", lambda *a, **k: {"tool_calls"}
        )
        (warning,) = [
            one
            for one in self._warnings(environment)
            if one["code"] == "checks_not_measured"
        ]
        assert warning["scenario_keys"] == [keys[0]]
        # The check no call can verify is promised unmeasured first; the one a call's own tool calls score follows.
        message = warning["message"]
        assert 0 <= message.index("thread_holds_reply") < message.index("reply_posted")

    def test_a_version_without_a_number_is_never_named_none(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-w-unnumbered", storage)
        pins = resolve_run_pins(environment)
        pins.suite_version.version_number = None

        assert {
            "code": "suite_unproved",
            "message": "Suite an unnumbered version hasn't been proved against"
            " environment v1",
            "piece": "suite",
        } in run_warnings(environment, pins)

    def test_an_agent_other_than_the_environment_was_built_with(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-w-differs", storage)
        e1 = _older_environment(environment, _second_agent(environment))

        warnings = self._warnings(
            environment, VersionPicks(environment_version_id=e1.id)
        )

        assert {
            "code": "agent_differs",
            "message": (
                "Agent v1 differs from the agent that environment v1 was built with"
            ),
            "piece": "agent",
        } in warnings

    def test_no_differs_when_the_environment_names_no_agent(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-w-no-agent", storage)
        HarnessEnvironmentVersion._base_manager.filter(
            id=environment.environment_version_id
        ).update(agent_version=None)

        warnings = self._warnings(environment)

        assert "agent_differs" not in [one["code"] for one in warnings]

    def test_a_failed_cache_row_of_the_defaults_takes_todays_path(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-w-failed-default", storage)
        row = _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            environment.suite_version,
        )
        _mark(row, "failed")

        codes = [one["code"] for one in self._warnings(environment)]

        assert "bundle_cache_failed" not in codes
        assert "bundle_cache_miss" not in codes

    def test_a_failed_cache_row(self, user, workspace, storage, settings):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-w-failed", storage)
        s1 = _suite(environment, 1)
        row = _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )
        _mark(row, "failed")

        warnings = self._warnings(environment, VersionPicks(suite_version_id=s1.id))

        assert warnings[-1] == {
            "code": "bundle_cache_failed",
            "message": "The last preparation of this combination failed and will be"
            " retried",
            "piece": None,
        }

    def test_a_miss_the_run_will_prepare(self, user, workspace, storage, settings):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-w-miss", storage)

        warnings = self._warnings(
            environment, VersionPicks(suite_version_id=_suite(environment, 1).id)
        )

        assert warnings[-1] == {
            "code": "bundle_cache_miss",
            "message": "The first run of this combination prepares it, which takes"
            " several minutes",
            "piece": None,
        }

    def test_a_miss_of_the_defaults_takes_todays_path_without_a_warning(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-w-default-miss", storage)
        HarnessAssembledBundle._base_manager.filter(job=environment).delete()

        codes = [one["code"] for one in self._warnings(environment)]

        assert "bundle_cache_miss" not in codes

    def test_versioning_off_has_no_warnings(self, user, workspace, storage, settings):
        environment = _environment(user, workspace, "pk-w-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        plan = preview_run(environment)
        assert {
            key: plan[key]
            for key in (
                "versions",
                "warnings",
                "bundle_cached",
                "blocked_tools",
                "runnable",
                "blocked_code",
                "held_back",
                "cost",
            )
        } == {
            "versions": {
                "agent": None,
                "environment": None,
                "suite": None,
                "split": None,
                "locked_version": None,
            },
            "warnings": [],
            "bundle_cached": None,
            "blocked_tools": [],
            "runnable": True,
            "blocked_code": None,
            "held_back": 0,
            "cost": {
                "available": False,
                "reason": "billing_off",
                "low": None,
                "high": None,
                "per_call_low": None,
                "per_call_high": None,
                "basis_runs": 0,
                "assumptions": [],
                "max_allowed": None,
            },
        }
        assert isinstance(plan["conversations"], int) and plan["conversations"] >= 0
        assert any(line["check"] == "cancel" for line in plan["readiness_lines"])
        assert plan["blockers"] == []


class TestRunPlan:
    def _plan(self, auth_client, environment, **params):
        return auth_client.get(f"{BASE}/{environment.id}/run-plan/", params or None)

    def test_the_defaults(self, auth_client, user, workspace, storage):
        environment = _environment(user, workspace, "pk-plan", storage)
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            environment.suite_version,
        )

        response = self._plan(auth_client, environment)

        assert response.status_code == 200, response.content
        body = response.json()
        assert {
            key: body[key]
            for key in (
                "versions",
                "warnings",
                "bundle_cached",
                "blocked_tools",
                "runnable",
                "blocked_code",
                "held_back",
                "trials",
                "calls",
                "max_executions",
                "cost",
            )
        } == {
            "versions": {
                "agent": {"id": str(environment.agent_version_id), "label": "v1"},
                "environment": {
                    "id": str(environment.environment_version_id),
                    "label": "v1",
                },
                "suite": {"id": str(environment.suite_version_id), "label": "v2"},
                "split": None,
                "locked_version": None,
            },
            "warnings": [
                {
                    "code": "suite_unproved",
                    "message": "Suite v2 hasn't been proved against environment v1",
                    "piece": "suite",
                }
            ],
            "bundle_cached": True,
            "blocked_tools": [],
            "runnable": True,
            "blocked_code": None,
            "held_back": 0,
            "trials": 1,
            "calls": 1,
            "max_executions": 4000,
            "cost": {
                "available": False,
                "reason": "billing_off",
                "low": None,
                "high": None,
                "per_call_low": None,
                "per_call_high": None,
                "basis_runs": 0,
                "assumptions": [],
                "max_allowed": None,
            },
        }
        assert isinstance(body["conversations"], int) and body["conversations"] >= 0
        assert any(line["check"] == "cancel" for line in body["readiness_lines"])
        assert body["blockers"] == []

    def test_run_plan_reports_the_configured_cap(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 321
        environment = _environment(user, workspace, "pk-plan-cap", storage)

        response = self._plan(auth_client, environment)

        assert response.status_code == 200, response.content
        assert response.json()["max_executions"] == 321

    def test_a_pick_writes_nothing(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-plan-pure", storage)
        s1 = _suite(environment, 1)
        bundles = HarnessAssembledBundle._base_manager.count()

        with CaptureQueriesContext(connection) as queries:
            response = self._plan(auth_client, environment, suite_version_id=str(s1.id))

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["versions"]["suite"] == {"id": str(s1.id), "label": "v1"}
        assert body["bundle_cached"] is False
        assert body["warnings"][-1]["code"] == "bundle_cache_miss"
        assert HarnessAssembledBundle._base_manager.count() == bundles
        writes = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert writes == []

    def test_refusals_match_run_create(self, auth_client, user, workspace, storage):
        environment = _environment(user, workspace, "pk-plan-422", storage)

        not_runnable = self._plan(
            auth_client, environment, suite_version_id=str(_suite(environment, 1).id)
        )
        not_pickable = self._plan(
            auth_client, environment, environment_version_id=str(uuid.uuid4())
        )

        assert not_runnable.status_code == 422
        assert not_runnable.json()["error"] == "version_not_runnable"
        assert not_pickable.status_code == 422
        assert not_pickable.json()["error"] == "version_not_pickable"

    def test_versioning_off_answers_the_verdict_and_refuses_a_pick(
        self, auth_client, user, workspace, storage, settings
    ):
        environment = _environment(user, workspace, "pk-plan-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        response = self._plan(auth_client, environment)
        picked = self._plan(
            auth_client, environment, suite_version_id=str(environment.suite_version_id)
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert {
            key: body[key]
            for key in (
                "versions",
                "warnings",
                "bundle_cached",
                "blocked_tools",
                "runnable",
                "blocked_code",
                "held_back",
                "trials",
                "calls",
                "max_executions",
                "cost",
            )
        } == {
            "versions": {
                "agent": None,
                "environment": None,
                "suite": None,
                "split": None,
                "locked_version": None,
            },
            "warnings": [],
            "bundle_cached": None,
            "blocked_tools": [],
            "runnable": True,
            "blocked_code": None,
            "held_back": 0,
            "trials": 1,
            "calls": 1,
            "max_executions": 4000,
            "cost": {
                "available": False,
                "reason": "billing_off",
                "low": None,
                "high": None,
                "per_call_low": None,
                "per_call_high": None,
                "basis_runs": 0,
                "assumptions": [],
                "max_allowed": None,
            },
        }
        assert isinstance(body["conversations"], int) and body["conversations"] >= 0
        assert any(line["check"] == "cancel" for line in body["readiness_lines"])
        assert body["blockers"] == []
        assert picked.status_code == 404
        assert picked.json()["error"] == "versioning_disabled"

    def test_another_workspace_is_not_found(
        self, auth_client, user, workspace, storage
    ):
        other = Workspace.objects.create(
            name="Other",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        environment = _environment(user, workspace, "pk-plan-scope", storage)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            workspace=other
        )

        response = self._plan(auth_client, environment)

        assert response.status_code == 404
        assert response.json() == {"detail": "Environment not found"}

    def test_a_failed_row_of_the_defaults_warns_neither_before_nor_after(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-plan-failed", storage)
        _proved(environment, keys=[_key(NAMES[0])])
        row = _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            environment.suite_version,
        )
        _mark(row, "failed")

        plan = self._plan(auth_client, environment).json()
        response = _post_run(
            auth_client, environment, {"scenario_ids": [_key(NAMES[0])], "trials": 1}
        )

        assert response.status_code == 202, response.content
        assert plan["warnings"] == []
        assert plan["bundle_cached"] is None
        assert response.json()["warnings"] == plan["warnings"]

    def test_a_failed_row_of_a_pick_warns_the_same_before_and_after_the_run(
        self, auth_client, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "pk-plan-failed-pick", storage)
        s1 = _suite(environment, 1)
        _proved(environment, s1, [ONLY_IN_S1])
        row = _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )
        _mark(row, "failed")
        body = {
            "scenario_ids": [ONLY_IN_S1],
            "trials": 1,
            "suite_version_id": str(s1.id),
        }

        plan = self._plan(auth_client, environment, suite_version_id=str(s1.id)).json()
        response = _post_run(auth_client, environment, body)
        repeated = _post_run(auth_client, environment, body)

        assert response.status_code == 202, response.content
        assert plan["warnings"][-1]["code"] == "bundle_cache_failed"
        assert plan["bundle_cached"] is False
        assert response.json()["warnings"] == plan["warnings"]
        assert repeated.json()["job_id"] == response.json()["job_id"]
        assert repeated.json()["warnings"] == plan["warnings"]
        row.refresh_from_db()
        assert row.state == "pending"

    @pytest.mark.parametrize("certify", [True, False])
    def test_an_uncached_default_run_is_not_assembled(
        self, auth_client, user, workspace, storage, settings, certify
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = certify
        environment = _environment(user, workspace, f"pk-plan-none-{certify}", storage)
        HarnessAssembledBundle._base_manager.filter(job=environment).delete()

        response = self._plan(auth_client, environment)

        assert response.status_code == 200, response.content
        assert response.json()["bundle_cached"] is None

    def test_an_unknown_parameter_is_refused(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-plan-unknown", storage)

        response = self._plan(auth_client, environment, agent="v1")

        assert response.status_code == 400


class TestRunLabels:
    def test_a_run_of_another_agent_is_tagged(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-label", storage)
        e1 = _older_environment(environment, _second_agent(environment))
        default = _create(environment, None, key="default")
        other = _create(
            environment, VersionPicks(environment_version_id=e1.id), key="e1"
        )

        labels = run_version_labels(
            [default.test_execution_id, other.test_execution_id]
        )

        assert labels[str(default.test_execution_id)]["agent_version"] == {
            "id": str(environment.agent_version_id),
            "label": "v1",
            "git_ref": "main",
        }
        assert labels[str(default.test_execution_id)]["agent_differs"] is False
        assert labels[str(other.test_execution_id)]["agent_version"] == {
            "id": str(environment.agent_version_id),
            "label": "v1",
            "git_ref": "main",
        }
        assert labels[str(other.test_execution_id)]["agent_differs"] is True

    def test_both_run_payloads_carry_the_agent_pin(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-label-api", storage)
        e1 = _older_environment(environment, _second_agent(environment))
        run = _create(
            environment,
            VersionPicks(
                agent_version_id=environment.agent_version_id,
                environment_version_id=e1.id,
            ),
            key="a1",
        )
        legacy = _legacy(user, workspace, "pk-label-legacy", storage)
        old = _create(legacy, None, key="old")

        rows = auth_client.get(
            f"/simulate/run-tests/{environment.run_test_id}/executions/"
        ).json()["results"]
        [row] = [one for one in rows if one["id"] == str(run.test_execution_id)]
        header = auth_client.get(
            f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
        ).json()["execution"]
        old_header = auth_client.get(
            f"/simulate/v3/test-executions/{old.test_execution_id}/calls/"
        ).json()["execution"]

        for payload in (row, header):
            assert payload["pinned_agent_version"] == {
                "id": str(environment.agent_version_id),
                "label": "v1",
                "git_ref": "main",
            }
            assert payload["agent_differs"] is True
            assert payload["agent_version"] == "v1"
        assert old_header["pinned_agent_version"] is None
        assert old_header["agent_differs"] is False


class TestSeed:
    def test_a_given_seed_is_stored_on_the_run_and_shown_with_it(
        self, auth_client, user, workspace, storage
    ):
        from simulate.models import HostedHarnessJob

        environment = _environment(user, workspace, "pk-seed", storage)

        seeded = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": 4242},
            key="seed-a",
        )
        plain = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1},
            key="seed-b",
        )
        plain_two = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1},
            key="seed-b2",
        )
        refused = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": -1},
            key="seed-c",
        )

        assert seeded.status_code == 202, seeded.content
        assert plain.status_code == 202, plain.content
        assert plain_two.status_code == 202, plain_two.content
        run = HostedHarnessJob.no_workspace_objects.get(id=seeded.json()["job_id"])
        assert run.seed == 4242
        again = HostedHarnessJob.no_workspace_objects.get(id=plain.json()["job_id"])
        second_plain = HostedHarnessJob.no_workspace_objects.get(
            id=plain_two.json()["job_id"]
        )
        assert again.seed is not None
        assert second_plain.seed is not None
        assert again.seed != environment.seed
        assert second_plain.seed != again.seed
        assert refused.status_code == 400
        from simulate.models import TestExecution
        from simulate.views.run_results_v3 import _execution_payload

        execution = TestExecution.objects.get(id=seeded.json()["test_execution_id"])
        assert _execution_payload(execution, {})["seed"] == "4242"

    def test_a_rerun_from_the_shown_seed_draws_the_runs_own_seed_exactly(
        self, auth_client, user, workspace, storage, monkeypatch
    ):
        """The journey: run without a seed, read the seed the run shows, re-run with it. A drawn seed is up to
        2^63 - 1, past what a JSON number keeps, so it travels as decimal text both ways and is never rounded."""
        from simulate.models import HostedHarnessJob, TestExecution
        from simulate.models.hosted_harness import MAX_SEED
        from simulate.services import hosted_harness as hh
        from simulate.views.run_results_v3 import _execution_payload

        environment = _environment(user, workspace, "pk-seed-rerun", storage)
        monkeypatch.setattr(hh.secrets, "randbits", lambda _bits: 7902065059689103066)

        first = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1},
            key="seed-r1",
        )
        assert first.status_code == 202, first.content
        shown = _execution_payload(
            TestExecution.objects.get(id=first.json()["test_execution_id"]), {}
        )["seed"]
        assert shown == "7902065059689103066"

        rerun = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": shown},
            key="seed-r2",
        )
        too_big = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": str(MAX_SEED + 1)},
            key="seed-r3",
        )

        assert rerun.status_code == 202, rerun.content
        assert (
            HostedHarnessJob.no_workspace_objects.get(id=rerun.json()["job_id"]).seed
            == 7902065059689103066
        )
        assert too_big.status_code == 400

    def test_a_seed_is_taken_as_whole_decimal_text_and_anything_else_is_refused(
        self, auth_client, user, workspace, storage
    ):
        from simulate.models import HostedHarnessJob

        environment = _environment(user, workspace, "pk-seed-text", storage)

        as_text = _post_run(
            auth_client,
            environment,
            {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": "42"},
            key="seed-t",
        )
        refused = [
            _post_run(
                auth_client,
                environment,
                {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": seed},
                key=f"seed-t{index}",
            ).status_code
            for index, seed in enumerate(
                ["4.2", "1e3", "-1", "", "\u00b2", True, "9" * 5000]
            )
        ]

        assert as_text.status_code == 202, as_text.content
        assert (
            HostedHarnessJob.no_workspace_objects.get(id=as_text.json()["job_id"]).seed
            == 42
        )
        assert refused == [400] * 7

    def test_a_request_key_reused_with_another_seed_is_refused(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-seed-key", storage)
        body = {"scenario_ids": [_key(NAMES[0])], "trials": 1, "seed": 7}

        first = _post_run(auth_client, environment, body, key="seed-k")
        again = _post_run(auth_client, environment, body, key="seed-k")
        other = _post_run(auth_client, environment, {**body, "seed": 8}, key="seed-k")

        assert first.status_code == 202, first.content
        assert again.json()["job_id"] == first.json()["job_id"]
        assert (other.status_code, other.json()["error"]) == (
            409,
            "idempotency_conflict",
        )


class TestProductionOnly:
    """A tool reaching a system the environment has no copy of is blocked in a controlled test: a run whose every
    selected scenario needs it is refused, naming the tool and the fix; one where only some do starts."""

    def _blocked(self, user, workspace, storage, key):
        environment = _environment(user, workspace, key, storage)
        s1 = _suite(environment, 1)
        _ready(
            environment,
            environment.agent_version_id,
            environment.environment_version,
            s1,
        )
        version = environment.environment_version
        version.documents = {
            **(version.documents or {}),
            "contract": {
                "dependencies": [
                    {
                        "name": "payments",
                        "kind": "service",
                        "engine": "http",
                        "reached": {"dsn_env": "PAYMENTS_API_URL"},
                        "used_by": ["issue_refund"],
                    }
                ],
            },
        }
        HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
            documents=version.documents
        )
        # Scenarios are the suite version's.
        HarnessSuiteVersion._base_manager.filter(id=s1.id).update(
            documents={
                **(s1.documents or {}),
                "scenarios": [
                    {"name": NAMES[0], "solution": [{"tool": "issue_refund"}]},
                    {"name": NAMES[1], "solution": [{"tool": "lookup_ride"}]},
                ],
            }
        )
        s1.refresh_from_db()
        from simulate.tests.harness_validation import prove_pair

        # Its cases are validated, so only the production-only tool holds them.
        prove_pair(environment, environment.environment_version, s1)
        return environment, s1

    def test_a_run_every_scenario_of_which_needs_it_is_refused_naming_the_tool(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-prod-all")

        response = _post_run(
            auth_client,
            environment,
            {
                "scenario_ids": [_key(NAMES[0])],
                "trials": 1,
                "suite_version_id": str(s1.id),
            },
        )

        assert response.status_code == 409, response.content
        body = response.json()
        # Readiness holds back every case needing the production-only tool, naming it and the fix.
        assert body["error"] == "all_cases_blocked"
        assert body["selection"]["held_back"]["by"] == {"tool_routing": 1}
        assert "issue_refund" in body["message"]
        assert "serve it from the agent's tools service or remove it" in body["message"]
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).exists()

    def test_a_run_where_only_some_scenarios_need_it_starts(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-prod-some")

        response = _post_run(
            auth_client,
            environment,
            {
                "scenario_ids": [_key(NAMES[0]), ONLY_IN_S1],
                "trials": 1,
                "suite_version_id": str(s1.id),
            },
        )

        assert response.status_code == 202, response.content

    def test_the_plan_lists_the_blocked_tool_and_the_scenarios_that_need_it(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-prod-plan")

        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/", {"suite_version_id": str(s1.id)}
        )

        assert response.status_code == 200, response.content
        assert response.json()["blocked_tools"] == [
            {
                "tool": "issue_refund",
                "scenarios": [{"key": _key(NAMES[0]), "name": NAMES[0]}],
            }
        ]


class TestRunPlanVerdict:
    """The plan says, for the scenarios a run would select, which blocked tools they meet, whether the run would start
    and, when it would not, how many are held back: the same rule the run itself applies."""

    _blocked = TestProductionOnly._blocked

    def _verdict(self, auth_client, environment, s1, **params):
        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/",
            {"suite_version_id": str(s1.id), **params},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        return (
            body["blocked_tools"],
            body["runnable"],
            body["blocked_code"],
            body["held_back"],
        )

    def test_a_selection_every_scenario_of_which_needs_a_blocked_tool_is_not_runnable(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-all")

        assert self._verdict(
            auth_client, environment, s1, scenario_keys=_key(NAMES[0])
        ) == (
            [
                {
                    "tool": "issue_refund",
                    "scenarios": [{"key": _key(NAMES[0]), "name": NAMES[0]}],
                }
            ],
            False,
            "production_only",
            1,
        )

    def test_a_mixed_selection_runs_every_scenario_and_holds_none_back(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-mix")

        tools, runnable, code, held = self._verdict(
            auth_client,
            environment,
            s1,
            scenario_keys=f"{_key(NAMES[0])},{_key(NAMES[1])}",
        )

        assert (runnable, code, held) == (True, None, 0)
        assert tools[0]["scenarios"] == [{"key": _key(NAMES[0]), "name": NAMES[0]}]

    def test_a_selection_that_needs_no_blocked_tool_names_none(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-none")

        assert self._verdict(
            auth_client, environment, s1, scenario_keys=_key(NAMES[1])
        ) == ([{"tool": "issue_refund", "scenarios": []}], True, None, 0)

    def test_the_verdict_matches_the_run(self, auth_client, user, workspace, storage):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-run")
        keys = [_key(NAMES[0])]

        _, runnable, _, _ = self._verdict(
            auth_client, environment, s1, scenario_keys=",".join(keys)
        )
        run = _post_run(
            auth_client,
            environment,
            {"scenario_ids": keys, "trials": 1, "suite_version_id": str(s1.id)},
        )

        assert runnable is False
        assert run.status_code == 409

    def test_an_absent_selection_reads_every_scenario(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-every")

        tools, runnable, code, held = self._verdict(auth_client, environment, s1)

        # One of the two needs the tool, so the whole suite still runs.
        assert (runnable, code, held) == (True, None, 0)
        assert tools[0]["scenarios"] == [{"key": _key(NAMES[0]), "name": NAMES[0]}]

    def test_too_many_scenarios_are_refused(
        self, auth_client, user, workspace, storage
    ):
        environment, s1 = self._blocked(user, workspace, storage, "pk-verdict-many")

        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/",
            {"scenario_keys": ",".join(f"k{n}" for n in range(1001))},
        )

        assert response.status_code == 400


def _reads_as_browser(*agent_version_ids):
    """Each named version's stored reading needs a browser; any other reads as chat."""
    needs = {str(one) for one in agent_version_ids}
    return patch(
        "simulate.services.agent_contracts.stored_version_contract",
        side_effect=lambda version_id: (
            {"modality": "chat", "environment_needs": ["browser"]}
            if str(version_id) in needs
            else {"modality": "chat"}
        ),
    )


class TestABrowserAgentRunsOnlyWithSites:
    def test_a_picked_browser_agent_is_refused_where_the_environment_names_no_sites(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-browser-none", storage)
        a2 = _second_agent(environment)
        _ready(
            environment,
            a2.id,
            environment.environment_version,
            environment.suite_version,
        )

        with _reads_as_browser(a2.id):
            refusal = _refusal(environment, VersionPicks(agent_version_id=a2.id))

        assert refusal.code == "browser_environment_required"

    def test_the_default_agent_is_held_to_the_same_rule(self, user, workspace, storage):
        environment = _environment(user, workspace, "pk-browser-default", storage)

        with _reads_as_browser(environment.agent_version_id):
            refusal = _refusal(environment, None)

        assert refusal.code == "browser_environment_required"

    def test_a_browser_agent_runs_where_the_environment_names_sites(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-browser-sites", storage)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "browser": {"allowed_sites": ["shop.example.com"]},
            }
        )
        environment.refresh_from_db()
        a2 = _second_agent(environment)
        _ready(
            environment,
            a2.id,
            environment.environment_version,
            environment.suite_version,
        )

        with _reads_as_browser(a2.id):
            run = _create(environment, VersionPicks(agent_version_id=a2.id))

        assert run.agent_version_id == a2.id

    def test_a_browser_agent_runs_where_the_environment_uses_local_world(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-browser-local-world", storage)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "metadata": {
                    **(environment.payload.get("metadata") or {}),
                    "surface_works_by": "page",
                    "browser_local_world": True,
                },
            }
        )
        environment.refresh_from_db()

        with _reads_as_browser(environment.agent_version_id):
            run = _create(environment)

        assert run.agent_version_id == environment.agent_version_id
        assert run.payload["metadata"]["browser_local_world"] is True

    def test_a_chat_agent_runs_where_the_environment_names_sites(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "pk-chat-sites", storage)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "browser": {"allowed_sites": ["shop.example.com"]},
            }
        )
        environment.refresh_from_db()

        with _reads_as_browser():
            run = _create(environment)

        assert run.agent_version_id == environment.agent_version_id

    def test_a_run_reads_the_agent_s_contract_before_the_lock_only(
        self, user, workspace, storage
    ):
        # The read goes to storage, so a run makes it before the environment's lock,
        # however often its pins are resolved: once for the values the test environment
        # makes, once for the browser check.
        environment = _environment(user, workspace, "pk-browser-read-once", storage)

        with _reads_as_browser() as reads:
            _create(environment)

        assert reads.call_count == 2

    def test_pins_that_move_before_the_lock_are_checked_again(
        self, user, workspace, storage, monkeypatch
    ):
        from simulate.services import hosted_harness

        environment = _environment(user, workspace, "pk-browser-moved", storage)
        # Early check sees sites on the environment; before the lock the environment pin moves
        # and its sites are removed (same agent, different environment_version -> _same_pair False).
        e1 = _older_environment(environment, environment.agent_version_id)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "browser": {"allowed_sites": ["shop.example.com"]},
            }
        )
        environment.refresh_from_db()
        resolve = hosted_harness.resolve_run_pins
        calls = []

        def moving(env, **kwargs):
            calls.append(kwargs)
            if len(calls) == 3:
                env.payload = {k: v for k, v in env.payload.items() if k != "browser"}
                kwargs["picks"] = VersionPicks(environment_version_id=e1.id)
            return resolve(env, **kwargs)

        monkeypatch.setattr(hosted_harness, "resolve_run_pins", moving)

        with _reads_as_browser(environment.agent_version_id) as reads:
            refusal = _refusal(environment, None)

        assert len(calls) == 3
        assert refusal.code == "browser_environment_required"
        # Values gate before lock + re-check under lock once the pin moved.
        assert reads.call_count == 2

    def test_the_pair_is_checked_before_the_lock_when_readiness_cannot_be_read(
        self, user, workspace, storage, monkeypatch
    ):
        from simulate.services import hosted_harness

        environment = _environment(user, workspace, "pk-browser-no-plan", storage)

        def unreadable(*_args, **_kwargs):
            raise HostedHarnessError(
                "readiness_unavailable", "readiness could not be read", status_code=503
            )

        monkeypatch.setattr(hosted_harness, "_readiness_plan", unreadable)

        with _reads_as_browser(environment.agent_version_id):
            refusal = _refusal(environment, None)

        assert refusal.code == "browser_environment_required"

    def test_the_run_preview_is_refused_as_the_run_would_be(
        self, user, workspace, storage
    ):
        from simulate.services.harness_versioning.run_warnings import preview_run

        environment = _environment(user, workspace, "pk-browser-preview", storage)

        with (
            _reads_as_browser(environment.agent_version_id),
            pytest.raises(HostedHarnessError) as caught,
        ):
            preview_run(environment)

        assert caught.value.code == "browser_environment_required"


class TestSplitRuns:
    def test_a_split_without_scenarios_runs_every_scenario_of_it(
        self, user, workspace, storage
    ):
        environment, locked_version = _locked(user, workspace, "sp-default", storage)

        run, created = _split_run(environment, "test")

        assert created
        assert run.split == "test"
        assert run.payload["metadata"]["selected_scenario_keys"] == TEST
        assert _pins(run) == _pins(environment)
        assert run.locked_version_id == locked_version.id

    def test_picked_scenarios_of_the_split_are_kept(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-picked", storage)

        run, _ = _split_run(environment, "test", TEST[1:])

        assert run.split == "test"
        assert run.payload["metadata"]["selected_scenario_keys"] == TEST[1:]

    def test_a_whole_suite_run_has_no_split(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-whole", storage)

        run = _create(environment, None, keys=[*TRAIN, *TEST], key="whole")

        assert (run.split, run.locked_version_id) == (None, None)

    def test_a_split_scenario_production_only_now_is_left_out(
        self, user, workspace, storage
    ):
        # The rule a lock counts with: a scenario the run can't play is not run.
        environment, _ = _locked(user, workspace, "sp-prod", storage)
        _needs_production(environment, {TEST[0]})

        with patch(
            "simulate.services.harness_versioning.locked_versions.actors_enabled",
            return_value=True,
        ):
            run, _ = _split_run(environment, "test")

        assert run.payload["metadata"]["selected_scenario_keys"] == TEST[1:]

    def test_a_name_that_is_another_splits_key_keeps_its_scenario(
        self, user, workspace, storage
    ):
        # The train scenario is named as the test one is keyed; only the test one needs
        # production, so the train one still runs.
        environment, _ = _locked(user, workspace, "sp-prod-name", storage)
        member = HarnessSuiteMember.no_workspace_objects.get(
            suite_version_id=environment.suite_version_id, scenario_key=TRAIN[0]
        )
        HarnessSuiteMember.no_workspace_objects.filter(id=member.id).update(
            content={**member.content, "name": NAMES[1]}
        )
        _needs_production(environment, {TEST[0]})

        with patch(
            "simulate.services.harness_versioning.locked_versions.actors_enabled",
            return_value=True,
        ):
            run, _ = _split_run(environment, "train")

        assert run.payload["metadata"]["selected_scenario_keys"] == TRAIN

    def test_a_scenario_the_lock_left_out_is_not_run(self, user, workspace, storage):
        # The lock's roster names the split, not the scenario's own split: a task
        # the lock couldn't run at lock time keeps its split but is not in this lock.
        environment, locked_version = _locked(user, workspace, "sp-roster", storage)
        [left_out] = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id, scenario_key=TEST[0]
        ).values_list("scenario_id", flat=True)
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=locked_version, scenario_id=left_out
        ).delete()

        run, _ = _split_run(environment, "test")

        assert run.payload["metadata"]["selected_scenario_keys"] == TEST[1:]

    def test_a_split_needs_a_locked_version(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-unlocked", storage, locked=False)

        refusal = _split_refusal(environment, "train")

        assert refusal.code == "split_needs_locked_version"
        # The pair a lock would cover, as the lock card names it.
        assert re.fullmatch(
            r"Lock environment v\d+, scenarios v\d+ to run their train and test "
            r"splits\.",
            refusal.message,
        )
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).exists()

    def test_a_split_of_versions_never_locked_is_refused(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "sp-none", storage)

        assert _split_refusal(environment, "test").code == "split_needs_locked_version"

    def test_a_split_without_versioning_is_refused(
        self, user, workspace, storage, settings
    ):
        environment, _ = _locked(user, workspace, "sp-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        assert _split_refusal(environment, "test").code == "split_needs_locked_version"

    def test_a_scenario_outside_the_split_is_refused(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-outside", storage)

        refusal = _split_refusal(environment, "test", [TEST[0], *TRAIN])

        assert refusal.code == "split_scenario_outside"
        assert TRAIN[0] in refusal.message
        assert "split of lock 2026.11.1." in refusal.message

    def test_no_scenarios_and_no_split_is_still_refused(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-empty", storage)

        with pytest.raises(HostedHarnessError) as caught:
            _split_run(environment, None)

        assert caught.value.code == "scenario_selection_empty"

    def test_a_repeat_replays_and_another_split_is_a_conflict(
        self, user, workspace, storage
    ):
        environment, _ = _locked(user, workspace, "sp-idem", storage)
        run, _ = _split_run(environment, "test", key="same")

        again, created = _split_run(environment, "test", key="same")
        with pytest.raises(HostedHarnessError) as caught:
            _split_run(environment, None, TEST, key="same")

        assert (created, again.id) == (False, run.id)
        assert caught.value.code == "idempotency_conflict"

    def test_a_repeat_replays_after_an_unlock(self, user, workspace, storage):
        environment, locked_version = _locked(user, workspace, "sp-idem-off", storage)
        run, _ = _split_run(environment, "test", key="same")
        _unlock(locked_version)

        again, created = _split_run(environment, "test", key="same")

        assert (created, again.id) == (False, run.id)

    def test_a_repeat_replays_after_a_relock(self, user, workspace, storage):
        environment, first = _locked(user, workspace, "sp-idem-relock", storage)
        run, _ = _split_run(environment, "test", TEST[1:], key="same")
        _unlock(first)
        _lock(environment, "2026.11.2")

        again, created = _split_run(environment, "test", TEST[1:], key="same")

        assert (created, again.id, again.locked_version_id) == (False, run.id, first.id)

    def test_a_relock_while_the_run_starts_refuses_it(self, user, workspace, storage):
        # The first lock left TEST[0] out. A relock with it lands after the run chose
        # TEST[1:], so the run would record the new lock with the old roster.
        from simulate.services import hosted_harness

        environment, first = _locked(user, workspace, "sp-relock-race", storage)
        [left_out] = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id, scenario_key=TEST[0]
        ).values_list("scenario_id", flat=True)
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=first, scenario_id=left_out
        ).delete()
        plan = hosted_harness._readiness_plan

        def relock_then_plan(*args, **kwargs):
            _unlock(first)
            _lock(environment, "2026.11.2")
            return plan(*args, **kwargs)

        with (
            patch.object(hosted_harness, "_readiness_plan", relock_then_plan),
            pytest.raises(HostedHarnessError) as caught,
        ):
            _split_run(environment, "test")

        assert (caught.value.code, caught.value.status_code) == ("split_changed", 409)
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).exists()

    def test_a_whole_split_repeat_of_a_picked_run_is_a_conflict(
        self, user, workspace, storage
    ):
        # The repeat reads the split of the lock its run recorded, which is all of TEST.
        environment, locked_version = _locked(user, workspace, "sp-idem-pick", storage)
        _split_run(environment, "test", TEST[1:], key="same")
        _unlock(locked_version)

        with pytest.raises(HostedHarnessError) as caught:
            _split_run(environment, "test", key="same")

        assert caught.value.code == "idempotency_conflict"

    def test_a_rerun_keeps_the_split(self, user, workspace, storage, settings):
        environment, locked_version = _locked(user, workspace, "sp-rerun", storage)
        source, _ = _split_run(environment, "test")

        rerun = _rerun_saved(user, workspace, source, settings)

        assert rerun.split == "test"
        assert rerun.payload["metadata"]["selected_scenario_keys"] == TEST
        assert rerun.locked_version_id == locked_version.id

    def test_a_rerun_after_a_relock_records_the_new_locked_version(
        self, user, workspace, storage, settings
    ):
        environment, first = _locked(user, workspace, "sp-rerun-relock", storage)
        source, _ = _split_run(environment, "test")
        _unlock(first)
        second = _lock(environment, "2026.11.2")

        rerun = _rerun_saved(user, workspace, source, settings)

        assert (source.locked_version_id, rerun.locked_version_id) == (
            first.id,
            second.id,
        )

    def test_a_rerun_onto_an_unlocked_pair_is_refused(
        self, user, workspace, storage, settings
    ):
        environment, locked_version = _locked(user, workspace, "sp-rerun-off", storage)
        source, _ = _split_run(environment, "test")
        _unlock(locked_version)

        with pytest.raises(HostedHarnessError) as caught:
            _rerun_saved(user, workspace, source, settings)

        assert caught.value.code == "split_needs_locked_version"


def _sql(migration):
    out = io.StringIO()
    call_command("sqlmigrate", "simulate", migration, stdout=out)
    return out.getvalue()


# Outside the test's transaction: a concurrent index refuses to plan inside one.
@pytest.mark.django_db(transaction=True)
class TestSplitRunMigration:
    """The hosted-jobs table is read and written by every run: no step that adds the
    run's locked version holds its lock for a scan or an index build."""

    def test_the_columns_are_added_alone(self):
        sql = _sql("0129_hostedharnessjob_split_locked_version")

        assert 'ADD COLUMN "locked_version_id" uuid NULL' in sql
        assert "REFERENCES" not in sql
        assert "FOREIGN KEY" not in sql
        assert "CREATE INDEX" not in sql

    def test_the_index_follows_concurrently(self):
        sql = _sql("0130_hostedharnessjob_locked_version_index")

        assert 'CREATE INDEX CONCURRENTLY "idx_hjob_locked_version"' in sql


class TestSplitRunKeepsItsLockedVersion:
    """A run's locked version is RESTRICT, like the locked version's own pins."""

    def test_a_locked_version_a_run_recorded_cannot_be_deleted_alone(
        self, user, workspace, storage
    ):
        environment, locked_version = _locked(user, workspace, "sp-keep", storage)
        _split_run(environment, "test")
        _unlock(locked_version)

        with pytest.raises(RestrictedError):
            HarnessLockedVersion._base_manager.filter(id=locked_version.id).delete()

    def test_the_environment_and_its_runs_can_still_be_removed(
        self, user, workspace, storage
    ):
        # The removal path a whole environment takes: its runs, then itself.
        environment, locked_version = _locked(user, workspace, "sp-remove", storage)
        run, _ = _split_run(environment, "test")
        _unlock(locked_version)

        HostedHarnessJob._base_manager.filter(environment=environment).delete()
        HostedHarnessJob._base_manager.filter(id=environment.id).delete()

        assert not HostedHarnessJob._base_manager.filter(id=run.id).exists()
        assert not HarnessLockedVersion._base_manager.filter(
            id=locked_version.id
        ).exists()


class TestSplitApi:
    def test_a_split_without_scenario_ids_runs_the_split(
        self, auth_client, user, workspace, storage
    ):
        environment, locked_version = _locked(user, workspace, "sp-api", storage)

        response = _post_run(auth_client, environment, {"split": "test", "trials": 1})

        assert response.status_code == 202, response.content
        body = response.json()
        assert body["scenario_count"] == len(TEST)
        assert body["versions"]["split"] == "test"
        assert body["versions"]["locked_version"] == {
            "id": str(locked_version.id),
            "label": "2026.11.1",
            "locked": True,
        }
        run = HostedHarnessJob.no_workspace_objects.get(id=body["job_id"])
        assert (run.split, run.locked_version_id) == ("test", locked_version.id)

    def test_an_unknown_split_is_refused(self, auth_client, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-api-bad", storage)

        response = _post_run(
            auth_client, environment, {"split": "holdout", "trials": 1}
        )

        assert response.status_code == 400, response.content

    def test_a_split_on_unlocked_versions_is_a_422(
        self, auth_client, user, workspace, storage
    ):
        environment, _ = _locked(
            user, workspace, "sp-api-unlocked", storage, locked=False
        )

        response = _post_run(auth_client, environment, {"split": "train", "trials": 1})

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "split_needs_locked_version"

    def test_the_run_plan_previews_a_split(self, auth_client, user, workspace, storage):
        environment, locked_version = _locked(user, workspace, "sp-plan", storage)

        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/", {"split": "train"}
        )

        assert response.status_code == 200, response.content
        # The split's scenarios, so the Run dialog reads their readiness.
        assert response.json()["scenario_keys"] == TRAIN
        versions = response.json()["versions"]
        assert versions["split"] == "train"
        assert versions["locked_version"] == {
            "id": str(locked_version.id),
            "label": "2026.11.1",
            "locked": True,
        }

    def test_an_empty_split_is_refused_by_the_plan_and_the_run(
        self, auth_client, user, workspace, storage
    ):
        # The lock left its one train scenario out, so the train split has none to play.
        environment, locked_version = _locked(user, workspace, "sp-plan-empty", storage)
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=locked_version, split="train"
        ).delete()

        plan = auth_client.get(f"{BASE}/{environment.id}/run-plan/", {"split": "train"})
        run = _post_run(auth_client, environment, {"split": "train", "trials": 1})

        for response in (plan, run):
            assert response.status_code == 422, response.content
            assert response.json()["error"] == "split_empty"
            assert response.json()["message"] == (
                "The train split of lock 2026.11.1 has no scenario this run can play."
            )

    def test_the_run_plan_refuses_a_split_of_unlocked_versions(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, "sp-plan-none", storage)

        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/", {"split": "train"}
        )

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "split_needs_locked_version"


class TestSplitMemberPage:
    """A split's page lists exactly the scenarios the run plan names for it."""

    def _page(self, auth_client, environment, suite_version_id=None, **params):
        suite = suite_version_id or environment.suite_version_id
        return auth_client.get(
            f"{BASE}/{environment.id}/versions/suite/{suite}/members/page/", params
        )

    def _plan(self, auth_client, environment, **params):
        return auth_client.get(f"{BASE}/{environment.id}/run-plan/", params)

    @staticmethod
    def _keys(response):
        return [one["scenario_key"] for one in response.json()["items"]]

    @pytest.mark.parametrize(("split", "expected"), [("train", TRAIN), ("test", TEST)])
    def test_each_split_lists_and_counts_only_its_own_scenarios(
        self, auth_client, user, workspace, storage, split, expected
    ):
        environment, _ = _locked(user, workspace, f"sp-page-{split}", storage)

        page = self._page(auth_client, environment, split=split)
        plan = self._plan(auth_client, environment, split=split)

        assert page.status_code == 200, page.content
        assert self._keys(page) == plan.json()["scenario_keys"] == expected
        assert page.json()["total"] == len(expected)
        assert page.json()["next"] is None

    def test_a_split_with_search_and_paging(
        self, auth_client, user, workspace, storage
    ):
        environment, _ = _locked(user, workspace, "sp-page-both", storage)

        first = self._page(auth_client, environment, split="test", search="-", limit=1)
        second = self._page(
            auth_client, environment, split="test", search="-", limit=1, cursor=1
        )
        pin = self._page(auth_client, environment, split="test", search="PIN")
        other = self._page(auth_client, environment, split="test", search=TRAIN[0])

        assert self._keys(first) + self._keys(second) == TEST
        assert (first.json()["next"], second.json()["next"]) == ("1", None)
        assert first.json()["total"] == second.json()["total"] == len(TEST)
        assert (self._keys(pin), pin.json()["total"]) == (["explain-pin"], 1)
        assert other.json() == {"items": [], "next": None, "total": 0}

    def test_the_split_is_the_lock_roster_less_what_the_run_leaves_out(
        self, auth_client, user, workspace, storage
    ):
        # TEST[0] is production-only now, so no split runs it; the lock's roster put
        # TEST[1] in train, which wins over the split it first got.
        environment, locked_version = _locked(user, workspace, "sp-page-out", storage)
        _needs_production(environment, {TEST[0]})
        [moved] = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id, scenario_key=TEST[1]
        ).values_list("scenario_id", flat=True)
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=locked_version, scenario_id=moved
        ).update(split="train")

        with patch(
            "simulate.services.harness_versioning.locked_versions.actors_enabled",
            return_value=True,
        ):
            page = self._page(auth_client, environment, split="train")
            plan = self._plan(auth_client, environment, split="train")
            test = self._page(auth_client, environment, split="test")
            test_plan = self._plan(auth_client, environment, split="test")

        assert self._keys(page) == plan.json()["scenario_keys"] == [*TRAIN, TEST[1]]
        assert page.json()["total"] == 2
        # The test split has none left to play: both refuse it alike.
        assert test.status_code == test_plan.status_code == 422, test.content
        assert test.json()["error"] == test_plan.json()["error"] == "split_empty"

    def test_held_back_scenarios_stay_out_of_a_split(self, user, workspace, storage):
        environment, _ = _locked(user, workspace, "sp-page-hidden", storage)

        page = suite_member_page(
            environment,
            environment.suite_version_id,
            hidden=(TEST[0],),
            split="test",
        )

        assert [one["scenario_key"] for one in page["items"]] == TEST[1:]
        assert page["total"] == len(TEST) - 1

    @pytest.mark.parametrize("locked", [False, None])
    def test_a_pair_without_a_lock_is_refused_as_the_run_plan_refuses_it(
        self, auth_client, user, workspace, storage, locked
    ):
        if locked is None:
            environment = _environment(user, workspace, "sp-page-never", storage)
        else:
            environment, _ = _locked(
                user, workspace, "sp-page-unlocked", storage, locked=False
            )

        page = self._page(auth_client, environment, split="train")
        plan = self._plan(auth_client, environment, split="train")
        whole = self._page(auth_client, environment)

        assert page.status_code == plan.status_code == 422, page.content
        assert page.json() == plan.json()
        assert page.json()["error"] == "split_needs_locked_version"
        assert whole.status_code == 200

    def test_another_suite_version_reads_its_own_pair(
        self, auth_client, user, workspace, storage
    ):
        # The lock covers the default pair only; an older suite is planned on its own.
        environment, _ = _locked(user, workspace, "sp-page-older", storage)
        older = _suite(environment, 1)

        page = self._page(auth_client, environment, older.id, split="test")
        plan = self._plan(
            auth_client, environment, split="test", suite_version_id=str(older.id)
        )

        assert page.status_code == plan.status_code == 422, page.content
        assert page.json() == plan.json()

    @pytest.mark.parametrize("split", ["validation", "TRAIN"])
    def test_an_invalid_split_is_a_400(
        self, auth_client, user, workspace, storage, split
    ):
        environment, _ = _locked(user, workspace, "sp-page-bad", storage)

        assert self._page(auth_client, environment, split=split).status_code == 400

    def test_the_whole_list_ignores_a_split(
        self, auth_client, user, workspace, storage
    ):
        environment, _ = _locked(user, workspace, "sp-page-list", storage)

        response = auth_client.get(
            f"{BASE}/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/",
            {"split": "train"},
        )

        assert response.status_code == 200
        assert [one["scenario_key"] for one in response.json()] == [*TRAIN, *TEST]

    @staticmethod
    def _older_locked(user, workspace, key, storage, *, ready=True, production=()):
        """``_locked``'s pair, then a contract edit: E1 keeps the lock and the suite,
        and E2 is the default, unlocked. ``ready`` caches a run of E1; the
        ``production`` keys need a production-only tool of E1."""
        environment, locked_version = _locked(user, workspace, key, storage)
        if production:
            _needs_production(environment, set(production))
        e1, suite = environment.environment_version, environment.suite_version
        record_authoring(
            environment,
            _authoring(names=NAMES, contract={"agent": "other", "tools": []}),
            origin="authoring",
        )
        environment.refresh_from_db()
        assert environment.environment_version_id != e1.id
        assert environment.suite_version_id == suite.id
        if ready:
            _ready(environment, environment.agent_version_id, e1, suite)
        return environment, e1, locked_version

    @pytest.mark.parametrize(("split", "expected"), [("train", TRAIN), ("test", TEST)])
    def test_a_picked_environment_version_lists_its_own_locked_pair(
        self, auth_client, user, workspace, storage, split, expected
    ):
        environment, e1, _ = self._older_locked(
            user, workspace, f"sp-pick-{split}", storage
        )
        pick = {"environment_version_id": str(e1.id)}

        page = self._page(auth_client, environment, split=split, **pick)
        plan = self._plan(
            auth_client,
            environment,
            split=split,
            suite_version_id=str(environment.suite_version_id),
            **pick,
        )
        default = self._page(auth_client, environment, split=split)

        assert page.status_code == plan.status_code == 200, page.content
        assert self._keys(page) == plan.json()["scenario_keys"] == expected
        assert page.json()["total"] == len(expected)
        assert plan.json()["versions"]["environment"]["id"] == str(e1.id)
        # Without the pick the list reads the defaults' pair, which has no lock.
        assert default.status_code == 422, default.content
        assert default.json()["error"] == "split_needs_locked_version"

    def test_a_picked_version_follows_its_own_lock_not_the_defaults(
        self, auth_client, user, workspace, storage
    ):
        # Both pairs are locked; the defaults' lock put TEST[0] in train.
        environment, e1, _ = self._older_locked(
            user, workspace, "sp-pick-both", storage
        )
        default_lock = _lock(environment, "2026.11.2")
        [moved] = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id, scenario_key=TEST[0]
        ).values_list("scenario_id", flat=True)
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=default_lock, scenario_id=moved
        ).update(split="train")
        pick = {"environment_version_id": str(e1.id)}

        picked = self._page(auth_client, environment, split="train", **pick)
        picked_plan = self._plan(auth_client, environment, split="train", **pick)
        default = self._page(auth_client, environment, split="train")
        default_plan = self._plan(auth_client, environment, split="train")

        assert picked.status_code == default.status_code == 200, picked.content
        assert self._keys(picked) == picked_plan.json()["scenario_keys"] == TRAIN
        assert (
            self._keys(default)
            == default_plan.json()["scenario_keys"]
            == [*TRAIN, TEST[0]]
        )
        assert (picked.json()["total"], default.json()["total"]) == (1, 2)

    def test_a_picked_pair_without_a_lock_is_refused_as_the_run_plan_refuses_it(
        self, auth_client, user, workspace, storage
    ):
        # Only the defaults' pair is locked now.
        environment, e1, first = self._older_locked(
            user, workspace, "sp-pick-unlocked", storage
        )
        _unlock(first)
        _lock(environment, "2026.11.2")
        pick = {"environment_version_id": str(e1.id)}

        page = self._page(auth_client, environment, split="train", **pick)
        plan = self._plan(auth_client, environment, split="train", **pick)
        default = self._page(auth_client, environment, split="train")

        assert page.status_code == plan.status_code == 422, page.content
        assert page.json() == plan.json()
        assert page.json()["error"] == "split_needs_locked_version"
        assert default.status_code == 200, default.content

    def test_a_refused_pick_is_refused_as_the_run_plan_refuses_it(
        self, auth_client, user, workspace, storage
    ):
        environment, e1, _ = self._older_locked(
            user, workspace, "sp-pick-refused", storage, ready=False
        )
        other = _environment(user, workspace, "sp-pick-refused-other", storage)
        stray = _agent_version(_definition(user, workspace, name="Neighbour"))
        failed = _second_agent(environment, preflight_status="failed")
        cases = [
            (
                {"environment_version_id": str(other.environment_version_id)},
                422,
                "version_not_pickable",
            ),
            (
                {"environment_version_id": str(uuid.uuid4())},
                422,
                "version_not_pickable",
            ),
            ({"environment_version_id": "not-a-uuid"}, 400, None),
            ({"environment_version_id": str(e1.id)}, 422, "version_not_runnable"),
            ({"agent_version_id": str(stray.id)}, 422, "version_not_pickable"),
            ({"agent_version_id": str(failed.id)}, 422, "version_not_pickable"),
            ({"agent_version_id": str(uuid.uuid4())}, 422, "version_not_pickable"),
            ({"agent_version_id": "not-a-uuid"}, 400, None),
        ]

        for picks, status, error in cases:
            page = self._page(auth_client, environment, split="test", **picks)
            plan = self._plan(auth_client, environment, split="test", **picks)

            assert page.status_code == plan.status_code == status, (picks, page.content)
            assert page.json() == plan.json(), picks
            if error is not None:
                assert page.json()["error"] == error, picks

        # Another workspace's environment is not found before any pick is read.
        elsewhere = Workspace.objects.create(
            name="Other",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=other.id).update(
            workspace=elsewhere
        )
        pick = {"environment_version_id": str(other.environment_version_id)}
        page = self._page(auth_client, other, split="test", **pick)
        plan = self._plan(auth_client, other, split="test", **pick)

        assert page.status_code == plan.status_code == 404, page.content
        assert page.json() == plan.json() == {"detail": "Environment not found"}

    def test_an_agent_pick_lists_as_the_run_plan_does(
        self, auth_client, user, workspace, storage, settings
    ):
        # With actors on, E1's issue_refund reaches production, so its test split
        # leaves TEST[0] out; the agent pick must be runnable with E1, as in a run.
        settings.HARNESS_ACTORS_ENABLED = True
        environment, e1, _ = self._older_locked(
            user, workspace, "sp-pick-agent", storage, production=TEST[:1]
        )
        a2 = _second_agent(environment)
        picks = {"environment_version_id": str(e1.id), "agent_version_id": str(a2.id)}

        unbuilt = self._page(auth_client, environment, split="test", **picks)
        unbuilt_plan = self._plan(auth_client, environment, split="test", **picks)
        _ready(environment, a2.id, e1, environment.suite_version)
        page = self._page(auth_client, environment, split="test", **picks)
        plan = self._plan(auth_client, environment, split="test", **picks)

        assert unbuilt.status_code == unbuilt_plan.status_code == 422, unbuilt.content
        assert unbuilt.json() == unbuilt_plan.json()
        assert unbuilt.json()["error"] == "version_not_runnable"
        assert page.status_code == plan.status_code == 200, page.content
        assert self._keys(page) == plan.json()["scenario_keys"] == TEST[1:]
        assert page.json()["total"] == len(TEST) - 1
        assert plan.json()["versions"]["agent"]["id"] == str(a2.id)

    @pytest.mark.parametrize("pick", ["agent_version_id", "environment_version_id"])
    def test_a_pick_without_a_split_is_a_400(
        self, auth_client, user, workspace, storage, pick
    ):
        environment, _ = _locked(user, workspace, f"sp-pick-{pick[:5]}", storage)

        version = {pick: str(uuid.uuid4())}

        response = self._page(auth_client, environment, **version)
        with_split = self._page(auth_client, environment, split="train", **version)

        assert response.status_code == 400, response.content
        # The same pick with a split is read, so only the missing split refused it.
        assert with_split.status_code == 422, with_split.content
        assert with_split.json()["error"] == "version_not_pickable"


class TestSplitLabels:
    def test_labels_carry_the_split_and_its_locked_version(
        self, user, workspace, storage
    ):
        environment, locked_version = _locked(user, workspace, "sp-labels", storage)
        split, _ = _split_run(environment, "test", key="split")
        whole = _create(environment, None, keys=TRAIN, key="whole")

        labels = run_version_labels([split.test_execution_id, whole.test_execution_id])

        held = labels[str(split.test_execution_id)]
        assert (held["split"], held["locked_version"]) == (
            "test",
            {"id": str(locked_version.id), "label": "2026.11.1", "locked": True},
        )
        # A run of the scenarios selected ran under no locked version, locked pair
        # or not.
        held = labels[str(whole.test_execution_id)]
        assert (held["split"], held["locked_version"]) == (None, None)

    def test_two_locks_of_one_pair_each_name_their_own_runs(
        self, user, workspace, storage
    ):
        environment, first = _locked(user, workspace, "sp-relock", storage)
        before, _ = _split_run(environment, "test", key="before")
        _unlock(first)
        second = _lock(environment, "2026.11.2")
        after, _ = _split_run(environment, "test", key="after")

        labels = run_version_labels([before.test_execution_id, after.test_execution_id])

        # The same environment and suite versions: only the run's own record tells
        # the two locks apart.
        assert _pins(before) == _pins(after)
        assert (before.locked_version_id, after.locked_version_id) == (
            first.id,
            second.id,
        )
        assert labels[str(before.test_execution_id)]["locked_version"] == {
            "id": str(first.id),
            "label": "2026.11.1",
            "locked": False,
        }
        assert labels[str(after.test_execution_id)]["locked_version"] == {
            "id": str(second.id),
            "label": "2026.11.2",
            "locked": True,
        }

    def test_a_run_of_versions_never_locked_has_none(self, user, workspace, storage):
        environment = _environment(user, workspace, "sp-never-locked", storage)
        run = _create(environment, None, key="plain")

        held = run_version_labels([run.test_execution_id])[str(run.test_execution_id)]

        assert (held["split"], held["locked_version"]) == (None, None)

    def test_the_run_list_and_header_carry_the_split_and_locked_version(
        self, auth_client, user, workspace, storage
    ):
        environment, locked_version = _locked(user, workspace, "sp-label-api", storage)
        run, _ = _split_run(environment, "test")

        rows = auth_client.get(
            f"/simulate/run-tests/{environment.run_test_id}/executions/"
        ).json()["results"]
        [row] = [one for one in rows if one["id"] == str(run.test_execution_id)]
        header = auth_client.get(
            f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
        ).json()["execution"]

        for payload in (row, header):
            assert payload["split"] == "test"
            assert payload["locked_version"] == {
                "id": str(locked_version.id),
                "label": "2026.11.1",
                "locked": True,
            }
