"""Held-back cases and verify: what a coding agent may read and run, and the counts it
gets back when it verifies an agent version on the cases it never saw."""

import dataclasses
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models import Organization, OrgApiKey
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessExecution,
    HostedHarnessJob,
    SimulateEvalConfig,
)
from simulate.models import TestExecution as Execution
from simulate.models.harness_versioning import (
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    VersionStatus,
)
from simulate.selectors.held_back import (
    CAUSE_WORDS,
    START_TIMEOUT_LINE,
    VERIFY_HELD_BACK_TOTAL_KEY,
    coding_agent_failure_message,
    coding_agent_run,
    failure_cause,
    has_plain_words,
    held_back,
    person_failure_message,
    verify_result,
    verify_run,
    version_verify,
)
from simulate.selectors.runs import user_environment_runs, user_executions, user_runs
from simulate.services.harness_environment import (
    environment_row,
    environment_run_counts,
)
from simulate.services.harness_verify import (
    _behind,
    _pair_lock,
    _permanent_test_keys,
    ensure_held_back,
    pick_held_back,
    read_held_back,
    start_verify,
)
from simulate.services.harness_versioning.versions import (
    move_default,
    record_authoring,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_selected_harness_run,
    project_terminal_job_onto_run,
    requested_scenario_keys,
)
from simulate.services.hosted_harness_gateway import (
    FAILURE_CAUSES,
    RUNTIME_VALIDATION_FAILED,
    FailureCause,
)
from simulate.services.run_compare import wilson_interval
from simulate.services.run_reliability_v3 import MIN_INTERVAL_SCENARIOS
from simulate.services.run_results_v3_scoring import LiveEval, LiveEvals
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _executions,
    _locked_version,
    _receipt,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixture
    environment as environment,
)
from simulate.tests.test_harness_affected_scenarios import _proved_on
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_run_compare import _done
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_picks import _second_agent
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
# A certify start timeout as the guest recorded it, from a run before failures carried a cause.
_START_TIMEOUT = "depends_on/depends_on_timeout (agent): agent: started_check did not pass within 180.0s"


def _cause_read(cause: str) -> str:
    """How a cause reads: a named one's words with its code last, unknown's words alone."""
    if cause == "unknown":
        return CAUSE_WORDS[cause]
    return f"{CAUSE_WORDS[cause]} (cause: {cause})"


VERIFY_FIELDS = {
    "state",
    "passed",
    "failed",
    "total",
    "trials",
    "held_back_pass_rate",
    "limited_validation",
    "held_back_by",
    "locked_version",
    "read_cases_left_out",
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True


@pytest.fixture(autouse=True)
def temporal():
    """The verify run's workflow and the usage check, as mocks."""
    with (
        patch(
            "simulate.services.harness_verify.start_hosted_harness_gateway_workflow"
        ) as start,
        patch("simulate.services.harness_verify.require_harness_call_usage") as usage,
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        yield SimpleNamespace(start=start, usage=usage)


def _suite_keys(environment):
    return sorted(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )


def _api_key(user, workspace, kind, environment=None):
    return OrgApiKey.no_workspace_objects.create(
        name=kind,
        organization=user.organization,
        workspace=workspace,
        type=kind,
        **({"minted_by": user} if kind == "coding_agent" else {"user": user}),
        simulation_environment_id=environment.id if environment else None,
    )


@pytest.fixture
def keys(user, workspace, environment):
    """A coding agent's key for the environment, and an ordinary user key of the
    same person."""
    return SimpleNamespace(
        coder=_api_key(user, workspace, "coding_agent", environment),
        user=_api_key(user, workspace, "user"),
    )


def _as(api_client, key, method, path, body=None, **headers):
    return getattr(api_client, method)(
        path,
        body,
        format="json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        **headers,
    )


def _verify(environment, agent_version, trials=2):
    return start_verify(environment, agent_version_id=agent_version.id, trials=trials)


class TestPickHeldBack:
    def test_about_a_third_of_the_suite_every_time(self):
        keys = [f"case-{number}" for number in range(30)]

        picked = pick_held_back("env-1", keys)

        assert len(picked) == 10
        assert set(picked) <= set(keys)
        assert pick_held_back("env-1", list(reversed(keys))) == picked
        assert pick_held_back("env-2", keys) != picked

    @pytest.mark.parametrize(
        ("size", "held"), [(1, 0), (2, 1), (3, 1), (5, 2), (12, 4)]
    )
    def test_a_small_suite_still_holds_back_its_share(self, size, held):
        assert len(pick_held_back("env", [f"k{n}" for n in range(size)])) == held


class TestChoosingTheSet:
    def test_chosen_once_from_the_current_suite_and_kept(self, environment):
        drawn_from = environment.suite_version_id

        chosen = ensure_held_back(environment)

        assert chosen.suite_version_id == drawn_from
        assert len(chosen.scenario_keys) == 1
        assert set(chosen.scenario_keys) <= set(_suite_keys(environment))
        assert ensure_held_back(environment) == chosen
        environment.refresh_from_db()
        assert held_back(environment) == chosen

    def test_no_run_s_payload_carries_the_set(self, environment):
        ensure_held_back(environment)

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=_suite_keys(environment),
            trials=1,
            idempotency_key="human",
        )

        assert "verify_held_back" not in run.payload["metadata"]


def _hold(environment, keys):
    """The set as if chosen from the current suite: ``keys``, not the hash's pick."""
    metadata = {
        **environment.payload["metadata"],
        "verify_held_back": {
            "suite_version_id": str(environment.suite_version_id),
            "scenario_keys": sorted(keys),
            "seen_keys": sorted(set(_suite_keys(environment)) - set(keys)),
        },
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload={**environment.payload, "metadata": metadata}
    )
    environment.refresh_from_db()


def _new_default_suite(environment, user, names):
    record_authoring(environment, _authoring(names=names), origin="manual", user=user)
    environment.refresh_from_db()


def _revert(environment, suite_version_id):
    """Make an older suite version the default again."""
    move_default(
        environment,
        "suite",
        suite_version_id,
        expected_default_id=environment.suite_version_id,
    )
    environment.refresh_from_db()


class TestWhenTheSuiteChanges:
    """A case the coding agent could read never becomes held back, and a held-back
    case never becomes readable."""

    ADDED = ("refund_late_order", "update_home_address", "report_lost_item")

    def test_a_third_of_the_new_cases_join_and_the_old_ones_stay(
        self, environment, user
    ):
        old_suite = environment.suite_version_id
        _hold(environment, [KEYS[1]])
        _new_default_suite(environment, user, [*NAMES[:2], *self.ADDED])
        added = [_key(name) for name in self.ADDED]

        chosen = ensure_held_back(environment)

        assert chosen.suite_version_id == environment.suite_version_id != old_suite
        joined = pick_held_back(str(environment.id), added)
        assert len(joined) == 1
        assert chosen.scenario_keys == tuple(sorted([KEYS[1], *joined]))
        assert KEYS[0] not in chosen.scenario_keys
        environment.refresh_from_db()
        assert held_back(environment) == chosen

    def test_a_dropped_held_back_case_stays_held_back_when_a_revert_brings_it_back(
        self, api_client, environment, user, keys
    ):
        old_suite = environment.suite_version_id
        _hold(environment, [KEYS[1]])
        # The new suite drops the held-back case and adds one, too few to hold back.
        _new_default_suite(environment, user, [NAMES[0], NAMES[2]])
        ensure_held_back(environment)

        with pytest.raises(HostedHarnessError) as refused:
            _verify(environment, _second_agent(environment))
        _revert(environment, old_suite)
        members = _as(
            api_client,
            keys.coder,
            "get",
            f"{BASE}/{environment.id}/versions/suite/{environment.suite_version_id}/members/",
        )

        assert refused.value.code == "held_back_empty"
        assert members.status_code == 200, members.content
        assert [row["scenario_key"] for row in members.json()] == [KEYS[0]]
        assert held_back(environment).scenario_keys == (KEYS[1],)

    def test_a_seen_case_stays_shown_when_a_revert_brings_it_back(
        self, environment, user
    ):
        _hold(environment, [KEYS[1]])
        _new_default_suite(environment, user, [*NAMES[:2], *self.ADDED])
        wide = environment.suite_version_id
        joined = ensure_held_back(environment).scenario_keys
        # The next suite drops every seen case; a revert brings them all back.
        _new_default_suite(environment, user, [NAMES[1]])
        ensure_held_back(environment)
        _revert(environment, wide)

        chosen = ensure_held_back(environment)

        assert len(joined) == 2
        assert chosen.scenario_keys == joined
        assert chosen.suite_version_id == environment.suite_version_id

    def test_a_coding_agent_reads_and_picks_only_the_default_suite(
        self, api_client, environment, user, keys
    ):
        old_suite = environment.suite_version_id
        _hold(environment, [KEYS[1]])
        _new_default_suite(environment, user, [*NAMES[:2], *self.ADDED])
        old = f"{BASE}/{environment.id}/versions/suite/{old_suite}/members/"

        coder = _as(api_client, keys.coder, "get", old)
        person = _as(api_client, keys.user, "get", old)
        plan = _as(
            api_client,
            keys.coder,
            "get",
            f"{BASE}/{environment.id}/run-plan/?suite_version_id={old_suite}",
        )
        run = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {
                "scenario_ids": [KEYS[0]],
                "trials": 1,
                "suite_version_id": str(old_suite),
            },
            HTTP_IDEMPOTENCY_KEY="old-suite",
        )

        assert coder.status_code == plan.status_code == run.status_code == 404
        assert run.json()["error"] == "version_not_found", run.content
        assert person.status_code == 200, person.content
        assert [row["scenario_key"] for row in person.json()] == KEYS

    def test_a_completed_verify_stays_final_once_its_cases_are_dropped(
        self, environment, user
    ):
        _hold(environment, [KEYS[1]])
        candidate = _second_agent(environment)
        first = _verify(environment, candidate)
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        _new_default_suite(environment, user, [NAMES[0], NAMES[2]])

        assert _verify(environment, candidate).id == first.id

    def test_a_discarded_pinned_suite_does_not_stop_a_verify(self, environment, user):
        old_suite = environment.suite_version_id
        _hold(environment, [KEYS[1]])
        _new_default_suite(environment, user, [*NAMES[:2], *self.ADDED])
        HarnessSuiteVersion.no_workspace_objects.filter(id=old_suite).update(
            status=VersionStatus.DISCARDED
        )
        candidate = _second_agent(environment)
        # The new suite proved, with no other agent version recorded on its validation.
        _proved_on(
            environment, environment.environment_version, environment.suite_version
        )
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).update(job=None)

        run = _verify(environment, candidate)

        assert run.suite_version_id == environment.suite_version_id
        assert KEYS[1] in run.payload["metadata"]["selected_scenario_keys"]
        assert KEYS[0] not in run.payload["metadata"]["selected_scenario_keys"]


def _lock(environment, *, test, train, unlocked=False):
    """A lock of the environment's default pair with ``test`` and ``train`` splits."""
    return _locked_version(
        SimpleNamespace(
            environment=environment,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
        ),
        test=test,
        train=train,
        unlocked=unlocked,
    )


