"""A run sends only cases validated on its own pair, and a pair with no proofs is validated first."""

from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    HarnessAssembledBundle,
    HarnessSuiteValidation,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.harness_versioning import validation
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    PROVED,
    REFUND_KEYS,
    _built,
    _environment,
    _suite,
    _ten,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_assembly import _row
from simulate.tests.test_harness_versioning_runs import _run

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]
KEYS = REFUND_KEYS + LOOKUP_KEYS


def _without_proofs(environment):
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).delete()


def _proving_jobs(environment):
    return list(
        HostedHarnessJob.no_workspace_objects.filter(
            environment_id=environment.id, payload__metadata__certify_only=True
        ).values_list("payload__metadata__scenario_proving", flat=True)
    )


def test_never_certified_pair_starts_validation(user, workspace, storage):
    environment = _environment(user, workspace, storage, "gate-never")
    _suite(environment, _ten())
    _without_proofs(environment)
    HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
        state="pending", object_key=None
    )
    _built(environment)
    before = _proving_jobs(environment)

    with pytest.raises(HostedHarnessError) as refused:
        _run(environment, KEYS, key="never")

    assert (refused.value.code, refused.value.status_code) == ("pair_validating", 409)
    assert refused.value.details["retry_after"] >= 60
    assert _proving_jobs(environment)[len(before) :] == ["with_certify"]


def test_certified_pair_without_proofs_starts_prove_job(user, workspace, storage):
    environment = _environment(user, workspace, storage, "gate-certified")
    _suite(environment, _ten())
    _without_proofs(environment)

    with pytest.raises(HostedHarnessError) as refused:
        _run(environment, KEYS, key="certified")

    assert refused.value.code == "pair_validating"
    assert "only" in _proving_jobs(environment)


def test_an_agent_fix_s_own_run_is_gated_by_readiness_not_by_lifecycle(
    user, workspace, storage
):
    """The cases an agent fix wrote are what its run measures: unproved, they go out instead of starting a validation,
    while the same run asked for by a person validates first."""
    from simulate.services.hosted_harness import create_selected_harness_run

    environment = _environment(user, workspace, storage, "gate-agent-fix")
    _suite(environment, _ten())
    _without_proofs(environment)

    with pytest.raises(HostedHarnessError) as refused:
        _run(environment, KEYS, key="person")
    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=KEYS,
        trials=1,
        idempotency_key="agent-fix",
        for_agent_fix=True,
    )

    assert refused.value.code == "pair_validating"
    chosen = run.payload["metadata"]["readiness_selection"]
    assert (chosen["running"], chosen["held_back"]["count"]) == (len(KEYS), 0)


def test_some_cases_proved_run_those(user, workspace, storage):
    environment = _environment(user, workspace, storage, "gate-some")
    _suite(environment, _ten())
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(proofs=dict.fromkeys(LOOKUP_KEYS, PROVED))

    run = _run(environment, KEYS, key="some")

    chosen = run.payload["metadata"]["readiness_selection"]
    assert chosen["held_back"]["by"] == {"not_validated": 4}
    assert chosen["running"] == 6


def test_all_cases_blocked_names_the_action_only_for_validation(
    user, workspace, storage
):
    from simulate.services.harness_readiness import selection

    environment = _environment(user, workspace, storage, "gate-action")
    _suite(environment, _ten())
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(proofs=dict.fromkeys(LOOKUP_KEYS, PROVED))
    with patch.object(validation, "live_check", return_value=object()):
        with pytest.raises(HostedHarnessError) as refused:
            _run(environment, REFUND_KEYS, key="unvalidated")
    assert refused.value.code == "all_cases_blocked"
    assert refused.value.details["action"] == "validate_scenarios"
    assert refused.value.message.endswith("Validate scenarios to run them.")

    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(proofs=dict.fromkeys(KEYS, PROVED))

    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key__in=REFUND_KEYS
    ).update(archived_at=timezone.now())
    with pytest.raises(HostedHarnessError) as archived:
        _run(environment, REFUND_KEYS, key="archived")
    assert archived.value.code == "all_cases_blocked"
    assert "action" not in archived.value.details
    assert (
        selection.ARCHIVED_ROW in archived.value.details["selection"]["held_back"]["by"]
    )


def test_check_unavailable_reads_validation_unavailable(user, workspace, storage):
    environment = _environment(user, workspace, storage, "gate-unavailable")
    _suite(environment, _ten())
    _without_proofs(environment)
    bundle = HarnessAssembledBundle._base_manager.get(id=_row(environment).id)

    with patch.object(
        validation,
        "start_validation",
        return_value=validation.Validation(
            validation.CHECK_UNAVAILABLE, bundle, "prove"
        ),
    ):
        run = _run(environment, KEYS, key="unavailable")

    assert run.payload["metadata"]["readiness_selection"]["running"] == len(KEYS)


def _lifecycle(state, reason=None):
    return {"state": state, "reason": reason, "reason_text": None}


