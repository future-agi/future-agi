"""Per-environment held-back split stability across sequential unlocked Epochs."""

from unittest.mock import patch

import pytest

from simulate.models import AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import FixRequest, LaunchScenario, Surface
from simulate.selectors.agent_fix import (
    carried_held_back_keys,
    engine_brief,
    held_back_keys,
    launch_options,
    unlocked_held_back,
)
from simulate.selectors.agent_fix_outside import run_held_back
from simulate.services import agent_fix_variations as variations
from simulate.services.agent_fix_runs import (
    close_fix_run,
    launch_fix_run,
    locked_test_keys,
    retry_fix_run,
)
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import HostedHarnessError
from simulate.temporal.types.agent_fix import VariationsStep
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    _locked_version,
    _receipts,
    _run,
    temporal,
)
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import _key
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

CASE_NAMES = [f"refund_case_{i:02d}" for i in range(18)]
CASE_KEYS = [_key(name) for name in CASE_NAMES]


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.AGENT_FIX_MIN_FAILING_CASES = 12


@pytest.fixture
def env_18(user, workspace, storage):
    """Unlocked environment with 18 proved scenarios."""
    from simulate.tests.test_harness_affected_scenarios import _proved_on

    built = _environment(user, workspace, "held-back-env", storage)
    record_authoring(built, _authoring(names=CASE_NAMES), origin="manual", user=user)
    built.refresh_from_db()
    _proved_on(built, built.environment_version)
    return built


def _source_run(environment, *, failing_keys, key):
    run = _run(environment, keys=CASE_KEYS, key=key)
    failing = set(failing_keys)
    _receipts(
        run,
        {
            scenario_key: {"refunded": scenario_key not in failing}
            for scenario_key in CASE_KEYS
        },
    )
    return run


def _launch_unlocked(source_run, user, *, targets):
    return launch_fix_run(
        source_run,
        target_scenario_keys=list(targets),
        surfaces=[Surface.PROMPT],
        locked_paths=[],
        budget_usd=5.0,
        max_minutes=30,
        user=user,
    )


class TestUnlockedHeldBackSplit:
    """Pure unit tests for carried held-back keys and previously searched exclusions."""

    def test_carried_held_back_cases_stay_held_back_below_twelve(self):
        failing = {f"s{i}": ["refunded"] for i in range(6)}

        held = unlocked_held_back("env-1", failing, {"s1", "s3"})

        assert held == ["s1", "s3"]

    def test_prior_searched_cases_are_never_sampled_into_held_back(self):
        failing = {f"s{i}": ["refunded"] for i in range(12)}
        prior_searched = {f"s{i}" for i in range(8)}

        for seed in (f"env-{n}" for n in range(40)):
            held = unlocked_held_back(seed, failing, (), excluded=prior_searched)
            assert set(held).isdisjoint(prior_searched)
            assert len(held) == 4
            assert set(held) == {f"s{i}" for i in range(8, 12)}

    def test_new_cases_fill_remaining_quota_without_taking_last_sub_goal_case(self):
        # 13 failing cases -> share is 4. "h0" is carried (takes 1 of 4) and fails
        # apologised. "n_only" is the sole searchable case failing apologised, so
        # sampling must leave it to search on and pick 3 of n0..n4 instead.
        failing = {
            "h0": ["apologised"],
            **{f"s{i}": ["refunded"] for i in range(6)},
            "n_only": ["apologised"],
            **{f"n{i}": ["refunded"] for i in range(5)},
        }
        prior_searched = {f"s{i}" for i in range(6)}

        for seed in (f"env-{n}" for n in range(40)):
            held = unlocked_held_back(seed, failing, {"h0"}, excluded=prior_searched)
            assert "h0" in held
            assert "n_only" not in held
            assert set(held).isdisjoint(prior_searched)
            assert len(held) == 4

    def test_prior_held_and_searched_overlap_favors_searched(self):
        # Legacy pre-fix overlap: a case both held and later searched is never
        # treated as unseen held-back again.
        failing = {f"s{i}": ["refunded"] for i in range(12)}

        for seed in (f"env-{n}" for n in range(20)):
            held = unlocked_held_back(seed, failing, {"s0", "s1"}, excluded={"s0"})
            assert "s1" in held
            assert "s0" not in held
            assert len(held) == 4

    def test_variations_inherit_parent_carried_and_searched_status(self):
        parents = {f"s{i}-v{n}": f"s{i}" for i in range(4) for n in (1, 2, 3)}
        failing = {f"s{i}": ["refunded"] for i in range(4)} | {
            var: ["refunded"] for var in parents
        }

        for seed in (f"env-{n}" for n in range(20)):
            held = unlocked_held_back(
                seed,
                failing,
                {"s0"},
                parents,
                excluded={"s1", "s2", "s3"},
            )
            assert set(held) == {"s0", "s0-v1", "s0-v2", "s0-v3"}

    def test_sample_is_dropped_when_combined_would_hold_back_every_failing_case(self):
        failing = {f"s{i}": ["refunded"] for i in range(12)}
        prior_held = {f"s{i}" for i in range(11)}

        with patch(
            "simulate.selectors.agent_fix.split_held_back", return_value=["s11"]
        ):
            held = unlocked_held_back("env-1", failing, prior_held)

        assert set(held) == prior_held
        assert "s11" not in held


