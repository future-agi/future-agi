"""The design a build proposes, read from an agent's contract, and the contract with a review's changes applied."""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Mapping
from typing import Any

KINDS = ("table", "tool", "rule", "use_case")
# The longest rule, use case or tool text a person may write.
MAX_RULE_CHARS = 2000

SETTINGS_SOURCE_KINDS = frozenset({"provider", "phone", "livekit"})


_COLUMN_WRAPPERS = frozenset({"fields", "columns", "properties"})
_KEY_METADATA = frozenset({"primary_key", "foreign_keys", "indexes"})
_TABLE_METADATA = _KEY_METADATA | {"key", "type", "description"}
_SCHEMA_TEXTS = frozenset({"type", "title"})
_SCHEMA_KEYWORDS = _TABLE_METADATA - {"type"} | {"additionalProperties"}


def _listed_columns(entries: list[object]) -> dict[str, object]:
    named = [one if isinstance(one, dict) else {"name": one} for one in entries]
    return {
        name: one.get("type")
        for one in named
        if isinstance(name := one.get("name"), str)
    }


def _schema_columns(table: dict[str, object]) -> dict[str, object] | None:
    wrapper, properties = "properties", table.get("properties")
    if not isinstance(properties, dict):
        wrapper, items = "items", table.get("items")
        properties = items.get("properties") if isinstance(items, dict) else None
    if not isinstance(properties, dict):
        return None
    typed = (
        wrapper == "items"
        or isinstance(table.get("required"), list)
        or all(isinstance(one, dict) for one in properties.values())
    )
    columns = {
        name
        for name, value in table.items()
        if not isinstance(value, (list, bool))
        and not (typed and name in _SCHEMA_TEXTS and not isinstance(value, dict))
    }
    return properties if columns <= _SCHEMA_KEYWORDS | {wrapper} else None


def declared_columns(table: object) -> dict[str, object]:
    if not isinstance(table, dict):
        return {}
    kind = table.get("type")
    items = table.get("items")
    properties = table.get("properties")
    if kind == "array" and isinstance(items, dict):
        columns = declared_columns({**items, "type": "object"})
        if "type" not in items and columns.get("type") == "object":
            columns = {name: one for name, one in columns.items() if name != "type"}
        return columns
    kinds = column_type(table).lower().split(" | ")
    if "object" in kinds and isinstance(properties, dict):
        return properties
    schema_columns = _schema_columns(table)
    if schema_columns is not None:
        return schema_columns
    others = set(table) - _TABLE_METADATA
    if kind in ("object", "array") and not others:
        return {}
    if kind in (None, "object") and len(others) == 1 and others <= _COLUMN_WRAPPERS:
        (wrapper,) = others
        inner = table[wrapper]
        if isinstance(inner, dict):
            return inner
        if isinstance(inner, list):
            return _listed_columns(inner)
    return {
        str(name): declaration
        for name, declaration in table.items()
        if name not in _KEY_METADATA or isinstance(declaration, str)
    }


def column_type(declaration: object) -> str:
    if isinstance(declaration, dict):
        kind = declaration.get("type")
        if isinstance(kind, list):
            return " | ".join(one for one in kind if isinstance(one, str))
        declaration = kind
    return declaration.strip() if isinstance(declaration, str) else ""


def _tool(spec: dict[str, Any], status: str, source: str) -> dict[str, Any]:
    from simulate.services.harness_tool_reach import tool_arguments

    inputs_from = spec.get("inputs_from")
    return {
        "id": str(spec.get("name") or ""),
        "name": str(spec.get("name") or ""),
        "description": str(spec.get("description") or ""),
        "args": [
            {"name": argument["name"], "type": argument["type"] or ""}
            for argument in tool_arguments(spec)
        ],
        "requires": _texts(spec.get("requires")),
        "inputs_from": (
            {str(arg): str(origin) for arg, origin in inputs_from.items()}
            if isinstance(inputs_from, dict)
            else {}
        ),
        "effects": str(spec.get("effects") or ""),
        "refuses": str(spec.get("refuses") or ""),
        "tables_read": _texts(spec.get("tables_read")),
        "tables_changed": _texts(spec.get("tables_changed")),
        "status": status,
        "source": source,
    }


def _texts(value: Any) -> list[str]:
    return (
        [str(one) for one in value if str(one).strip()]
        if isinstance(value, list)
        else []
    )


def numbered_items(texts: Any, prefix: str) -> list[tuple[str, str]]:
    return [
        (f"{prefix}-{index}", str(text))
        for index, text in enumerate(texts if isinstance(texts, list) else [], 1)
    ]