class TestOnALockedPair:
    """On a locked default pair, the held-back cases are the lock's test split, not the
    hash's pick; every environment already holds a hash pick when its pair is locked."""

    def test_the_test_split_replaces_the_hash_pick(self, environment):
        _hold(environment, [KEYS[1]])
        locked = _lock(environment, test=[KEYS[0]], train=[KEYS[1]])

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == (KEYS[0],)
        assert chosen.seen_keys == (KEYS[1],)
        assert chosen.locked_version_id == locked.id
        environment.refresh_from_db()
        assert held_back(environment) == chosen

    def test_a_verify_runs_exactly_the_test_split(self, api_client, environment, keys):
        _hold(environment, [KEYS[1]])
        locked = _lock(environment, test=[KEYS[0]], train=[KEYS[1]])

        run = _verify(environment, _second_agent(environment))
        read = _as(
            api_client, keys.coder, "get", f"{BASE}/{environment.id}/verify/{run.id}/"
        )

        assert run.payload["metadata"]["selected_scenario_keys"] == [KEYS[0]]
        assert read.status_code == 200, read.content
        assert read.json()["held_back_by"] == "lock"
        assert read.json()["locked_version"] == {
            "id": str(locked.id),
            "label": locked.label,
            "locked": True,
        }

    def test_a_verify_before_the_lock_stays_a_sample(self, environment):
        _hold(environment, [KEYS[1]])
        candidate = _second_agent(environment)
        before = _verify(environment, candidate)
        HostedHarnessJob.no_workspace_objects.filter(id=before.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]])

        again = _verify(environment, candidate)

        assert again.id == before.id
        before.refresh_from_db()
        result = verify_result(before)
        assert result["held_back_by"] == "sample"
        assert result["locked_version"] is None

    def test_a_verify_reports_only_a_lock_of_its_own_organization(self, environment):
        _hold(environment, [KEYS[1]])
        locked = _lock(environment, test=[KEYS[0]], train=[KEYS[1]])
        run = _verify(environment, _second_agent(environment))
        assert verify_result(run)["locked_version"]["id"] == str(locked.id)

        run.organization = Organization.objects.create(name="Other Organization")
        result = verify_result(run)

        assert result["held_back_by"] == "sample"
        assert result["locked_version"] is None

    def test_a_held_back_case_the_suite_dropped_stays_held_back(self, environment):
        _hold(environment, [KEYS[1], "dropped_case"])
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]])

        chosen = ensure_held_back(environment)
        run = _verify(environment, _second_agent(environment))

        assert chosen.scenario_keys == tuple(sorted([KEYS[0], "dropped_case"]))
        assert run.payload["metadata"]["selected_scenario_keys"] == [KEYS[0]]

    def test_a_held_back_case_the_lock_gives_no_split_stays_held_back(
        self, environment
    ):
        # KEYS[1] is in the suite but off the lock's roster: a later lock may test it.
        _hold(environment, [KEYS[1]])
        _lock(environment, test=[KEYS[0]], train=[])

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == (KEYS[0], KEYS[1])
        assert chosen.seen_keys == ()

    def test_a_lock_before_any_set_holds_back_its_test_split(self, environment):
        # The hash alone would hold back KEYS[1].
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]])

        assert ensure_held_back(environment).scenario_keys == (KEYS[0],)

    def test_a_relock_keeps_the_test_split_held_back(self, environment):
        _hold(environment, [KEYS[1]])
        first = _lock(environment, test=[KEYS[0]], train=[KEYS[1]])
        ensure_held_back(environment)
        now = timezone.now()
        HarnessLockedVersion.no_workspace_objects.filter(id=first.id).update(
            unlocked_at=now
        )
        ensure_held_back(environment)
        # Locking the same versions again: a new lock with the same splits.
        second = HarnessLockedVersion.no_workspace_objects.create(
            environment=environment,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
            label="2026.11.2",
            locked_at=now,
            train_count=1,
            test_count=1,
        )
        for member in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=first
        ):
            HarnessLockedVersionMember.no_workspace_objects.create(
                locked_version=second,
                scenario_id=member.scenario_id,
                split=member.split,
            )

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == (KEYS[0],)
        assert chosen.locked_version_id == second.id

    def test_an_unlocked_pair_keeps_the_hash_pick_and_permanent_test_split(
        self, environment
    ):
        _hold(environment, [KEYS[1]])
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]], unlocked=True)

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == tuple(sorted((KEYS[0], KEYS[1])))
        assert chosen.locked_version_id is None

    def test_an_unlock_keeps_the_test_split_held_back(self, environment):
        _hold(environment, [KEYS[1]])
        locked = _lock(environment, test=[KEYS[0]], train=[KEYS[1]])
        ensure_held_back(environment)
        HarnessLockedVersion.no_workspace_objects.filter(id=locked.id).update(
            unlocked_at=timezone.now()
        )

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == (KEYS[0],)
        assert chosen.locked_version_id is None

    def test_live_relock_leaving_out_prior_test_case_keeps_it_held_back(
        self, environment
    ):
        first = _lock(environment, test=[KEYS[0]], train=[KEYS[1]], unlocked=True)
        lock_b = HarnessLockedVersion.no_workspace_objects.create(
            environment=environment,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
            label="2026.11.2",
            locked_at=timezone.now(),
            train_count=1,
            test_count=0,
        )
        for member in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=first, split="train"
        ):
            HarnessLockedVersionMember.no_workspace_objects.create(
                locked_version=lock_b,
                scenario_id=member.scenario_id,
                split=member.split,
            )

        chosen = ensure_held_back(environment)

        assert KEYS[0] in chosen.scenario_keys
        assert chosen.locked_version_id == lock_b.id

        after_read = read_held_back(environment)
        assert KEYS[0] in after_read.scenario_keys
        assert KEYS[0] not in after_read.seen_keys
        assert KEYS[0] not in after_read.read_keys

        environment.refresh_from_db()
        stored_payload = dict(environment.payload)
        assert (
            _behind(
                held_back(environment),
                environment.suite_version_id,
                _pair_lock(environment),
                _permanent_test_keys(environment),
            )
            is False
        )
        second = ensure_held_back(environment)
        assert second == after_read
        environment.refresh_from_db()
        assert environment.payload == stored_payload

    def test_a_coding_agent_reads_and_runs_without_the_test_split(
        self, api_client, environment, keys
    ):
        _hold(environment, [KEYS[1]])
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]])
        members = (
            f"{BASE}/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/"
        )

        detail = _as(api_client, keys.coder, "get", f"{BASE}/{environment.id}/")
        listed = _as(api_client, keys.coder, "get", members)
        named = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": [KEYS[0]], "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-test-key",
        )
        every = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-run-all",
        )

        assert detail.status_code == listed.status_code == 200, detail.content
        assert [row["scenario_key"] for row in detail.json()["scenarios"]] == [KEYS[1]]
        assert [row["scenario_key"] for row in listed.json()] == [KEYS[1]]
        assert KEYS[0] not in detail.content.decode() + listed.content.decode()
        assert named.status_code == 400, named.content
        assert named.json()["error"] == "scenario_selection_unknown"
        assert every.status_code == 202, every.content
        run = HostedHarnessJob.no_workspace_objects.get(id=every.json()["job_id"])
        assert run.payload["metadata"]["selected_scenario_keys"] == [KEYS[1]]


class TestVerify:
    def test_runs_the_held_back_cases_at_n_trials_pinned_to_their_suite(
        self, environment, temporal, django_capture_on_commit_callbacks
    ):
        candidate = _second_agent(environment)
        chosen = ensure_held_back(environment)

        with django_capture_on_commit_callbacks(execute=True):
            run = _verify(environment, candidate, trials=3)

        run.refresh_from_db()
        metadata = run.payload["metadata"]
        assert run.verify_of_id == environment.id
        assert run.agent_version_id == candidate.id
        assert run.suite_version_id == chosen.suite_version_id
        assert metadata["selected_scenario_keys"] == list(chosen.scenario_keys)
        assert metadata["trials"] == 3
        assert _executions(run).count() == 3 * len(chosen.scenario_keys)
        assert "coding_agent_key_id" not in metadata
        temporal.usage.assert_called_once()
        temporal.start.assert_called_once()
        assert temporal.start.call_args.args[0] == str(run.id)

    def test_trials_shrink_to_fit_the_run_cap(self, environment, settings):
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 2
        cases = len(ensure_held_back(environment).scenario_keys)

        run = _verify(environment, _second_agent(environment), trials=5)

        assert run.payload["metadata"]["trials"] == 2 // cases
        assert VERIFY_HELD_BACK_TOTAL_KEY not in run.payload["metadata"]
        assert _executions(run).count() == cases * (2 // cases)

    def test_held_back_set_larger_than_cap_freezes_deterministic_sample(
        self, environment, user, settings
    ):
        _new_default_suite(
            environment,
            user,
            [
                *NAMES[:2],
                "refund_late_order",
                "update_home_address",
                "report_lost_item",
                "cancel_subscription",
            ],
        )
        _proved_on(
            environment, environment.environment_version, environment.suite_version
        )
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).update(job=None)
        all_held_back = _suite_keys(environment)[:4]
        _hold(environment, all_held_back)
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 2

        first_run = _verify(environment, _second_agent(environment), trials=3)
        first_run.state = HostedHarnessJob.State.COMPLETED
        first_run.save(update_fields=["state"])
        second_run = _verify(environment, environment.agent_version, trials=3)

        first_meta = first_run.payload["metadata"]
        second_meta = second_run.payload["metadata"]
        assert first_meta["trials"] == 1
        assert len(first_meta["selected_scenario_keys"]) == 2
        assert set(first_meta["selected_scenario_keys"]).issubset(all_held_back)
        assert first_meta[VERIFY_HELD_BACK_TOTAL_KEY] == 4
        assert _executions(first_run).count() == 2
        assert (
            second_meta["selected_scenario_keys"]
            == first_meta["selected_scenario_keys"]
        )
        assert second_meta[VERIFY_HELD_BACK_TOTAL_KEY] == 4

    def test_a_version_is_verified_once(self, environment, temporal):
        candidate = _second_agent(environment)

        first = _verify(environment, candidate, trials=2)
        again = _verify(environment, candidate, trials=5)

        assert again.id == first.id
        assert (
            HostedHarnessJob.no_workspace_objects.filter(verify_of=environment).count()
            == 1
        )
        temporal.usage.assert_called_once()

    def test_a_completed_verify_is_final(self, environment):
        candidate = _second_agent(environment)
        first = _verify(environment, candidate)
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )

        assert _verify(environment, candidate, trials=5).id == first.id

    def test_missing_callback_url_fails_the_verify_job_and_execution(
        self, environment, temporal, settings, django_capture_on_commit_callbacks
    ):
        candidate = _second_agent(environment)
        settings.HARNESS_PUBLIC_BASE_URL = ""
        with django_capture_on_commit_callbacks(execute=True):
            run = _verify(environment, candidate)

        temporal.start.assert_not_called()
        run.refresh_from_db()
        assert run.state == HostedHarnessJob.State.FAILED
        assert run.failure["code"] == "public_base_url_missing"
        execution = run.test_execution
        assert execution.status == Execution.ExecutionStatus.FAILED
        assert execution.error_reason == run.failure["message"]

    def test_a_verify_that_could_not_be_scheduled_runs_again(
        self, environment, temporal, django_capture_on_commit_callbacks
    ):
        candidate = _second_agent(environment)
        temporal.start.side_effect = RuntimeError("temporal down")
        with django_capture_on_commit_callbacks(execute=True):
            first = _verify(environment, candidate)
        first.refresh_from_db()
        assert first.failure["code"] == "scheduler_unavailable"

        temporal.start.side_effect = None
        with django_capture_on_commit_callbacks(execute=True):
            again = _verify(environment, candidate)

        assert again.id != first.id
        again.refresh_from_db()
        assert again.state == HostedHarnessJob.State.QUEUED
        assert temporal.start.call_args.args[0] == str(again.id)
        assert version_verify(environment, candidate.id) == again
        # The failed one stays out of every user read, and still reads by its id.
        assert not HostedHarnessJob.no_workspace_objects.filter(
            user_runs(), id=first.id
        ).exists()
        assert verify_run(environment, first.id) == first

    def test_a_canceled_verify_runs_again(self, environment):
        candidate = _second_agent(environment)
        first = _verify(environment, candidate)
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            state=HostedHarnessJob.State.CANCELED
        )

        again = _verify(environment, candidate)

        assert again.id != first.id
        assert again.verify_of_id == environment.id

    def test_a_run_holding_the_verify_key_does_not_block_it(
        self, api_client, environment, keys
    ):
        candidate = _second_agent(environment)
        chosen = ensure_held_back(environment)
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        squatter = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY=f"verify:{candidate.id}",
        )
        assert squatter.status_code == 202, squatter.content

        posted = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/verify/",
            {"agent_version_id": str(candidate.id), "trials": 1},
        )

        assert posted.status_code == 202, posted.content
        verify = HostedHarnessJob.no_workspace_objects.get(
            id=posted.json()["verify_id"]
        )
        assert verify.id != uuid.UUID(squatter.json()["job_id"])
        assert verify.verify_of_id == environment.id
        assert verify.payload["metadata"]["selected_scenario_keys"] == list(
            chosen.scenario_keys
        )

    def test_another_version_gets_its_own_verify(self, environment):
        first = _verify(environment, _second_agent(environment))

        other = _verify(environment, environment.agent_version)

        assert other.id != first.id

    def test_an_environment_with_one_scenario_holds_nothing_back(self, environment):
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).exclude(scenario_key=_suite_keys(environment)[0]).delete()

        with pytest.raises(HostedHarnessError) as refused:
            _verify(environment, _second_agent(environment))

        assert refused.value.code == "held_back_empty"
        assert refused.value.message == (
            "this environment's scenarios include no held-back case to verify on"
        )


