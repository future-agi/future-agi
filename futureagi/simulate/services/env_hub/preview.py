"""Allowlisted task-card preview and withheld-summary contracts and strict validators."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Literal, TypedDict

from simulate.models.env_hub import EnvHubAnswerExposure

MAX_PREVIEW_TASKS = 100
MAX_PREVIEW_BYTES = 256 * 1024
MAX_INSTRUCTION_CHARS = 8000


class PreviewSplit(StrEnum):
    TRAIN = "train"


class WithheldKind(StrEnum):
    HELD_OUT_TASKS = "held-out tasks"
    VERIFIER_CODE = "verifier code"
    REFERENCE_SOLUTIONS = "reference solutions"


TASK_CARD_KEYS = frozenset(
    {"id", "title", "split", "instruction", "category", "modalities", "tools"}
)
PREVIEW_KEYS = frozenset({"tasks"})
WITHHELD_SUMMARY_KEYS = frozenset({"test_tasks", "kinds", "answer_exposure"})
CANONICAL_WITHHELD_KIND_ORDER: tuple[str, ...] = tuple(
    kind.value for kind in WithheldKind
)
ALLOWED_WITHHELD_KINDS = frozenset(CANONICAL_WITHHELD_KIND_ORDER)
ALLOWED_ANSWER_EXPOSURES = frozenset(EnvHubAnswerExposure.values)


class PreviewValidationError(ValueError):
    """Raised when a preview payload, task card, or withheld summary violates the public shape."""


class TaskCard(TypedDict):
    id: str
    title: str
    split: Literal["train"]
    instruction: str
    category: str
    modalities: list[str]
    tools: list[str]


class EnvPreview(TypedDict):
    tasks: list[TaskCard]


class WithheldSummary(TypedDict):
    test_tasks: int
    kinds: list[str]
    answer_exposure: Literal["withheld", "public_upstream"]


def preview_json_bytes(preview: Mapping[str, object]) -> int:
    """Return the compact UTF-8 JSON byte size of a preview document."""
    encoded = json.dumps(preview, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return len(encoded)


def _require_exact_keys(
    payload: Mapping[str, object],
    allowed_keys: frozenset[str],
    *,
    label: str,
) -> None:
    keys = set(payload.keys())
    unknown_keys = sorted(str(key) for key in keys - allowed_keys)
    if unknown_keys:
        raise PreviewValidationError(
            f"{label} contains disallowed keys: {', '.join(unknown_keys)}"
        )
    missing_keys = sorted(allowed_keys - keys)
    if missing_keys:
        raise PreviewValidationError(
            f"{label} is missing required keys: {', '.join(missing_keys)}"
        )


def _validate_string_list(value: object, *, field_name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PreviewValidationError(f"{field_name} must be a list of strings")
    return list(value)


def validate_task_card(raw_card: Mapping[str, object]) -> TaskCard:
    """Validate and copy a single train-split TaskCard against the closed allowlist."""
    if not isinstance(raw_card, Mapping):
        raise PreviewValidationError("task card must be an object")

    _require_exact_keys(raw_card, TASK_CARD_KEYS, label="task card")

    task_id = raw_card["id"]
    if not isinstance(task_id, str) or not task_id.strip():
        raise PreviewValidationError("task card id must be a non-empty string")

    title = raw_card["title"]
    if not isinstance(title, str):
        raise PreviewValidationError("task card title must be a string")

    split = raw_card["split"]
    if split != PreviewSplit.TRAIN.value:
        raise PreviewValidationError("task card split must be 'train'")

    instruction = raw_card["instruction"]
    if not isinstance(instruction, str):
        raise PreviewValidationError("task card instruction must be a string")
    if len(instruction) > MAX_INSTRUCTION_CHARS:
        raise PreviewValidationError(
            f"task card instruction exceeds {MAX_INSTRUCTION_CHARS} characters"
        )

    category = raw_card["category"]
    if not isinstance(category, str):
        raise PreviewValidationError("task card category must be a string")

    modalities = _validate_string_list(
        raw_card["modalities"], field_name="task card modalities"
    )
    tools = _validate_string_list(raw_card["tools"], field_name="task card tools")

    return TaskCard(
        id=task_id,
        title=title,
        split="train",
        instruction=instruction,
        category=category,
        modalities=modalities,
        tools=tools,
    )


def validate_preview(raw_preview: Mapping[str, object]) -> EnvPreview:
    """Validate a public EnvPreview: train split only, <= 100 tasks, <= 256 KiB UTF-8 JSON."""
    if not isinstance(raw_preview, Mapping):
        raise PreviewValidationError("preview must be an object")

    # The ALK certifier adds a count-only `withheld` summary (G-3: never task content); check it, drop it.
    if "withheld" in raw_preview:
        raw_withheld = raw_preview["withheld"]
        if not isinstance(raw_withheld, Mapping):
            raise PreviewValidationError("preview withheld must be an object")
        validate_withheld_summary(raw_withheld)
        raw_preview = {
            key: value for key, value in raw_preview.items() if key != "withheld"
        }
    _require_exact_keys(raw_preview, PREVIEW_KEYS, label="preview")

    raw_tasks = raw_preview["tasks"]
    if not isinstance(raw_tasks, list):
        raise PreviewValidationError("preview tasks must be a list")
    if len(raw_tasks) > MAX_PREVIEW_TASKS:
        raise PreviewValidationError(
            f"preview contains {len(raw_tasks)} tasks; maximum is {MAX_PREVIEW_TASKS}"
        )

    validated_tasks = [validate_task_card(raw_card) for raw_card in raw_tasks]
    validated = EnvPreview(tasks=validated_tasks)

    byte_size = preview_json_bytes(validated)
    if byte_size > MAX_PREVIEW_BYTES:
        raise PreviewValidationError(
            f"preview is {byte_size} bytes; maximum is {MAX_PREVIEW_BYTES} bytes (256 KiB)"
        )

    return validated


def validate_withheld_summary(raw_summary: Mapping[str, object]) -> WithheldSummary:
    """Validate a WithheldSummary against closed keys, non-negative counts, and allowed kinds."""
    if not isinstance(raw_summary, Mapping):
        raise PreviewValidationError("withheld summary must be an object")

    _require_exact_keys(raw_summary, WITHHELD_SUMMARY_KEYS, label="withheld summary")

    test_tasks = raw_summary["test_tasks"]
    if (
        isinstance(test_tasks, bool)
        or not isinstance(test_tasks, int)
        or test_tasks < 0
    ):
        raise PreviewValidationError(
            "withheld test_tasks must be a non-negative integer"
        )

    raw_kinds = raw_summary["kinds"]
    if not isinstance(raw_kinds, list) or not all(
        isinstance(kind, str) for kind in raw_kinds
    ):
        raise PreviewValidationError("withheld kinds must be a list of strings")

    invalid_kinds = [kind for kind in raw_kinds if kind not in ALLOWED_WITHHELD_KINDS]
    if invalid_kinds:
        raise PreviewValidationError("withheld kinds contains disallowed values")

    unique_kinds = set(raw_kinds)
    ordered_kinds = [
        kind for kind in CANONICAL_WITHHELD_KIND_ORDER if kind in unique_kinds
    ]

    answer_exposure = raw_summary["answer_exposure"]
    if (
        not isinstance(answer_exposure, str)
        or answer_exposure not in ALLOWED_ANSWER_EXPOSURES
    ):
        raise PreviewValidationError(
            "withheld answer_exposure must be 'withheld' or 'public_upstream'"
        )

    typed_exposure: Literal["withheld", "public_upstream"] = (
        "withheld"
        if answer_exposure == EnvHubAnswerExposure.WITHHELD.value
        else "public_upstream"
    )
    return WithheldSummary(
        test_tasks=test_tasks,
        kinds=ordered_kinds,
        answer_exposure=typed_exposure,
    )


def build_preview(raw_tasks: Iterable[Mapping[str, object]]) -> EnvPreview:
    """Build a bounded, strictly validated EnvPreview from raw task dicts using an allowlist."""
    cards: list[TaskCard] = []
    for raw_task in raw_tasks:
        if not isinstance(raw_task, Mapping):
            raise PreviewValidationError("each task input must be an object")
        if raw_task.get("split") != PreviewSplit.TRAIN.value:
            continue
        if len(cards) >= MAX_PREVIEW_TASKS:
            break
        projected = {key: raw_task[key] for key in TASK_CARD_KEYS if key in raw_task}
        card = validate_task_card(projected)
        candidate = EnvPreview(tasks=[*cards, card])
        if preview_json_bytes(candidate) > MAX_PREVIEW_BYTES:
            break
        cards.append(card)
    return validate_preview({"tasks": cards})


def build_withheld_summary(
    *,
    test_tasks: int,
    kinds: Iterable[str],
    answer_exposure: str,
) -> WithheldSummary:
    """Construct and validate a WithheldSummary."""
    return validate_withheld_summary(
        {
            "test_tasks": test_tasks,
            "kinds": list(kinds),
            "answer_exposure": answer_exposure,
        }
    )


__all__ = [
    "ALLOWED_ANSWER_EXPOSURES",
    "ALLOWED_WITHHELD_KINDS",
    "CANONICAL_WITHHELD_KIND_ORDER",
    "EnvPreview",
    "MAX_INSTRUCTION_CHARS",
    "MAX_PREVIEW_BYTES",
    "MAX_PREVIEW_TASKS",
    "PREVIEW_KEYS",
    "PreviewSplit",
    "PreviewValidationError",
    "TASK_CARD_KEYS",
    "TaskCard",
    "WITHHELD_SUMMARY_KEYS",
    "WithheldKind",
    "WithheldSummary",
    "build_preview",
    "build_withheld_summary",
    "preview_json_bytes",
    "validate_preview",
    "validate_task_card",
    "validate_withheld_summary",
]
