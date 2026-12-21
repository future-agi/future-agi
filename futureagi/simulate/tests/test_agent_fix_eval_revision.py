from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from simulate.pydantic_schemas.agent_fix import EvalGrading
from simulate.selectors import agent_fix as selectors
from simulate.utils.verdicts import (
    eval_config_revision,
    is_current_verdict,
    stored_eval_revision,
)


def _make_config(
    *,
    criteria="Be concise",
    model="gpt-4o",
    mapping=None,
    config=None,
    status="Completed",
    name="Tone",
):
    template = SimpleNamespace(
        config={"rule": criteria},
        criteria=criteria,
        choices=None,
        multi_choice=False,
        model=model,
        eval_type="llm_as_a_judge",
        output_type_normalized="boolean",
        pass_threshold=None,
        choice_scores=None,
        aggregation_enabled=False,
        aggregation_function=None,
    )
    return SimpleNamespace(
        id=uuid4(),
        eval_template_id=uuid4(),
        eval_template=template,
        config=config or {"threshold": 0.8},
        mapping=mapping or {"output": "chat_transcript"},
        model=model,
        kb_id_id=None,
        filters=None,
        status=status,
        name=name,
    )


def test_eval_config_revision_tracks_grading_definition_not_status_or_name():
    cfg = _make_config(criteria="Be polite", status="Pending", name="Politeness")
    rev_initial = eval_config_revision(cfg)
    assert len(rev_initial) == 16

    # Status and cosmetic name changes must not alter the revision digest.
    cfg.status = "Completed"
    cfg.name = "Politeness v2"
    assert eval_config_revision(cfg) == rev_initial

    # Changing template criteria, model, or config must produce a new revision.
    cfg.eval_template.criteria = "Be strictly formal"
    rev_edited = eval_config_revision(cfg)
    assert rev_edited != rev_initial

    cfg.model = "gpt-4.1"
    assert eval_config_revision(cfg) != rev_edited


def test_eval_config_revision_ignores_required_flag_toggle_but_tracks_criteria():
    cfg = _make_config(
        criteria="Be polite",
        config={"threshold": 0.8, "required": True},
    )
    rev_required = eval_config_revision(cfg)

    cfg.config = {"threshold": 0.8, "required": False}
    assert eval_config_revision(cfg) == rev_required

    cfg.config = {"threshold": 0.8}
    assert eval_config_revision(cfg) == rev_required

    cfg_none = _make_config(criteria="Be polite")
    cfg_none.config = None
    rev_none = eval_config_revision(cfg_none)
    cfg_none.config = {"required": True}
    assert eval_config_revision(cfg_none) == rev_none
    cfg_none.config = {"required": False}
    assert eval_config_revision(cfg_none) == rev_none

    cfg.eval_template.criteria = "Be concise and polite"
    assert eval_config_revision(cfg) != rev_required


def test_is_current_verdict_distinguishes_stale_current_and_legacy_rows():
    assert stored_eval_revision({"output": True, "eval_revision": "rev-1"}) == "rev-1"
    assert stored_eval_revision({"output": True}) is None
    assert stored_eval_revision(None) is None

    sealed_rev1 = {"output": True, "status": "Completed", "eval_revision": "rev-1"}
    sealed_rev2 = {"output": True, "status": "Completed", "eval_revision": "rev-2"}
    sealed_legacy = {"output": True, "status": "Completed"}
    pending = {"status": "pending"}

    assert is_current_verdict(sealed_rev1, "rev-1") is True
    assert is_current_verdict(sealed_rev1, "rev-2") is False
    assert is_current_verdict(sealed_rev2, "rev-2") is True
    assert is_current_verdict(sealed_legacy, "rev-2") is True
    assert is_current_verdict(pending, "rev-2") is False


def test_lacking_flags_calls_with_stale_evaluator_revision():
    cfg_id = str(uuid4())
    stale_job = uuid4()
    fresh_job = uuid4()
    stale_row = {"output": True, "status": "Completed", "eval_revision": "rev-old"}
    fresh_row = {"output": True, "status": "Completed", "eval_revision": "rev-new"}
    calls = [
        (stale_job, {cfg_id: stale_row}),
        (fresh_job, {cfg_id: fresh_row}),
    ]

    assert selectors._lacking(calls, [cfg_id], revisions={cfg_id: "rev-new"}) == {
        stale_job
    }
    assert selectors._lacking(calls, [cfg_id], revisions={cfg_id: "rev-old"}) == {
        fresh_job
    }