def test_a_held_back_trial_failed_only_by_a_check_its_proof_never_verified_is_not_counted_failed(
    environment,
):
    from simulate.selectors.held_back import verify_result
    from simulate.services.hosted_harness_ingestion import UNVERIFIED_KEY

    run = _verify(environment, _second_agent(environment))
    executions = list(_executions(run).order_by("trial_index"))
    key = executions[0].source_scenario.scenario_key
    _receipt(executions[0].call_execution, key, {"refunded": True})
    unverified = executions[1].call_execution
    _receipt(unverified, key, {"refunded": False})
    unverified.call_metadata = {
        **unverified.call_metadata,
        UNVERIFIED_KEY: ["refunded"],
    }
    unverified.save(update_fields=["call_metadata"])

    result = verify_result(run)

    assert (result["passed"], result["failed"], result["total"]) == (1, 0, 2)


class TestVerifyApi:
    def test_post_then_get_counts_only(self, api_client, environment, keys):
        candidate = _second_agent(environment)

        posted = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/verify/",
            {"agent_version_id": str(candidate.id), "trials": 2},
        )

        assert posted.status_code == 202, posted.content
        assert set(posted.json()) == {"verify_id", "state"}
        run = HostedHarnessJob.no_workspace_objects.get(id=posted.json()["verify_id"])
        executions = list(_executions(run).order_by("trial_index"))
        key = executions[0].source_scenario.scenario_key
        _receipt(executions[0].call_execution, key, {"refunded": True})
        _receipt(executions[1].call_execution, key, {"refunded": False})
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )

        read = _as(
            api_client,
            keys.coder,
            "get",
            f"{BASE}/{environment.id}/verify/{run.id}/",
        )

        assert read.status_code == 200, read.content
        body = read.json()
        assert set(body) == VERIFY_FIELDS
        assert body == {
            "state": "completed",
            "passed": 1,
            "failed": 1,
            "total": 2,
            "trials": 2,
            "held_back_pass_rate": None,
            "limited_validation": True,
            "held_back_by": "sample",
            "locked_version": None,
            "read_cases_left_out": 0,
        }
        text = json.dumps(body)
        names = executions[0].source_scenario.scenario.name
        for hidden in (key, names, "refunded"):
            assert hidden not in text

    def test_verify_result_zero_held_back_cases_is_not_limited_validation(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from simulate.pydantic_schemas.agent_fix import HELD_BACK_VERIFIED_MIN
        from simulate.selectors.held_back import verify_result

        class _EmptyExecs:
            def select_related(self, *_args):
                return self

            def only(self, *_args):
                return []

        monkeypatch.setattr(
            HostedHarnessExecution.no_workspace_objects,
            "filter",
            lambda **_kwargs: _EmptyExecs(),
        )

        def _run_for(keys):
            return SimpleNamespace(
                id="run-1",
                state="completed",
                run_test_id=None,
                payload={"metadata": {"selected_scenario_keys": keys, "trials": 1}},
            )

        assert verify_result(_run_for([]))["limited_validation"] is False
        assert verify_result(_run_for(["s1"]))["limited_validation"] is True
        at_min = [f"s{i}" for i in range(HELD_BACK_VERIFIED_MIN)]
        assert verify_result(_run_for(at_min))["limited_validation"] is False

    def test_held_back_range_treats_case_as_sampling_unit_and_hides_below_min(self):
        def _exec(case_id, passed_verdict):
            if passed_verdict is None:
                meta = {}
            else:
                meta = {
                    "hosted_harness_receipt": {
                        "status": "passed" if passed_verdict else "failed",
                        "sub_goals": [{"name": "ok", "held": passed_verdict}],
                    }
                }
            return SimpleNamespace(
                source_scenario_id=case_id,
                call_execution=SimpleNamespace(call_metadata=meta),
            )

        def _run_with(execs, case_count, trials):
            run = SimpleNamespace(
                state=HostedHarnessJob.State.COMPLETED,
                run_test_id=None,
                payload={
                    "metadata": {
                        "selected_scenario_keys": [f"c-{i}" for i in range(case_count)],
                        "trials": trials,
                    }
                },
            )
            qs = SimpleNamespace(
                select_related=lambda *_a, **_kw: SimpleNamespace(
                    only=lambda *_oa, **_okw: execs
                )
            )
            with patch.object(
                HostedHarnessExecution.no_workspace_objects,
                "filter",
                return_value=qs,
            ):
                return verify_result(run)

        # Two cases × 5 trials = 10 decided trials, still below MIN_INTERVAL_SCENARIOS.
        small_execs = [_exec(f"case-{c}", True) for c in range(2) for _ in range(5)]
        small = _run_with(small_execs, 2, 5)
        assert (small["passed"], small["failed"], small["total"]) == (10, 0, 10)
        assert small["held_back_pass_rate"] is None

        # MIN_INTERVAL_SCENARIOS (10) decided cases with unequal trial counts
        # (8 × 1/1, 1 × 3/4, 1 × 0/4) + 1 undecided case:
        # per-case mean = 8.75 / 10 (0.875) vs pooled trials = 11 / 16 (0.6875).
        assert MIN_INTERVAL_SCENARIOS == 10
        large_execs = []
        for idx in range(8):
            large_execs.append(_exec(f"case-{idx}", True))
        for outcome in (True, True, True, False):
            large_execs.append(_exec("case-8", outcome))
        for _ in range(4):
            large_execs.append(_exec("case-9", False))
        large_execs.append(_exec("case-undecided", None))

        large = _run_with(large_execs, MIN_INTERVAL_SCENARIOS + 1, 4)
        assert (large["passed"], large["failed"]) == (11, 5)
        assert large["held_back_pass_rate"] == [0.568, 0.9739]
        decided = large["passed"] + large["failed"]
        trial_rate = [
            round(bound, 4) for bound in wilson_interval(large["passed"], decided)
        ]
        assert large["held_back_pass_rate"] != trial_rate

    def test_a_trial_the_run_results_fail_on_a_required_eval_counts_as_failed(
        self, settings, environment
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
        run = _verify(environment, _second_agent(environment), trials=1)
        execution = _executions(run).first()
        call = execution.call_execution
        _receipt(call, execution.source_scenario.scenario_key, {"refunded": True})
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {**call.call_metadata, "harness_outcome_status": "passed"}
        call.save(update_fields=["status", "call_metadata"])
        required = LiveEvals(
            {"policy": LiveEval(SimpleNamespace(config={"required": True}), None)}
        )

        with (
            patch(
                "simulate.services.run_results_v3_scoring.live_eval_specs",
                return_value=required,
            ) as specs,
            patch(
                "simulate.services.run_results_v3.call_outcome",
                return_value="failed",
            ) as outcome,
        ):
            result = verify_result(run)

        specs.assert_called_once_with(run.run_test_id)
        assert outcome.call_count == 1
        assert (result["passed"], result["failed"]) == (0, 1)

    @pytest.mark.parametrize(
        ("required_rule", "held_sub_goal", "expected"),
        [
            (True, True, (0, 0, 1)),
            (True, False, (0, 1, 1)),
            (False, True, (1, 0, 1)),
        ],
    )
    def test_skipped_required_eval_does_not_count_held_back_trial_as_passed(
        self, settings, environment, required_rule, held_sub_goal, expected
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
        run = _verify(environment, _second_agent(environment), trials=1)
        template = EvalTemplate.objects.create(
            name="Coherence",
            config={"output": "Pass/Fail"},
            organization=environment.organization,
            output_type_normalized="pass_fail",
        )
        required = SimulateEvalConfig.objects.create(
            name="Coherence",
            eval_template=template,
            run_test_id=run.run_test_id,
            config={"required": True},
        )
        execution = _executions(run).first()
        call = execution.call_execution
        _receipt(
            call, execution.source_scenario.scenario_key, {"refunded": held_sub_goal}
        )
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            **call.call_metadata,
            "harness_outcome_status": "passed" if held_sub_goal else "failed",
        }
        call.eval_outputs = {
            str(required.id): {"status": "skipped", "skipped": True, "output": None}
        }
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        result = verify_result(run)

        assert (result["passed"], result["failed"], result["total"]) == expected

    def test_repeat_post_returns_the_same_verify(self, api_client, environment, keys):
        candidate = _second_agent(environment)
        path = f"{BASE}/{environment.id}/verify/"

        first = _as(
            api_client,
            keys.coder,
            "post",
            path,
            {"agent_version_id": str(candidate.id)},
        )
        again = _as(
            api_client,
            keys.coder,
            "post",
            path,
            {"agent_version_id": str(candidate.id), "trials": 7},
        )

        assert first.status_code == again.status_code == 202, again.content
        assert again.json()["verify_id"] == first.json()["verify_id"]
        run = HostedHarnessJob.no_workspace_objects.get(id=first.json()["verify_id"])
        assert run.payload["metadata"]["trials"] == 3

    def test_unfinished_verify_has_no_range(self, api_client, environment, keys):
        run = _verify(environment, _second_agent(environment))

        read = _as(
            api_client, keys.coder, "get", f"{BASE}/{environment.id}/verify/{run.id}/"
        )

        assert read.json()["held_back_pass_rate"] is None
        assert read.json()["passed"] == read.json()["failed"] == 0

    def test_get_reads_only_this_environment_s_verifies(
        self, api_client, environment, keys, user, workspace, storage
    ):
        verify = _verify(environment, _second_agent(environment))
        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=_suite_keys(environment),
            trials=1,
            idempotency_key="human",
        )
        other = _environment(user, workspace, "other-env", storage)

        def read(on, run_id, key=keys.coder):
            path = f"{BASE}/{on.id}/verify/{run_id}/"
            return _as(api_client, key, "get", path).status_code

        assert read(environment, verify.id) == 200
        assert read(environment, run.id) == 404
        # The coding agent's key is refused on any other environment before the view;
        # a person's key reaches the view, which finds no verify of that environment.
        assert read(other, verify.id) == 403
        assert read(other, verify.id, key=keys.user) == 404

    @pytest.mark.parametrize("trials", [0, 21])
    def test_trials_out_of_range(self, api_client, environment, keys, trials):
        posted = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/verify/",
            {"agent_version_id": str(environment.agent_version_id), "trials": trials},
        )

        assert posted.status_code == 400

    def test_a_coding_agent_may_not_run_a_split(self, api_client, environment, keys):
        posted = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"split": "test", "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-split",
        )

        assert posted.status_code == 422, posted.content
        assert posted.json()["error"] == "split_not_for_coding_agent"
        assert (
            posted.json()["message"]
            == "A coding agent runs every scenario. Leave out the split."
        )
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment, split__isnull=False
        ).exists()

    @pytest.mark.parametrize("scenario_keys", [None, "first", "last"])
    def test_a_coding_agent_may_not_plan_a_split(
        self, api_client, environment, keys, scenario_keys
    ):
        # One refusal for every selection: none of them says which split a case is in.
        query = {"split": "test"}
        if scenario_keys is not None:
            suite = _suite_keys(environment)
            query["scenario_keys"] = suite[0] if scenario_keys == "first" else suite[-1]

        plan = api_client.get(
            f"{BASE}/{environment.id}/run-plan/",
            query,
            HTTP_X_API_KEY=keys.coder.api_key,
            HTTP_X_SECRET_KEY=keys.coder.secret_key,
        )

        assert plan.status_code == 422, plan.content
        assert plan.json()["error"] == "split_not_for_coding_agent"
        assert (
            plan.json()["message"]
            == "A coding agent runs every scenario. Leave out the split."
        )


