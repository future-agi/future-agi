"""Field-by-field merging for colliding guardrail check entries.

When a stored organization config or global policy names one guardrail check
more than once (under its catalog name and an alias, or repeated in a list),
these helpers combine the colliding entries into one entry that is at least as
strict as every enabled entry on each field whose stricter direction is defined
in the gateway.

When any field without a defined stricter direction (or any identity, endpoint,
or credential field) differs across colliding entries, the whole config of the
strongest-action entry is kept unchanged and the differing field names are
reported so an operator can resolve them without mixing credentials or targets.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from agentcc.guardrail_config_validation import (
    can_redact,
    canonical_check_name,
    gateway_check_action,
)

if TYPE_CHECKING:
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

# Strongest first, as the gateway ranks outcomes: block > redact > warn > log.
_ACTION_RANK = {"log": 0, "warn": 1, "redact": 2, "block": 3}
# The actions that let the request through.
_NON_BLOCKING_ACTIONS = ("log", "warn")
_SENSITIVITY_RANK = {"low": 0, "medium": 1, "high": 2}
_RANK_TO_SENSITIVITY = {0: "low", 1: "medium", 2: "high"}
_REMEDIATION_MODES = frozenset({"block", "mask", "redact", "hash"})
_FI_DEFAULT_PROVIDERS = frozenset({None, "", "futureagi"})
_EXTERNAL_PROVIDERS = frozenset(
    {
        "lakera",
        "azure_content_safety",
        "presidio",
        "llama_guard",
        "bedrock_guardrails",
        "hiddenlayer",
        "dynamoai",
        "enkrypt",
        "ibm_ai",
        "pangea",
        "zscaler",
        "crowdstrike",
        "aporia",
        "lasso",
        "grayswan",
    }
)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return val


def _positive_int(value: Any, default: int) -> int:
    num = _finite_number(value)
    if num is None or int(num) <= 0:
        return default
    return int(num)


def _nonneg_int(value: Any, default: int = 0) -> int:
    num = _finite_number(value)
    if num is None or int(num) < 0:
        return default
    return int(num)


def _effective_bool(value: Any, default: bool, *, accept_string: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if accept_string and isinstance(value, str):
        return value == "true"
    return default


def _string_list(value: Any, *, allow_csv: bool = False) -> list[str] | None:
    if value is None:
        return []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                return None
            s = item.strip() if allow_csv else item
            if s:
                out.append(s)
        return out
    if allow_csv and isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return None


def _dedupe_strings(items: list[str], *, case_insensitive: bool = False) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.lower() if case_insensitive else item
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _union_all_wins_empty(
    configs: list[dict[str, Any]],
    field: str,
    *,
    allow_csv: bool = False,
) -> tuple[bool, Any, bool]:
    """Union detect lists where absent/empty means 'all' (absent/empty wins).

    Returns ``(ok, value_or_none_to_omit, present_in_merged)``.
    """
    combined: list[str] = []
    for cfg in configs:
        if field not in cfg:
            return True, None, False
        parsed = _string_list(cfg.get(field), allow_csv=allow_csv)
        if parsed is None:
            return False, None, False
        if not parsed:
            return True, None, False
        combined.extend(parsed)
    return True, _dedupe_strings(combined), True


def _same_category_set(
    configs: list[dict[str, Any]], field: str
) -> tuple[bool, Any, bool]:
    """Merge a category list only when every entry enables the same set.

    Absent and empty both mean "all categories". Returns
    ``(ok, value_or_none_to_omit, present_in_merged)``; ``ok`` is False when
    the entries enable different sets or a value cannot be parsed.
    """
    sets: list[frozenset[str] | None] = []
    first_list: list[str] | None = None
    for cfg in configs:
        parsed = _string_list(cfg.get(field)) if field in cfg else []
        if parsed is None:
            return False, None, False
        if parsed:
            sets.append(frozenset(parsed))
            if first_list is None:
                first_list = _dedupe_strings(parsed)
        else:
            sets.append(None)
    if any(s != sets[0] for s in sets[1:]):
        return False, None, False
    if first_list is None:
        return True, None, False
    return True, first_list, True


def _union_list(
    configs: list[dict[str, Any]],
    field: str,
    *,
    case_insensitive: bool = False,
    allow_csv: bool = False,
) -> tuple[bool, Any, bool]:
    """Union detect/deny lists where empty means match nothing."""
    any_present = any(field in cfg for cfg in configs)
    if not any_present:
        return True, None, False
    combined: list[str] = []
    for cfg in configs:
        if field not in cfg:
            continue
        parsed = _string_list(cfg.get(field), allow_csv=allow_csv)
        if parsed is None:
            return False, None, False
        combined.extend(parsed)
    return True, _dedupe_strings(combined, case_insensitive=case_insensitive), True


def _intersect_allow_list(
    configs: list[dict[str, Any]],
    field: str,
    *,
    case_insensitive: bool = False,
    allow_csv: bool = False,
    allow_empty_intersection: bool = False,
) -> tuple[bool, Any, bool]:
    """Intersect allow lists where absent/empty means no restriction (weakest).

    A non-empty list beats an empty/absent one. When two or more non-empty
    lists are disjoint, ``allow_empty_intersection=True`` keeps ``[]`` (only
    for checks whose gateway runtime fails closed on an empty allowlist);
    otherwise an empty intersection returns unmerged so the strongest entry's
    enforced allowlist is preserved and the conflict is reported.
    """
    non_empty: list[list[str]] = []
    any_present = any(field in cfg for cfg in configs)
    for cfg in configs:
        if field not in cfg:
            continue
        parsed = _string_list(cfg.get(field), allow_csv=allow_csv)
        if parsed is None:
            return False, None, False
        if parsed:
            non_empty.append(parsed)
    if not non_empty:
        return True, [] if any_present else None, any_present
    if len(non_empty) == 1:
        return (
            True,
            _dedupe_strings(non_empty[0], case_insensitive=case_insensitive),
            True,
        )
    other_sets = [
        {item.lower() if case_insensitive else item for item in lst}
        for lst in non_empty[1:]
    ]
    result = [
        item
        for item in _dedupe_strings(non_empty[0], case_insensitive=case_insensitive)
        if all(
            (item.lower() if case_insensitive else item) in other
            for other in other_sets
        )
    ]
    if not result and not allow_empty_intersection:
        return False, None, False
    return True, result, True


def _topic_entry_key(item: Any) -> tuple[str, tuple[str, ...]] | None:
    if isinstance(item, str):
        return ("", (item,))
    if not isinstance(item, dict):
        return None
    name = item.get("name", "")
    if not isinstance(name, str):
        return None
    keywords = item.get("keywords")
    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
        return None
    return (name, tuple(keywords))


def _merge_forbidden_topics(
    configs: list[dict[str, Any]],
) -> tuple[bool, Any, bool]:
    if not any("forbidden_topics" in cfg for cfg in configs):
        return True, None, False
    out: list[Any] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for cfg in configs:
        raw = cfg.get("forbidden_topics")
        if raw is None:
            continue
        if not isinstance(raw, list):
            return False, None, False
        for item in raw:
            key = _topic_entry_key(item)
            if key is None:
                return False, None, False
            if key not in seen:
                seen.add(key)
                out.append(copy.deepcopy(item))
    return True, out, True


def _merge_allowed_topics(
    configs: list[dict[str, Any]],
) -> tuple[bool, Any, bool]:
    any_present = any("allowed_topics" in cfg for cfg in configs)
    non_empty: list[list[Any]] = []
    for cfg in configs:
        if "allowed_topics" not in cfg:
            continue
        raw = cfg.get("allowed_topics")
        if raw is None:
            continue
        if not isinstance(raw, list):
            return False, None, False
        for item in raw:
            if _topic_entry_key(item) is None:
                return False, None, False
        if raw:
            non_empty.append(raw)
    if not non_empty:
        return True, [] if any_present else None, any_present
    if len(non_empty) == 1:
        return True, copy.deepcopy(non_empty[0]), True

    # String-shaped allowed_topics intersect directly.
    if all(isinstance(item, str) for lst in non_empty for item in lst):
        return _intersect_allow_list(configs, "allowed_topics")

    # Topic-object lists: if two entries share keywords under different names,
    # topic names have no defined stricter value and fall back to default.
    if not all(isinstance(item, dict) for lst in non_empty for item in lst):
        return False, None, False

    by_keywords: dict[tuple[str, ...], set[str]] = {}
    for lst in non_empty:
        for item in lst:
            kw_key = tuple(sorted(set(item["keywords"])))
            by_keywords.setdefault(kw_key, set()).add(item.get("name", ""))
    if any(len(names) > 1 for names in by_keywords.values()):
        return False, None, False

    other_sets = [{_topic_entry_key(item) for item in lst} for lst in non_empty[1:]]
    seen: set[tuple[str, tuple[str, ...]]] = set()
    result: list[Any] = []
    for item in non_empty[0]:
        key = _topic_entry_key(item)
        if key is not None and key not in seen and all(key in s for s in other_sets):
            seen.add(key)
            result.append(copy.deepcopy(item))
    if not result:
        return False, None, False
    return True, result, True


def _looks_for_formats(cfg: dict[str, Any]) -> bool:
    """Whether a pii-detection config looks for a type that international_formats is
    about. A list that is empty or missing means every type, and anything else than a
    list of texts none."""
    entities = cfg.get("entities")
    if entities is None or entities == []:
        return True
    return (
        isinstance(entities, list)
        and all(isinstance(item, str) for item in entities)
        and ("phone" in entities or "iban" in entities)
    )


def _merge_remediation(
    configs: list[dict[str, Any]],
) -> tuple[bool, Any, bool]:
    """Merge pii-detection remediation values.

    Any rewrite (mask, redact, hash) beats block; redact beats mask and hash;
    mask against hash has no defined stricter value and triggers fallback.
    """
    any_present = any("remediation" in cfg for cfg in configs)
    if not any_present:
        return True, None, False
    effective: list[str] = []
    for cfg in configs:
        raw = cfg.get("remediation")
        if raw is None or raw == "":
            effective.append("block")
        elif isinstance(raw, str) and raw.lower() in _REMEDIATION_MODES:
            effective.append(raw.lower())
        else:
            return False, None, False
    unique = set(effective)
    if "redact" in unique:
        return True, "redact", True
    if "mask" in unique and "hash" in unique:
        return False, None, False
    if "mask" in unique:
        return True, "mask", True
    if "hash" in unique:
        return True, "hash", True
    return True, "block", True


def _merge_eval_ids(
    configs: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    """Unite futureagi eval_ids / eval_id (with eval_id set to first)."""
    any_plural = any("eval_ids" in cfg for cfg in configs)
    any_scalar = any("eval_id" in cfg for cfg in configs)
    if not any_plural and not any_scalar:
        return True, {}
    combined: list[str] = []
    for cfg in configs:
        ids = cfg.get("eval_ids")
        if ids is not None:
            if not isinstance(ids, list):
                ids = [ids]
            for item in ids:
                if isinstance(item, bool) or not isinstance(item, (str, int)):
                    return False, {}
                s = str(item).strip()
                if s:
                    combined.append(s)
        elif cfg.get("eval_id") not in (None, ""):
            item = cfg.get("eval_id")
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                return False, {}
            s = str(item).strip()
            if s:
                combined.append(s)
    merged_ids = _dedupe_strings(combined)
    out: dict[str, Any] = {}
    if merged_ids:
        out["eval_ids"] = merged_ids
        out["eval_id"] = merged_ids[0]
    elif any_plural:
        out["eval_ids"] = []
    return True, out


def _merge_grayswan_policies(
    configs: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    any_plural = any("policy_ids" in cfg for cfg in configs)
    any_scalar = any("policy_id" in cfg for cfg in configs)
    if not any_plural and not any_scalar:
        return True, {}
    combined: list[str] = []
    for cfg in configs:
        if "policy_ids" in cfg:
            parsed = _string_list(cfg.get("policy_ids"))
            if parsed is None:
                return False, {}
            combined.extend(parsed)
        if cfg.get("policy_id") not in (None, ""):
            val = cfg.get("policy_id")
            if not isinstance(val, str):
                return False, {}
            combined.append(val)
    merged_ids = _dedupe_strings(combined)
    out: dict[str, Any] = {}
    if merged_ids:
        out["policy_ids"] = merged_ids
        if any_scalar:
            out["policy_id"] = merged_ids[0]
    elif any_plural:
        out["policy_ids"] = []
    return True, out


_ENKRYPT_DEFAULT_CHECKS = ("toxicity", "injection_attack")


def _merge_enkrypt_checks(
    configs: list[dict[str, Any]],
) -> tuple[bool, Any, bool]:
    """Unite Enkrypt AI checks, expanding omitted/empty lists to the gateway
    defaults (``toxicity``, ``injection_attack``) so defaults are not dropped."""
    if not any("checks" in cfg for cfg in configs):
        return True, None, False
    combined: list[str] = []
    for cfg in configs:
        raw = cfg.get("checks")
        if raw is None:
            combined.extend(_ENKRYPT_DEFAULT_CHECKS)
            continue
        parsed = _string_list(raw)
        if parsed is None:
            return False, None, False
        combined.extend(parsed if parsed else _ENKRYPT_DEFAULT_CHECKS)
    return True, _dedupe_strings(combined), True


def _check_family(canonical_name: str, configs: list[dict[str, Any]]) -> str:
    """Resolve the gateway check family for field-level merging."""
    providers = [cfg.get("provider") for cfg in configs]
    non_empty_providers = [p for p in providers if isinstance(p, str) and p]
    if canonical_name in (
        "pii-detection",
        "secret-detection",
        "prompt-injection",
        "content-moderation",
        "keyword-blocklist",
        "input-validation",
        "topic-restriction",
        "language-detection",
    ):
        return canonical_name
    if any(
        p in ("mcpsec", "mcp_sec", "mcp-security", "mcp_security")
        for p in non_empty_providers
    ) or canonical_name in ("mcpsec", "mcp-security", "mcp_security"):
        return "mcpsec"
    if any(
        p
        in (
            "toolperm",
            "tool_perm",
            "tool-permissions",
            "tool_permission",
            "tool_permissions",
        )
        for p in non_empty_providers
    ) or canonical_name in (
        "toolperm",
        "tool-permissions",
        "tool_permission",
        "tool_permissions",
    ):
        return "toolperm"
    if any(p == "webhook" for p in non_empty_providers) or canonical_name == "webhook":
        return "webhook"
    ext = {p for p in non_empty_providers if p in _EXTERNAL_PROVIDERS}
    if ext:
        if len(ext) == 1 and all((p in ext) for p in providers if p not in (None, "")):
            return f"external:{next(iter(ext))}"
        return "external:mixed"
    if canonical_name in ("futureagi-eval", "futureagi") or all(
        p in _FI_DEFAULT_PROVIDERS for p in providers
    ):
        if any(
            k in cfg
            for cfg in configs
            for k in ("eval_ids", "eval_id", "call_type", "base_url")
        ) or canonical_name in ("futureagi-eval", "futureagi"):
            return "futureagi"
    return "unknown"


def _normalize_identity_value(family: str, key: str, value: Any) -> Any:
    if family == "futureagi" and key == "provider" and value in _FI_DEFAULT_PROVIDERS:
        return "futureagi"
    if family == "toolperm" and key == "mode" and value in (None, ""):
        return "denylist"
    return value


def _differing_other_fields(
    family: str, configs: list[dict[str, Any]], handled: set[str]
) -> list[str]:
    all_keys = sorted({k for cfg in configs for k in cfg if k not in handled})
    differing: list[str] = []
    for key in all_keys:
        first = _normalize_identity_value(family, key, configs[0].get(key))
        for cfg in configs[1:]:
            val = _normalize_identity_value(family, key, cfg.get(key))
            if val != first:
                differing.append(key)
                break
    return differing


def merge_guardrail_configs(
    canonical_name: str, configs: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, list[str]]:
    """Merge ``configs`` field by field according to the gateway semantics.

    Returns ``(merged_config, unmerged_fields)``.
    When ``unmerged_fields`` is non-empty, ``merged_config`` is ``None`` and
    the caller should keep the strongest-action entry's whole config and report
    ``unmerged_fields`` in ``guardrail_conflicts``.
    """
    if not configs:
        return {}, []
    if len(configs) == 1:
        return copy.deepcopy(configs[0]), []

    family = _check_family(canonical_name, configs)
    merged: dict[str, Any] = {}
    handled: set[str] = set()
    unmerged: list[str] = []

    def _apply_min_pos_int(field: str, default: int) -> None:
        handled.add(field)
        if not any(field in cfg for cfg in configs):
            return
        vals = [_positive_int(cfg.get(field), default) for cfg in configs]
        merged[field] = min(vals)

    def _apply_min_float(field: str, default: float) -> None:
        handled.add(field)
        if not any(field in cfg for cfg in configs):
            return
        vals: list[float] = []
        for cfg in configs:
            if field not in cfg or cfg.get(field) is None:
                vals.append(default)
            else:
                num = _finite_number(cfg.get(field))
                if num is None:
                    unmerged.append(field)
                    return
                vals.append(num)
        merged[field] = min(vals)

    def _apply_min_int(field: str, default: int) -> None:
        handled.add(field)
        if not any(field in cfg for cfg in configs):
            return
        vals: list[int] = []
        for cfg in configs:
            if field not in cfg or cfg.get(field) is None:
                vals.append(default)
            else:
                num = _finite_number(cfg.get(field))
                if num is None:
                    unmerged.append(field)
                    return
                vals.append(int(num))
        merged[field] = min(vals)

    if family == "pii-detection":
        handled.update(
            {"entities", "max_entities", "remediation", "international_formats"}
        )
        if any(
            cfg.get("international_formats") is True and _looks_for_formats(cfg)
            for cfg in configs
        ):
            merged["international_formats"] = True
        ok, val, present = _union_all_wins_empty(configs, "entities")
        if not ok:
            unmerged.append("entities")
        elif present:
            merged["entities"] = val
        _apply_min_pos_int("max_entities", 1)
        ok, val, present = _merge_remediation(configs)
        if not ok:
            unmerged.append("remediation")
        elif present:
            merged["remediation"] = val

    elif family == "secret-detection":
        handled.update({"types", "max_secrets"})
        ok, val, present = _union_all_wins_empty(configs, "types")
        if not ok:
            unmerged.append("types")
        elif present:
            merged["types"] = val
        _apply_min_pos_int("max_secrets", 1)

    elif family == "prompt-injection":
        handled.update({"categories", "sensitivity"})
        ok, val, present = _union_all_wins_empty(configs, "categories")
        if not ok:
            unmerged.append("categories")
        elif present:
            merged["categories"] = val
        if any("sensitivity" in cfg for cfg in configs):
            ranks: list[int] = []
            for cfg in configs:
                raw = cfg.get("sensitivity")
                if raw is None or raw == "":
                    ranks.append(_SENSITIVITY_RANK["medium"])
                elif isinstance(raw, str) and raw.lower() in _SENSITIVITY_RANK:
                    ranks.append(_SENSITIVITY_RANK[raw.lower()])
                else:
                    ranks.append(_SENSITIVITY_RANK["medium"])
            merged["sensitivity"] = _RANK_TO_SENSITIVITY[max(ranks)]

    elif family == "content-moderation":
        # The gateway averages scores over the enabled categories, so adding
        # a category (or widening to "all") lowers the score for content that
        # matches the original one. Categories only merge when every entry
        # enables the same set; otherwise the strongest entry is kept whole.
        handled.update({"categories", "category_threshold"})
        ok, val, present = _same_category_set(configs, "categories")
        if not ok:
            unmerged.append("categories")
        elif present:
            merged["categories"] = val
        _apply_min_pos_int("category_threshold", 3)

    elif family == "keyword-blocklist":
        handled.update({"words", "whole_word", "max_matches"})
        ok, val, present = _union_list(configs, "words", case_insensitive=True)
        if not ok:
            unmerged.append("words")
        elif present:
            merged["words"] = val
        if any("whole_word" in cfg for cfg in configs):
            eff = [_effective_bool(cfg.get("whole_word"), False) for cfg in configs]
            merged["whole_word"] = all(eff)
        _apply_min_pos_int("max_matches", 1)

    elif family == "input-validation":
        handled.update(
            {
                "deny_patterns",
                "require_patterns",
                "max_message_length",
                "max_total_length",
                "min_message_length",
            }
        )
        for field in ("deny_patterns", "require_patterns"):
            ok, val, present = _union_list(configs, field)
            if not ok:
                unmerged.append(field)
            elif present:
                merged[field] = val
        for field in ("max_message_length", "max_total_length"):
            if any(field in cfg for cfg in configs):
                positives = [
                    _nonneg_int(cfg.get(field), 0)
                    for cfg in configs
                    if _nonneg_int(cfg.get(field), 0) > 0
                ]
                merged[field] = min(positives) if positives else 0
        if any("min_message_length" in cfg for cfg in configs):
            merged["min_message_length"] = max(
                _nonneg_int(cfg.get("min_message_length"), 0) for cfg in configs
            )
        min_len = merged.get("min_message_length", 0)
        for field in ("max_message_length", "max_total_length"):
            max_len = merged.get(field, 0)
            if max_len > 0 and min_len > max_len:
                unmerged.extend(["min_message_length", field])

    elif family == "topic-restriction":
        handled.update({"forbidden_topics", "allowed_topics"})
        ok, val, present = _merge_forbidden_topics(configs)
        if not ok:
            unmerged.append("forbidden_topics")
        elif present:
            merged["forbidden_topics"] = val
        ok, val, present = _merge_allowed_topics(configs)
        if not ok:
            unmerged.append("allowed_topics")
        elif present:
            merged["allowed_topics"] = val

    elif family == "language-detection":
        handled.add("allowed_scripts")
        ok, val, present = _intersect_allow_list(
            configs, "allowed_scripts", case_insensitive=True
        )
        if not ok:
            unmerged.append("allowed_scripts")
        elif present:
            merged["allowed_scripts"] = val

    elif family == "mcpsec":
        handled.update(
            {
                "blocked_tools",
                "custom_patterns",
                "allowed_servers",
                "validate_inputs",
                "validate_outputs",
                "max_calls_per_request",
            }
        )
        for field in ("blocked_tools", "custom_patterns"):
            ok, val, present = _union_list(configs, field, allow_csv=True)
            if not ok:
                unmerged.append(field)
            elif present:
                merged[field] = val
        ok, val, present = _intersect_allow_list(
            configs, "allowed_servers", allow_csv=True
        )
        if not ok:
            unmerged.append("allowed_servers")
        elif present:
            merged["allowed_servers"] = val
        for field in ("validate_inputs", "validate_outputs"):
            if any(field in cfg for cfg in configs):
                eff = [
                    _effective_bool(cfg.get(field), True, accept_string=True)
                    for cfg in configs
                ]
                merged[field] = any(eff)
        if any("max_calls_per_request" in cfg for cfg in configs):
            call_limits: list[int] = []
            for cfg in configs:
                if (
                    "max_calls_per_request" not in cfg
                    or cfg.get("max_calls_per_request") is None
                ):
                    call_limits.append(10)
                else:
                    num = _finite_number(cfg.get("max_calls_per_request"))
                    if num is not None and int(num) > 0:
                        call_limits.append(int(num))
            if call_limits:
                merged["max_calls_per_request"] = min(call_limits)
            else:
                merged["max_calls_per_request"] = configs[-1]["max_calls_per_request"]

    elif family == "toolperm":
        handled.update({"apply_to", "tools"})
        if any("apply_to" in cfg for cfg in configs):
            eff_apply = [
                (cfg.get("apply_to") or "both")
                if isinstance(cfg.get("apply_to"), str)
                else "both"
                for cfg in configs
            ]
            merged["apply_to"] = eff_apply[0] if len(set(eff_apply)) == 1 else "both"
        modes = [
            _normalize_identity_value(family, "mode", cfg.get("mode"))
            for cfg in configs
        ]
        if len(set(modes)) == 1:
            if modes[0] == "allowlist":
                ok, val, present = _intersect_allow_list(
                    configs,
                    "tools",
                    allow_csv=True,
                    allow_empty_intersection=True,
                )
            else:
                ok, val, present = _union_list(configs, "tools", allow_csv=True)
            if not ok:
                unmerged.append("tools")
            elif present:
                merged["tools"] = val

    elif family == "futureagi":
        handled.update({"eval_ids", "eval_id"})
        ok, vals = _merge_eval_ids(configs)
        if not ok:
            unmerged.append("eval_ids")
        else:
            merged.update(vals)

    elif family == "external:presidio":
        handled.update({"entities", "score_threshold"})
        ok, val, present = _union_all_wins_empty(configs, "entities")
        if not ok:
            unmerged.append("entities")
        elif present:
            merged["entities"] = val
        _apply_min_float("score_threshold", 0.5)

    elif family == "external:lakera":
        handled.add("categories")
        ok, val, present = _union_all_wins_empty(configs, "categories")
        if not ok:
            unmerged.append("categories")
        elif present:
            merged["categories"] = val

    elif family == "external:azure_content_safety":
        handled.update({"categories", "severity_threshold"})
        ok, val, present = _union_all_wins_empty(configs, "categories")
        if not ok:
            unmerged.append("categories")
        elif present:
            merged["categories"] = val
        _apply_min_int("severity_threshold", 2)

    elif family == "external:crowdstrike":
        handled.add("severity_threshold")
        _apply_min_int("severity_threshold", 3)

    elif family == "external:aporia":
        handled.add("policies")
        ok, val, present = _union_list(configs, "policies")
        if not ok:
            unmerged.append("policies")
        elif present:
            merged["policies"] = val

    elif family == "external:dynamoai":
        handled.add("policy_ids")
        ok, val, present = _union_list(configs, "policy_ids")
        if not ok:
            unmerged.append("policy_ids")
        elif present:
            merged["policy_ids"] = val

    elif family == "external:grayswan":
        handled.update({"policy_ids", "policy_id"})
        ok, vals = _merge_grayswan_policies(configs)
        if not ok:
            unmerged.append("policy_ids")
        else:
            merged.update(vals)

    elif family == "external:pangea":
        handled.add("services")
        ok, val, present = _union_list(configs, "services")
        if not ok:
            unmerged.append("services")
        elif present:
            merged["services"] = val

    elif family == "external:zscaler":
        handled.add("dlp_profiles")
        ok, val, present = _union_all_wins_empty(configs, "dlp_profiles")
        if not ok:
            unmerged.append("dlp_profiles")
        elif present:
            merged["dlp_profiles"] = val

    elif family == "external:enkrypt":
        handled.add("checks")
        ok, val, present = _merge_enkrypt_checks(configs)
        if not ok:
            unmerged.append("checks")
        elif present:
            merged["checks"] = val

    # Check every remaining (identity / undefined) field across all entries.
    other_diffs = _differing_other_fields(family, configs, handled)
    all_unmerged = sorted(set(unmerged) | set(other_diffs))
    if all_unmerged:
        return None, all_unmerged

    # Copy identical shared identity/other fields into the merged config.
    for key, val in configs[0].items():
        if key not in handled:
            merged[key] = copy.deepcopy(val)
    return merged, []


def _threshold_sort_key(
    entry: Any, default_threshold: float | None
) -> tuple[int, float]:
    """Compare cutoffs; in map shape (default_threshold=None), an explicit
    cutoff beats an omitted one so a missing cutoff on a static engine rule is
    not mistaken for 0."""
    raw = entry.get("confidence_threshold") if isinstance(entry, dict) else None
    num = _finite_number(raw)
    if num is not None:
        return (0, num)
    if default_threshold is None:
        return (1, 0.0)
    return (0, float(default_threshold))


def merge_colliding_entries(
    canonical_name: str,
    entries: list[dict[str, Any]],
    default_action: str,
    default_threshold: float | None,
) -> tuple[dict[str, Any], list[str]]:
    """Merge colliding wire-shaped entries for one check.

    Returns ``(merged_entry, unmerged_fields)``.
    """
    views = [
        _collision_view(entry, default_action, canonical_name) for entry in entries
    ]
    live = [i for i, view in enumerate(views) if view["enabled"]]
    pool = live or list(range(len(entries)))
    top = max(_ACTION_RANK[views[i]["action"]] for i in pool)
    candidates = [i for i in pool if _ACTION_RANK[views[i]["action"]] == top]
    best = min(
        candidates,
        key=lambda i: (_threshold_sort_key(entries[i], default_threshold), -i),
    )

    pool_entries = [entries[i] for i in pool]
    pool_configs = [
        dict(e.get("config") or {})
        if isinstance(e, dict) and isinstance(e.get("config"), dict)
        else {}
        for e in pool_entries
    ]
    merged_config, unmerged_fields = merge_guardrail_configs(
        canonical_name, pool_configs
    )

    source = entries[best]
    merged = copy.deepcopy(source) if isinstance(source, dict) else {}
    merged["enabled"] = bool(live)
    merged["action"] = views[best]["action"]

    if unmerged_fields:
        return merged, unmerged_fields

    # Field-by-field merge succeeded: also take the lowest effective confidence
    # threshold across all entries in the pool (preferring explicit over missing
    # when default_threshold is None).
    explicit_cutoffs = [
        num
        for e in pool_entries
        if isinstance(e, dict)
        and (num := _finite_number(e.get("confidence_threshold"))) is not None
    ]
    if default_threshold is not None:
        effective_cutoffs = [
            num
            if (num := _finite_number(e.get("confidence_threshold"))) is not None
            else float(default_threshold)
            for e in pool_entries
            if isinstance(e, dict)
        ]
        if effective_cutoffs:
            merged["confidence_threshold"] = min(effective_cutoffs)
    elif explicit_cutoffs:
        merged["confidence_threshold"] = min(explicit_cutoffs)

    if merged_config or any(
        isinstance(e, dict) and "config" in e for e in pool_entries
    ):
        merged["config"] = merged_config or {}
    return merged, []


def _collision_view(
    entry: Any, default_action: str, canonical_name: str | None = None
) -> dict[str, Any]:
    view = entry if isinstance(entry, dict) else {}
    enabled = view.get("enabled", True)
    action = view.get("action", default_action)
    return {
        "enabled": enabled if isinstance(enabled, bool) else True,
        "action": gateway_check_action(action, canonical_name),
    }


def collision_unmerged_fields_for_guardrails(
    guardrails: Any,
) -> dict[tuple[str, str], list[str]]:
    """Return ``{(section, canonical_name): sorted_differing_fields}`` for any
    colliding check in ``guardrails`` whose undefined/identity fields differ."""
    if not isinstance(guardrails, dict):
        return {}
    result: dict[tuple[str, str], list[str]] = {}
    for section in ("checks", "rules"):
        entries = guardrails.get(section)
        groups: dict[str, list[dict[str, Any]]] = {}
        default_action = "block"
        default_threshold: float | None = 0.8
        if isinstance(entries, dict):
            default_action = "log"
            default_threshold = None
            for name, cfg in entries.items():
                if not isinstance(name, str) or not name or not isinstance(cfg, dict):
                    continue
                canonical = canonical_check_name(name)
                groups.setdefault(canonical, []).append(cfg)
        elif isinstance(entries, list):
            for row in entries:
                if not isinstance(row, dict):
                    continue
                name = row.get("name")
                if not isinstance(name, str) or not name:
                    continue
                canonical = canonical_check_name(name)
                groups.setdefault(canonical, []).append(
                    {
                        "enabled": row.get("enabled", True),
                        "action": row.get("action", "block"),
                        "confidence_threshold": row.get("threshold", 0.8),
                        "config": dict(row.get("config") or {})
                        if isinstance(row.get("config"), dict)
                        else {},
                    }
                )
        else:
            continue

        for canonical, grouped_entries in groups.items():
            if len(grouped_entries) < 2:
                continue
            _, unmerged = merge_colliding_entries(
                canonical, grouped_entries, default_action, default_threshold
            )
            if unmerged:
                result[(section, canonical)] = unmerged
    return result


def merge_policy_checks_within_policy(
    checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse any colliding check entries stored within a single global policy.

    Preserves non-colliding checks and metadata fields while merging duplicate
    or aliased entries for the same canonical check using the field-by-field
    rules.
    """
    if not isinstance(checks, list) or len(checks) < 2:
        return list(checks) if isinstance(checks, list) else []

    order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    passthrough: list[tuple[int, Any]] = []
    for idx, check in enumerate(checks):
        if (
            not isinstance(check, dict)
            or not isinstance(check.get("name"), str)
            or not check.get("name")
        ):
            passthrough.append((idx, check))
            continue
        canonical = canonical_check_name(check["name"])
        if canonical not in grouped:
            order.append(canonical)
            grouped[canonical] = []
        grouped[canonical].append(check)

    if all(len(v) == 1 for v in grouped.values()):
        return list(checks)

    collapsed: list[dict[str, Any]] = []
    for canonical in order:
        group = grouped[canonical]
        if len(group) == 1:
            collapsed.append(group[0])
            continue
        wire_entries = [
            {
                "enabled": item.get("enabled", True),
                "action": item.get("action", "block"),
                "confidence_threshold": item.get("threshold", 0.8),
                "config": dict(item.get("config") or {})
                if isinstance(item.get("config"), dict)
                else {},
            }
            for item in group
        ]
        merged_wire, _ = merge_colliding_entries(canonical, wire_entries, "block", 0.8)
        base = copy.deepcopy(group[-1])
        base["name"] = canonical
        base["enabled"] = merged_wire["enabled"]
        base["action"] = merged_wire["action"]
        if "confidence_threshold" in merged_wire:
            base["threshold"] = merged_wire["confidence_threshold"]
        if "config" in merged_wire:
            base["config"] = merged_wire["config"]
        collapsed.append(base)

    for _, item in passthrough:
        collapsed.append(item)
    return collapsed


