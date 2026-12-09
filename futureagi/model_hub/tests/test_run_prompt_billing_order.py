"""Unit tests for OME-703: RunPrompts.process_row bill/refund ordering.

Verifies that:
1. api_call_log_row.status remains PROCESSING and no billable UsageEvent is emitted
   until AFTER both prompt execution and cell DB save succeed.
2. When cell DB save fails, api_call_log_row is marked ERROR, no billable UsageEvent
   is emitted, and refund_cost_for_api_call is invoked.
3. When prompt execution fails (CellStatus.ERROR), api_call_log_row is marked ERROR,
   no billable UsageEvent is emitted, and refund_cost_for_api_call is invoked.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid

import pytest
from django.db import DatabaseError

from model_hub.models.choices import CellStatus
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

pytestmark = pytest.mark.unit


class _FakeAPICallLogRow:
    def __init__(self, status=APICallStatusChoices.PROCESSING.value):
        self.id = uuid.uuid4()
        self.status = status
        self.saved_statuses = []

    def save(self):
        self.saved_statuses.append(self.status)


class _FakeMeter:
    is_managed = False


def _build_runner(monkeypatch, view, *, api_row, emitted, refunded, cell_create_side_effect=None, llm_side_effect=None):
    from model_hub.services import selective_rerun

    observed_during_llm = {}
    observed_during_save = {}

    def _log_and_deduct(org, call_type, config=None, workspace=None):
        return api_row

    def _refund(row, config=None):
        refunded.append((row, config))

    def _run_metered(meter, fn, **kwargs):
        observed_during_llm["status"] = api_row.status
        observed_during_llm["emitted_count"] = len(emitted)
        if llm_side_effect is not None:
            raise llm_side_effect
        return ("hello world", {"data": {"response": "hello world"}}), None

    def _cell_create(**kwargs):
        observed_during_save["status"] = api_row.status
        observed_during_save["emitted_count"] = len(emitted)
        observed_during_save["cell_status"] = kwargs.get("status")
        if cell_create_side_effect is not None:
            raise cell_create_side_effect
        return SimpleNamespace(id=uuid.uuid4())

    fake_cells = SimpleNamespace(
        objects=SimpleNamespace(create=MagicMock(side_effect=_cell_create))
    )

    monkeypatch.setattr(view, "log_and_deduct_cost_for_api_request", _log_and_deduct)
    monkeypatch.setattr(view, "refund_cost_for_api_call", _refund)
    monkeypatch.setattr(view, "populate_placeholders", lambda *a, **k: [{"role": "user", "content": "hi"}])
    monkeypatch.setattr(view, "remove_empty_text_from_messages", lambda m: m)
    monkeypatch.setattr(view, "close_old_connections", lambda: None)
    monkeypatch.setattr(view, "Cell", fake_cells)
    monkeypatch.setattr(view, "RunPrompt", lambda **kwargs: SimpleNamespace(litellm_response=lambda: ("ok", {})))
    monkeypatch.setattr(view.credit_ledger, "call_meter", lambda **kwargs: _FakeMeter())
    monkeypatch.setattr(view.credit_ledger, "require_single_billing_path", lambda *a, **k: None)
    monkeypatch.setattr(view.credit_ledger, "run_metered", _run_metered)
    monkeypatch.setattr(view.credit_ledger, "is_managed_refusal", lambda e: False)
    monkeypatch.setattr(selective_rerun, "input_fingerprints", lambda *a, **k: {})
    monkeypatch.setattr(selective_rerun, "save_fingerprints", lambda *a, **k: None)

    import sys
    import types

    class _FakeUsageEvent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    fake_events_mod = types.ModuleType("ee.usage.schemas.events")
    fake_events_mod.UsageEvent = _FakeUsageEvent
    fake_emitter_mod = types.ModuleType("ee.usage.services.emitter")
    fake_emitter_mod.emit = lambda ev: emitted.append(ev)

    monkeypatch.setitem(sys.modules, "ee.usage.schemas.events", fake_events_mod)
    monkeypatch.setitem(sys.modules, "ee.usage.services.emitter", fake_emitter_mod)

    workspace = SimpleNamespace(id=uuid.uuid4())
    org = SimpleNamespace(id=uuid.uuid4())
    dataset = SimpleNamespace(id=uuid.uuid4(), workspace=workspace)

    runner = view.RunPrompts.__new__(view.RunPrompts)
    runner.run_prompt_id = str(uuid.uuid4())
    runner.is_editing = False
    runner.tools_config = []
    runner.dead_column_references = lambda: []
    runner.run_prompt_model = SimpleNamespace(
        organization=org,
        dataset=dataset,
        messages=[{"role": "user", "content": "hi"}],
        model="gpt-4o",
        temperature=0.1,
        frequency_penalty=None,
        presence_penalty=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        output_format="string",
        run_prompt_config={},
    )
    row = SimpleNamespace(id=uuid.uuid4(), dataset=dataset)
    column = SimpleNamespace(id=uuid.uuid4())
    return runner, row, column, observed_during_llm, observed_during_save


def test_cell_save_failure_marks_error_skips_usage_and_refunds(monkeypatch):
    from model_hub.views import run_prompt as view

    api_row = _FakeAPICallLogRow()
    emitted = []
    refunded = []
    runner, row, column, during_llm, during_save = _build_runner(
        monkeypatch,
        view,
        api_row=api_row,
        emitted=emitted,
        refunded=refunded,
        cell_create_side_effect=DatabaseError("simulated cell save failure"),
    )

    with pytest.raises(DatabaseError, match="simulated cell save failure"):
        runner.process_row(row, column)

    assert during_llm["status"] == APICallStatusChoices.PROCESSING.value
    assert during_save["status"] == APICallStatusChoices.PROCESSING.value
    assert api_row.status == APICallStatusChoices.ERROR.value
    assert api_row.saved_statuses == [APICallStatusChoices.ERROR.value]
    assert emitted == []
    assert len(refunded) == 1
    assert refunded[0][0] is api_row
    assert refunded[0][1]["run_prompt_id"] == runner.run_prompt_id
    assert refunded[0][1]["row_id"] == str(row.id)
    assert refunded[0][1]["reason"] == "cell_save_error"


def test_execution_failure_marks_error_skips_usage_and_refunds(monkeypatch):
    from model_hub.views import run_prompt as view

    api_row = _FakeAPICallLogRow()
    emitted = []
    refunded = []
    runner, row, column, _during_llm, during_save = _build_runner(
        monkeypatch,
        view,
        api_row=api_row,
        emitted=emitted,
        refunded=refunded,
        llm_side_effect=RuntimeError("provider boom"),
    )

    runner.process_row(row, column)

    assert during_save["cell_status"] == CellStatus.ERROR.value
    assert api_row.status == APICallStatusChoices.ERROR.value
    assert api_row.saved_statuses == [APICallStatusChoices.ERROR.value]
    assert emitted == []
    assert len(refunded) == 1
    assert refunded[0][0] is api_row
    assert refunded[0][1]["reason"] == "execution_error"


def test_success_marks_success_and_emits_only_after_cell_save(monkeypatch):
    from model_hub.views import run_prompt as view

    api_row = _FakeAPICallLogRow()
    emitted = []
    refunded = []
    runner, row, column, during_llm, during_save = _build_runner(
        monkeypatch,
        view,
        api_row=api_row,
        emitted=emitted,
        refunded=refunded,
    )

    runner.process_row(row, column)

    assert during_llm["status"] == APICallStatusChoices.PROCESSING.value
    assert during_llm["emitted_count"] == 0
    assert during_save["status"] == APICallStatusChoices.PROCESSING.value
    assert during_save["emitted_count"] == 0
    assert api_row.status == APICallStatusChoices.SUCCESS.value
    assert api_row.saved_statuses == [APICallStatusChoices.SUCCESS.value]
    assert len(emitted) == 1
    assert emitted[0].event_type == APICallTypeChoices.DATASET_RUN_PROMPT.value
    assert refunded == []