class TestCodingAgentExclude:
    """An exclude is resolved from the cases a coding agent may read: a held-back one
    reads as unknown, and is never run."""

    def _both(self, api_client, environment, keys, exclude, only=None):
        if only == "run":
            return self._run(api_client, environment, keys, exclude)
        plan = api_client.get(
            f"{BASE}/{environment.id}/run-plan/",
            {"exclude_scenario_keys": ",".join(exclude)},
            HTTP_X_API_KEY=keys.coder.api_key,
            HTTP_X_SECRET_KEY=keys.coder.secret_key,
        )
        if only == "plan":
            return plan
        return plan, self._run(api_client, environment, keys, exclude)

    def _run(self, api_client, environment, keys, exclude):
        return _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"exclude_scenario_ids": exclude, "trials": 1},
            HTTP_IDEMPOTENCY_KEY=f"coder-exclude-{exclude[0]}",
        )

    def test_a_held_back_case_reads_as_an_unknown_one(
        self, api_client, environment, keys
    ):
        _hold(environment, [KEYS[1]])

        held = self._both(api_client, environment, keys, [KEYS[1]])
        unknown = self._both(api_client, environment, keys, ["no-such-case"])

        for (plan, run), name in ((held, KEYS[1]), (unknown, "no-such-case")):
            for response in (plan, run):
                assert response.status_code == 400, response.content
                assert response.json()["error"] == "scenario_selection_unknown"
                assert (
                    response.json()["message"]
                    == f"{name} is not in this scenario version"
                )

    @pytest.mark.parametrize("first", ["plan", "run"])
    def test_its_first_call_holds_back_before_the_exclude_is_read(
        self, api_client, environment, keys, first, monkeypatch
    ):
        # The set the first call chooses, pinned rather than left to the hash.
        monkeypatch.setattr(
            "simulate.services.harness_verify._pick",
            lambda seed, keys, count: [key for key in keys if key == KEYS[0]],
        )
        assert held_back(environment) is None

        answer = self._both(api_client, environment, keys, [KEYS[0]], only=first)

        environment.refresh_from_db()
        assert held_back(environment).scenario_keys == (KEYS[0],)
        assert answer.status_code == 400, answer.content
        assert (answer.json()["error"], answer.json()["message"]) == (
            "scenario_selection_unknown",
            f"{KEYS[0]} is not in this scenario version",
        )

    def test_it_runs_the_suite_without_its_held_back_and_excluded_cases(
        self, api_client, environment, keys, user
    ):
        names = [*NAMES, "report_lost_item"]
        _new_default_suite(environment, user, names)
        _proved_on(environment, environment.environment_version)
        suite = [_key(name) for name in names]
        _hold(environment, [suite[1]])

        run = self._run(api_client, environment, keys, [suite[2]])

        assert run.status_code == 202, run.content
        metadata = HostedHarnessJob.no_workspace_objects.get(
            id=run.json()["job_id"]
        ).payload["metadata"]
        expected = [suite[0], suite[3]]
        assert requested_scenario_keys(metadata) == expected
        assert metadata["selected_scenario_keys"] == expected

    def test_excluding_every_case_it_reads_runs_no_held_back_one(
        self, api_client, environment, keys
    ):
        _hold(environment, [KEYS[1]])

        plan, run = self._both(api_client, environment, keys, [KEYS[0]])

        for response in (plan, run):
            assert response.status_code == 400, response.content
            assert response.json()["error"] == "scenario_selection_empty"
        assert KEYS[1] not in plan.content.decode() + run.content.decode()
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).exists()


class TestVerifyRunsStayOutOfTheUsersRuns:
    @pytest.fixture
    def runs(self, environment):
        human, _ = create_selected_harness_run(
            environment,
            scenario_keys=_suite_keys(environment),
            trials=1,
            idempotency_key="human",
        )
        verify = _verify(environment, _second_agent(environment))
        for run in (human, verify):
            _done(run)
        return SimpleNamespace(human=human, verify=verify)

    def test_the_selectors(self, environment, runs):
        executions = set(user_executions().values_list("id", flat=True))
        environment_runs = set(
            user_environment_runs(environment).values_list("id", flat=True)
        )

        assert runs.human.test_execution_id in executions
        assert runs.verify.test_execution_id not in executions
        assert environment_runs == {runs.human.id}

    def test_an_execution_without_a_harness_run_stays(self, environment):
        plain = Execution.objects.create(
            run_test=environment.run_test,
            status=Execution.ExecutionStatus.COMPLETED,
        )

        assert user_executions().filter(id=plain.id).exists()

    def test_the_environments_run_count(self, environment, runs):
        assert environment_run_counts([environment.id]) == {environment.id: 1}
        assert environment_row(environment)["runs_count"] == 1

    def test_the_run_history(self, auth_client, environment, runs):
        response = auth_client.get(
            f"/simulate/run-tests/{environment.run_test_id}/executions/"
        )

        assert response.status_code == 200, response.content
        listed = {row["id"] for row in response.json()["results"]}
        assert str(runs.human.test_execution_id) in listed
        assert str(runs.verify.test_execution_id) not in listed

    def test_the_harness_job_list(self, auth_client, runs):
        response = auth_client.get("/simulate/api/harness-jobs/")

        assert response.status_code == 200, response.content
        listed = {row["job"]["job_id"] for row in response.json()}
        assert str(runs.human.id) in listed
        assert str(runs.verify.id) not in listed


class TestRunsACodingAgentAsksFor:
    def _run(self, api_client, key, environment, scenario_keys, idempotency_key):
        return _as(
            api_client,
            key,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": scenario_keys, "trials": 1},
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
        )

    def test_a_held_back_case_reads_as_an_unknown_one(
        self, api_client, environment, keys
    ):
        hidden = ensure_held_back(environment).scenario_keys[0]

        held = self._run(api_client, keys.coder, environment, [hidden], "held")
        unknown = self._run(api_client, keys.coder, environment, ["no-such"], "none")

        assert held.status_code == unknown.status_code == 400, held.content
        assert held.json()["error"] == unknown.json()["error"]
        assert held.json()["error"] == "scenario_selection_unknown"
        assert held.json()["message"].replace(hidden, "KEY") == unknown.json()[
            "message"
        ].replace("no-such", "KEY")

    def test_a_mixed_selection_names_only_what_it_sent(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)

        response = self._run(
            api_client, keys.coder, environment, _suite_keys(environment), "coder"
        )

        assert response.status_code == 400, response.content
        assert response.json()["error"] == "scenario_selection_unknown"
        shown = set(_suite_keys(environment)) - set(chosen.scenario_keys)
        assert not any(key in response.json()["message"] for key in shown)

    def test_the_first_run_chooses_the_set_before_it_checks(
        self, api_client, environment, keys
    ):
        assert held_back(environment) is None

        response = self._run(
            api_client, keys.coder, environment, _suite_keys(environment), "coder"
        )

        assert response.status_code == 400, response.content
        environment.refresh_from_db()
        assert held_back(environment) is not None

    def test_the_rest_runs_and_carries_the_key(self, api_client, environment, keys):
        chosen = ensure_held_back(environment)
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]

        response = self._run(api_client, keys.coder, environment, shown, "coder")

        assert response.status_code == 202, response.content
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job_id"])
        assert run.payload["metadata"]["coding_agent_key_id"] == str(keys.coder.id)
        assert run.verify_of_id is None

    def test_its_request_key_never_returns_a_person_s_or_another_key_s_run(
        self, api_client, user, workspace, environment, keys
    ):
        chosen = ensure_held_back(environment)
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        person = self._run(api_client, keys.user, environment, shown, "shared")
        # The person's run could not be scheduled, so a replay of it would re-queue it.
        HostedHarnessJob.no_workspace_objects.filter(id=person.json()["job_id"]).update(
            state=HostedHarnessJob.State.FAILED,
            failure={"code": "scheduler_unavailable"},
        )
        other = _api_key(user, workspace, "coding_agent", environment)

        coder = self._run(api_client, keys.coder, environment, shown, "shared")
        again = self._run(api_client, keys.coder, environment, shown, "shared")
        second = self._run(api_client, other, environment, shown, "shared")

        assert coder.status_code == second.status_code == 202, coder.content
        ids = {person.json()["job_id"], coder.json()["job_id"], second.json()["job_id"]}
        assert len(ids) == 3
        assert again.json()["job_id"] == coder.json()["job_id"]
        untouched = HostedHarnessJob.no_workspace_objects.get(
            id=person.json()["job_id"]
        )
        assert untouched.state == HostedHarnessJob.State.FAILED

    def test_a_person_still_runs_every_case(self, api_client, environment, keys):
        ensure_held_back(environment)

        response = self._run(
            api_client, keys.user, environment, _suite_keys(environment), "person"
        )

        assert response.status_code == 202, response.content
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job_id"])
        assert "coding_agent_key_id" not in run.payload["metadata"]

    def test_the_service_refuses_for_a_coding_agent_only(self, environment):
        chosen = ensure_held_back(environment)

        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=list(chosen.scenario_keys),
                trials=1,
                idempotency_key="coder",
                coding_agent_key_id=str(uuid4()),
            )
        allowed, created = create_selected_harness_run(
            environment,
            scenario_keys=list(chosen.scenario_keys),
            trials=1,
            idempotency_key="fix-or-chat",
        )

        assert refused.value.code == "scenario_selection_unknown"
        assert created and allowed.verify_of_id is None

    def test_the_service_refuses_a_coding_agent_without_a_held_back_set(
        self, environment
    ):
        assert held_back(environment) is None

        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=_suite_keys(environment),
                trials=1,
                idempotency_key="coder",
                coding_agent_key_id=str(uuid4()),
            )

        assert refused.value.code == "coding_agent_needs_suite_version"
        assert refused.value.status_code == 409