def test_eval_review_refuses_cross_revision_comparison_and_marks_incomplete():
    cfg = _make_config(criteria="Strict v2")
    cfg_id = str(cfg.id)
    rev_v2 = eval_config_revision(cfg)
    rev_v1 = "0000000000000001"
    assert rev_v1 != rev_v2

    base_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    final_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    fix_run = SimpleNamespace(environment=SimpleNamespace(run_test_id=uuid4()))
    winner = SimpleNamespace(id=uuid4())
    live = SimpleNamespace(config=cfg, spec=SimpleNamespace())

    base_row = {"output": True, "status": "Completed", "eval_revision": rev_v1}
    final_row = {"output": False, "status": "Completed", "eval_revision": rev_v2}
    base_calls = [(base_run.id, {cfg_id: base_row})]
    final_calls = [(final_run.id, {cfg_id: final_row})]

    def fake_trials(run_ids, _evals):
        if list(run_ids) == [final_run.id]:
            return {cfg_id: {rev_v2: {"s1": [0, 10]}}}
        return {cfg_id: {rev_v1: {"s1": [10, 10]}}}

    with (
        patch.object(selectors, "fix_winner", return_value=winner),
        patch.object(
            selectors, "graded_check_runs", return_value=([base_run], [final_run])
        ),
        patch.object(selectors, "runnable_eval_config_ids", return_value=[cfg_id]),
        patch.object(selectors, "_graded_calls", side_effect=[base_calls, final_calls]),
        patch.object(selectors.TestExecution.objects, "filter") as mock_te_filter,
        patch.object(selectors, "live_eval_specs", return_value={cfg_id: live}),
        patch.object(selectors, "_eval_trials", side_effect=fake_trials),
    ):
        mock_te_filter.return_value.exists.return_value = False
        review = selectors.eval_review(fix_run)

    # Different evaluator revisions across arms must not produce a regression warning
    # and must report INCOMPLETE rather than DONE.
    assert review.warnings == []
    assert review.grading == EvalGrading.INCOMPLETE


def test_eval_review_compares_arms_and_completes_when_revisions_match():
    cfg = _make_config(criteria="Strict v2")
    cfg_id = str(cfg.id)
    rev_v2 = eval_config_revision(cfg)

    base_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    final_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    fix_run = SimpleNamespace(environment=SimpleNamespace(run_test_id=uuid4()))
    winner = SimpleNamespace(id=uuid4())
    live = SimpleNamespace(config=cfg, spec=SimpleNamespace())

    base_row = {"output": True, "status": "Completed", "eval_revision": rev_v2}
    final_row = {"output": False, "status": "Completed", "eval_revision": rev_v2}
    base_calls = [(base_run.id, {cfg_id: base_row})]
    final_calls = [(final_run.id, {cfg_id: final_row})]

    def fake_trials(run_ids, _evals):
        if list(run_ids) == [final_run.id]:
            return {cfg_id: {rev_v2: {"s1": [0, 10]}}}
        return {cfg_id: {rev_v2: {"s1": [10, 10]}}}

    with (
        patch.object(selectors, "fix_winner", return_value=winner),
        patch.object(
            selectors, "graded_check_runs", return_value=([base_run], [final_run])
        ),
        patch.object(selectors, "runnable_eval_config_ids", return_value=[cfg_id]),
        patch.object(selectors, "_graded_calls", side_effect=[base_calls, final_calls]),
        patch.object(selectors.TestExecution.objects, "filter") as mock_te_filter,
        patch.object(selectors, "live_eval_specs", return_value={cfg_id: live}),
        patch.object(selectors, "_eval_trials", side_effect=fake_trials),
    ):
        mock_te_filter.return_value.exists.return_value = False
        review = selectors.eval_review(fix_run)

    assert len(review.warnings) == 1
    assert review.warnings[0].name == cfg.name
    assert review.grading == EvalGrading.DONE


