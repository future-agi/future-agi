"""Regression tests for simulate query-param parsing, primary reads, and verify metadata."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import serializers as drf_serializers

from simulate.serializers.requests.query_params import (
    MAX_JSON_ARRAY_QUERY_ITEMS,
    parse_json_array_query_param,
    parse_uuid_query_item,
)
from simulate.serializers.requests.run_test_evals import (
    EvalSummaryComparisonFilterSerializer,
)
from simulate.serializers.requests.scenarios import (
    ScenarioMultiDatasetFilterSerializer,
)


def test_parse_json_list_query_param_enforces_cap_and_uuid_validation():
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    parsed = parse_json_array_query_param(
        json.dumps([u1, u2]), item_validator=parse_uuid_query_item
    )
    assert parsed == [uuid.UUID(u1), uuid.UUID(u2)]

    too_many = json.dumps(
        [str(uuid.uuid4()) for _ in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)]
    )
    with pytest.raises(drf_serializers.ValidationError):
        parse_json_array_query_param(too_many, item_validator=parse_uuid_query_item)


def test_eval_summary_comparison_filter_uses_shared_parser_and_preserves_messages():
    ser = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "not-json"})
    assert not ser.is_valid()
    assert "execution_ids must be valid JSON" in str(ser.errors)

    ser_not_list = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "{}"})
    assert not ser_not_list.is_valid()
    assert "execution_ids must be a JSON array" in str(ser_not_list.errors)

    ser_empty = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "[]"})
    assert not ser_empty.is_valid()
    assert "execution_ids list is required" in str(ser_empty.errors)

    too_many = json.dumps([f"id-{i}" for i in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)])
    ser_cap = EvalSummaryComparisonFilterSerializer(data={"execution_ids": too_many})
    assert not ser_cap.is_valid()
    assert "execution_ids cannot contain more than 100 items" in str(ser_cap.errors)


def test_scenario_multi_dataset_filter_uses_shared_parser_and_enforces_cap():
    u1 = str(uuid.uuid4())
    ser = ScenarioMultiDatasetFilterSerializer(data={"scenarios": json.dumps([u1])})
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["scenarios"] == [uuid.UUID(u1)]

    too_many = json.dumps(
        [str(uuid.uuid4()) for _ in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)]
    )
    ser_cap = ScenarioMultiDatasetFilterSerializer(data={"scenarios": too_many})
    assert not ser_cap.is_valid()


def test_create_optimiser_run_wraps_debug_failures_refusal_in_force_primary():
    from simulate.utils.agent_optimiser import create_optimiser_run_for_test_execution

    events: list[str] = []

    @contextmanager
    def _fake_force_primary():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    class _Refusal(Exception):
        pass

    def _fake_refusal(execution):
        events.append("refusal")
        return _Refusal("blocked")

    with (
        patch("tfc.routers.force_primary", _fake_force_primary),
        patch(
            "tracer.services.simulation_investigation.debug_failures_refusal",
            _fake_refusal,
        ),
        pytest.raises(_Refusal),
    ):
        create_optimiser_run_for_test_execution(
            SimpleNamespace(id="te-1"), SimpleNamespace(id="opt-1")
        )

    assert events == ["enter", "refusal", "exit"]


@pytest.mark.parametrize(
    "bad_metadata",
    [["not", "a", "mapping"], [], ""],
    ids=["non_empty_list", "empty_list", "empty_string"],
)
def test_read_held_back_refuses_non_mapping_metadata_using_real_held_back(
    bad_metadata,
):
    from simulate.selectors.held_back import held_back
    from simulate.services import harness_verify
    from simulate.services.hosted_harness import HostedHarnessError

    locked = SimpleNamespace(
        id="env-1",
        payload={"metadata": bad_metadata, "keep": True},
        save=MagicMock(),
    )
    fake_mgr = MagicMock()
    fake_mgr.select_for_update.return_value.get.return_value = locked

    @contextmanager
    def _noop_atomic():
        yield

    chosen = SimpleNamespace(
        suite_version_id=uuid.uuid4(),
        scenario_keys=("s1",),
        seen_keys=("s1",),
        read_keys=(),
        locked_version_id=None,
    )
    env = SimpleNamespace(
        id="env-1",
        suite_version_id=chosen.suite_version_id,
        payload=locked.payload,
    )
    # Strict held_back() refuses non-mapping metadata fail-closed instead of
    # raising AttributeError or silently overwriting corrupt metadata.
    with pytest.raises(HostedHarnessError) as read_exc:
        held_back(env)
    assert (read_exc.value.code, read_exc.value.status_code) == (
        "held_back_invalid",
        409,
    )

    with (
        patch.object(harness_verify.transaction, "atomic", _noop_atomic),
        patch.object(
            harness_verify,
            "HostedHarnessJob",
            SimpleNamespace(no_workspace_objects=fake_mgr),
        ),
        patch.object(harness_verify, "_pair_lock", return_value=None),
        patch.object(harness_verify, "_next", return_value=chosen),
        pytest.raises(HostedHarnessError) as write_exc,
    ):
        harness_verify.read_held_back(env, frozenset({"s1"}))

    assert (write_exc.value.code, write_exc.value.status_code) == (
        "held_back_invalid",
        409,
    )
    assert locked.payload["keep"] is True
    assert locked.payload["metadata"] == bad_metadata
    locked.save.assert_not_called()