class TestWithoutASuiteVersion:
    """Nothing can be held back without a suite version, so a coding agent is refused
    rather than shown every case."""

    def test_require_held_back_refuses(self, user, workspace, storage, settings):
        from simulate.services.harness_verify import require_held_back
        from simulate.tests.test_harness_versioning_backfill import _legacy

        settings.HARNESS_VERSIONING_ENABLED = False
        legacy = _legacy(user, workspace, "no-suite", storage)
        assert legacy.suite_version_id is None

        with pytest.raises(HostedHarnessError) as refused:
            require_held_back(legacy)

        assert refused.value.code == "coding_agent_needs_suite_version"
        assert refused.value.status_code == 409

    def test_a_verify_is_refused_with_nothing_held_back(
        self, user, workspace, storage, settings
    ):
        from simulate.tests.test_harness_versioning_backfill import _legacy

        settings.HARNESS_VERSIONING_ENABLED = False
        legacy = _legacy(user, workspace, "no-suite-verify", storage)
        assert legacy.suite_version_id is None

        with pytest.raises(HostedHarnessError) as refused:
            start_verify(legacy, agent_version_id=uuid4(), trials=1)

        assert refused.value.code == "held_back_empty"
        assert refused.value.status_code == 409

    def test_the_reads_refuse_rather_than_hide_nothing(self, environment, keys):
        from simulate.views.harness_environment import _held_back_from

        coder = SimpleNamespace(org_api_key=keys.coder)
        person = SimpleNamespace(org_api_key=keys.user)
        with patch(
            "simulate.services.harness_verify.read_held_back", return_value=None
        ):
            with pytest.raises(HostedHarnessError) as refused:
                _held_back_from(coder, environment)
            assert _held_back_from(person, environment) == ()

        assert refused.value.code == "coding_agent_needs_suite_version"