def test_eval_review_accepts_legacy_unversioned_baseline_against_versioned_final():
    cfg = _make_config(criteria="Strict v2")
    cfg_id = str(cfg.id)
    rev_v2 = eval_config_revision(cfg)

    base_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    final_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    fix_run = SimpleNamespace(environment=SimpleNamespace(run_test_id=uuid4()))
    winner = SimpleNamespace(id=uuid4())
    live = SimpleNamespace(config=cfg, spec=SimpleNamespace())

    base_row = {"output": True, "status": "Completed"}  # legacy: no eval_revision
    final_row = {"output": False, "status": "Completed", "eval_revision": rev_v2}
    base_calls = [(base_run.id, {cfg_id: base_row})]
    final_calls = [(final_run.id, {cfg_id: final_row})]

    def fake_trials(run_ids, _evals):
        if list(run_ids) == [final_run.id]:
            return {cfg_id: {rev_v2: {"s1": [0, 10]}}}
        return {cfg_id: {None: {"s1": [10, 10]}}}

    with (
        patch.object(selectors, "fix_winner", return_value=winner),
        patch.object(
            selectors, "graded_check_runs", return_value=([base_run], [final_run])
        ),
        patch.object(selectors, "runnable_eval_config_ids", return_value=[cfg_id]),
        patch.object(selectors, "_graded_calls", side_effect=[base_calls, final_calls]),
        patch.object(selectors.TestExecution.objects, "filter") as mock_te_filter,
        patch.object(selectors, "live_eval_specs", return_value={cfg_id: live}),
        patch.object(selectors, "_eval_trials", side_effect=fake_trials),
    ):
        mock_te_filter.return_value.exists.return_value = False
        review = selectors.eval_review(fix_run)

    assert len(review.warnings) == 1
    assert review.warnings[0].name == cfg.name
    assert review.grading == EvalGrading.DONE


def test_eval_review_accepts_mixed_legacy_and_current_baseline_against_versioned_final():
    cfg = _make_config(criteria="Strict v2")
    cfg_id = str(cfg.id)
    rev_v2 = eval_config_revision(cfg)

    base_legacy_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    base_current_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    final_run = SimpleNamespace(id=uuid4(), test_execution_id=uuid4())
    fix_run = SimpleNamespace(environment=SimpleNamespace(run_test_id=uuid4()))
    winner = SimpleNamespace(id=uuid4())
    live = SimpleNamespace(config=cfg, spec=SimpleNamespace())

    base_calls = [
        (base_legacy_run.id, {cfg_id: {"output": True, "status": "Completed"}}),
        (
            base_current_run.id,
            {cfg_id: {"output": True, "status": "Completed", "eval_revision": rev_v2}},
        ),
    ]
    final_calls = [
        (
            final_run.id,
            {cfg_id: {"output": False, "status": "Completed", "eval_revision": rev_v2}},
        )
    ]

    def fake_trials(run_ids, _evals):
        if list(run_ids) == [final_run.id]:
            return {cfg_id: {rev_v2: {"s1": [0, 10]}}}
        return {cfg_id: {None: {"s1": [5, 5]}, rev_v2: {"s1": [5, 5]}}}

    with (
        patch.object(selectors, "fix_winner", return_value=winner),
        patch.object(
            selectors,
            "graded_check_runs",
            return_value=([base_legacy_run, base_current_run], [final_run]),
        ),
        patch.object(selectors, "runnable_eval_config_ids", return_value=[cfg_id]),
        patch.object(selectors, "_graded_calls", side_effect=[base_calls, final_calls]),
        patch.object(selectors.TestExecution.objects, "filter") as mock_te_filter,
        patch.object(selectors, "live_eval_specs", return_value={cfg_id: live}),
        patch.object(selectors, "_eval_trials", side_effect=fake_trials),
    ):
        mock_te_filter.return_value.exists.return_value = False
        review = selectors.eval_review(fix_run)

    assert len(review.warnings) == 1
    assert review.warnings[0].base_trials == 10
    assert review.grading == EvalGrading.DONE
