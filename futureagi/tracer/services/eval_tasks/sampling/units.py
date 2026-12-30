"""From the spans of a sampling window to units, strata and a selection.

Nothing here reads a database. The names of units and strata are stored with
saved cohorts and cell quotas, some of them written when ClickHouse computed
them, so ``number_text`` and ``json_array`` write values the way it did.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from tracer.services.eval_tasks.sampling.errors import (
    MAX_GROUP_VALUE_BYTES,
    MAX_UNIT_ID_BYTES,
    SamplingValueTooLarge,
    oversized_group_message,
    oversized_unit_message,
)
from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    HASH_SPACE,
    OVERFLOW_V1,
    cell_rule,
    prn_order_key,
    target_size,
    threshold,
)

NIL_UUID = "00000000-0000-0000-0000-000000000000"
_NO_ID = (None, "", NIL_UUID)
ROW_KIND = {"spans": "span", "traces": "trace", "sessions": "session"}

# -- text ------------------------------------------------------------------------------


def number_text(value: float) -> str:
    """The shortest text of a Float64: 42.0 is "42", 1e21 is "1e21"."""
    number = float(value)
    if number == 0:
        return "-0" if math.copysign(1, number) < 0 else "0"
    if not math.isfinite(number):
        return "nan" if math.isnan(number) else "inf" if number > 0 else "-inf"
    sign, digits, exponent = Decimal(repr(number)).normalize().as_tuple()
    text = "".join(map(str, digits))
    point = len(text) + int(exponent)
    if 0 < point <= 21:
        text = text.ljust(point, "0")
        text = f"{text[:point]}.{text[point:]}".rstrip(".")
    elif -6 < point <= 0:
        text = f"0.{'0' * -point}{text}"
    else:
        fraction = f".{text[1:]}" if len(text) > 1 else ""
        text = f"{text[0]}{fraction}e{point - 1}"
    return f"-{text}" if sign else text


_CONTROL = re.compile(r"\\u00([0-9a-f]{2})")


def json_array(*items: Any) -> str:
    """A JSON array with no spaces and every "/" escaped."""
    text = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    text = _CONTROL.sub(lambda found: f"\\u00{found[1].upper()}", text)
    text = text.replace("/", "\\/")
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


_FLOAT = re.compile(
    r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?|[+-]?(nan|inf|infinity)", re.IGNORECASE
)


def parsed_number(text: str) -> float | None:
    return float(text) if _FLOAT.fullmatch(text) else None


# -- attribute values --------------------------------------------------------------------


class Value(NamedTuple):
    """An attribute as text. A list, an object or a null is no scalar."""

    present: bool
    scalar: bool
    text: str


ABSENT = Value(False, True, "")


def _json_object(document: Any) -> Mapping[str, Any]:
    if not isinstance(document, str) or document in ("", "{}"):
        return {}
    try:
        found = json.loads(document)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _scalar_text(value: Any) -> str | None:
    """None for what is no scalar."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return number_text(value)
    return None


class Attributes:
    """The attributes a policy names, read from the columns of one span.

    ``stored`` holds the values the span has as typed attributes. Any other one
    (a list, an object, a null, a guarded name) is in ``extra``, the JSON of
    ``attributes_extra``. ``resource`` and ``metadata`` are JSON as well.
    """

    __slots__ = ("_documents", "_parsed", "_stored")

    def __init__(
        self, stored: Mapping[str, Any], extra: Any, resource: Any, metadata: Any
    ) -> None:
        self._stored = stored
        self._documents = {"span": extra, "resource": resource, "metadata": metadata}
        self._parsed: dict[str, Mapping[str, Any]] = {}

    def value(self, item: Mapping[str, Any]) -> Value:
        source, key = item.get("source", "span"), item["key"]
        if source == "span" and (found := self._stored.get(key)) is not None:
            text = number_text(found) if type(found) in (int, float) else _scalar_text(found)
            return Value(True, True, text or "")
        if source not in self._parsed:
            self._parsed[source] = _json_object(self._documents[source])
        document = self._parsed[source]
        if key not in document:
            return ABSENT
        scalar = _scalar_text(document[key])
        return Value(True, scalar is not None, scalar or "")