class TestWhatACodingAgentReads:
    def test_the_environment_leaves_out_the_held_back_cases(
        self, api_client, environment, keys
    ):
        path = f"{BASE}/{environment.id}/"

        coder = _as(api_client, keys.coder, "get", path)
        person = _as(api_client, keys.user, "get", path)

        assert coder.status_code == person.status_code == 200, coder.content
        environment.refresh_from_db()
        chosen = held_back(environment)
        hidden = chosen.scenario_keys[0]
        every = _suite_keys(environment)
        assert set(chosen.read_keys) == set(every) - {hidden}
        assert "full_scope_read_at" not in environment.payload["metadata"]
        assert {row["scenario_key"] for row in person.json()["scenarios"]} == set(every)
        assert {row["scenario_key"] for row in coder.json()["scenarios"]} == set(
            every
        ) - {hidden}
        assert hidden not in coder.content.decode()
        assert (
            coder.json()["overview"]["scenario_count"]
            == person.json()["overview"]["scenario_count"] - 1
        )

    def test_a_suite_version_leaves_out_the_held_back_cases(
        self, api_client, environment, keys
    ):
        path = (
            f"{BASE}/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/"
        )

        coder = _as(api_client, keys.coder, "get", path)
        person = _as(api_client, keys.user, "get", path)

        assert coder.status_code == person.status_code == 200, coder.content
        environment.refresh_from_db()
        hidden = held_back(environment).scenario_keys[0]
        every = _suite_keys(environment)
        assert [row["scenario_key"] for row in person.json()] == every
        assert [row["scenario_key"] for row in coder.json()] == [
            key for key in every if key != hidden
        ]
        assert hidden not in coder.content.decode()

    def test_a_page_counts_and_searches_without_the_held_back_cases(
        self, api_client, environment, keys
    ):
        path = (
            f"{BASE}/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/"
        )
        _as(api_client, keys.coder, "get", path)
        environment.refresh_from_db()
        hidden = held_back(environment).scenario_keys[0]
        every = _suite_keys(environment)
        path += "page/"

        page = _as(api_client, keys.coder, "get", path, {"limit": 1})
        searched = _as(api_client, keys.coder, "get", path, {"search": hidden})
        person = _as(api_client, keys.user, "get", path, {"search": hidden})

        assert page.status_code == searched.status_code == 200, page.content
        assert page.json()["total"] == len(every) - 1
        assert hidden not in page.content.decode()
        assert searched.json() == {"items": [], "next": None, "total": 0}
        assert [row["scenario_key"] for row in person.json()["items"]] == [hidden]

    def test_a_page_of_a_split_is_refused(self, api_client, environment, keys):
        # A split would name the test cases, which hold the held-back ones.
        path = (
            f"{BASE}/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/page/"
        )

        response = _as(api_client, keys.coder, "get", path, {"split": "test"})
        # Refused before any picked version is read.
        picked = _as(
            api_client,
            keys.coder,
            "get",
            path,
            {"split": "test", "environment_version_id": str(uuid.uuid4())},
        )

        for one in (response, picked):
            assert one.status_code == 422, one.content
            assert one.json()["error"] == "split_not_for_coding_agent"

    def test_its_own_run_reads_without_the_held_back_cases(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)
        hidden = chosen.scenario_keys[0]
        member = HarnessSuiteMember.no_workspace_objects.get(
            suite_version_id=chosen.suite_version_id, scenario_key=hidden
        )
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder",
        )
        assert created.status_code == 202, created.content
        path = f"/simulate/api/harness-jobs/{created.json()['job_id']}/"

        coder = _as(api_client, keys.coder, "get", path)
        person = _as(api_client, keys.user, "get", path)

        assert coder.status_code == person.status_code == 200, coder.content
        # The control: the run's stage outputs name every case of its suite.
        assert hidden in json.dumps(person.json()["stage_outputs"])
        body = coder.json()
        assert set(body) == {"job", "status", "receipts", "consumption", "platform"}
        assert set(body["job"]) == {
            "job_id",
            "run_id",
            "run_test_id",
            "test_execution_id",
            "metadata",
        }
        assert set(body["job"]["metadata"]) <= {
            "environment_job_id",
            "selected_scenario_keys",
            "trials",
            "rerun_execution_keys",
            "version_pins",
        }
        assert body["job"]["metadata"]["selected_scenario_keys"] == shown
        assert body["job"]["test_execution_id"] == created.json()["test_execution_id"]
        assert body["status"] == person.json()["status"]
        text = json.dumps(body)
        for secret in (hidden, member.content["instruction"], member.content["name"]):
            assert secret not in text

    def test_a_failed_run_reads_without_the_guest_output(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)
        hidden = chosen.scenario_keys[0]
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-failed",
        )
        assert created.status_code == 202, created.content
        # A cache-miss certify runs every case of the suite, and the guest's output
        # names them: in the details and in the cause the message ends with.
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "message": f"{RUNTIME_VALIDATION_FAILED}: RuntimeError: {hidden} said hi",
            "details": {
                "guest_log_tail": f"chat timed out in {hidden}: caller said hello",
                "process_logs": f"{hidden} transcript",
            },
        }
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = failure
        run.save(update_fields=["state", "failure", "updated_at"])
        project_terminal_job_onto_run(run, timezone.now())
        execution = created.json()["test_execution_id"]
        call = CallExecution.objects.filter(test_execution_id=execution).first()
        job_path = f"/simulate/api/harness-jobs/{run.id}/"
        reads = [
            job_path,
            f"/simulate/test-executions/{execution}/",
            f"/simulate/v3/test-executions/{execution}/calls/",
            f"/simulate/v3/call-executions/{call.id}/",
        ]

        coder = {path: _as(api_client, keys.coder, "get", path) for path in reads}
        person = _as(api_client, keys.user, "get", job_path)

        for path, response in coder.items():
            assert response.status_code == 200, (path, response.content)
            assert hidden not in json.dumps(response.json()), path
        assert coder[job_path].json()["status"]["failure"] == {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "message": RUNTIME_VALIDATION_FAILED,
        }
        assert person.json()["status"]["failure"] == {
            **failure,
            "details": {},
            "person_message": RUNTIME_VALIDATION_FAILED,
        }
        assert coder[job_path].json()["status"]["failure_summary"] is None
        assert person.json()["status"]["failure_summary"] is None
        assert (
            coder[job_path].json()["status"]["state"] == HostedHarnessJob.State.FAILED
        )

    @pytest.mark.parametrize(
        "stored,read",
        [
            ("agent_exited_before_ready", "agent_exited_before_ready"),
            ("chat_target_timeout", "chat_target_timeout"),
            ("dependency_not_ready_in_time", "dependency_not_ready_in_time"),
            ("chat_ingress_unsupported", "chat_ingress_unsupported"),
            ("unknown", "unknown"),
            # A guest that wrote free text in the cause: the key reads none of it.
            ("RuntimeError: {hidden} said hi", "unknown"),
        ],
    )
    def test_a_failed_run_names_its_cause_only_from_the_closed_set(
        self, api_client, environment, keys, stored, read
    ):
        chosen = ensure_held_back(environment)
        hidden = chosen.scenario_keys[0]
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY=f"coder-cause-{len(stored)}",
        )
        assert created.status_code == 202, created.content
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "message": f"{RUNTIME_VALIDATION_FAILED}: RuntimeError: {hidden} said hi",
            "cause": stored.format(hidden=hidden),
        }
        run.save(update_fields=["state", "failure", "updated_at"])
        project_terminal_job_onto_run(run, timezone.now())
        execution = created.json()["test_execution_id"]
        call = CallExecution.objects.filter(test_execution_id=execution).first()
        job_path = f"/simulate/api/harness-jobs/{run.id}/"
        call_path = f"/simulate/v3/call-executions/{call.id}/"

        job = _as(api_client, keys.coder, "get", job_path)
        call_read = _as(api_client, keys.coder, "get", call_path)

        message = _cause_read(read)
        assert job.json()["status"]["failure"] == {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": read,
            "message": message,
        }
        assert job.json()["status"]["failure_summary"] is None
        assert message in json.dumps(call_read.json(), ensure_ascii=False)
        for response in (job, call_read):
            assert hidden not in json.dumps(response.json())

    @pytest.mark.parametrize(
        "cause,detail,read",
        [
            (
                "agent_exited_before_ready",
                "agent: exited early",
                "agent_exited_before_ready",
            ),
            (None, "agent: exited early", None),
            # The cause decides, never the message: a start timeout recorded without a cause,
            # or as unknown, is not read as the agent's slow start.
            (None, _START_TIMEOUT, None),
            ("unknown", _START_TIMEOUT, "unknown"),
            # A process the agent depends on was not ready: its own cause, not the agent's.
            (
                "dependency_not_ready_in_time",
                _START_TIMEOUT,
                "dependency_not_ready_in_time",
            ),
            # Exit 78 with no recorded cause: the unknown words, not the guest's message.
            ("unknown", "agent: exited early", "unknown"),
        ],
    )
    def test_a_person_s_calls_read_a_named_cause_in_plain_words(
        self, api_client, environment, keys, cause, detail, read
    ):
        created = _as(
            api_client,
            keys.user,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": _suite_keys(environment)[:2], "trials": 1},
            HTTP_IDEMPOTENCY_KEY=f"person-cause-{cause}-{read}-{len(detail)}",
        )
        assert created.status_code == 202, created.content
        raw = f"{RUNTIME_VALIDATION_FAILED}: ProcessRuntimeError: {detail}"
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "message": raw,
            **({"cause": cause} if cause else {}),
        }
        run.save(update_fields=["state", "failure", "updated_at"])

        project_terminal_job_onto_run(run, timezone.now())

        reasons = set(
            CallExecution.objects.filter(
                test_execution_id=created.json()["test_execution_id"]
            ).values_list("ended_reason", flat=True)
        )
        # With a cause every call says it plainly, then what the person's agent printed: it is
        # their own run, and it names which crash it was. Without one, the stored message as before.
        assert reasons == (
            {f"{_cause_read(read)} ProcessRuntimeError: {detail}"} if read else {raw}
        )
        job = _as(api_client, keys.user, "get", f"/simulate/api/harness-jobs/{run.id}/")
        assert job.status_code == 200, job.content
        assert reasons == {job.json()["status"]["failure"]["person_message"]}
        run.refresh_from_db()
        assert run.failure["message"] == raw

    @pytest.mark.parametrize(
        "code,expected",
        [
            ("depends_on_timeout", START_TIMEOUT_LINE),
            (
                "sandbox_launch_failed",
                "Stopped while running the agent — a temporary platform issue "
                "occurred. Run it again; it doesn't count against the agent.",
            ),
        ],
    )
    def test_a_person_reads_the_same_infrastructure_failure_on_the_job_and_calls(
        self, api_client, environment, keys, code, expected
    ):
        created = _as(
            api_client,
            keys.user,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": _suite_keys(environment)[:2], "trials": 1},
            HTTP_IDEMPOTENCY_KEY="person-run-start-timeout",
        )
        assert created.status_code == 202, created.content
        # The run path records the closed code and no cause; the message ends with what the
        # process printed.
        raw = f"{_START_TIMEOUT}\n--- output ---\nlistening soon"
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = {
            "domain": "infrastructure",
            "stage": "running",
            "code": code,
            "message": raw,
        }
        run.save(update_fields=["state", "failure", "updated_at"])

        project_terminal_job_onto_run(run, timezone.now())

        reasons = set(
            CallExecution.objects.filter(
                test_execution_id=created.json()["test_execution_id"]
            ).values_list("ended_reason", flat=True)
        )
        assert reasons == {expected}
        job = _as(api_client, keys.user, "get", f"/simulate/api/harness-jobs/{run.id}/")
        assert job.status_code == 200, job.content
        assert reasons == {job.json()["status"]["failure"]["person_message"]}
        run.refresh_from_db()
        assert run.failure["message"] == raw

    def test_a_run_that_fails_to_install_its_agent_fails_every_call_with_a_reason(
        self, api_client, environment, keys
    ):
        created = _as(
            api_client,
            keys.user,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": _suite_keys(environment)[:2], "trials": 1},
            HTTP_IDEMPOTENCY_KEY="person-run-install-egress",
        )
        assert created.status_code == 202, created.content
        raw = (
            "this run installs its agent's packages, which needs 21 egress domains; "
            "the sandbox provider allows 20"
        )
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "agent_install_egress",
            "message": raw,
        }
        run.save(update_fields=["state", "failure", "updated_at"])

        project_terminal_job_onto_run(run, timezone.now())

        execution = Execution.no_workspace_objects.get(
            id=created.json()["test_execution_id"]
        )
        calls = list(CallExecution.objects.filter(test_execution_id=execution.id))
        assert calls
        assert {call.status for call in calls} == {CallExecution.CallStatus.FAILED}
        reasons = {call.ended_reason for call in calls}
        assert reasons == {raw}
        job = _as(api_client, keys.user, "get", f"/simulate/api/harness-jobs/{run.id}/")
        assert job.status_code == 200, job.content
        assert reasons == {job.json()["status"]["failure"]["person_message"]}
        # The run's own error reads the same words.
        assert execution.status == Execution.ExecutionStatus.FAILED
        assert execution.error_reason == raw

    def test_egress_blocked_run_names_validated_hosts_for_both_readers_without_leaking_guest_text(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)
        hidden = chosen.scenario_keys[0]
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-egress-blocked",
        )
        assert created.status_code == 202, created.content
        failure = {
            "domain": "agent",
            "stage": "building_environment",
            "code": "egress_blocked",
            "message": f"blocked api.stripe.com during {hidden} (not in allowed egress hosts)",
            "details": {
                "blocked_hosts": [
                    "api.stripe.com",
                    f"{hidden} invalid",
                    "not-a-domain",
                ],
                "guest_log_tail": f"{hidden} log line",
            },
        }
        run = HostedHarnessJob.no_workspace_objects.get(id=created.json()["job_id"])
        run.state = HostedHarnessJob.State.FAILED
        run.failure = failure
        run.save(update_fields=["state", "failure", "updated_at"])
        project_terminal_job_onto_run(run, timezone.now())

        job_path = f"/simulate/api/harness-jobs/{run.id}/"
        coder_job = _as(api_client, keys.coder, "get", job_path)
        person_job = _as(api_client, keys.user, "get", job_path)
        assert coder_job.status_code == 200, coder_job.content
        assert person_job.status_code == 200, person_job.content

        coder_failure = coder_job.json()["status"]["failure"]
        assert hidden not in json.dumps(coder_job.json())
        assert coder_failure["code"] == "egress_blocked"
        assert coder_failure["details"] == {"blocked_hosts": ["api.stripe.com"]}
        assert "api.stripe.com" in coder_failure["message"]
        assert (
            "Additional egress domains (security.allowed_egress_domains)"
            in coder_failure["message"]
        )
        assert "\u2014" not in coder_failure["message"]
        assert (
            person_job.json()["status"]["failure"]["person_message"]
            == coder_failure["message"]
        )
        execution = Execution.no_workspace_objects.get(
            id=created.json()["test_execution_id"]
        )
        assert execution.error_reason == coder_failure["message"]
        call_reasons = set(
            CallExecution.objects.filter(test_execution_id=execution.id).values_list(
                "ended_reason", flat=True
            )
        )
        assert call_reasons == {coder_failure["message"]}

    def test_its_result_rows_name_each_failure_s_domain_and_code(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 2},
            HTTP_IDEMPOTENCY_KEY="coder-errored",
        )
        assert created.status_code == 202, created.content
        execution = created.json()["test_execution_id"]
        calls = list(CallExecution.objects.filter(test_execution_id=execution))
        for call, code in zip(
            calls, ("evidence_missing", "not a code: it said hi"), strict=True
        ):
            call.call_metadata = {
                **(call.call_metadata or {}),
                "hosted_harness_receipt": {
                    "status": "error",
                    "failure": {
                        "domain": "simulator",
                        "stage": "grading",
                        "code": code,
                        "message": "free text",
                    },
                },
            }
            call.save(update_fields=["call_metadata"])

        response = _as(
            api_client,
            keys.coder,
            "get",
            f"/simulate/v3/test-executions/{execution}/calls/",
        )

        assert response.status_code == 200, response.content
        rows = {row["id"]: row for row in response.json()["results"]}
        assert rows[str(calls[0].id)]["failure_domain"] == "simulator"
        assert rows[str(calls[0].id)]["failure_code"] == "evidence_missing"
        # A code that is not a code is free text; it is left out.
        assert rows[str(calls[1].id)]["failure_domain"] == "simulator"
        assert rows[str(calls[1].id)]["failure_code"] is None

    def test_a_person_s_read_chooses_nothing(self, api_client, environment, keys):
        _as(api_client, keys.user, "get", f"{BASE}/{environment.id}/")

        environment.refresh_from_db()
        assert held_back(environment) is None


def test_a_coding_agent_starting_a_run_reads_no_readiness_selection(
    api_client, environment, keys
):
    chosen = ensure_held_back(environment)
    hidden = chosen.scenario_keys[0]
    shown = [key for key in _suite_keys(environment) if key not in chosen.scenario_keys]

    created = _as(
        api_client,
        keys.coder,
        "post",
        f"{BASE}/{environment.id}/run/",
        {"scenario_ids": shown, "trials": 1},
        HTTP_IDEMPOTENCY_KEY="coder-selection",
    )

    assert created.status_code == 202, created.content
    assert created.json()["selection"] is None
    assert hidden not in created.content.decode()


def test_a_coding_agent_s_verify_refused_by_readiness_names_no_case(
    api_client, environment, keys, monkeypatch
):
    from simulate.services import harness_readiness

    chosen = ensure_held_back(environment)
    candidate = _second_agent(environment)
    real = harness_readiness.select_for_run

    def every_case_held(pairing, *, keys, trials, **options):
        # Readiness holding back every case the verify sends (a Blocked start row, or
        # a production-only tool every held-back case uses); the 409 is the PR's own.
        plan = real(pairing, keys=keys, trials=trials, **options)
        view = {
            **plan.view,
            "running": 0,
            "held_back": {
                "count": len(keys),
                "keys": list(keys),
                "truncated": False,
                "by": {"start": len(keys)},
            },
            "reasons": {"start": "The agent did not start in the test sandbox"},
        }
        return dataclasses.replace(plan, view=view, held=frozenset(keys))

    monkeypatch.setattr(harness_readiness, "select_for_run", every_case_held)

    refused = _as(
        api_client,
        keys.coder,
        "post",
        f"{BASE}/{environment.id}/verify/",
        {"agent_version_id": str(candidate.id), "trials": 1},
    )

    assert refused.status_code == 409, refused.content
    assert refused.json()["error"] == "all_cases_blocked"
    assert "selection" not in refused.json()
    assert not any(key in refused.content.decode() for key in chosen.scenario_keys)