def _actors(contract: dict[str, Any]) -> list[dict[str, str]]:
    actors = contract.get("actors")
    return [
        {
            "id": str(one.get("id") or one["name"]),
            "name": str(one["name"]),
            "role": str(one.get("role") or ""),
        }
        for one in (actors if isinstance(actors, list) else [])
        if isinstance(one, dict) and one.get("name")
    ]


def unsupported_tools(contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    from simulate.services.harness_tool_reach import tool_status

    reaches: dict[str, list[str]] = {}
    for dependency in contract.get("dependencies") or []:
        if not isinstance(dependency, dict) or not dependency.get("name"):
            continue
        for tool in _texts(dependency.get("used_by")):
            reaches.setdefault(tool, []).append(str(dependency["name"]))
    return [
        {"tool": row["tool"], "reaches": reaches.get(row["tool"], [])}
        for row in tool_status(dict(contract))
        if row["status"] == "unsupported"
    ]


def require_use_case_kept(remaining: int) -> None:
    """Refuse `design_keep_one_use_case` (422) when an edit would leave no use case to test."""
    from simulate.services.hosted_harness import HostedHarnessError

    if remaining < 1:
        raise HostedHarnessError(
            "design_keep_one_use_case",
            "Keep at least one use case, or there is nothing to test",
            status_code=422,
        )


def _mentions(text: str, name: str) -> bool:
    return (
        bool(name)
        and re.search(rf"\b{re.escape(name)}\b", text or "", re.I) is not None
    )


def normalize_untestable_rule(
    raw: Any,
    rules_by_id: Mapping[str, Mapping[str, Any]],
    rules_by_text: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        matched = rules_by_text.get(text.casefold())
        return {
            "id": str(matched["id"]) if matched else "",
            "text": str(matched["text"]) if matched else text,
            "reason": "Cannot be tested automatically",
        }
    if not isinstance(raw, Mapping):
        return None
    rule_id = str(raw.get("id") or raw.get("rule_id") or "").strip()
    text = str(raw.get("text") or raw.get("rule") or "").strip()
    if not text and rule_id and rule_id in rules_by_id:
        text = str(rules_by_id[rule_id]["text"])
    if not text:
        return None
    if not rule_id or rule_id not in rules_by_id:
        matched = rules_by_text.get(text.casefold())
        if matched:
            rule_id = str(matched["id"])
    reason = (
        str(raw.get("reason") or raw.get("untestable_reason") or "").strip()
        or "Cannot be tested automatically"
    )
    return {"id": rule_id, "text": text, "reason": reason}


def merge_untestable_rules(
    entries: Iterable[Mapping[str, Any]],
    *,
    rules_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    rules_by_text: Mapping[str, Mapping[str, Any]] | None = None,
    include_removed: bool = False,
) -> list[dict[str, Any]]:
    """Deduplicate untestable-rule entries by (id, casefolded text) and merge distinct reasons."""
    by_id = rules_by_id or {}
    by_text = rules_by_text or {}
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries:
        rule_id = str(entry.get("id") or entry.get("rule_id") or "").strip()
        text = str(entry.get("text") or entry.get("rule") or "")
        matched = by_id.get(rule_id) or by_text.get(text.strip().casefold())
        effective_id = str(matched["id"]) if matched else rule_id
        effective_text = str(matched["text"]) if matched else text
        reason = (
            str(entry.get("reason") or "").strip() or "Cannot be tested automatically"
        )
        key = (effective_id, effective_text.strip().casefold())
        existing = merged.get(key)
        if existing is None:
            record: dict[str, Any] = {
                "id": effective_id,
                "text": effective_text,
                "reason": reason,
            }
            if include_removed:
                record["removed"] = bool(matched and matched.get("removed"))
            merged[key] = record
            continue
        reasons = [
            part.strip() for part in existing["reason"].split(";") if part.strip()
        ]
        for part in reason.split(";"):
            cleaned = part.strip()
            if cleaned and cleaned not in reasons:
                reasons.append(cleaned)
        existing["reason"] = "; ".join(reasons)
    return list(merged.values())


def detect_untestable_rules(
    rules: list[dict[str, Any]],
    unsupported: list[dict[str, Any]],
    *,
    removed_tools: set[str] | None = None,
    removed_tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Identify rules that cannot be tested automatically (referencing
    unsupported/removed tools or removed tables)."""
    collected: list[dict[str, Any]] = []

    unsupported_names = [
        str(one["tool"])
        for one in unsupported
        if isinstance(one, Mapping) and one.get("tool")
    ]
    removed_tool_set = removed_tools or set()
    removed_table_set = removed_tables or set()

    for rule in rules:
        rule_id = str(rule.get("id") or "")
        text = str(rule.get("text") or "")
        if not text.strip():
            continue
        for tool in unsupported_names:
            if any(_mentions(text, alias) for alias in (tool, tool.replace("_", " "))):
                reason = (
                    f"References removed tool {tool}"
                    if tool in removed_tool_set
                    else f"References unsupported tool {tool}"
                )
                collected.append({"id": rule_id, "text": text, "reason": reason})
        for tool in sorted(removed_tool_set):
            if tool in unsupported_names:
                continue
            if any(_mentions(text, alias) for alias in (tool, tool.replace("_", " "))):
                collected.append(
                    {
                        "id": rule_id,
                        "text": text,
                        "reason": f"References removed tool {tool}",
                    }
                )
        for table in sorted(removed_table_set):
            if any(
                _mentions(text, alias) for alias in (table, table.replace("_", " "))
            ):
                collected.append(
                    {
                        "id": rule_id,
                        "text": text,
                        "reason": f"References removed table {table}",
                    }
                )

    return merge_untestable_rules(collected)


def build_proposal(
    contract: dict[str, Any],
    scenario_count: int,
    source_kind: str | None = None,
) -> dict[str, Any]:
    from simulate.services.harness_tool_reach import tool_status

    tool_source = (
        "agent_settings" if source_kind in SETTINGS_SOURCE_KINDS else "agent_code"
    )
    schema = contract.get("data_schema") or {}
    statuses = {row["tool"]: row["status"] for row in tool_status(contract)}
    unsupported = unsupported_tools(contract)
    rules = [
        {"id": item_id, "text": text, "source": "agent_prompt"}
        for item_id, text in numbered_items(contract.get("hard_constraints"), "rule")
        if text.strip()
    ]
    return {
        "scenario_count": max(int(scenario_count or 0), 0),
        "brief": {
            "description": str(contract.get("one_liner") or ""),
            "channel": "voice" if contract.get("modality") == "voice" else "chat",
        },
        "actors": _actors(contract),
        "unsupported": unsupported,
        "tables": [
            {
                "id": str(name),
                "name": str(name),
                "columns": sorted(declared_columns(body)),
                "source": "agent_reading",
            }
            for name, body in (schema.items() if isinstance(schema, dict) else [])
        ],
        "tools": [
            _tool(spec, statuses.get(str(spec["name"]), "unknown"), tool_source)
            for spec in contract.get("tools") or []
            if isinstance(spec, dict) and spec.get("name")
        ],
        "rules": rules,
        "untestable_rules": detect_untestable_rules(rules, unsupported),
        "use_cases": [
            {"id": item_id, "text": text, "source": "agent_reading"}
            for item_id, text in numbered_items(
                contract.get("real_use_cases"), "use-case"
            )
            if text.strip()
        ],
    }


def _removed_texts(numbered: list[tuple[str, str]], removed: set[str]) -> set[str]:
    return {text for item_id, text in numbered if item_id in removed}


def _kept_details(details: Any, removed: set[str], reworded: dict[str, str]) -> Any:
    if not isinstance(details, list):
        return details
    kept = []
    for item in details:
        text = item.get("text") if isinstance(item, dict) else None
        if not isinstance(text, str):
            kept.append(item)
            continue
        if text in removed:
            continue
        kept.append({**item, "text": reworded[text]} if text in reworded else item)
    return kept


def _without(values: Any, removed: set[str]) -> Any:
    if not isinstance(values, list):
        return values
    return [one for one in values if not (isinstance(one, str) and one in removed)]


def _without_origins(inputs_from: Any, removed: set[str]) -> Any:
    if not isinstance(inputs_from, dict):
        return inputs_from
    return {
        arg: origin
        for arg, origin in inputs_from.items()
        if str(origin).split(".", 1)[0] not in removed
    }


def drop_tool_links(edited: dict[str, Any], tools: set[str]) -> None:
    """Drop the removed tools' entrypoints and their names from the dependencies that list them."""
    for field in ("tool_entrypoints", "tool_entrypoint_details"):
        if isinstance(edited.get(field), list):
            edited[field] = [
                entry
                for entry in edited[field]
                if not (isinstance(entry, dict) and entry.get("tool") in tools)
            ]
    if isinstance(edited.get("dependencies"), list):
        edited["dependencies"] = [
            (
                {**dependency, "used_by": _without(dependency["used_by"], tools)}
                if isinstance(dependency, dict)
                and isinstance(dependency.get("used_by"), list)
                and any(
                    isinstance(one, str) and one in tools
                    for one in dependency["used_by"]
                )
                else dependency
            )
            for dependency in edited["dependencies"]
        ]


def _drop_tools_and_tables(
    edited: dict[str, Any], tools: set[str], tables: set[str]
) -> None:
    edited["tools"] = [
        (
            {
                **tool,
                "tables_read": _without(tool.get("tables_read"), tables),
                "tables_changed": _without(tool.get("tables_changed"), tables),
                "requires": _without(tool.get("requires"), tools),
                "inputs_from": _without_origins(tool.get("inputs_from"), tools),
            }
            if isinstance(tool, dict)
            else tool
        )
        for tool in edited.get("tools") or []
        if not (isinstance(tool, dict) and tool.get("name") in tools)
    ]
    drop_tool_links(edited, tools)
    for field in ("data_schema", "data_schema_columns"):
        if isinstance(edited.get(field), dict):
            edited[field] = {
                name: body for name, body in edited[field].items() if name not in tables
            }


def _review_amendments(
    rules: list[tuple[str, str]],
    cases: list[tuple[str, str]],
    removed: dict[str, set[str]],
    rewording: dict[str, str],
    added_rules: list[tuple[str, str]] | None = None,
) -> list[str]:
    return [
        *(
            f"use case removed - {text}: removed in the design review"
            for item_id, text in cases
            if item_id in removed["use_case"]
        ),
        *(
            f"rule removed - {text}: removed in the design review"
            for item_id, text in rules
            if item_id in removed["rule"]
        ),
        *(
            f"rule reworded - {text}: reworded in the design review to: "
            f"{rewording[item_id]}"
            for item_id, text in rules
            if item_id in rewording and item_id not in removed["rule"]
        ),
        *(
            f"rule added - {rewording.get(item_id, text)}: added in the design review"
            for item_id, text in (added_rules or [])
            if item_id not in removed["rule"]
        ),
    ]


def apply_edits_to_contract(
    contract: dict[str, Any], edits: list[dict[str, Any]]
) -> dict[str, Any]:
    """The contract with every change of a review applied wherever it is named."""
    edited = copy.deepcopy(contract)
    rules = numbered_items(edited.get("hard_constraints"), "rule")
    cases = numbered_items(edited.get("real_use_cases"), "use-case")
    removed: dict[str, set[str]] = {kind: set() for kind in KINDS}
    rewording: dict[str, str] = {}
    added_rules: list[tuple[str, str]] = []
    seen_added: set[str] = set()
    for edit in edits:
        if edit["op"] == "remove":
            removed[edit["kind"]].add(str(edit.get("id")))
        elif edit["op"] == "edit" and edit["kind"] == "rule":
            rewording[str(edit.get("id"))] = edit["text"]
        elif edit["op"] == "add" and edit["kind"] == "rule":
            item_id = str(edit.get("id") or "")
            if item_id and item_id not in seen_added:
                seen_added.add(item_id)
                added_rules.append((item_id, edit["text"]))
    removed_rules = _removed_texts(rules, removed["rule"])
    reworded = {
        text: rewording[item_id]
        for item_id, text in rules
        if item_id in rewording and item_id not in removed["rule"]
    }
    edited["hard_constraints"] = [
        *(
            rewording.get(item_id, text)
            for item_id, text in rules
            if item_id not in removed["rule"]
        ),
        *(
            rewording.get(item_id, text)
            for item_id, text in added_rules
            if item_id not in removed["rule"]
        ),
    ]
    edited["hard_constraint_details"] = _kept_details(
        edited.get("hard_constraint_details"), removed_rules, reworded
    )
    edited["real_use_cases"] = [
        text for item_id, text in cases if item_id not in removed["use_case"]
    ]
    edited["real_use_case_details"] = _kept_details(
        edited.get("real_use_case_details"),
        _removed_texts(cases, removed["use_case"]),
        {},
    )
    _drop_tools_and_tables(edited, removed["tool"], removed["table"])
    changes = _review_amendments(rules, cases, removed, rewording, added_rules)
    if changes:
        held = edited.get("amendments")
        edited["amendments"] = [*(held if isinstance(held, list) else []), *changes]
    for field in ("hard_constraint_details", "real_use_case_details"):
        if edited[field] is None and field not in contract:
            del edited[field]
    return edited