class PolicyReader:
    """What a policy says about one span: its unit, slice and groups."""

    def __init__(self, policy: dict, row_type: str) -> None:
        self.policy = policy
        self.unit = policy["sampling_unit"]
        self.row_kind = ROW_KIND[row_type]
        self.rules = [*policy["strata"], policy["default"]]
        self._typed = policy.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1

    def named(self, source: str) -> list[str]:
        """The keys the policy reads from ``source``."""
        items = [item for rule in self.policy["strata"] for item in rule["filters"]]
        items += self.policy["group_by"]
        if self.unit == "attribute":
            items.append(self.policy["unit_attribute"])
        return list(
            dict.fromkeys(
                item["key"] for item in items if item.get("source", "span") == source
            )
        )

    def _knows_scalars(self, item: Mapping[str, Any]) -> bool:
        return self._typed and item.get("source", "span") == "span"

    def unit_id(
        self,
        row_id: str,
        *,
        span_id: str,
        trace_id: str,
        session_id: str,
        user_id: str,
        attributes: Attributes,
    ) -> str:
        """``kind:id``, or "" for a row the policy leaves out."""
        if self.unit == "attribute":
            found = attributes.value(self.policy["unit_attribute"])
            identity = found.text if found.present and found.scalar else ""
        else:
            identity = {
                "span": span_id,
                "trace": trace_id,
                "session": session_id,
                "user": user_id,
            }[self.unit]
        if identity not in _NO_ID:
            unit_id = f"{self.unit}:{identity}"
        elif self.policy["missing_id"] == "exclude":
            return ""
        else:
            unit_id = f"{self.row_kind}:{row_id}"
        if len(unit_id.encode()) > MAX_UNIT_ID_BYTES:
            raise SamplingValueTooLarge(oversized_unit_message(self.policy))
        return unit_id

    def rule_index(self, attributes: Attributes) -> int:
        """The first slice whose predicates all hold; the last is the default."""
        for index, rule in enumerate(self.policy["strata"]):
            if all(self._holds(item, attributes) for item in rule["filters"]):
                return index
        return len(self.policy["strata"])

    def _holds(self, item: Mapping[str, Any], attributes: Attributes) -> bool:
        found, op = attributes.value(item), item["op"]
        if op in ("exists", "missing"):
            return found.present is (op == "exists")
        if not found.present:
            return False
        if op in ("gt", "gte", "lt", "lte"):
            number, bound = parsed_number(found.text), item["values"][0]
            if number is None or math.isnan(number):
                return False
            return {
                "gt": number > bound,
                "gte": number >= bound,
                "lt": number < bound,
                "lte": number <= bound,
            }[op]
        same = _is_one_of(found.text, item["values"])
        if self._knows_scalars(item):
            same = same and found.scalar
        return same if op == "in" else not same

    def groups(self, attributes: Attributes) -> tuple[str, ...]:
        found = []
        for index, item in enumerate(self.policy["group_by"]):
            value = attributes.value(item)
            if value.present and not value.scalar and self._knows_scalars(item):
                text = "[1,null]"
            else:
                text = json_array(int(value.present), value.text)
            if len(text.encode()) > MAX_GROUP_VALUE_BYTES:
                raise SamplingValueTooLarge(oversized_group_message(self.policy, index))
            found.append(text)
        return tuple(found)

    def stratum(self, rule_index: int, groups: Sequence[str]) -> str:
        return json_array(self.rules[rule_index].get("name", "default"), list(groups))


def _is_one_of(text: str, values: Iterable[Any]) -> bool:
    """Strings and booleans compare as text. A JSON number keeps its text form
    (an attribute stored as the string "42.0" still matches) and also compares
    as a number, 42 and 42.0 being one value. Both sides must be exact for that:
    the predicate value must be one a Float64 holds, and the stored text the
    shortest one of its number. A 17-digit id stored as text, such as
    "9007199254740993", never matches its rounded neighbour 9007199254740992 in
    either direction."""
    for value in values:
        if isinstance(value, bool):
            if text == str(value).lower():
                return True
            continue
        if text == str(value):
            return True
        if isinstance(value, str):
            continue
        try:
            exact = float(value) == value
        except OverflowError:
            continue  # Beyond Float64: only its digits can match.
        if exact and (number := parsed_number(text)) is not None:
            if number == value and number_text(number) == text:
                return True
    return False


# -- rows and units ------------------------------------------------------------------------


class Fact(NamedTuple):
    """One span of a row: the span itself, or a root of its trace or session."""

    row_id: str
    unit_id: str
    rule_index: int
    groups: tuple[str, ...]
    start_ns: int
    span_id: str


def rows_of(facts: Iterable[Fact]) -> list[Fact]:
    """One fact per row. Its unit is that of its first span; its slice is the
    first any of its spans is in, with the groups of the first such span."""
    unit: dict[str, tuple[int, str, str]] = {}
    cell: dict[str, tuple[int, int, str, tuple[str, ...]]] = {}
    for fact in facts:
        if fact.row_id in _NO_ID:
            continue
        place = fact.start_ns, fact.span_id
        mine = (*place, fact.unit_id)
        unit[fact.row_id] = min(unit.get(fact.row_id, mine), mine)
        own = (fact.rule_index, *place, fact.groups)
        cell[fact.row_id] = min(cell.get(fact.row_id, own), own)
    return [
        Fact(row_id, unit_id, cell[row_id][0], cell[row_id][3], start_ns, span_id)
        for row_id, (start_ns, span_id, unit_id) in unit.items()
    ]