def test_only_active_and_kept_as_written_cases_run():
    """Only Active cases (proved in a saved suite) and Kept as written ones run; a Validated case, proved on
    versions not saved yet, waits until they are saved."""
    from simulate.services.harness_scenario_lifecycle import runnable

    assert runnable(_lifecycle("active")) is True
    assert runnable(_lifecycle("kept_as_written")) is True
    assert runnable(_lifecycle("validated")) is False
    assert runnable(_lifecycle("draft", "not_validated")) is False
    assert runnable(_lifecycle("draft", "in_draft")) is False
    assert runnable(_lifecycle("draft", "no_negative_control")) is False
    assert runnable(_lifecycle("archived")) is False
    assert runnable(_lifecycle("draft", "validation_unavailable")) is True
    # No lifecycle at all (a fix's own check run): nothing is held for it.
    assert runnable(None) is True


def test_the_dialog_preview_holds_back_what_the_run_holds_back(
    user, workspace, storage
):
    from simulate.services.harness_readiness import selection
    from simulate.services.harness_readiness.report import resolve_pairing

    environment = _environment(user, workspace, storage, "gate-preview")
    _suite(environment, _ten())
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(proofs=dict.fromkeys(LOOKUP_KEYS, PROVED))
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=LOOKUP_KEYS[0]
    ).update(archived_at=timezone.now())

    preview = selection.selection_report(
        resolve_pairing(environment), keys=KEYS, trials=1
    )["selection"]
    run = _run(environment, KEYS, key="preview")
    sent = run.payload["metadata"]["readiness_selection"]

    assert (
        preview["held_back"]["by"]
        == sent["held_back"]["by"]
        == {
            "not_validated": 4,
            selection.ARCHIVED_ROW: 1,
        }
    )
    assert sorted(preview["held_back"]["keys"]) == sorted(sent["held_back"]["keys"])
    assert preview["running"] == sent["running"] == 5
    assert (
        preview["reasons"][selection.ARCHIVED_ROW]
        == sent["reasons"][selection.ARCHIVED_ROW]
    )


def test_the_preview_says_why_each_held_back_case_cannot_run(user, workspace, storage):
    from simulate.services.harness_readiness import selection
    from simulate.services.harness_readiness.report import resolve_pairing
    from simulate.services.harness_scenario_lifecycle import REASON_TEXTS

    environment = _environment(user, workspace, storage, "gate-reasons")
    _suite(environment, _ten())
    failing = {"format": 2, "proved": False}
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(
        proofs={
            **dict.fromkeys(LOOKUP_KEYS, PROVED),
            REFUND_KEYS[0]: {**failing, "blocked_reason": "no_negative_control"},
            REFUND_KEYS[1]: {**failing, "blocked_reason": "vacuous"},
        }
    )

    preview = selection.selection_report(
        resolve_pairing(environment), keys=KEYS, trials=1
    )["selection"]

    # A proof's verdicts are held under their own row: a validation would only repeat them.
    shown = preview["reasons"][selection.PROOF_FAILED_ROW]
    assert REASON_TEXTS["no_negative_control"] in shown
    assert REASON_TEXTS["vacuous"] in shown


def _preview_next(environment, keys):
    from simulate.services.harness_readiness import selection
    from simulate.services.harness_readiness.report import resolve_pairing

    return selection.selection_report(
        resolve_pairing(environment), keys=keys, trials=1
    )["selection"]["next"]


def test_the_preview_says_a_run_validates_first_and_the_run_does(
    user, workspace, storage
):
    environment = _environment(user, workspace, storage, "gate-next-validate")
    _suite(environment, _ten())
    _without_proofs(environment)

    assert _preview_next(environment, KEYS) == "validate_first"
    with pytest.raises(HostedHarnessError) as refused:
        _run(environment, KEYS, key="next-validate")
    assert refused.value.code == "pair_validating"


def test_the_preview_says_cases_run_unvalidated_and_the_run_sends_them(
    user, workspace, storage
):
    environment = _environment(user, workspace, storage, "gate-next-unvalidated")
    _suite(environment, _ten())
    _without_proofs(environment)
    HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
        state="pending",
        object_key=None,
        error={
            "last_attempt": {"code": validation.CHECK_UNAVAILABLE, "template": "t:1"}
        },
    )
    _built(environment)
    before = _proving_jobs(environment)

    with patch.object(validation, "_template", return_value="t:1"):
        assert _preview_next(environment, KEYS) == "run_unvalidated"
        run = _run(environment, KEYS, key="next-unvalidated")

    chosen = run.payload["metadata"]["readiness_selection"]
    assert (chosen["running"], chosen["validation"]) == (len(KEYS), "not_enforced")
    # Released cases are no longer held: none is listed, and none keeps a holding row.
    assert (chosen["held_back"]["keys"], chosen["held_back"]["by_key"]) == ([], {})
    assert _proving_jobs(environment) == before


