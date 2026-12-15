"""What a batch does with an item that cannot be graded, and what is charged.

Items are graded one at a time and each is charged only after it succeeds.

- An item the agent evaluator refuses as too large to grade becomes its own
  entry in the 200, and the batch goes on: the SDK client resends a 400, which
  would grade and charge the earlier items again on every send.
- Any other failure stops the batch: the 400 hands back the earlier entries in
  ``completed_results`` with the failed item's ``failed_index``. The failed item
  is not charged and the later ones are not run.
"""

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.usage.schemas.events import CheckResult
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from sdk.tests import test_evaluations as evaluation_fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

api_key = evaluation_fixtures.api_key
eval_template = evaluation_fixtures.eval_template
sdk_client = evaluation_fixtures.sdk_client

TOO_LARGE = "far too long to grade"
BROKEN = "breaks the evaluator"


@pytest.fixture
def billing(monkeypatch):
    """The ledger rows opened and the usage events emitted, by item input."""
    from sdk.utils import evaluations

    monkeypatch.setitem(
        sys.modules,
        "ee.usage.services.metering",
        SimpleNamespace(check_usage=MagicMock(return_value=CheckResult(allowed=True))),
    )
    rows: dict[str, str] = {}

    def open_row(*args, **kwargs):
        log_id = f"row-{len(rows)}"
        rows[log_id] = kwargs["config"]["mappings"]["input"]
        return SimpleNamespace(
            log_id=log_id,
            status="processing",
            config=json.dumps(kwargs["config"]),
            cost=0,
            deducted_cost=0,
            save=MagicMock(),
        )

    charged: list[str] = []
    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", open_row)
    monkeypatch.setattr(evaluations, "_emit_jev_usage", lambda *a, **kw: False)
    from ee.usage.services.config import BillingConfig

    real_config = BillingConfig.get()
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        lambda *a, **kw: SimpleNamespace(
            get_eval_per_run_fee=lambda: 0,
            calculate_ai_credits=lambda cost: 1.0,
            # The per-organization API rate limit reads its default from the
            # billing config after authentication (#10957): keep the real one.
            get_entitlement_default=real_config.get_entitlement_default,
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *a, **kw: charged.append(rows[event.properties["log_id"]]),
    )
    return SimpleNamespace(charged=charged, opened=lambda: sorted(rows.values()))


@pytest.fixture
def engine():
    """Grades every input, refuses ``TOO_LARGE`` and fails on ``BROKEN``."""
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent
    from evaluations.engine import EvalResult

    def run(request):
        item = request.inputs["input"]
        if item == TOO_LARGE:
            raise InputTooLargeNotSent()
        if item == BROKEN:
            raise RuntimeError("Evaluation engine failed")
        return EvalResult(
            value=1.0,
            data=dict(request.inputs),
            reason=f"graded {item}",
            failure=None,
            runtime=0.1,
            model_used=None,
            metrics=[],
            metadata={},
            output_type="score",
        )

    with patch("evaluations.engine.run_eval", side_effect=run):
        yield


def _post(client, template, inputs):
    batch = isinstance(inputs, list)
    return client.post(
        "/sdk/api/v1/new-eval/",
        {
            "eval_name": template.name,
            "inputs": {
                "input": inputs,
                "output": ["out"] * len(inputs) if batch else "out",
            },
            "is_async": False,
        },
        format="json",
    )


def _entries(response):
    return response.data["result"][0]["evaluations"]


def _is_refused(entry, template):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    assert entry["status"] == "not_graded"
    assert entry["error_code"] == "input_too_large_not_sent"
    assert entry["reason"].startswith(str(InputTooLargeNotSent()))
    assert "not charged" in entry["reason"]
    assert "failed_index" not in entry["reason"]
    assert (entry["output"], entry["runtime"], entry["eval_id"]) == (None, 0, None)
    assert (entry["name"], entry["output_type"]) == (
        template.name,
        template.config.get("output", "score"),
    )
    return True


def test_a_refused_item_is_its_own_entry_and_the_batch_goes_on(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, ["one", TOO_LARGE, "three"])

    assert response.status_code == 200, response.data
    entries = _entries(response)
    # Only the refused item says it was not graded; a graded entry has no status.
    assert [e.get("status") for e in entries] == [None, "not_graded", None]
    first, refused, third = entries
    assert (first["reason"], third["reason"]) == ("graded one", "graded three")
    assert "error_code" not in first
    assert _is_refused(refused, eval_template)
    assert billing.charged == ["one", "three"]
    assert billing.opened() == sorted(["one", TOO_LARGE, "three"])


def test_a_batch_of_only_refused_items_charges_nothing(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, [TOO_LARGE, TOO_LARGE])

    assert response.status_code == 200, response.data
    assert all(_is_refused(e, eval_template) for e in _entries(response))
    assert billing.charged == []


def test_a_list_of_one_refused_item_is_a_batch(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, [TOO_LARGE])

    assert response.status_code == 200, response.data
    assert all(_is_refused(e, eval_template) for e in _entries(response))
    assert billing.charged == []


def test_a_grading_error_after_a_refusal_stops_with_both_earlier_entries(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, ["one", TOO_LARGE, BROKEN])

    assert response.status_code == 400, response.data
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert response.data["failed_index"] == 2
    first, refused = response.data["completed_results"]
    assert first["reason"] == "graded one"
    assert _is_refused(refused, eval_template)
    assert billing.charged == ["one"]
    assert billing.opened() == sorted(["one", TOO_LARGE, BROKEN])


def test_a_grading_error_stops_the_batch_with_the_earlier_results(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, ["one", BROKEN, "three"])

    assert response.status_code == 400, response.data
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert response.data["failed_index"] == 1
    assert [r["reason"] for r in response.data["completed_results"]] == ["graded one"]
    assert billing.charged == ["one"]
    assert billing.opened() == sorted(["one", BROKEN])


def test_a_first_item_failure_returns_an_empty_list_of_earlier_results(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, [BROKEN, "two"])

    assert response.status_code == 400, response.data
    assert response.data["completed_results"] == []
    assert response.data["failed_index"] == 0
    assert billing.charged == []


def test_a_single_refused_call_is_a_400_with_the_refusals_code(
    sdk_client, eval_template, billing, engine
):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    response = _post(sdk_client, eval_template, TOO_LARGE)

    assert response.status_code == 400, response.data
    assert response.data["code"] == "input_too_large_not_sent"
    assert response.data["message"] == str(InputTooLargeNotSent())
    assert "completed_results" not in response.data
    assert billing.charged == []
