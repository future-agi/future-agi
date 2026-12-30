"""The full content of spans whose content was stored apart from their row.

For a while the collector could keep a span's messages in ``trajectory_items``
and only a preview in ``spans.input`` and ``spans.output``
(``payload_encoding = 'items_v1'``). TrajectDB has no such split, so the
migration joins them again: each side is the envelope's literal gaps with the
item contents in slot order, and must match the checksum the collector stored.
A side that cannot be rebuilt stops the run, since its preview would pass for
the content.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .adapters import ClickHouseSource, batches, sql_text

ITEMS_ENCODING = "items_v1"
_INLINE = frozenset({"", "inline", None})
_PROJECT_SCOPE, _PROJECT_PREFIX = "__project__", "p:"
_POINTERS = ("payload_encoding", "payload_envelope", "item_scope_id", "input_item_hashes", "output_item_hashes", "tool_def_hashes")
# Marks of an attribute the collector dropped because it equals the input or
# output, with the attribute's name; the second says that it was JSON.
_PROMOTED = (
    ("input", "__fi_promoted_input_key", "__fi_promoted_input_json", frozenset({"input.value", "span.input", "gen_ai.prompt", "gen_ai.input.messages"})),
    ("output", "__fi_promoted_output_key", "__fi_promoted_output_json", frozenset({"output.value", "span.output", "gen_ai.completion", "gen_ai.output.messages"})),
)


class ContentError(ValueError):
    """A span whose stored content cannot be rebuilt."""


def _refs(side: Mapping[str, Any], hashes: Sequence[str], tools: Sequence[str]) -> list[str]:
    gaps, slots = side.get("g"), side.get("r")
    if (
        not isinstance(gaps, list)
        or not isinstance(slots, str)
        or len(gaps) != len(slots) + 1
        or slots.count("m") != len(hashes)
        or slots.count("t") != len(tools)
        or set(slots) - set("mts")
        or ("s" in slots and not side.get("sh"))
    ):
        raise ContentError("its envelope does not fit its items")
    message, tool = iter(hashes), iter(tools)
    return [str(next(message) if s == "m" else next(tool) if s == "t" else side["sh"]) for s in slots]


def _scoped(ref: str, scope: str) -> tuple[str, str]:
    if ref.startswith(_PROJECT_PREFIX):
        return _PROJECT_SCOPE, ref[len(_PROJECT_PREFIX):]
    return scope, ref


def _sides(row: Mapping[str, Any]) -> dict[str, tuple[Mapping[str, Any], list[tuple[str, str]]]]:
    try:
        envelope = json.loads(row.get("payload_envelope") or "")
    except ValueError:
        raise ContentError("its envelope is not JSON") from None
    if not isinstance(envelope, dict) or envelope.get("v") != 2:
        raise ContentError("its envelope has an unknown version")
    scope, found = str(row.get("item_scope_id") or ""), {}
    for column, key, hashes, tools in (
        ("input", "in", row.get("input_item_hashes"), row.get("tool_def_hashes")),
        ("output", "out", row.get("output_item_hashes"), ()),
    ):
        side = envelope.get(key)
        if side is None:
            if hashes or tools:
                raise ContentError(f"its envelope has no {column}")
            continue
        found[column] = (side, [_scoped(ref, scope) for ref in _refs(side, list(hashes or ()), list(tools or ()))])
    return found


def _restore_promoted(row: dict[str, Any], pointer: bool) -> None:
    extra = row.get("attributes_extra")
    values = extra
    if isinstance(extra, str):
        if "__fi_promoted_" not in extra:
            return
        values = json.loads(extra)
    if not isinstance(values, Mapping):
        return
    values = dict(values)
    present = set(values) | set(row.get("attrs_string") or ())
    for column, key, is_json, names in _PROMOTED:
        name = values.get(key)
        if key not in values or not isinstance(name, str) or (not pointer and (name not in names or name in present)):
            continue  # A customer's own attribute that shares the name.
        del values[key]
        was_json = values.pop(is_json, False) is True
        if name in present:
            continue
        content = row.get(column) or ""
        values[name] = json.loads(content) if was_json else content
    row["attributes_extra"] = json.dumps(values, ensure_ascii=False)


def with_full_content(
    rows: Iterable[Mapping[str, Any]],
    fetch: Callable[[str, set[tuple[str, str]]], Mapping[tuple[str, str], str]],
) -> list[dict[str, Any]]:
    """``rows`` with their whole input and output, and no pointer to items.

    ``fetch(project, {(scope, hash)})`` gives the contents of items.
    """
    rows = [dict(row) for row in rows]
    pointers: list[tuple[dict[str, Any], dict[str, Any]]] = []
    wanted: dict[str, set[tuple[str, str]]] = {}
    for row in rows:
        encoding = row.get("payload_encoding")
        if encoding in _INLINE:
            if row.get("payload_envelope"):
                raise ContentError(f"span {row.get('id')} is inline and has an envelope")
            _restore_promoted(row, pointer=False)
            continue
        try:
            if encoding != ITEMS_ENCODING:
                raise ContentError(f"unknown payload encoding {encoding!r}")
            sides = _sides(row)
        except ContentError as exc:
            raise ContentError(f"span {row.get('id')}: {exc}") from None
        pointers.append((row, sides))
        for _, refs in sides.values():
            wanted.setdefault(str(row["project_id"]), set()).update(refs)
    items = {project: fetch(project, refs) for project, refs in wanted.items() if refs}
    for row, sides in pointers:
        contents = items.get(str(row["project_id"]), {})
        for column, (side, refs) in sides.items():
            if missing := [ref for ref in refs if ref not in contents]:
                raise ContentError(f"span {row.get('id')}: {len(missing)} items of its {column} are gone")
            text = side["g"][0] + "".join(contents[ref] + gap for ref, gap in zip(refs, side["g"][1:]))
            if hashlib.sha256(text.encode()).digest()[:16].hex() != side.get("x"):
                raise ContentError(f"span {row.get('id')}: its {column} does not match its checksum")
            row[column] = text
        _restore_promoted(row, pointer=True)
    for row in rows:
        for name in _POINTERS:
            row.pop(name, None)
    return rows


def item_reader(source: ClickHouseSource) -> Callable[[str, set[tuple[str, str]]], dict[tuple[str, str], str]]:
    def fetch(project: str, refs: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
        found: dict[tuple[str, str], str] = {}
        for part in batches(sorted(refs), 1000):
            scopes = ", ".join(sorted({sql_text(scope) for scope, _ in part}))
            hashes = ", ".join(sorted({sql_text(item) for _, item in part}))
            asked = set(part)
            for row in source.query(
                "SELECT scope_id, toString(item_hash) AS item_hash, content FROM trajectory_items FINAL"
                f" WHERE project_id = {sql_text(project)} AND scope_id IN ({scopes}) AND item_hash IN ({hashes})"
            ):
                key = (str(row["scope_id"]), str(row["item_hash"]).rstrip("\0"))
                if key in asked:
                    found[key] = row["content"]
        return found

    return fetch
