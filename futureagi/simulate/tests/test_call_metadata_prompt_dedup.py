"""Unit tests for prompt deduplication across pre-created CallExecution metadata."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

from simulate.services.call_metadata_prompts import (
    CALL_METADATA_PROMPT_DEDUP_MIN_CALLS,
    CALL_PROMPT_REFS_KEY,
    DEDUPLICATED_PROMPT_KEYS,
    EXECUTION_PROMPT_STORE_KEY,
    deduplicate_call_metadata_prompts,
    resolve_call_metadata_prompt,
)


def _make_call(
    *,
    base_prompt: str,
    agent_description: str,
    dynamic_prompt: str | None = None,
) -> SimpleNamespace:
    system_prompt = dynamic_prompt or base_prompt
    return SimpleNamespace(
        call_metadata={
            "call_channel": "livekit",
            "external_runner": "alk",
            "row_data": {"topic": "billing"},
            "base_prompt": base_prompt,
            "agent_description": agent_description,
            "agent_prompt": agent_description,
            "dynamic_prompt": dynamic_prompt,
            "system_prompt": system_prompt,
            "language": "en",
        }
    )


def test_deduplicate_call_metadata_prompts_shrinks_large_runs_and_shares_digests():
    agent_prompt = "You are a helpful enterprise support assistant. " * 100
    base_prompt = "Simulate a customer calling about an invoice dispute. " * 60
    dynamic_prompts = [
        f"Scenario {idx % 3}: " + ("Detailed persona context. " * 50)
        for idx in range(25)
    ]

    execution = SimpleNamespace(execution_metadata={"harness_job_id": "job-1"})
    calls = [
        _make_call(
            base_prompt=base_prompt,
            agent_description=agent_prompt,
            dynamic_prompt=dynamic_prompts[idx],
        )
        for idx in range(25)
    ]

    before_bytes = sum(len(json.dumps(c.call_metadata)) for c in calls)
    changed = deduplicate_call_metadata_prompts(execution, calls)
    after_bytes = sum(len(json.dumps(c.call_metadata)) for c in calls)

    assert changed is True
    store = execution.execution_metadata[EXECUTION_PROMPT_STORE_KEY]
    # 1 agent_prompt + 1 base_prompt + 3 distinct dynamic_prompts = 5 unique entries.
    assert len(store) == 5
    # Serialized per-call metadata shrinks dramatically (>80% reduction).
    assert after_bytes < before_bytes * 0.2

    for idx, call in enumerate(calls):
        for key in DEDUPLICATED_PROMPT_KEYS:
            assert key not in call.call_metadata
        refs = call.call_metadata[CALL_PROMPT_REFS_KEY]
        assert refs["agent_description"] == refs["agent_prompt"]
        assert refs["dynamic_prompt"] == refs["system_prompt"]
        assert (
            resolve_call_metadata_prompt(
                call.call_metadata, "agent_description", test_execution=execution
            )
            == agent_prompt
        )
        assert (
            resolve_call_metadata_prompt(
                call.call_metadata, "agent_prompt", test_execution=execution
            )
            == agent_prompt
        )
        assert (
            resolve_call_metadata_prompt(
                call.call_metadata, "base_prompt", test_execution=execution
            )
            == base_prompt
        )
        assert (
            resolve_call_metadata_prompt(
                call.call_metadata, "dynamic_prompt", test_execution=execution
            )
            == dynamic_prompts[idx]
        )
        assert (
            resolve_call_metadata_prompt(
                call.call_metadata, "system_prompt", test_execution=execution
            )
            == dynamic_prompts[idx]
        )


def test_deduplicate_call_metadata_prompts_preserves_inline_keys_for_small_runs():
    execution = SimpleNamespace(execution_metadata={"harness_job_id": "job-small"})
    calls = [
        _make_call(
            base_prompt="Short base prompt",
            agent_description="Short agent prompt",
            dynamic_prompt="Short dynamic prompt",
        )
        for _ in range(CALL_METADATA_PROMPT_DEDUP_MIN_CALLS - 1)
    ]

    changed = deduplicate_call_metadata_prompts(execution, calls)

    assert changed is False
    assert EXECUTION_PROMPT_STORE_KEY not in execution.execution_metadata
    for call in calls:
        assert CALL_PROMPT_REFS_KEY not in call.call_metadata
        assert call.call_metadata["agent_prompt"] == "Short agent prompt"
        assert call.call_metadata["system_prompt"] == "Short dynamic prompt"


def test_resolve_call_metadata_prompt_prefers_inline_values_for_legacy_and_overrides():
    legacy_meta = {
        "agent_description": "Legacy inline agent prompt",
        "base_prompt": "Legacy base prompt",
    }
    assert (
        resolve_call_metadata_prompt(legacy_meta, "agent_description")
        == "Legacy inline agent prompt"
    )
    assert (
        resolve_call_metadata_prompt(
            legacy_meta, "dynamic_prompt", default="fallback-value"
        )
        == "fallback-value"
    )

    exec_meta = {EXECUTION_PROMPT_STORE_KEY: {"abc123": "Shared prompt"}}
    override_meta = {
        "agent_description": "Per-call override prompt",
        CALL_PROMPT_REFS_KEY: {"agent_description": "abc123", "base_prompt": "abc123"},
    }
    assert (
        resolve_call_metadata_prompt(
            override_meta, "agent_description", execution_metadata=exec_meta
        )
        == "Per-call override prompt"
    )
    assert (
        resolve_call_metadata_prompt(
            override_meta, "base_prompt", execution_metadata=exec_meta
        )
        == "Shared prompt"
    )


def test_deduplicate_call_metadata_prompts_merges_across_paginated_batches():
    execution = SimpleNamespace(execution_metadata={})
    page_one = [
        _make_call(
            base_prompt="Shared base prompt",
            agent_description="Shared agent prompt",
            dynamic_prompt="Page one scenario prompt",
        )
        for _ in range(5)
    ]
    page_two = [
        _make_call(
            base_prompt="Shared base prompt",
            agent_description="Shared agent prompt",
            dynamic_prompt="Page two scenario prompt",
        )
        for _ in range(5)
    ]

    assert (
        deduplicate_call_metadata_prompts(
            execution,
            page_one,
            total_expected_calls=CALL_METADATA_PROMPT_DEDUP_MIN_CALLS,
        )
        is True
    )
    assert (
        deduplicate_call_metadata_prompts(
            execution,
            page_two,
            total_expected_calls=CALL_METADATA_PROMPT_DEDUP_MIN_CALLS,
        )
        is True
    )
    # 1 base + 1 agent + 2 distinct dynamic prompts = 4 entries preserved across pages.
    assert len(execution.execution_metadata[EXECUTION_PROMPT_STORE_KEY]) == 4
    assert (
        resolve_call_metadata_prompt(
            page_one[0].call_metadata, "dynamic_prompt", test_execution=execution
        )
        == "Page one scenario prompt"
    )
    assert (
        resolve_call_metadata_prompt(
            page_two[0].call_metadata, "dynamic_prompt", test_execution=execution
        )
        == "Page two scenario prompt"
    )


def test_preallocated_call_metadata_keys_preserves_prompt_refs():
    ingestion_path = (
        Path(__file__).resolve().parents[1] / "services" / "alk_simulate_ingestion.py"
    )
    tree = ast.parse(ingestion_path.read_text(encoding="utf-8"))
    preallocated_values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "PREALLOCATED_CALL_METADATA_KEYS"
                    and isinstance(node.value, ast.Tuple)
                ):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            preallocated_values.add(elt.value)
                        elif isinstance(elt, ast.Name):
                            preallocated_values.add(elt.id)
    assert (
        "CALL_PROMPT_REFS_KEY" in preallocated_values
        or CALL_PROMPT_REFS_KEY in preallocated_values
    )
