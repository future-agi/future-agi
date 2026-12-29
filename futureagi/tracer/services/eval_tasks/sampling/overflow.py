"""Statement-local expressions for overflow-v1 span attributes (literal keys).

Keep projections and the physical candidate seed on one expression graph. The
seed runs below latest-state replay and cannot refer to projected aliases.
"""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class SpanAttribute:
    present: str
    scalar: str
    value: str
    definitions: dict[str, str]

    def identity(self, *, physical: bool = False) -> str:
        expression = f"if({self.present} AND {self.scalar}, {self.value}, '')"
        if physical:
            # Definitions are in dependency order. Identifiers are synthetic;
            # no attribute key or user value is interpolated in these strings.
            for alias, definition in reversed(self.definitions.items()):
                expression = expression.replace(alias, f"({definition})")
            expression = expression.replace("s.", "")
        return expression


class SpanAttributes:
    def __init__(self, policy: dict, bind: Callable[[object], str]) -> None:
        self.bind = bind
        references = [
            item
            for rule in policy["strata"]
            for item in rule["filters"]
            if item["op"] not in ("exists", "missing")
        ] + list(policy["group_by"])
        if policy["sampling_unit"] == "attribute":
            references.append(policy["unit_attribute"])
        self.value_keys = {
            item["key"] for item in references if item.get("source", "span") == "span"
        }
        self.slots: dict[str, SpanAttribute] = {}
        self.keys: dict[str, str] = {}

    def resolve(self, name: str) -> tuple[str, str]:
        if name not in self.keys:
            self.keys[name] = self.bind(name)
        key = self.keys[name]
        string, number, boolean = (
            f"mapContains(s.attrs_{kind}, {key})"
            for kind in ("string", "number", "bool")
        )
        doc = "toString(s.attributes_extra)"
        if name not in self.value_keys:
            return f"({string} OR {number} OR {boolean} OR JSONHas({doc}, {key}))", "''"
        if name not in self.slots:
            prefix = f"sa_{len(self.slots) + 1}_"
            typed, raw, head, present, scalar, value = (prefix + c for c in "trhekv")
            no_text = "('', 'n', '{', '[')"
            definitions = {
                typed: f"({string} OR {number} OR {boolean})",
                raw: f"JSONExtractRaw({doc}, {key})",
                head: f"substring({raw}, 1, 1)",
                present: f"({typed} OR {raw} != '')",
                scalar: f"({typed} OR {head} NOT IN {no_text})",
                # Only numbers need the type of the original document member:
                # serializing a Double to raw text can lose its decimal point.
                value: (
                    f"multiIf({string}, s.attrs_string[{key}], "
                    f"{number}, toString(s.attrs_number[{key}]), "
                    f"{boolean}, if(s.attrs_bool[{key}], 'true', 'false'), "
                    f"{head} = '\"', JSONExtractString({raw}), "
                    f"{head} IN ('t', 'f'), {raw}, {head} IN {no_text}, '', "
                    f"JSONType({doc}, {key}) = 'Double' OR "
                    f"abs(JSONExtractFloat({raw})) < 9007199254740992, "
                    f"toString(JSONExtractFloat({raw})), {raw})"
                ),
            }
            self.slots[name] = SpanAttribute(present, scalar, value, definitions)
        attr = self.slots[name]
        return attr.present, attr.value

    def with_clause(self) -> str:
        definitions = [
            f"{definition} AS {alias}"
            for slot in self.slots.values()
            for alias, definition in slot.definitions.items()
        ]
        return "WITH " + ", ".join(definitions) + " " if definitions else ""
