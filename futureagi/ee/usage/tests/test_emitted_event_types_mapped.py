"""Every usage event type this code emits must be mapped by the paired billing.yaml.

The usage consumer acknowledges and drops an event type it cannot map, and a
meter's watermark still moves forward, so an unmapped emit loses that usage for
good. billing.yaml ships only with the private cloud overlay, so the mapping
check runs wherever CI pairs that overlay with this repository. The scanner
check runs everywhere.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest
import yaml
from django.conf import settings as _settings

from ee.usage.schemas.event_types import BillingEventType, V2BillingEventType

FUTUREAGI_ROOT = Path(__file__).resolve().parents[3]

_ENUMS = {
    "BillingEventType": BillingEventType,
    "V2BillingEventType": V2BillingEventType,
}
_SKIPPED_DIRS = {"tests", "migrations", "node_modules", "__pycache__"}

# Tracking events that are emitted on purpose without a billing.yaml mapping.
# The consumer drops them and nothing is billed. Adding an event type here is a
# pricing decision; map anything that should be billed instead.
UNBILLED_TRACKING_EVENT_TYPES = {
    "annotation_creation": "model_hub/views/develop_annotations.py",
    "dataset_row_from_spans": "tracer/tasks/dataset.py",
}


def _billing_yaml_path() -> Path | None:
    candidates = (
        getattr(_settings, "BILLING_CONFIG_PATH", None),
        os.path.join(_settings.BASE_DIR, "billing.yaml"),
        FUTUREAGI_ROOT / "ee" / "cloud" / "billing.yaml",
    )
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return Path(candidate)
    return None


def _source_files():
    for path in FUTUREAGI_ROOT.rglob("*.py"):
        rel = path.relative_to(FUTUREAGI_ROOT)
        if rel.parts[:2] == ("ee", "cloud"):
            continue  # the overlay itself, not an emitter in this repository
        if _SKIPPED_DIRS & set(rel.parts) or any(
            part.startswith(".") for part in rel.parts
        ):
            continue
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        yield path, rel


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _emitted_event_types() -> dict[str, str]:
    """Event type -> first source location that names it.

    Counts every reference to a BillingEventType / V2BillingEventType member and
    every string literal passed as ``event_type`` to ``UsageEvent(...)``.
    """
    found: dict[str, str] = {}
    for path, rel in _source_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "EventType" not in text and "UsageEvent" not in text:
            continue
        for node in ast.walk(ast.parse(text, filename=str(rel))):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in _ENUMS
            ):
                member = _ENUMS[node.value.id].__members__.get(node.attr)
                if member is not None:
                    found.setdefault(member.value, f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Call) and _call_name(node.func) == "UsageEvent":
                for keyword in node.keywords:
                    if (
                        keyword.arg == "event_type"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                    ):
                        found.setdefault(keyword.value.value, f"{rel}:{node.lineno}")
    return found


def _mapped_event_types(raw: dict) -> set[str]:
    mapped = set((raw.get("api_call_types") or {}).keys())
    pricing_v2 = raw.get("pricing_v2") or {}
    mapped |= set((pricing_v2.get("v2_call_types") or {}).keys())
    return mapped


def test_scanner_finds_known_emitters():
    emitted = _emitted_event_types()

    assert emitted["voice_call"].startswith("ee/voice/")
    assert emitted["sandbox_vcpu_seconds"].startswith("simulate/services/")
    assert emitted["rl_environment_model_micros"].startswith("simulate/services/")
    for event_type, module in UNBILLED_TRACKING_EVENT_TYPES.items():
        assert emitted[event_type].startswith(module)


@pytest.mark.skipif(
    _billing_yaml_path() is None,
    reason="billing.yaml ships only with the private cloud overlay",
)
def test_every_emitted_usage_event_type_is_mapped_by_billing_yaml():
    raw = yaml.safe_load(_billing_yaml_path().read_text(encoding="utf-8"))
    mapped = _mapped_event_types(raw)
    unmapped = {
        event_type: where
        for event_type, where in sorted(_emitted_event_types().items())
        if event_type not in mapped and event_type not in UNBILLED_TRACKING_EVENT_TYPES
    }

    assert not unmapped, (
        "These event types are emitted but billing.yaml (api_call_types or "
        "pricing_v2.v2_call_types) does not map them, so the consumer drops "
        f"them: {unmapped}. Map them in the paired billing.yaml first."
    )
