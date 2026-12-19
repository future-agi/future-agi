"""Deduplication and resolution of repeated prompt strings on CallExecution metadata.

Large runs pre-create hundreds or thousands of ``CallExecution`` rows that share
the same ``agent_description`` / ``agent_prompt`` / ``base_prompt`` /
``dynamic_prompt`` / ``system_prompt`` strings. Storing those strings once on
``TestExecution.execution_metadata["shared_prompts"]`` keyed by content digest
and keeping compact ``prompt_refs`` on each ``CallExecution.call_metadata`` row
shrinks per-call JSONB size while remaining transparent to readers and fully
backward-compatible with legacy inline rows.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

EXECUTION_PROMPT_STORE_KEY = "shared_prompts"
CALL_PROMPT_REFS_KEY = "prompt_refs"
DEDUPLICATED_PROMPT_KEYS = (
    "base_prompt",
    "agent_description",
    "agent_prompt",
    "dynamic_prompt",
    "system_prompt",
)
# Runs at or above this call count store repeated prompt text once on
# TestExecution.execution_metadata["shared_prompts"] and keep compact content
# digest references in CallExecution.call_metadata["prompt_refs"].
CALL_METADATA_PROMPT_DEDUP_MIN_CALLS = 20


def _prompt_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def resolve_call_metadata_prompt(
    call_metadata: Mapping[str, Any] | None,
    key: str,
    *,
    execution_metadata: Mapping[str, Any] | None = None,
    test_execution: Any = None,
    default: Any = None,
) -> Any:
    """Read a prompt field from ``call_metadata``, resolving ``prompt_refs`` transparently.

    Inline values on ``call_metadata`` always win so legacy rows and explicit
    per-call overrides remain unaffected during rolling deploys.
    """
    if isinstance(call_metadata, Mapping):
        inline = call_metadata.get(key)
        if inline is not None:
            return inline
        refs = call_metadata.get(CALL_PROMPT_REFS_KEY)
        if isinstance(refs, Mapping):
            digest = refs.get(key)
            if isinstance(digest, str) and digest:
                exec_meta = (
                    execution_metadata
                    if execution_metadata is not None
                    else (
                        getattr(test_execution, "execution_metadata", None)
                        if test_execution is not None
                        else None
                    )
                )
                store = (
                    exec_meta.get(EXECUTION_PROMPT_STORE_KEY)
                    if isinstance(exec_meta, Mapping)
                    else None
                )
                if isinstance(store, Mapping) and digest in store:
                    return store[digest]
    return default


def deduplicate_call_metadata_prompts(
    test_execution: Any,
    calls: Sequence[Any],
    *,
    total_expected_calls: int | None = None,
) -> bool:
    """Deduplicate repeated prompt strings across pre-created calls into execution_metadata.

    Returns True if ``test_execution.execution_metadata`` was updated and should be saved.
    """
    effective_count = (
        total_expected_calls if total_expected_calls is not None else len(calls)
    )
    if effective_count < CALL_METADATA_PROMPT_DEDUP_MIN_CALLS or not calls:
        return False

    raw_exec_meta = getattr(test_execution, "execution_metadata", None)
    exec_meta = dict(raw_exec_meta) if isinstance(raw_exec_meta, Mapping) else {}
    raw_store = exec_meta.get(EXECUTION_PROMPT_STORE_KEY)
    prompt_store: dict[str, str] = (
        {str(k): str(v) for k, v in raw_store.items() if isinstance(v, str)}
        if isinstance(raw_store, Mapping)
        else {}
    )
    store_changed = False

    for call in calls:
        meta = getattr(call, "call_metadata", None)
        if not isinstance(meta, dict):
            continue
        raw_refs = meta.get(CALL_PROMPT_REFS_KEY)
        refs: dict[str, str] = (
            {str(k): str(v) for k, v in raw_refs.items() if isinstance(v, str)}
            if isinstance(raw_refs, Mapping)
            else {}
        )
        call_changed = False
        for key in DEDUPLICATED_PROMPT_KEYS:
            value = meta.get(key)
            if isinstance(value, str) and value:
                digest = _prompt_digest(value)
                if prompt_store.get(digest) != value:
                    prompt_store[digest] = value
                    store_changed = True
                refs[key] = digest
                meta.pop(key, None)
                call_changed = True
        if call_changed:
            meta[CALL_PROMPT_REFS_KEY] = refs
            call.call_metadata = meta

    if store_changed:
        exec_meta[EXECUTION_PROMPT_STORE_KEY] = prompt_store
        test_execution.execution_metadata = exec_meta
    return store_changed
