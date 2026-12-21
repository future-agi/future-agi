"""Grader config selection skips recording configs on no-recording environments."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.harness_evals import (
    filter_configs_for_recordings,
    runnable_eval_config_ids,
    runnable_eval_configs,
)

RECORDING_MAPPING = {"input_audio": "voice_recording"}
TEXT_MAPPING = {"input": "transcript"}


def _stub_cfg(cfg_id: str, mapping: dict) -> SimpleNamespace:
    return SimpleNamespace(id=cfg_id, mapping=mapping)


def test_filter_configs_for_recordings_drops_recording_configs_when_no_recordings() -> None:
    rec = _stub_cfg("rec-1", RECORDING_MAPPING)
    txt = _stub_cfg("txt-1", TEXT_MAPPING)
    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        kept = filter_configs_for_recordings([rec, txt], "rt-1")
    assert kept == [txt]


def test_filter_configs_for_recordings_keeps_all_when_recordings_kept() -> None:
    rec = _stub_cfg("rec-1", RECORDING_MAPPING)
    txt = _stub_cfg("txt-1", TEXT_MAPPING)
    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=True,
    ):
        kept = filter_configs_for_recordings([rec, txt], "rt-1")
    assert kept == [rec, txt]


@pytest.mark.django_db
def test_runnable_eval_configs_excludes_recording_configs_when_no_recordings(
    organization, workspace, user
) -> None:
    from model_hub.models import EvalTemplates
    from simulate.models import RunTest, SimulateEvalConfig

    run_test = RunTest.objects.create(
        name="No-recording env",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    tpl_rec = EvalTemplates.objects.create(
        name="audio-check",
        organization=organization,
        workspace=workspace,
    )
    tpl_txt = EvalTemplates.objects.create(
        name="text-check",
        organization=organization,
        workspace=workspace,
    )
    cfg_rec = SimulateEvalConfig.objects.create(
        run_test=run_test,
        eval_template=tpl_rec,
        name="audio-check",
        mapping=RECORDING_MAPPING,
        organization=organization,
        workspace=workspace,
    )
    cfg_txt = SimulateEvalConfig.objects.create(
        run_test=run_test,
        eval_template=tpl_txt,
        name="text-check",
        mapping=TEXT_MAPPING,
        organization=organization,
        workspace=workspace,
    )

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        assert list(runnable_eval_configs(run_test.id)) == [cfg_txt]
        assert runnable_eval_config_ids(run_test.id) == [str(cfg_txt.id)]

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=True,
    ):
        ids = set(runnable_eval_config_ids(run_test.id))
        assert ids == {str(cfg_rec.id), str(cfg_txt.id)}


@pytest.mark.django_db
def test_standalone_grader_and_completion_skip_recording_configs_when_no_recordings(
    organization, workspace, user
) -> None:
    from model_hub.models import EvalTemplates
    from simulate.models import (
        CallExecution,
        RunTest,
        SimulateEvalConfig,
        TestExecution,
    )
    from simulate.temporal.activities.xl import (
        _check_eval_completion,
        _run_evaluations_standalone,
    )

    run_test = RunTest.objects.create(
        name="No-recording rerun env",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    te = TestExecution.objects.create(
        run_test=run_test,
        organization=organization,
        workspace=workspace,
    )
    call = CallExecution.objects.create(
        test_execution=te,
        organization=organization,
        workspace=workspace,
        call_metadata={},
    )
    tpl_rec = EvalTemplates.objects.create(
        name="audio-rerun-check",
        organization=organization,
        workspace=workspace,
    )
    cfg_rec = SimulateEvalConfig.objects.create(
        run_test=run_test,
        eval_template=tpl_rec,
        name="audio-rerun-check",
        mapping=RECORDING_MAPPING,
        organization=organization,
        workspace=workspace,
    )

    # Path 1 (eval-only rerun: eval_config_ids=None) and Path 2/3 (explicit IDs)
    # both skip the recording config and mark eval_completed=True without grading.
    with (
        patch(
            "simulate.utils.recording_visibility.run_test_recordings_kept",
            return_value=False,
        ),
        patch(
            "simulate.temporal.activities.xl._run_single_evaluation"
        ) as run_single,
    ):
        _run_evaluations_standalone(call, eval_config_ids=None)
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True
        run_single.assert_not_called()

        call.call_metadata = {}
        call.save(update_fields=["call_metadata"])
        _run_evaluations_standalone(call, eval_config_ids=[str(cfg_rec.id)])
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True
        run_single.assert_not_called()

        call.call_metadata = {}
        call.save(update_fields=["call_metadata"])
        _check_eval_completion(call, eval_config_ids=None, run_test=run_test)
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True
