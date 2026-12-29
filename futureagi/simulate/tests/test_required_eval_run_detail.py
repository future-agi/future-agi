import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import SimulateEvalConfig
from simulate.services import run_outcome
from simulate.services.run_results_v3 import call_outcome
from simulate.tests.test_hosted_harness_conversation import (
    _chat_run,
    _detail_matching_the_list,
    _graded_as,
    _shown,
)
from simulate.tests.test_run_failure_attribution import _seal
from simulate.utils.processing_outcomes import (
    HARNESS_VERDICT_WITHHELD_KEY,
    build_missing_input_eval_output_payload,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def required_eval_rule(settings):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True


def _eval_config(run, name, *, required):
    run_test = run[0].run_test
    template = EvalTemplate.objects.create(
        name=name,
        organization=run_test.organization,
        workspace=run_test.workspace,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        run_test=run_test,
        eval_template=template,
        config={"required": required},
        mapping={"conversation": "transcript"},
    )


def _entry(output, *, status="completed"):
    return {
        "status": status,
        "output": output,
        "output_type": "Pass/Fail",
        "reason": "The agent quoted the wrong refund window.",
        "name": "Refund policy",
    }


def _store(call, eval_outputs):
    call.eval_outputs = eval_outputs
    call.save(update_fields=["eval_outputs"])


@pytest.mark.parametrize("allocated", [False, True], ids=["registration", "trial"])
@pytest.mark.parametrize(
    ("entry", "outcome"),
    [
        (_entry("Failed"), "failed"),
        (_entry("Passed"), "passed"),
        (_entry(None, status="error"), "skipped"),
        (
            build_missing_input_eval_output_payload(
                eval_name="Refund policy",
                reason="The transcript was empty.",
                fields=("transcript",),
                output_type="Pass/Fail",
            ),
            "skipped",
        ),
    ],
    ids=["failed", "passed", "errored", "input-missing"],
)
def test_detail_and_totals_grade_a_passed_receipt_by_its_required_evaluation(
    organization, workspace, allocated, entry, outcome
):
    run, hosted, conversation = _chat_run(organization, workspace)
    required = _eval_config(run, "Refund policy", required=True)
    call, _ = _seal(run, hosted, "refund", None, sealed="passed", allocated=allocated)
    _store(call, {str(required.id): entry})

    calls = _detail_matching_the_list(conversation, hosted[0])

    assert _shown(calls) == [(1, "passed", outcome)]


def test_detail_and_totals_ignore_an_optional_evaluation_that_failed(
    organization, workspace
):
    run, hosted, conversation = _chat_run(organization, workspace)
    required = _eval_config(run, "Refund policy", required=True)
    optional = _eval_config(run, "Tone", required=False)
    call, _ = _seal(run, hosted, "refund", None, sealed="passed")
    _store(
        call, {str(required.id): _entry("Passed"), str(optional.id): _entry("Failed")}
    )

    calls = _detail_matching_the_list(conversation, hosted[0])

    assert _shown(calls) == [(1, "passed", "passed")]


def test_a_call_with_no_score_that_fails_its_required_evaluation_counts_only_as_failed(
    organization, workspace
):
    run, hosted, conversation = _chat_run(organization, workspace)
    required = _eval_config(run, "Refund policy", required=True)
    call, _ = _seal(run, hosted, "refund", None, sealed="passed")
    _graded_as(call, "no_score")
    _store(call, {str(required.id): _entry("Failed")})

    calls = _detail_matching_the_list(conversation, hosted[0])

    assert _shown(calls) == [(1, "passed", "failed")]


@pytest.mark.parametrize("stored", [None, {}, []], ids=["null", "empty", "list"])
def test_a_passed_call_with_no_evaluation_results_stays_passed(
    organization, workspace, stored
):
    run, hosted, conversation = _chat_run(organization, workspace)
    _eval_config(run, "Refund policy", required=True)
    call, _ = _seal(run, hosted, "refund", None, sealed="passed")
    _store(call, stored)

    calls = _detail_matching_the_list(conversation, hosted[0])

    assert _shown(calls) == [(1, "passed", "passed")]


@pytest.mark.parametrize("graded", [False, True], ids=["no-results", "optional-only"])
def test_a_withheld_call_with_no_score_reads_the_same_with_or_without_optional_results(
    organization, workspace, graded
):
    run, hosted, conversation = _chat_run(organization, workspace)
    required = _eval_config(run, "Refund policy", required=True)
    optional = _eval_config(run, "Tone", required=False)
    call, _ = _seal(run, hosted, "refund", None, sealed="passed")
    call.call_metadata = {
        **call.call_metadata,
        "harness_outcome_status": "no_score",
        HARNESS_VERDICT_WITHHELD_KEY: True,
    }
    call.save(update_fields=["call_metadata"])
    _store(call, {str(optional.id): _entry("Passed")} if graded else {})

    [row] = _detail_matching_the_list(conversation, hosted[0])

    assert row["outcome"] == "skipped"
    live_configs = {str(one.id): one for one in (required, optional)}
    assert call_outcome(call, live_configs) == "inconclusive"


def test_totals_load_only_what_the_required_verdicts_read(
    organization, workspace, monkeypatch, django_assert_num_queries
):
    run, hosted, _ = _chat_run(organization, workspace)
    job, _ = hosted
    required = _eval_config(run, "Refund policy", required=True)
    optional = _eval_config(run, "Tone", required=False)
    for key in ("first", "second", "third"):
        call, _ = _seal(run, hosted, key, None, sealed="passed")
        _store(
            call,
            {str(required.id): _entry("Failed"), str(optional.id): _entry("Passed")},
        )
    loaded = []
    judge = run_outcome.receipt_outcome_with_evals

    def recording(**kwargs):
        loaded.append(kwargs["eval_outputs"])
        return judge(**kwargs)

    monkeypatch.setattr(run_outcome, "receipt_outcome_with_evals", recording)

    with django_assert_num_queries(4):
        tally = run_outcome.receipt_outcome_counts([job.pk])[job.pk]

    assert tally["by_status"] == {"failed": 3}
    assert loaded == 3 * [
        {
            str(required.id): {
                "status": "completed",
                "output": "Failed",
                "output_type": "Pass/Fail",
                "reason_code": None,
                "subject": None,
            }
        }
    ]