def test_a_coding_agent_reads_each_cause_in_plain_words_beside_its_code():
    """The words a coding agent reads; the code stays at the end for a program to match."""
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "agent_exited_before_ready",
    }

    # With a cause, only its words and its code: the run's label is not repeated before them.
    assert coding_agent_failure_message(failure) == (
        "Didn't start — the agent exited before it was ready. Fix the crash on startup, "
        "then push a new agent version. (cause: agent_exited_before_ready)"
    )
    assert coding_agent_failure_message(
        {**failure, "cause": "agent_not_ready_in_time"}
    ) == (
        "Didn't start in time — the agent wasn't ready within the limit. "
        "Run it again; if it repeats, make it start or listen sooner. "
        "(cause: agent_not_ready_in_time)"
    )
    # A process the agent depends on was not ready: its own words, which never blame the agent.
    assert coding_agent_failure_message(
        {**failure, "cause": "dependency_not_ready_in_time"}
    ) == (
        "Didn't start in time — a service this run needs wasn't ready within the limit. "
        "Run it again. (cause: dependency_not_ready_in_time)"
    )
    chat_ingress_message = coding_agent_failure_message(
        {**failure, "cause": FailureCause.CHAT_INGRESS_UNSUPPORTED}
    )
    assert chat_ingress_message == (
        f"{CAUSE_WORDS[FailureCause.CHAT_INGRESS_UNSUPPORTED]} "
        f"(cause: {FailureCause.CHAT_INGRESS_UNSUPPORTED})"
    )
    assert "run it again" not in chat_ingress_message.lower()
    assert "retry" not in chat_ingress_message.lower()
    assert (
        person_failure_message(
            {
                **failure,
                "cause": FailureCause.CHAT_INGRESS_UNSUPPORTED,
                "message": (
                    f"{RUNTIME_VALIDATION_FAILED}: unsupported_chat_ingress: "
                    "interactive console REPL detected"
                ),
            }
        )
        == f"{chat_ingress_message} unsupported_chat_ingress: interactive console REPL detected"
    )
    tool_not_bound_message = coding_agent_failure_message(
        {**failure, "cause": FailureCause.TOOL_NOT_BOUND}
    )
    assert tool_not_bound_message == (
        f"{CAUSE_WORDS[FailureCause.TOOL_NOT_BOUND]} "
        f"(cause: {FailureCause.TOOL_NOT_BOUND})"
    )
    assert "start the agent on your own machine" not in tool_not_bound_message.lower()
    person_tool_msg = person_failure_message(
        {
            **failure,
            "cause": FailureCause.TOOL_NOT_BOUND,
            "message": (
                f"{RUNTIME_VALIDATION_FAILED}: Every tool call stopped before the world ran it. "
                "verify_requester: factory-created (createTools in src/tools.ts:12)"
            ),
        },
        audience="staff",
    )
    assert CAUSE_WORDS[FailureCause.TOOL_NOT_BOUND] in person_tool_msg
    assert (
        "verify_requester: factory-created (createTools in src/tools.ts:12)"
        in person_tool_msg
    )
    assert "start the agent on your own machine" not in person_tool_msg.lower()
    # Exit 78 with no recorded cause: words only, with a next step and no code.
    assert coding_agent_failure_message({**failure, "cause": "unknown"}) == (
        "We couldn't run this agent version in its environment. "
        "Run it again; if it repeats, start the agent on your own machine and check "
        "that it comes up."
    )
    # Without one, the fixed label for its code.
    assert (
        coding_agent_failure_message({"code": "authoring_runtime_validation_failed"})
        == "We couldn't run this agent version in its environment"
    )
    # The cause decides, never the message, which can carry what the guest printed: an exit-78
    # start timeout recorded as unknown, as an invalid value or with no cause stays so.
    start_timeout = {
        "code": "authoring_runtime_validation_failed",
        "message": f"{RUNTIME_VALIDATION_FAILED}: ProcessRuntimeError: {_START_TIMEOUT}",
    }
    assert failure_cause({**start_timeout, "cause": "unknown"}) == "unknown"
    assert failure_cause({**start_timeout, "cause": "depends_on_timeout"}) == "unknown"
    assert failure_cause(start_timeout) is None
    assert not has_plain_words(start_timeout)
    # A run's start timeout, recorded by its closed code without a cause, reads as one: it names
    # no process and never says it doesn't count against the agent.
    run_timeout = {
        "code": "depends_on_timeout",
        "domain": "infrastructure",
        "message": _START_TIMEOUT,
    }
    assert failure_cause(run_timeout) is None
    assert has_plain_words(run_timeout)
    assert coding_agent_failure_message(run_timeout) == (
        "Stopped — a service this run needs didn't start in time. Run it again."
    )
    # A person's own run: the words, then what their agent printed after the run's label. A
    # message that is only the label adds nothing, and a failure without a cause reads its words.
    crash = {
        **failure,
        "cause": "unknown",
        "message": f"{RUNTIME_VALIDATION_FAILED}: ModuleNotFoundError: No module named 'x'",
    }
    assert person_failure_message(crash) == (
        f"{CAUSE_WORDS['unknown']} ModuleNotFoundError: No module named 'x'"
    )
    assert (
        person_failure_message({**crash, "message": RUNTIME_VALIDATION_FAILED})
        == CAUSE_WORDS["unknown"]
    )
    assert person_failure_message(run_timeout) == START_TIMEOUT_LINE
    # A named cause wins over the code, and a failure with neither has none.
    assert (
        failure_cause({**start_timeout, "cause": "chat_target_timeout"})
        == "chat_target_timeout"
    )
    assert failure_cause({"code": "authoring_runtime_validation_failed"}) is None
    # Every value the cause can take, unknown included, has words.
    assert set(CAUSE_WORDS) == {*FAILURE_CAUSES, "unknown"}
    egress_cause = coding_agent_failure_message(
        {**failure, "cause": FailureCause.EGRESS_BLOCKED}
    )
    assert egress_cause == (
        f"{CAUSE_WORDS[FailureCause.EGRESS_BLOCKED]} (cause: egress_blocked)"
    )
    assert "Additional egress domains (security.allowed_egress_domains)" in egress_cause
    assert "\u2014" not in egress_cause
    multi_host = coding_agent_failure_message(
        {
            "domain": "agent",
            "stage": "validating_environment",
            "code": "egress_blocked",
            "message": "raw guest secret",
            "details": {
                "blocked_hosts": [
                    "API.Stripe.com.",
                    "hooks.slack.com",
                    "not a host",
                    "singlelabel",
                ]
            },
        }
    )
    assert "api.stripe.com, hooks.slack.com" in multi_host
    assert "Additional egress domains (security.allowed_egress_domains)" in multi_host
    assert "raw guest secret" not in multi_host
    assert "not a host" not in multi_host
    assert "singlelabel" not in multi_host


def test_coding_agent_run_clears_failure_summary():
    """Defense in depth: even if a serialized read carried a failure_summary with
    guest output or an unclosed cause, coding_agent_run zeroes it."""
    hidden = "book-ride-airport"
    trimmed = coding_agent_run(
        {
            "job": {"job_id": "j1", "run_id": "r1", "metadata": {}},
            "status": {
                "state": "failed",
                "failure": {
                    "domain": "environment",
                    "stage": "validating_environment",
                    "code": "authoring_runtime_validation_failed",
                    "cause": f"RuntimeError: {hidden} said hi",
                    "message": f"{RUNTIME_VALIDATION_FAILED}: {hidden}",
                    "details": {"guest_log_tail": hidden},
                },
                "failure_summary": {
                    "owner": "environment",
                    "title": "Environment build could not complete",
                    "message": f"RuntimeError: {hidden} said hi",
                    "action_hint": "Review details.",
                    "evidence_excerpt": f"trace for {hidden}",
                    "cause": f"RuntimeError: {hidden} said hi",
                    "code": "authoring_runtime_validation_failed",
                },
            },
            "receipts": [],
            "consumption": {},
            "platform": {},
        }
    )

    assert trimmed["status"]["failure_summary"] is None
    assert trimmed["status"]["failure"]["cause"] == "unknown"
    assert hidden not in json.dumps(trimmed)


def test_serialize_job_scopes_failure_summary_to_public_build_failures(environment):
    from simulate.services.harness_provider import serialize_job

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=_suite_keys(environment),
        trials=1,
        idempotency_key="summary-scope-run",
    )
    run.state = HostedHarnessJob.State.FAILED
    run.failure = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "authoring_runtime_validation_failed",
        "cause": "agent_exited_before_ready",
        "message": "RuntimeError: book-ride-airport said hi",
    }
    run.save(update_fields=["state", "failure", "updated_at"])

    assert serialize_job(run)["status"]["failure_summary"] is None

    environment.state = HostedHarnessJob.State.FAILED
    environment.failure = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "authoring_runtime_validation_failed",
        "cause": "agent_exited_before_ready",
        "message": "Agent exited",
        "details": {
            "process_logs": "ModuleNotFoundError: No module named 'hidden_private_pkg'",
            "guest_log_tail": "SyntaxError: hidden_guest_tail_token",
        },
    }
    environment.save(update_fields=["state", "failure", "updated_at"])

    serialized = serialize_job(environment)
    summary = serialized["status"]["failure_summary"]
    assert summary is not None
    assert summary["owner"] == "agent_code"
    dumped = json.dumps(serialized)
    assert "hidden_private_pkg" not in dumped
    assert "hidden_guest_tail_token" not in dumped


class TestActorRoutesRefuseACodingAgent:
    def test_a_coding_agent_cannot_read_an_actor_in_a_held_back_scenario(
        self, api_client, environment, keys
    ):
        hidden = ensure_held_back(environment).scenario_keys[0]
        path = f"{BASE}/{environment.id}/actors/nobody/?scenario_key={hidden}"

        coder = _as(api_client, keys.coder, "get", path)

        # The actor routes are not on a coding agent's allow-list, so no actor read names a held-back case.
        assert coder.status_code == 403, coder.content
        assert coder.json()["code"] == "coding_agent_route_refused"
        assert hidden not in coder.content.decode()


JOBS = "/simulate/api/harness-jobs"


class TestGenericJobReadOfAVerifyRun:
    """The generic job read gives a verify run as its counts only, as the
    environment's verify read does; a coding agent key does not find it."""

    def test_a_person_reads_only_the_counts(self, api_client, environment, keys):
        verify = _verify(environment, _second_agent(environment))

        read = _as(api_client, keys.user, "get", f"{JOBS}/{verify.id}/")

        assert read.status_code == 200, read.content
        body = read.json()
        assert set(body) == VERIFY_FIELDS
        text = json.dumps(body)
        for hidden in _suite_keys(environment):
            assert hidden not in text

    def test_a_coding_agent_key_does_not_find_it(self, api_client, environment, keys):
        verify = _verify(environment, _second_agent(environment))

        read = _as(api_client, keys.coder, "get", f"{JOBS}/{verify.id}/")

        assert read.status_code == 404

    def test_an_ordinary_run_reads_as_before(self, api_client, environment, keys):
        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=_suite_keys(environment),
            trials=1,
            idempotency_key="human",
        )

        read = _as(api_client, keys.user, "get", f"{JOBS}/{run.id}/")

        assert read.status_code == 200, read.content
        assert read.json()["job"]["job_id"] == str(run.id)


