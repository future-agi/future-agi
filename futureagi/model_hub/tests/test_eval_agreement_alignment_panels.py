"""Alignment panel extensions: judge comparison, training split, and confidence bins."""

import pytest
from rest_framework.exceptions import ValidationError

from model_hub.services import eval_agreement
from model_hub.views.eval_agreement import EvalAgreementQuery


def _sample_pairs():
    return [
        {"row_id": "r-01", "human": "Pass", "judge": "Pass"},
        {"row_id": "r-02", "human": "Pass", "judge": "Pass"},
        {"row_id": "r-03", "human": "Pass", "judge": "Fail"},
        {"row_id": "r-04", "human": "Fail", "judge": "Fail"},
        {"row_id": "r-05", "human": "Fail", "judge": "Fail"},
        {"row_id": "r-06", "human": "Fail", "judge": "Pass"},
    ]


def test_eval_agreement_query_accepts_alignment_panel_params():
    ser = EvalAgreementQuery(
        data={
            "source": "b1:l1",
            "include": "training",
            "train_share": 60,
            "validation_share": 20,
            "test_share": 20,
            "seed": "42",
        }
    )
    assert ser.is_valid(), ser.errors

    cmp_ser = EvalAgreementQuery(
        data={"source": "b1:l1", "compare_judge_model": "gpt-4.1-mini"}
    )
    assert cmp_ser.is_valid(), cmp_ser.errors

    conf_ser = EvalAgreementQuery(
        data={
            "view": "confidence",
            "run_id": "10000000-0000-4000-8000-000000000001",
        }
    )
    assert conf_ser.is_valid(), conf_ser.errors


def test_build_training_split_is_deterministic_and_stratified():
    pairs = _sample_pairs()
    report = {
        "dataset_name": "Support QA",
        "binding_name": "Correctness",
        "label_name": "Human review",
    }
    notes = {"r-03": ["Missed refund policy clause"]}

    first = eval_agreement.build_training_split(
        eval_name="Correctness",
        instructions="Grade whether the answer is grounded.",
        version_number=3,
        report=report,
        pairs=pairs,
        train_share=50,
        validation_share=17,
        test_share=33,
        seed="seed-7",
        notes=notes,
    )
    second = eval_agreement.build_training_split(
        eval_name="Correctness",
        instructions="Grade whether the answer is grounded.",
        version_number=3,
        report=report,
        pairs=pairs,
        train_share=50,
        validation_share=17,
        test_share=33,
        seed="seed-7",
        notes=notes,
    )

    assert first == second
    assert first["eval_name"] == "Correctness"
    assert first["dataset_name"] == "Support QA"
    assert first["version_number"] == 3
    assert len(first["rows"]) == 6
    assert len(first["split"]["train"]) >= 2
    assert len(first["split"]["test"]) >= 2
    all_ids = (
        first["split"]["train"]
        + first["split"]["validation"]
        + first["split"]["test"]
    )
    assert sorted(all_ids) == sorted(p["row_id"] for p in pairs)
    row_3 = next(r for r in first["rows"] if r["row_id"] == "r-03")
    assert "Missed refund policy clause" in row_3["assistant"]


def test_build_training_split_rejects_invalid_shares_or_blank_seed():
    pairs = _sample_pairs()
    report = {"dataset_name": "Support QA"}

    with pytest.raises(ValidationError):
        eval_agreement.build_training_split(
            eval_name="Correctness",
            instructions="",
            version_number=1,
            report=report,
            pairs=pairs,
            train_share=60,
            validation_share=20,
            test_share=10,
            seed="1",
        )

    with pytest.raises(ValidationError):
        eval_agreement.build_training_split(
            eval_name="Correctness",
            instructions="",
            version_number=1,
            report=report,
            pairs=pairs,
            train_share=70,
            validation_share=10,
            test_share=20,
            seed="   ",
        )


def test_build_compare_report_computes_kappa_confusion_and_judge_vs_judge():
    pairs = _sample_pairs()
    # Candidate judge agrees with human on 5/6 rows (only misses r-06)
    candidate_verdicts = {
        "r-01": "Pass",
        "r-02": "Pass",
        "r-03": "Pass",
        "r-04": "Fail",
        "r-05": "Fail",
        "r-06": "Pass",
    }
    cmp = eval_agreement.build_compare_report(
        pairs=pairs,
        current_judge_model="turing_large",
        compare_judge_model="gpt-4.1",
        candidate_verdicts=candidate_verdicts,
    )

    assert cmp["judge_model"] == "gpt-4.1"
    assert cmp["n"] == 6
    assert cmp["accuracy"] == pytest.approx(5 / 6)
    assert cmp["kappa"] == pytest.approx(2 / 3)
    assert cmp["labels"] == ["Fail", "Pass"]
    assert cmp["matrix"] == [[2, 1], [0, 3]]
    assert cmp["current"]["judge_model"] == "turing_large"
    assert cmp["current"]["accuracy"] == pytest.approx(4 / 6)
    assert cmp["current"]["kappa"] == pytest.approx(1 / 3)
    # Current judge vs candidate judge differ ONLY on r-03
    assert cmp["judge_vs_judge"]["differ_rows"] == ["r-03"]
    assert cmp["judge_vs_judge"]["agreement"] == pytest.approx(5 / 6)
    assert cmp["judge_calls"] == 12


def test_build_confidence_histogram_bins_probabilities_and_clamps_one():
    runs = [
        {"id": "run-a", "label": "Run A", "dataset_id": "ds-1", "experiment_id": "exp-1"},
        {"id": "run-b", "label": "Run B", "dataset_id": "ds-1", "experiment_id": "exp-1"},
    ]
    cells_by_run = {
        "run-a": [
            {"row_id": "r-1", "confidence": 0.05},
            {"row_id": "r-2", "confidence": 0.52},
            {"row_id": "r-3", "confidence": 0.99},
            {"row_id": "r-4", "confidence": 1.0},
        ],
        "run-b": [
            {"row_id": "r-9", "confidence": 0.75},
        ],
    }

    hist = eval_agreement.build_confidence_histogram(
        cells_by_run, runs, selected_run_id="run-a"
    )

    assert hist["run_id"] == "run-a"
    assert hist["n"] == 4
    assert len(hist["bins"]) == 10
    assert hist["bins"][0]["count"] == 1
    assert hist["bins"][0]["row_ids"] == ["r-1"]
    assert hist["bins"][5]["count"] == 1
    assert hist["bins"][5]["row_ids"] == ["r-2"]
    assert hist["bins"][9]["count"] == 2
    assert hist["bins"][9]["row_ids"] == ["r-3", "r-4"]