def test_no_next_step_while_some_cases_run_or_no_check_can(user, workspace, storage):
    environment = _environment(user, workspace, storage, "gate-next-none")
    _suite(environment, _ten())
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=environment.suite_version
    ).update(proofs=dict.fromkeys(LOOKUP_KEYS, PROVED))

    assert _preview_next(environment, KEYS) is None
    assert _preview_next(environment, REFUND_KEYS) == "validate_first"
    with patch.object(validation, "can_validate", return_value=False):
        assert _preview_next(environment, REFUND_KEYS) is None
    with patch.object(validation, "live_check", return_value=object()):
        assert _preview_next(environment, REFUND_KEYS) is None


def test_a_released_case_leaves_no_reason_of_its_own_in_the_held_back_list():
    from simulate.services.harness_readiness.selection import NOT_VALIDATED_ROW
    from simulate.services.hosted_harness import _released_view

    view = {
        "requested": 3,
        "running": 1,
        "held_back": {
            "count": 2,
            "keys": ["refund", "late"],
            "truncated": False,
            "names": {},
            "by": {NOT_VALIDATED_ROW: 2},
            "by_key": {"refund": NOT_VALIDATED_ROW, "late": NOT_VALIDATED_ROW},
            "reason_by_key": {
                "refund": "Not validated on these versions yet.",
                "late": "Validation did not finish this case; validate again.",
            },
        },
        "reasons": {NOT_VALIDATED_ROW: "Not validated on these versions yet."},
    }

    one = _released_view(view, frozenset({"refund", "late"}), {"refund"})
    both = _released_view(view, frozenset({"refund", "late"}), {"refund", "late"})

    assert one["held_back"]["keys"] == ["late"]
    assert one["held_back"]["reason_by_key"] == {
        "late": "Validation did not finish this case; validate again."
    }
    assert "reason_by_key" not in both["held_back"]


def test_run_gate_refuses_worker_only_scenario_and_accepts_task_plus_worker(
    user, workspace, storage
):
    from simulate.models import HarnessEnvironmentVersion, HarnessSuiteMember
    from simulate.services.hosted_harness import refuse_ungradable_scenarios

    environment = _environment(user, workspace, storage, "gate-worker-only")
    _suite(environment, _ten())
    HarnessEnvironmentVersion._base_manager.filter(
        id=environment.environment_version_id
    ).update(
        documents={
            "sub_goals": [
                {"name": "refunded", "subject": "task"},
                {"name": "w_check", "subject": "worker:refund"},
            ]
        }
    )
    HarnessSuiteMember.no_workspace_objects.filter(
        suite_version=environment.suite_version, scenario_key=LOOKUP_KEYS[0]
    ).update(
        content={
            "name": LOOKUP_KEYS[0],
            "sub_goals": [{"name": "w_check", "subject": "worker:refund"}],
        }
    )
    HarnessSuiteMember.no_workspace_objects.filter(
        suite_version=environment.suite_version, scenario_key=LOOKUP_KEYS[1]
    ).update(
        content={
            "name": LOOKUP_KEYS[1],
            "sub_goals": [
                {"name": "refunded", "subject": "task"},
                {"name": "w_check", "subject": "worker:refund"},
            ],
        }
    )

    with pytest.raises(HostedHarnessError) as refused:
        _run(environment, [LOOKUP_KEYS[0]], key="gate-worker-refused")

    assert (refused.value.code, refused.value.status_code) == (
        "scenario_ungradable",
        422,
    )
    assert LOOKUP_KEYS[0] in refused.value.message
    assert "worker sub-goals" in refused.value.message

    run = _run(environment, [LOOKUP_KEYS[1]], key="gate-worker-mixed")
    assert run.id is not None

    env_sub_goals = [
        {"name": "refunded", "subject": "task"},
        {"name": "w_check", "subject": "worker:refund"},
    ]
    # 3 selected, 1 worker-only -> message names only the worker-only key.
    with pytest.raises(HostedHarnessError) as three_selected:
        refuse_ungradable_scenarios(
            [
                ("ok-1", [{"name": "refunded", "subject": "task"}]),
                ("refund-2", [{"name": "w_check", "subject": "worker:refund"}]),
                ("ok-2", [{"name": "refunded", "subject": "task"}]),
            ],
            env_sub_goals,
        )
    assert "refund-2" in three_selected.value.message
    assert "ok-1" not in three_selected.value.message
    assert "ok-2" not in three_selected.value.message

    # Worker-only `a` + unknown sub-goal `b` -> both named and both reasons reported.
    with pytest.raises(HostedHarnessError) as both:
        refuse_ungradable_scenarios(
            [
                ("a", [{"name": "w_check", "subject": "worker:refund"}]),
                ("b", [{"name": "unknown_goal", "subject": "task"}]),
            ],
            env_sub_goals,
        )
    assert "a" in both.value.message
    assert "b" in both.value.message
    assert "worker sub-goals" in both.value.message
    assert "no sub-goal of this environment version" in both.value.message