@dataclass(slots=True)
class Unit:
    unit_id: str
    rule_index: int
    groups: tuple[str, ...]
    rows: int = 1


class UnitFold:
    """Rows to units: a unit is in the first slice any of its rows is in, with
    the groups of the first such row."""

    def __init__(self) -> None:
        self._units: dict[str, list[Any]] = {}

    def add(self, row: Fact) -> None:
        if not row.unit_id:
            return
        place = row.rule_index, row.start_ns, row.row_id
        held = self._units.get(row.unit_id)
        if held is None:
            self._units[row.unit_id] = [place, row.groups, 1]
            return
        held[2] += 1
        if place < held[0]:
            held[0], held[1] = place, row.groups

    def units(self) -> Iterable[Unit]:
        for unit_id, (place, groups, rows) in self._units.items():
            yield Unit(unit_id, place[0], groups, rows)


# -- strata and selection --------------------------------------------------------------------


class Decision(NamedTuple):
    unit_id: str
    stratum: str
    probability: float
    selected: bool


class Selection:
    """Which units a policy takes. ``seed`` is that of every unit's hash."""

    def __init__(self, reader: PolicyReader, seed: str) -> None:
        self.reader = reader
        self.policy = reader.policy
        self._seed = seed
        self._start = self.policy.get("prn_start", 0)
        self._widths = [
            int(threshold(rule.get("rate", 100)), 16) for rule in reader.rules
        ]

    def order_key(self, unit_id: str) -> int:
        return prn_order_key(self._seed, unit_id, self._start)

    def live(self, unit: Unit) -> Decision:
        """A live policy decides every unit by its own hash."""
        rate = self.reader.rules[unit.rule_index].get("rate", 100)
        return Decision(
            unit.unit_id,
            self.reader.stratum(unit.rule_index, unit.groups),
            rate / 100,
            self.order_key(unit.unit_id) < self._widths[unit.rule_index],
        )


class _Cell:
    """The units of one stratum. Of a stratum sampled by a rate only those with a
    small hash are kept, enough of them for its share of a large population."""

    __slots__ = ("cut", "kept", "population", "rows", "rule")

    def __init__(self, rule: dict, *, keep_all: bool) -> None:
        self.rule = rule
        self.population = 0
        self.rows = 0
        self.kept: list[tuple[int, str, int]] = []
        by_rate = not {"target_n", "min_n", "rare_below"} & set(rule)
        self.cut = HASH_SPACE
        if by_rate and not keep_all:
            share = int(threshold(rule.get("rate", 100)), 16)
            self.cut = min(HASH_SPACE, share + share // 8 + HASH_SPACE // 500)

    def add(self, key: int, unit: Unit) -> None:
        self.population += 1
        self.rows += unit.rows
        if key < self.cut:
            self.kept.append((key, unit.unit_id, unit.rows))

    @property
    def size(self) -> int:
        return target_size(self.rule, self.population)  # type: ignore[arg-type]


class TooFewKept(Exception):
    """A stratum needs units ``ClosedSample`` did not keep. Read it again with
    ``keep_all``. Only a small population can come out so uneven."""


class ClosedSample:
    """An exact bottom-k sample of every stratum of a closed window."""

    def __init__(self, selection: Selection, *, keep_all: bool = False) -> None:
        self._selection = selection
        self._keep_all = keep_all
        self._cells: dict[tuple[int, tuple[str, ...]], _Cell] = {}

    def __len__(self) -> int:
        return len(self._cells)

    def add(self, unit: Unit) -> None:
        cell = self._cells.get((unit.rule_index, unit.groups))
        if cell is None:
            reader = self._selection.reader
            rule = cell_rule(
                reader.policy,
                reader.stratum(unit.rule_index, unit.groups),
                reader.rules[unit.rule_index],
            )
            cell = _Cell(rule or {}, keep_all=self._keep_all)
            self._cells[unit.rule_index, unit.groups] = cell
        cell.add(self._selection.order_key(unit.unit_id), unit)

    def strata(self) -> Iterable[tuple[str, _Cell, list[tuple[int, str, int]]]]:
        """``(stratum, its cell, the selected units)``."""
        for (rule_index, groups), cell in self._cells.items():
            if cell.size > len(cell.kept) and cell.cut < HASH_SPACE:
                raise TooFewKept
            taken = sorted(cell.kept)[: cell.size]
            yield self._selection.reader.stratum(rule_index, groups), cell, taken


__all__ = [
    "ABSENT",
    "NIL_UUID",
    "Attributes",
    "ClosedSample",
    "Decision",
    "Fact",
    "PolicyReader",
    "Selection",
    "TooFewKept",
    "Unit",
    "UnitFold",
    "Value",
    "json_array",
    "number_text",
    "parsed_number",
    "rows_of",
]