def enforce_policy_check_names(policies: Iterable[AgentccGuardrailPolicy]) -> set[str]:
    """Canonical names of every check the enforce-mode ``policies`` hold.

    A check turned off counts too: its enforce policy decides what it does.
    """
    names: set[str] = set()
    for policy in policies:
        if policy.mode == policy.MODE_MONITOR or not isinstance(policy.checks, list):
            continue
        for check in policy.checks:
            name = check.get("name") if isinstance(check, dict) else None
            if isinstance(name, str) and name:
                names.add(canonical_check_name(name))
    return names


def _observing_check(check: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``check`` that only logs or warns when it matches.

    On the checks that can rewrite a request, ``config.remediation`` rewrites
    it whatever the action is, so the copy has none.
    """
    action = check.get("action")
    observing = {
        **check,
        "action": action if action in _NON_BLOCKING_ACTIONS else "log",
    }
    config = check.get("config")
    if can_redact(check.get("name")) and isinstance(config, dict):
        observing["config"] = {
            key: value for key, value in config.items() if key != "remediation"
        }
    return observing


def global_policy_checks_to_merge(
    policy: AgentccGuardrailPolicy, checks: list[Any], enforce_names: set[str]
) -> list[Any]:
    """The ``checks`` of a global ``policy`` that take part in the org-wide merge.

    The gateway has no mode on an org-wide check and runs the action it is
    sent, so each check of a monitor policy is returned as a copy that only
    logs or warns and never rewrites the request. One that an enforce policy
    also holds, under any of its names (``enforce_names``), is left out, so a
    monitor policy never changes an enforced check, whatever the policies'
    priorities. The checks of an enforce policy are returned as they are.
    """
    if policy.mode != policy.MODE_MONITOR:
        return checks
    result: list[Any] = []
    for check in checks:
        if not isinstance(check, dict):
            result.append(check)
            continue
        name = check.get("name")
        if isinstance(name, str) and canonical_check_name(name) in enforce_names:
            continue
        result.append(_observing_check(check))
    return result


def drop_replaced_aliases(merged: dict[str, Any], checks: Iterable[Any]) -> None:
    """Remove from ``merged`` what a later policy's ``checks`` name differently.

    ``merged`` holds the checks of the earlier policies by their stored names. A
    catalog name and its aliases are one check on the gateway, which would merge
    the fields of both policies if both names were sent. An entry stored under
    the same name stays, for the caller to overwrite in its place.
    """
    names = {
        check["name"]
        for check in checks
        if isinstance(check, dict) and isinstance(check.get("name"), str)
    }
    replaced = {canonical_check_name(name) for name in names}
    for name in list(merged):
        if name not in names and canonical_check_name(name) in replaced:
            del merged[name]
