import asyncio
from unittest.mock import AsyncMock, MagicMock

from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
    _PROMPT_VARIABLE_FALLBACK,
    SyntheticDataAgent,
    _extract_batch_records,
)


def _make_stub_agent() -> SyntheticDataAgent:
    agent = object.__new__(SyntheticDataAgent)
    agent.should_continue_async = AsyncMock(return_value=True)
    agent.should_continue = MagicMock(return_value=True)
    return agent


def _make_seed_agent() -> MagicMock:
    seed_agent = MagicMock()
    seed_agent.fetch_few_shots_per_datapoint = MagicMock(
        return_value={"1": [{"chunk_id": "c1", "chunk_text": "domain context"}]}
    )
    return seed_agent


def test_extract_batch_records_unwraps_container_and_normalizes_field_names():
    schema = {
        "User Query": {"type": "string"},
        "Expected Answer": {"type": "string"},
        "Metadata": {"type": "json"},
    }
    batch = {
        "datapoints": [
            {
                "user_query": "How do I reset my password?",
                "expected answer": "Click reset.",
            },
            {
                "User_Query": "What is my balance?",
                "Expected_Answer": "$42.00",
                "metadata": {"k": 1},
            },
        ]
    }
    records = _extract_batch_records(batch, schema)
    assert len(records) == 2
    assert records[0]["User Query"] == "How do I reset my password?"
    assert records[0]["Expected Answer"] == "Click reset."
    assert records[0]["Metadata"] == {}
    assert records[1]["User Query"] == "What is my balance?"
    assert records[1]["Expected Answer"] == "$42.00"
    assert records[1]["Metadata"] == {"k": 1}


def test_extract_batch_records_accepts_non_digit_row_dict_keys_and_string_schema():
    schema = {"question": "string", "answer": "string"}
    batch = {
        "row_1": {"question": "Q1", "answer": "A1"},
        "row_2": {"question": "Q2", "answer": "A2"},
    }
    records = _extract_batch_records(batch, schema)
    assert records == [
        {"question": "Q1", "answer": "A1"},
        {"question": "Q2", "answer": "A2"},
    ]


def test_extract_batch_records_drops_all_placeholder_rows():
    schema = {"question": {"type": "string"}, "answer": {"type": "string"}}
    batch = {"1": {"unrelated": "noise"}}
    assert _extract_batch_records(batch, schema) == []


def test_generate_plan_data_async_retries_empty_batch_without_forfeiting_rows():
    agent = _make_stub_agent()
    payload = {
        "schema": {"question": {"type": "string"}, "answer": {"type": "string"}},
        "requirements": "QA pairs",
        "constraints": [],
    }
    agent.get_ins_async = AsyncMock(return_value={"1": "ask 1", "2": "ask 2"})
    agent._generate_data_for_plan_async = AsyncMock(
        side_effect=[
            {"1": {"unrelated": "empty"}},
            {
                "1": {"question": "Q1", "answer": "A1"},
                "2": {"question": "Q2", "answer": "A2"},
            },
        ]
    )
    agent._validate_and_repair_batch_async = AsyncMock(side_effect=lambda b, _p: b)

    _plan_id, result, _chunks = asyncio.run(
        agent._generate_plan_data_async(
            plan_info=(0, "1", {"Description": "plan"}),
            retry_count=0,
            payload=payload,
            seed_agent=None,
            all_generated_data={"plans": {}},
            dataset_id=None,
            headers=None,
            base_url=None,
            params=payload,
            dp_per_plan_list=[2],
        )
    )

    generated = result["generated_data"]
    assert len(generated) == 2
    assert all(
        _PROMPT_VARIABLE_FALLBACK not in row.values() for row in generated.values()
    )
    assert agent._generate_data_for_plan_async.await_count == 2


def test_generate_plan_data_async_retries_single_row_transient_error():
    agent = _make_stub_agent()
    payload = {
        "schema": {"question": {"type": "string"}},
        "knowledge_base": "kb-1",
        "requirements": "KB QA",
        "constraints": [],
    }
    agent.get_ins_async = AsyncMock(return_value={"1": "ask 1"})
    agent._generate_data_for_plan_async = AsyncMock(
        side_effect=[
            RuntimeError("transient timeout"),
            {"1": {"question": "Recovered Q1"}},
        ]
    )
    agent._validate_and_repair_batch_async = AsyncMock(side_effect=lambda b, _p: b)

    _plan_id, result, chunks = asyncio.run(
        agent._generate_plan_data_async(
            plan_info=(0, "1", {"Description": "kb plan"}),
            retry_count=0,
            payload=payload,
            seed_agent=_make_seed_agent(),
            all_generated_data={"plans": {}},
            dataset_id=None,
            headers=None,
            base_url=None,
            params=payload,
            dp_per_plan_list=[1],
        )
    )

    assert result["generated_data"] == {1: {"question": "Recovered Q1"}}
    assert chunks == {"c1"}
    assert agent._generate_data_for_plan_async.await_count == 2


def test_generate_plan_data_async_empty_batch_retries_are_bounded():
    agent = _make_stub_agent()
    payload = {
        "schema": {"question": {"type": "string"}},
        "requirements": "QA",
        "constraints": [],
    }
    agent.get_ins_async = AsyncMock(return_value={"1": "ask 1"})
    agent._generate_data_for_plan_async = AsyncMock(return_value={"1": {"bad": "only"}})
    agent._validate_and_repair_batch_async = AsyncMock(side_effect=lambda b, _p: b)

    _plan_id, result, _chunks = asyncio.run(
        agent._generate_plan_data_async(
            plan_info=(0, "1", {"Description": "plan"}),
            retry_count=0,
            payload=payload,
            seed_agent=None,
            all_generated_data={"plans": {}},
            dataset_id=None,
            headers=None,
            base_url=None,
            params=payload,
            dp_per_plan_list=[1],
        )
    )
    assert result["generated_data"] == {}
    assert agent._generate_data_for_plan_async.await_count == 3


def test_generate_plan_data_sync_recovers_from_empty_batch_and_single_row_error():
    agent = _make_stub_agent()
    payload = {
        "schema": {"question": {"type": "string"}},
        "knowledge_base": "kb-1",
        "requirements": "QA",
        "constraints": [],
    }
    all_generated_data = {"plans": {}}
    agent.get_ins = MagicMock(return_value={"1": "ask 1"})
    agent._generate_data_for_plan = MagicMock(
        side_effect=[
            RuntimeError("transient error"),
            {"1": {"unrelated": "empty"}},
            {"1": {"question": "Recovered sync Q1"}},
        ]
    )
    agent._validate_and_repair_batch = MagicMock(side_effect=lambda b, _p: b)

    _plan_id, result, chunks = agent._generate_plan_data(
        plan_info=(0, "1", {"Description": "kb plan"}),
        retry_count=0,
        payload=payload,
        seed_agent=_make_seed_agent(),
        all_generated_data=all_generated_data,
        dataset_id=None,
        headers=None,
        base_url=None,
        params=payload,
        dp_per_plan_list=[1],
    )

    assert result["generated_data"] == {1: {"question": "Recovered sync Q1"}}
    assert chunks == {"c1"}
    assert agent._generate_data_for_plan.call_count == 3