PER_CASE_ROUTES = [
    "conversation/history/?kind=messages&before=1000",
    "conversation/history/?kind=events&before=1000",
    "scenarios/",
    "scenarios/coverage/",
]


class TestPerCaseReadsOfAVerifyRun:
    """Reads that show a run's cases (builder chat history, scenarios, coverage) do
    not find a verify run, for a person or a coding agent key."""

    @staticmethod
    def _with_conversation(job):
        from simulate.models import HostedHarnessConversation

        # A run may already have its conversation; make sure one exists.
        HostedHarnessConversation.no_workspace_objects.get_or_create(
            job=job,
            defaults={"organization": job.organization, "workspace": job.workspace},
        )
        return job

    @pytest.mark.parametrize("route", PER_CASE_ROUTES)
    def test_a_verify_run_is_not_found_by_a_person(
        self, api_client, environment, keys, route
    ):
        verify = self._with_conversation(
            _verify(environment, _second_agent(environment))
        )

        read = _as(api_client, keys.user, "get", f"{JOBS}/{verify.id}/{route}")

        assert read.status_code == 404, read.content

    @pytest.mark.parametrize("route", PER_CASE_ROUTES)
    def test_a_coding_agent_key_is_refused_the_route(
        self, api_client, environment, keys, route
    ):
        # These routes are closed to a coding agent's key for every job (the key's
        # route table lists only the job read), so a verify run is never reached.
        verify = self._with_conversation(
            _verify(environment, _second_agent(environment))
        )

        read = _as(api_client, keys.coder, "get", f"{JOBS}/{verify.id}/{route}")

        assert read.status_code == 403, read.content
        assert read.json().get("code") == "coding_agent_route_refused"

    def test_an_ordinary_run_s_chat_history_reads_as_before(
        self, api_client, environment, keys
    ):
        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=_suite_keys(environment),
            trials=1,
            idempotency_key="human",
        )
        self._with_conversation(run)

        read = _as(
            api_client,
            keys.user,
            "get",
            f"{JOBS}/{run.id}/conversation/history/?kind=messages&before=1000",
        )

        assert read.status_code == 200, read.content

    def test_the_environment_s_scenarios_read_as_before(
        self, api_client, environment, keys
    ):
        read = _as(api_client, keys.user, "get", f"{JOBS}/{environment.id}/scenarios/")

        assert read.status_code == 200, read.content

    def test_job_metadata_read_omits_held_back_keys(self, environment):
        from simulate.services.harness_provider import serialize_job

        chosen = ensure_held_back(environment)
        environment.refresh_from_db()
        assert "verify_held_back" in (environment.payload.get("metadata") or {})

        serialized = serialize_job(environment)
        metadata = serialized["job"]["metadata"]

        assert "verify_held_back" not in metadata
        metadata_json = json.dumps(metadata)
        for key in chosen.scenario_keys:
            assert key not in metadata_json

    def test_coding_agent_job_detail_omits_held_back_keys(
        self, api_client, environment, keys
    ):
        chosen = ensure_held_back(environment)
        shown = [
            key for key in _suite_keys(environment) if key not in chosen.scenario_keys
        ]
        created = _as(
            api_client,
            keys.coder,
            "post",
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": shown, "trials": 1},
            HTTP_IDEMPOTENCY_KEY="coder-meta-check",
        )
        assert created.status_code == 202, created.content
        run_id = created.json()["job_id"]

        run_read = _as(api_client, keys.coder, "get", f"{JOBS}/{run_id}/")
        assert run_read.status_code == 200, run_read.content
        body = run_read.json()
        assert "verify_held_back" not in (body.get("job", {}).get("metadata") or {})
        body_json = json.dumps(body)
        for key in chosen.scenario_keys:
            assert key not in body_json

        env_job_read = _as(api_client, keys.coder, "get", f"{JOBS}/{environment.id}/")
        assert env_job_read.status_code == 404, env_job_read.content


def test_held_back_includes_permanent_test_splits_after_lock_unlocked():
    from types import SimpleNamespace
    from unittest.mock import patch
    from uuid import uuid4

    from simulate.selectors.held_back import HeldBack
    from simulate.services.harness_verify import _behind, _carried

    suite_v1 = uuid4()
    env = SimpleNamespace(id=uuid4(), suite_version_id=suite_v1)
    prior = HeldBack(
        suite_version_id=suite_v1,
        scenario_keys=("case-1",),
        seen_keys=("case-2", "case-3"),
        read_keys=(),
        locked_version_id=None,
    )
    permanent_test = frozenset({"case-2"})

    assert _behind(prior, suite_v1, None, permanent_test) is True

    with patch(
        "simulate.services.harness_verify._suite_keys",
        return_value=["case-1", "case-2", "case-3"],
    ):
        updated = _carried(env, prior, frozenset(), permanent_test)

    assert "case-2" in updated.scenario_keys
    assert "case-2" not in updated.seen_keys
    assert _behind(updated, suite_v1, None, permanent_test) is False


def test_relock_dropping_permanent_test_case_keeps_it_held_back_without_looping():
    from simulate.selectors.held_back import HeldBack
    from simulate.services.harness_verify import _behind, _test_split

    suite_v2 = uuid4()
    lock_b = SimpleNamespace(
        id=uuid4(),
        suite_version_id=suite_v2,
        train_keys=frozenset({"case-1"}),
        test_keys=frozenset({"case-2"}),
    )
    prior = HeldBack(
        suite_version_id=uuid4(),
        scenario_keys=(),
        seen_keys=("case-1",),
        read_keys=(),
        locked_version_id=None,
    )
    permanent_test = frozenset({"case-0"})

    with patch(
        "simulate.services.harness_verify._suite_keys",
        return_value=["case-0", "case-1", "case-2"],
    ):
        updated = _test_split(prior, lock_b, frozenset(), permanent_test)

    assert set(updated.scenario_keys) == {"case-0", "case-2"}
    assert "case-0" not in updated.seen_keys
    assert _behind(updated, suite_v2, lock_b, permanent_test) is False


def test_permanent_test_split_does_not_hide_case_already_read_by_coding_agent():
    from simulate.selectors.held_back import HeldBack
    from simulate.services.harness_verify import _behind, _carried, _test_split

    suite_v1 = uuid4()
    env = SimpleNamespace(id=uuid4(), suite_version_id=suite_v1)
    prior = HeldBack(
        suite_version_id=suite_v1,
        scenario_keys=("case-1",),
        seen_keys=("case-read", "case-3"),
        read_keys=("case-read",),
        locked_version_id=None,
    )
    permanent_test = frozenset({"case-read"})

    assert _behind(prior, suite_v1, None, permanent_test) is False

    with patch(
        "simulate.services.harness_verify._suite_keys",
        return_value=["case-1", "case-read", "case-3"],
    ):
        carried = _carried(env, prior, frozenset(), permanent_test)
        lock = SimpleNamespace(
            id=uuid4(),
            suite_version_id=suite_v1,
            train_keys=frozenset({"case-3"}),
            test_keys=frozenset({"case-1"}),
        )
        locked = _test_split(prior, lock, frozenset(), permanent_test)

    assert "case-read" not in carried.scenario_keys
    assert "case-read" in carried.seen_keys
    assert "case-read" not in locked.scenario_keys
    assert "case-read" in locked.seen_keys
    assert _behind(locked, suite_v1, lock, permanent_test) is False


def test_current_locked_pair_reads_skip_loading_full_lock_roster(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
    from simulate.services import harness_verify

    env_ver = uuid4()
    suite_ver = uuid4()
    lock_id = uuid4()
    env = SimpleNamespace(
        id=uuid4(),
        environment_version_id=env_ver,
        suite_version_id=suite_ver,
        payload={
            "metadata": {
                HELD_BACK_METADATA_KEY: {
                    "suite_version_id": str(suite_ver),
                    "scenario_keys": ["s_test"],
                    "seen_keys": ["s_train"],
                    "read_keys": ["s_train"],
                    "locked_version_id": str(lock_id),
                }
            }
        },
    )

    def _forbid_full_roster(*_args, **_kwargs):
        raise AssertionError("full lock roster must not load when held-back is current")

    monkeypatch.setattr(
        harness_verify, "pair_locked_version_id", lambda _e, _s: lock_id
    )
    monkeypatch.setattr(harness_verify, "pair_locked_version", _forbid_full_roster)
    monkeypatch.setattr(
        harness_verify, "_permanent_test_keys", lambda _env: frozenset({"s_test"})
    )

    ensured = harness_verify.ensure_held_back(env)
    read = harness_verify.read_held_back(env)
    preview = harness_verify.preview_held_back(env)

    assert ensured is not None and ensured.locked_version_id == lock_id
    assert read is not None and read.locked_version_id == lock_id
    assert preview is not None and preview.locked_version_id == lock_id


def test_stale_locked_pair_loads_full_lock_roster_once_to_recompute(monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    from simulate.models.harness_versioning import TaskSplit
    from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
    from simulate.services import harness_verify
    from simulate.services.harness_versioning.locked_versions import LockedVersionSplits

    env_ver = uuid4()
    suite_ver = uuid4()
    old_lock_id = uuid4()
    new_lock_id = uuid4()
    env = SimpleNamespace(
        id=uuid4(),
        environment_version_id=env_ver,
        suite_version_id=suite_ver,
        payload={
            "metadata": {
                HELD_BACK_METADATA_KEY: {
                    "suite_version_id": str(suite_ver),
                    "scenario_keys": ["s_old_test"],
                    "seen_keys": ["s_train"],
                    "read_keys": ["s_train"],
                    "locked_version_id": str(old_lock_id),
                }
            }
        },
    )
    loaded: list[tuple[UUID, UUID]] = []
    new_lock = LockedVersionSplits(
        id=new_lock_id,
        label="v2",
        suite_version_id=suite_ver,
        splits={"s_new_test": TaskSplit.TEST, "s_train": TaskSplit.TRAIN},
    )

    def _load_splits(e_id, s_id):
        loaded.append((e_id, s_id))
        return new_lock

    monkeypatch.setattr(
        harness_verify, "pair_locked_version_id", lambda _e, _s: new_lock_id
    )
    monkeypatch.setattr(harness_verify, "pair_locked_version", _load_splits)
    monkeypatch.setattr(
        harness_verify, "_permanent_test_keys", lambda _env: frozenset()
    )
    monkeypatch.setattr(
        harness_verify, "_suite_keys", lambda _s: ["s_new_test", "s_train"]
    )

    preview = harness_verify.preview_held_back(env)

    assert loaded == [(env_ver, suite_ver)]
    assert preview is not None
    assert preview.locked_version_id == new_lock_id
    assert "s_new_test" in preview.scenario_keys