class TestPerEnvironmentHeldBackAcrossEpochs:
    """End-to-end DB tests proving no later unlocked Epoch searches an earlier Epoch's
    held-back cases across different source runs on the same environment."""

    def test_two_source_runs_before_any_epoch_agree_on_the_split(self, env_18):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="run-1")
        run_2 = _source_run(env_18, failing_keys=failing, key="run-2")
        by_scenario = {key: ["refunded"] for key in failing}

        held_1 = held_back_keys(run_1, by_scenario, None)
        held_2 = held_back_keys(run_2, by_scenario, None)
        opts_1 = launch_options(run_1)
        opts_2 = launch_options(run_2)

        assert len(held_1) == 5
        assert held_1 == held_2
        assert opts_1.held_back_scenario_keys == held_1
        assert opts_2.held_back_scenario_keys == held_1

    def test_second_epoch_on_new_source_run_never_searches_earlier_held_back(
        self, env_18, user
    ):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="epoch-1-run")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing)
        held_1 = set(epoch_1.request["held_back_scenario_keys"])
        searched_1 = set(failing) - held_1
        assert len(held_1) == 5
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # Different source run on the same unlocked environment.
        run_2 = _source_run(env_18, failing_keys=failing, key="epoch-2-run")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing)
        held_2 = set(epoch_2.request["held_back_scenario_keys"])
        searched_2 = set(failing) - held_2
        brief_2 = engine_brief(epoch_2)

        assert held_2 == held_1
        assert searched_2.isdisjoint(held_1)
        assert held_2.isdisjoint(searched_1)
        assert {one.scenario_key for one in brief_2.source_failures} == searched_1

    def test_shrinking_failing_set_keeps_earlier_held_back_cases_held_back(
        self, env_18, user, settings
    ):
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="shrink-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # After Epoch 1 fixes most failures, only 8 fail (< 12 floor): 4 held, 4 searched.
        settings.AGENT_FIX_MIN_FAILING_CASES = 1
        failing_2 = [*held_1[:4], *searched_1[:4]]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="shrink-run-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing_2)
        held_2 = set(epoch_2.request["held_back_scenario_keys"])

        assert held_2 == set(held_1[:4])
        assert held_2.isdisjoint(searched_1)
        assert {
            one.scenario_key for one in engine_brief(epoch_2).source_failures
        } == set(searched_1[:4])

    def test_all_failing_cases_held_back_by_earlier_epoch_is_refused(
        self, env_18, user, settings
    ):
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="refuse-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # Only 2 cases still fail, and both were held back by Epoch 1.
        settings.AGENT_FIX_MIN_FAILING_CASES = 1
        only_held = held_1[:2]
        run_2 = _source_run(env_18, failing_keys=only_held, key="refuse-run-2")

        with pytest.raises(HostedHarnessError) as refused:
            _launch_unlocked(run_2, user, targets=only_held)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_targets_held_back",
            422,
        )
        assert refused.value.details == {"cases": 2}
        assert AgentFixRun.no_workspace_objects.filter(source_run=run_2).count() == 0

    def test_new_failing_cases_fill_remaining_share_while_preserving_prior_split(
        self, env_18, user
    ):
        failing_1 = CASE_KEYS[:12]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="grow-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        assert len(held_1) == 4
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # Two prior held-back cases pass, while 6 brand-new cases start failing:
        # 2 prior held + 8 prior searched + 6 new = 16 failing -> share is 5.
        new_cases = CASE_KEYS[12:18]
        failing_2 = [*held_1[:2], *searched_1, *new_cases]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="grow-run-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing_2)
        held_2 = set(epoch_2.request["held_back_scenario_keys"])

        assert set(held_1[:2]) <= held_2
        assert held_2.isdisjoint(searched_1)
        assert len(held_2) == 5
        assert len(held_2 & set(new_cases)) == 3

    def test_soft_deleted_earlier_epoch_still_guards_its_held_back_cases(
        self, env_18, user
    ):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="soft-del-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing)
        held_1 = set(epoch_1.request["held_back_scenario_keys"])
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)
        AgentFixRun.no_workspace_objects.filter(id=epoch_1.id).update(deleted=True)

        run_2 = _source_run(env_18, failing_keys=failing, key="soft-del-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing)

        assert set(epoch_2.request["held_back_scenario_keys"]) == held_1
        assert carried_held_back_keys(env_18.id) == held_1

    def test_outside_attempt_verify_change_and_too_few_cases_do_not_pollute_ledger(
        self, env_18, user
    ):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="noise-run-1")
        base_request = {
            "target_scenario_keys": failing,
            "held_back_scenario_keys": [],
            "failing_sub_goals": ["refunded"],
            "surfaces": ["prompt"],
            "budget_usd": 5.0,
            "max_minutes": 30,
        }
        # Outside attempt (reader=None), verify-change run, and TOO_FEW_CASES run.
        for state, extra in (
            (
                AgentFixRun.State.READY,
                {"outside_candidate": {"summary": "fix", "number": 1}},
            ),
            (
                AgentFixRun.State.READY,
                {"verify_change": {"number": 1}},
            ),
            (
                AgentFixRun.State.TOO_FEW_CASES,
                {},
            ),
        ):
            AgentFixRun.no_workspace_objects.create(
                organization_id=env_18.organization_id,
                workspace_id=env_18.workspace_id,
                environment=env_18,
                source_run=run_1,
                base_agent_version_id=run_1.agent_version_id,
                created_by=user,
                state=state,
                request={**base_request, **extra},
            )

        run_2 = _source_run(env_18, failing_keys=failing, key="noise-run-2")
        epoch = _launch_unlocked(run_2, user, targets=failing)

        assert len(epoch.request["held_back_scenario_keys"]) == 5

    def test_run_held_back_hides_environment_split_and_earlier_held_back_cases(
        self, env_18, user
    ):
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="hide-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = set(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # On run_2, one previously held-back case now passes; run_held_back still hides it.
        passed_held = next(iter(held_1))
        failing_2 = [key for key in failing_1 if key != passed_held]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="hide-run-2")
        ran_2 = [
            LaunchScenario(
                key=key,
                name=key,
                passed=key not in failing_2,
                failing_sub_goals=[] if key not in failing_2 else ["refunded"],
            )
            for key in CASE_KEYS
        ]

        hidden = run_held_back(run_2, ran_2)

        assert held_1 <= hidden
        assert passed_held in hidden
        assert hidden.isdisjoint(searched_1)

    def test_variations_settle_preserves_earlier_epoch_split_and_excludes_prior_searched(
        self, env_18, user
    ):
        failing_1 = CASE_KEYS[:12]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="var-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # Epoch 2 starts with 4 failing cases (1 held from Epoch 1 + 3 searched from Epoch 1).
        subset = [held_1[0], *searched_1[:3]]
        run_2 = _source_run(env_18, failing_keys=subset, key="var-run-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=subset)
        AgentFixRun.no_workspace_objects.filter(id=epoch_2.id).update(
            state=AgentFixRun.State.RUNNING
        )
        epoch_2.refresh_from_db()

        assert epoch_2.request["variations_pending"] is True
        assert epoch_2.request["held_back_scenario_keys"] == [held_1[0]]

        # Builder writes 3 failing variations for each of the 4 parents -> 16 failing cases.
        var_map = {f"{parent}-fix-v{n}": parent for parent in subset for n in (1, 2, 3)}
        var_results = [
            LaunchScenario(
                key=key, name=key, passed=False, failing_sub_goals=["refunded"]
            )
            for key in [*subset, *var_map]
        ]
        fake_var_run = _run(env_18, keys=subset, key="var-check-run")
        with patch(
            "simulate.services.agent_fix_variations.scenario_results",
            return_value=var_results,
        ):
            step = variations._settle(epoch_2, fake_var_run, var_map)

        assert step == VariationsStep.DONE
        epoch_2.refresh_from_db()
        settled = FixRequest.model_validate(epoch_2.request)
        expected_held = {held_1[0], *(f"{held_1[0]}-fix-v{n}" for n in (1, 2, 3))}
        assert set(settled.held_back_scenario_keys) == expected_held
        for searched_parent in searched_1[:3]:
            assert searched_parent not in settled.held_back_scenario_keys
            for n in (1, 2, 3):
                assert (
                    f"{searched_parent}-fix-v{n}" not in settled.held_back_scenario_keys
                )

    def test_launch_options_is_read_only_and_matches_launch(self, env_18, user):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="ro-run-1")
        payload_before = dict(env_18.payload)

        options = launch_options(run_1)
        env_18.refresh_from_db()
        assert env_18.payload == payload_before

        epoch_1 = _launch_unlocked(run_1, user, targets=failing)
        assert (
            options.held_back_scenario_keys
            == epoch_1.request["held_back_scenario_keys"]
        )
        assert len(options.held_back_scenario_keys) == 5
        # Verify the environment payload stays clean (no hidden side-effect writes).
        env_18.refresh_from_db()
        assert (
            HostedHarnessJob.no_workspace_objects.get(id=env_18.id).payload
            == payload_before
        )

    def test_passing_previously_held_back_case_cannot_be_protected_or_suggested(
        self, env_18, user
    ):
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="prot-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # On run_2, one previously held-back case now passes (alongside CASE_KEYS[15:18]).
        passed_held = held_1[0]
        failing_2 = [key for key in failing_1 if key != passed_held]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="prot-run-2")

        options = launch_options(run_2)
        assert passed_held not in options.suggested.protected_scenario_keys
        assert set(CASE_KEYS[15:18]) <= set(options.suggested.protected_scenario_keys)
        assert passed_held in locked_test_keys(run_2)

        with pytest.raises(HostedHarnessError) as refused:
            launch_fix_run(
                run_2,
                target_scenario_keys=failing_2,
                protected_scenario_keys=[passed_held],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )

        assert (refused.value.code, refused.value.status_code) == (
            "fix_protected_in_held_back",
            422,
        )
        assert AgentFixRun.no_workspace_objects.filter(source_run=run_2).count() == 0
        # Protecting a genuinely non-held passing case still succeeds.
        epoch_2 = launch_fix_run(
            run_2,
            target_scenario_keys=failing_2,
            protected_scenario_keys=[CASE_KEYS[15]],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        assert set(epoch_2.request["held_back_scenario_keys"]) == set(held_1[1:])
        assert set(epoch_2.request["held_back_scenario_keys"]).isdisjoint(searched_1)

    def test_launch_options_below_floor_surfaces_carried_held_back_keys(
        self, env_18, user
    ):
        # Before any Epoch, fewer than 12 failing cases leave held-back to variations (None).
        run_small = _source_run(env_18, failing_keys=CASE_KEYS[:4], key="opts-small-0")
        assert launch_options(run_small).held_back_scenario_keys is None

        # After Epoch 1 holds back 5 of 15, a later small run surfaces carried held-back keys.
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="opts-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        subset = [held_1[0], *searched_1[:3]]
        run_2 = _source_run(env_18, failing_keys=subset, key="opts-run-2")
        options_2 = launch_options(run_2)
        assert options_2.held_back_scenario_keys == [held_1[0]]

        # When none of the small run's failing cases were held back, variations still decide.
        run_3 = _source_run(env_18, failing_keys=searched_1[:4], key="opts-run-3")
        assert launch_options(run_3).held_back_scenario_keys is None

    def test_retry_fix_run_keeps_original_split_and_ledger(self, env_18, user):
        failing = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing, key="retry-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        close_fix_run(epoch_1.id, AgentFixRun.State.FAILED)
        epoch_1.refresh_from_db()

        retried = retry_fix_run(epoch_1, user=user)
        assert retried.request["held_back_scenario_keys"] == held_1
        close_fix_run(retried.id, AgentFixRun.State.READY)

        run_2 = _source_run(env_18, failing_keys=failing, key="retry-run-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing)
        assert set(epoch_2.request["held_back_scenario_keys"]) == set(held_1)

    def test_failed_variations_pending_epoch_does_not_mark_targets_searched(
        self, env_18, user
    ):
        # Epoch 1 fails while still writing variations (never ran the engine).
        run_1 = _source_run(env_18, failing_keys=CASE_KEYS[:4], key="vp-run-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=CASE_KEYS[:4])
        assert epoch_1.request["variations_pending"] is True
        close_fix_run(epoch_1.id, AgentFixRun.State.FAILED)

        # Later full run on 15 failing cases (including CASE_KEYS[:4]) still splits
        # cleanly without excluding CASE_KEYS[:4] as searched.
        failing_2 = CASE_KEYS[:15]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="vp-run-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=failing_2)
        assert len(epoch_2.request["held_back_scenario_keys"]) == 5
        assert set(epoch_2.request["held_back_scenario_keys"]) == set(
            held_back_keys(run_2, {key: ["refunded"] for key in failing_2}, None)
        )

    def test_earlier_lock_test_case_and_carried_epoch_held_back_compose(
        self, env_18, user, settings
    ):
        failing_1 = CASE_KEYS[:15]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="compose-run-1")
        earlier_tested = CASE_KEYS[0]
        _locked_version(
            run_1,
            test=[earlier_tested],
            train=CASE_KEYS[1:],
            unlocked=True,
        )
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        assert earlier_tested in held_1
        assert len(held_1) == 5
        carried_only = [key for key in held_1 if key != earlier_tested]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # On run_2, earlier_tested and one carried_only case pass; neither is suggested
        # as must-pass, and locked_test_keys guards both.
        failing_2 = [
            key for key in failing_1 if key not in {earlier_tested, carried_only[0]}
        ]
        run_2 = _source_run(env_18, failing_keys=failing_2, key="compose-run-2")
        options = launch_options(run_2)
        assert earlier_tested not in options.suggested.protected_scenario_keys
        assert carried_only[0] not in options.suggested.protected_scenario_keys
        assert {earlier_tested, carried_only[0]} <= locked_test_keys(run_2)
        by_key = {one.key: one.split for one in options.scenarios}
        assert by_key[earlier_tested] == "test"
        assert by_key[carried_only[0]] is None

        # Refused when the only failing targets are one earlier-lock test case plus one
        # earlier-Epoch held-back case: nothing searchable remains.
        settings.AGENT_FIX_MIN_FAILING_CASES = 1
        mixed_only = [earlier_tested, carried_only[0]]
        run_3 = _source_run(env_18, failing_keys=mixed_only, key="compose-run-3")
        with pytest.raises(HostedHarnessError) as refused:
            _launch_unlocked(run_3, user, targets=mixed_only)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_targets_held_back",
            422,
        )
        assert refused.value.details == {"cases": 2}

    def test_variations_settle_ignores_lock_after_launch_but_keeps_earlier_epoch_split(
        self, env_18, user
    ):
        failing_1 = CASE_KEYS[:12]
        run_1 = _source_run(env_18, failing_keys=failing_1, key="late-lock-1")
        epoch_1 = _launch_unlocked(run_1, user, targets=failing_1)
        held_1 = list(epoch_1.request["held_back_scenario_keys"])
        searched_1 = [key for key in failing_1 if key not in held_1]
        close_fix_run(epoch_1.id, AgentFixRun.State.READY)

        # Launch Epoch 2 off unlocked run_2 with 1 carried + 3 searched parents.
        subset = [held_1[0], *searched_1[:3]]
        run_2 = _source_run(env_18, failing_keys=subset, key="late-lock-2")
        epoch_2 = _launch_unlocked(run_2, user, targets=subset)
        AgentFixRun.no_workspace_objects.filter(id=epoch_2.id).update(
            state=AgentFixRun.State.RUNNING
        )
        epoch_2.refresh_from_db()

        # A lock created AFTER launch puts searched_1[0] into test: settle ignores it.
        _locked_version(run_2, test=[searched_1[0]], train=[held_1[0], *searched_1[1:]])

        var_map = {f"{parent}-fix-v{n}": parent for parent in subset for n in (1, 2, 3)}
        var_results = [
            LaunchScenario(
                key=key, name=key, passed=False, failing_sub_goals=["refunded"]
            )
            for key in [*subset, *var_map]
        ]
        fake_var_run = _run(env_18, keys=subset, key="late-lock-check")
        with patch(
            "simulate.services.agent_fix_variations.scenario_results",
            return_value=var_results,
        ):
            step = variations._settle(epoch_2, fake_var_run, var_map)

        assert step == VariationsStep.DONE
        epoch_2.refresh_from_db()
        settled = FixRequest.model_validate(epoch_2.request)
        expected_held = {held_1[0], *(f"{held_1[0]}-fix-v{n}" for n in (1, 2, 3))}
        assert set(settled.held_back_scenario_keys) == expected_held
        assert searched_1[0] not in settled.held_back_scenario_keys
