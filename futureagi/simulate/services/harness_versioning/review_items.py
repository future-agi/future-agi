"""The items of an authoring tree and the changes a draft makes to them, one per item.

A change is one item whose content differs between the default (the saved version) and the draft: a tool, a rule or
any other contract field, a sub-goal, an actor, a source, a scenario, or any other file. Items are found by one rule
per document, so a writer the review has never heard of still shows up, as a file. Each change carries an RFC 6902
patch of the item that starts with `test` operations on what it read, so a decision cannot land on an item that moved
underneath it.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal, NotRequired, Required, TypedDict

import jsonpatch

from simulate.services.harness_versioning import archives, hashing, world_sqlite
from simulate.services.harness_versioning.diffs import _CONTRACT_IGNORED_FIELDS

# Kinds in the order a review lists them.
KINDS = (
    "tool",
    "rule",
    "contract_field",
    "sub_goal",
    "actor",
    "world_state",
    "source",
    "scenario",
    "file",
)
LISTED = {
    "sub_goals.json": ("sub_goal", "sub_goals", "name"),
    "actors.json": ("actor", "actors", "id"),
    "sub_actors.json": ("actor", "sub_actors", "id"),
    "sources.json": ("source", "sources", "id"),
}
# Files whose whole content is read as items above, never as a file of its own.
_ITEM_DOCUMENTS = frozenset({"contract.json", *LISTED})


Decision = Literal["accepted", "rejected"]
# One RFC 6902 operation; `from` is a keyword, hence the functional form.
JsonPatchOp = TypedDict(
    "JsonPatchOp",
    {"op": Required[str], "path": Required[str], "value": Any, "from": str},
    total=False,
)


class WorldRowCounts(TypedDict):
    """One table's rows a world store change adds, removes and changes."""

    table: str
    added: int
    removed: int
    changed: int


class SourceAgent(TypedDict, total=False):
    kind: Required[str]
    user_id: str
    on_behalf_of: str


class SourceUsed(TypedDict):
    kind: str
    id: str
    # For an imported file, the row it read; None for the whole file.
    row: NotRequired[int | None]
    # For an imported file, its name as a person reads it ("orders.csv").
    name: NotRequired[str]


class UsedFile(TypedDict):
    """An imported file a write read: the file, and its row (None for the whole file)."""

    file_id: str
    row: NotRequired[int | None]
    # The file's name; the last part of `file_id` (its path in the environment) when not given.
    name: NotRequired[str]


class SourceChange(TypedDict):
    """One uploaded source the sources manifest change adds or removes, as a person reads it."""

    source_id: str
    action: Literal["added", "removed"]
    filename: str
    role: str | None
    rows: int | None
    rules: list[str]


class ChangeSource(TypedDict):
    """Where a change came from: who, through what, when, at which draft revision, and what it used."""

    origin: str
    agent: SourceAgent
    at: str
    draft_revision: int
    used: NotRequired[list[SourceUsed]]


class ReviewChange(TypedDict):
    """One item a draft changes. The review fills in the keys after `summary` once it reads every change."""

    id: str
    kind: str
    key: str
    document: str
    action: str
    fields: list[str]
    patch: list[JsonPatchOp]
    base_digest: str | None
    draft_digest: str | None
    summary: str
    rows: NotRequired[list[WorldRowCounts] | None]
    piece: NotRequired[str]
    sources: NotRequired[list[ChangeSource]]
    decision: NotRequired[Decision | None]
    # The scenario keys it touches, or `all`.
    affects: NotRequired[list[str] | str]
    depends_on: NotRequired[list[str]]
    graded: NotRequired[bool]
    revalidate: NotRequired[list[str]]
    # A scenario renamed: the key it had in the saved version.
    renamed_from: NotRequired[str]
    # For the uploaded-sources manifest: each source added or removed, as a person reads it.
    source_changes: NotRequired[list[SourceChange]]


class SavedChange(TypedDict):
    """What a saved version keeps of one reviewed change."""

    id: str
    kind: str
    key: str
    action: str
    summary: str
    decision: Decision
    affects: list[str] | str
    graded: bool
    revalidate: list[str]
    # The member keys `revalidate` named when the version was saved, kept because a key survives a rename.
    revalidate_keys: NotRequired[list[str]]


def saved_changes(documents: Any) -> list[SavedChange]:
    """The reviewed changes a saved version keeps (`documents["review_changes"]`), each read into its shape; an
    entry that is not one is left out."""
    found = (
        (documents or {}).get("review_changes")
        if isinstance(documents, Mapping)
        else None
    )
    changes: list[SavedChange] = []
    for one in found if isinstance(found, list) else []:
        if not isinstance(one, Mapping) or one.get("decision") not in (
            "accepted",
            "rejected",
        ):
            continue
        affects = one.get("affects")
        change = SavedChange(
            id=str(one.get("id") or ""),
            kind=str(one.get("kind") or ""),
            key=str(one.get("key") or ""),
            action=str(one.get("action") or ""),
            summary=str(one.get("summary") or ""),
            decision=one["decision"],
            affects=affects
            if isinstance(affects, str)
            else [str(key) for key in affects or []],
            graded=one.get("graded") is True,
            revalidate=[str(key) for key in one.get("revalidate") or []],
        )
        if one.get("revalidate_keys"):
            change["revalidate_keys"] = [str(key) for key in one["revalidate_keys"]]
        changes.append(change)
    return changes


@dataclass(frozen=True)
class Item:
    kind: str
    key: str
    document: str
    value: Any
    # The item's bytes when it is not JSON (a world file, a PDF): compared by digest only.
    raw: bytes | None = None

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.key}"

    @property
    def digest(self) -> str:
        body = self.raw if self.raw is not None else canonical(self.value)
        return "sha256:" + hashlib.sha256(body).hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()


def read_json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except ValueError:
        return None


def rule_key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def contract_list_items(contract: Any) -> dict[str, list[Item | None]]:
    """The contract's tool and rule lists entry by entry, in order: each entry's item, None for an entry that is
    no item."""
    if not isinstance(contract, dict):
        return {"tool": [], "rule": []}
    return {
        "tool": [
            Item("tool", str(tool["name"]), "contract.json", tool)
            if isinstance(tool, dict) and tool.get("name")
            else None
            for tool in contract.get("tools") or []
        ],
        "rule": [
            Item("rule", rule_key(str(rule)), "contract.json", rule)
            if rule is not None
            else None
            for rule in contract.get("hard_constraints") or []
        ],
    }


def _contract_items(contract: Any) -> list[Item]:
    if not isinstance(contract, dict):
        return []
    listed = contract_list_items(contract)
    items = [one for one in [*listed["tool"], *listed["rule"]] if one is not None]
    items += [
        Item("contract_field", field, "contract.json", value)
        for field, value in contract.items()
        if field not in ("tools", "hard_constraints")
        and field not in _CONTRACT_IGNORED_FIELDS
    ]
    return items


def _listed_items(document: str, body: Any) -> list[Item]:
    kind, field, key = LISTED[document]
    entries = body.get(field) if isinstance(body, dict) else body
    return [
        Item(kind, str(entry[key]), document, entry)
        for entry in entries or []
        if isinstance(entry, dict) and entry.get(key)
    ]


def _unique_keys(entries: Any, keyed: Any) -> bool:
    """Whether every entry is a list member with its own key."""
    if entries is None:
        return True
    if not isinstance(entries, list):
        return False
    keys = [keyed(entry) for entry in entries]
    return all(keys) and len(set(keys)) == len(keys)


def whole_documents(
    files: Mapping[str, bytes], other: Mapping[str, bytes] | None = None
) -> set[str]:
    """The keyed documents that cannot be split into items without losing content: not JSON of the expected shape,
    an entry without its key, or two entries with one key; with ``other`` (the tree it is compared with), also a
    listed document whose data next to its entries differs between the two. An empty value there (`limits: {}`)
    reads as unset, as the actors writer leaves it out. Such a document is reviewed as one file, so nothing in it
    can change unseen."""
    whole = _malformed(files)
    if other is not None:
        whole |= _malformed(other)
        for document, (_, field, _) in LISTED.items():
            if document not in files or document not in other:
                continue
            sides = [read_json(tree[document]) for tree in (files, other)]
            rest = [
                {
                    name: one
                    for name, one in side.items()
                    if name != field and one not in (None, {}, [])
                }
                if isinstance(side, dict)
                else {}
                for side in sides
            ]
            if rest[0] != rest[1]:
                whole.add(document)
    return whole


def _malformed(files: Mapping[str, bytes]) -> set[str]:
    whole = set()
    if "contract.json" in files:
        contract = read_json(files["contract.json"])
        if not isinstance(contract, dict) or not (
            _unique_keys(
                contract.get("tools"),
                lambda one: (
                    isinstance(one, dict) and one.get("name") and str(one["name"])
                ),
            )
            and _unique_keys(
                contract.get("hard_constraints"),
                lambda one: one is not None and rule_key(str(one)),
            )
        ):
            whole.add("contract.json")
    for document, (_, field, key) in LISTED.items():
        if document not in files:
            continue
        body = read_json(files[document])
        entries = body.get(field) if isinstance(body, dict) else body
        if not _unique_keys(
            entries,
            lambda one, key=key: (
                isinstance(one, dict) and one.get(key) and str(one[key])
            ),
        ):
            whole.add(document)
    whole |= _shared_keys(files)
    index = read_json(files.get("scenarios.json", b"null"))
    if "scenarios.json" in files and not _unique_keys(index, index_key):
        whole.add("scenarios.json")
    return whole


def _shared_keys(files: Mapping[str, bytes]) -> set[str]:
    """The listed documents of one kind that hold an entry with the same key (an actor and a sub-actor sharing an id):
    their items would share one review id, so each such document is reviewed as one file."""
    seen: dict[tuple[str, str], str] = {}
    shared: set[str] = set()
    for document, (kind, field, key) in LISTED.items():
        if document not in files:
            continue
        body = read_json(files[document])
        entries = body.get(field) if isinstance(body, dict) else body
        for entry in entries if isinstance(entries, list) else []:
            if not (isinstance(entry, dict) and entry.get(key)):
                continue
            other = seen.setdefault((kind, str(entry[key])), document)
            if other != document:
                shared |= {document, other}
    return shared


# Where a scenario item keeps its entry in the suite index, which runs read as the scenario.
INDEX_ENTRY = "_index"


def _folder_key(folder: Any) -> str:
    if not isinstance(folder, str):
        return ""
    parts = [
        part
        for part in PurePosixPath(folder.strip()).parts
        if part not in ("", ".", "/")
    ]
    if not parts or ".." in parts:
        return ""
    if parts[0] in hashing.SCENARIO_ROOTS:
        return parts[1] if len(parts) >= 2 else ""
    return parts[-1]


def index_key(entry: Any) -> str:
    """The scenario folder a suite index entry stands for: its folder name when
    present, else its name, else its scenario key; empty when none."""
    if not isinstance(entry, dict):
        return ""
    return _folder_key(entry.get("folder")) or str(
        entry.get("name") or entry.get("scenario_key") or ""
    )


def _scenario_items(files: Mapping[str, bytes], whole: set[str]) -> list[Item]:
    folders: dict[str, dict[str, bytes]] = {}
    # Like ALK and the suite hash, `scenarios/` wins and the older `scenario/` is read only without it.
    root = next(
        (
            one
            for one in hashing.SCENARIO_ROOTS
            if any(path.startswith(one + "/") for path in files)
        ),
        hashing.SCENARIO_ROOTS[0],
    )
    for path, data in files.items():
        parts = path.split("/")
        if parts[0] == root and len(parts) >= 3:
            folders.setdefault(parts[1], {})["/".join(parts[2:])] = data
    index = read_json(files.get("scenarios.json", b"null"))
    entries = (
        {}
        if "scenarios.json" in whole or not isinstance(index, list)
        else {index_key(one): one for one in index}
    )
    items = []
    for key in sorted(set(folders) | set(entries)):
        inside = folders.get(key, {})
        parsed = read_json(inside.get("scenario.json", b""))
        document = (
            {
                name: one
                for name, one in parsed.items()
                if name not in hashing.INDEX_ONLY_FIELDS
            }
            if isinstance(parsed, dict)
            else {}
        )
        # A scenario.json that is not a JSON object is compared by its bytes, so a change to it is still reviewed.
        others = {
            name: archives.sha256_hex(data)
            for name, data in sorted(inside.items())
            if name != "scenario.json" or not isinstance(parsed, dict)
        }
        value = {
            **document,
            **({"_files": others} if others else {}),
            **({INDEX_ENTRY: entries[key]} if key in entries else {}),
        }
        items.append(Item("scenario", key, f"{root}/{key}/scenario.json", value))
    return items


def index_mismatch(value: Any) -> list[str]:
    """The fields where a scenario's suite index entry and its own document disagree, or `_index` when the entry has
    no scenario folder to agree with."""
    if not isinstance(value, dict) or INDEX_ENTRY not in value:
        return []
    entry = value[INDEX_ENTRY]
    document = {
        name: one for name, one in value.items() if name not in (INDEX_ENTRY, "_files")
    }
    if not document:
        return [INDEX_ENTRY]
    return sorted(
        name for name in set(entry) & set(document) if entry[name] != document[name]
    )


def index_in_step(files: Mapping[str, bytes]) -> dict[str, bytes]:
    """The tree with each suite index entry's fields that its scenario document also has taken from the document, so
    an edit to a scenario's own file (its faults, its limits) never leaves the entry runs read saying otherwise. The
    index is rewritten only when an entry changed."""
    index = read_json(files.get("scenarios.json", b"null"))
    if not isinstance(index, list):
        return dict(files)
    changed = False
    for entry in index:
        key = index_key(entry)
        document = next(
            (
                read_json(files[path])
                for root in hashing.SCENARIO_ROOTS
                if (path := f"{root}/{key}/scenario.json") in files
            ),
            None,
        )
        if not key or not isinstance(document, dict):
            continue
        for name in set(entry) & set(document):
            if entry[name] != document[name]:
                entry[name] = document[name]
                changed = True
    if not changed:
        return dict(files)
    return {**files, "scenarios.json": json.dumps(index, indent=2).encode("utf-8")}


def item_index(
    files: Mapping[str, bytes], whole: set[str] | frozenset[str] = frozenset()
) -> dict[str, Item]:
    """Every reviewable item of an authoring tree, by id. A document in ``whole`` is one file item."""
    whole = set(whole) | _malformed(files)
    items = (
        []
        if "contract.json" in whole
        else _contract_items(read_json(files.get("contract.json", b"null")))
    )
    for document in LISTED:
        if document in files and document not in whole:
            items += _listed_items(document, read_json(files[document]))
    items += _scenario_items(files, whole)
    for path, data in sorted(files.items()):
        # Sealed bundles, the suite's index, coverage and proofs, and session files are not what a version means.
        if path not in whole and (
            path in _ITEM_DOCUMENTS
            or path in archives.SUITE_FILES
            or path.split("/")[0] in hashing.SCENARIO_ROOTS
            or hashing.is_environment_unhashed(path)
        ):
            continue
        kind = (
            "world_state"
            if path.rsplit("/", 1)[-1] in hashing.WORLD_SEED_FILES
            else "file"
        )
        items.append(Item(kind, path, path, None, raw=data))
    return {item.id: item for item in items}


def _world_tables(path: str, data: bytes | None) -> dict[str, dict[str, str]] | None:
    """A world store's rows per table, each keyed by its primary key (or its position) with the row's digest; None when
    the store cannot be read as tables."""
    if data is None:
        return {}
    if path.endswith(".json"):
        body = read_json(data)
        if not isinstance(body, dict):
            return None
        tables = {}
        for name, rows in body.items():
            if isinstance(rows, list):
                tables[name] = {
                    (
                        str(row.get("id", index))
                        if isinstance(row, dict)
                        else str(index)
                    ): hashlib.sha256(canonical(row)).hexdigest()
                    for index, row in enumerate(rows)
                }
        return tables
    if path.endswith(".sqlite"):
        import sqlite3
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".sqlite") as handle:
            handle.write(data)
            handle.flush()
            try:
                with world_sqlite.open_world(handle.name) as connection:
                    tables = {}
                    for name in world_sqlite.table_names(connection):
                        info = world_sqlite.table_columns(connection, name)
                        keys = [row[1] for row in info if row[5]]
                        tables[name] = {}
                        # A table name cannot be a parameter: it is quoted, and read from the
                        # file's own sqlite_schema, never from a request.
                        quoted = world_sqlite.quoted(name)
                        rows = connection.execute(f"select * from {quoted}")  # noqa: S608
                        columns = [one[0] for one in rows.description]
                        for index, row in enumerate(rows):
                            record = dict(zip(columns, row, strict=True))
                            key = (
                                "|".join(str(record[k]) for k in keys)
                                if keys
                                else str(index)
                            )
                            tables[name][key] = hashlib.sha256(
                                repr(sorted(record.items())).encode()
                            ).hexdigest()
                    return tables
            except sqlite3.DatabaseError:
                return None
    return None


def world_rows(
    path: str, before: bytes | None, after: bytes | None
) -> list[WorldRowCounts] | None:
    """Per table, how many rows a world store change adds, removes and changes, keyed by primary key; None when either
    side cannot be read as tables."""
    old, new = _world_tables(path, before), _world_tables(path, after)
    if old is None or new is None:
        return None
    out: list[WorldRowCounts] = []
    for table in sorted(set(old) | set(new)):
        was, now = old.get(table, {}), new.get(table, {})
        counts = WorldRowCounts(
            table=table,
            added=len(set(now) - set(was)),
            removed=len(set(was) - set(now)),
            changed=sum(was[key] != now[key] for key in set(was) & set(now)),
        )
        if counts["added"] or counts["removed"] or counts["changed"]:
            out.append(counts)
    return out


def _patch(before: Any, after: Any) -> list[JsonPatchOp]:
    """The ops that turn ``before`` into ``after``. jsonpatch's own diff can misplace a dict moved and edited in a list
    (its ops fail, or land in another order), so a diff that does not rebuild ``after`` replaces the whole value."""
    patch: list[JsonPatchOp] = jsonpatch.make_patch(before, after).patch
    try:
        # A trial on copies: the diff's added values are the draft's own objects, which a later op could edit.
        if jsonpatch.apply_patch(copy.deepcopy(before), copy.deepcopy(patch)) == after:
            return copy.deepcopy(patch)
    except (
        jsonpatch.JsonPatchException,
        jsonpatch.JsonPointerException,
        TypeError,
        KeyError,
        IndexError,
    ):
        pass
    return [{"op": "replace", "path": "", "value": copy.deepcopy(after)}]


def _tested(before: Any, patch: list[JsonPatchOp]) -> list[JsonPatchOp]:
    """The patch with a `test` on each value it replaces or removes, so it applies only to what was read. Each test sits
    just before its op and reads the document as the earlier ops left it: an earlier add or remove shifts list indexes."""
    doc = copy.deepcopy(before)
    out: list[JsonPatchOp] = []
    for op in patch:
        if op["op"] in ("replace", "remove"):
            value = jsonpatch.JsonPointer(op["path"]).resolve(doc)
            out.append(
                {"op": "test", "path": op["path"], "value": copy.deepcopy(value)}
            )
        out.append(copy.deepcopy(op))
        doc = jsonpatch.apply_patch(doc, [copy.deepcopy(op)], in_place=True)
    return out


def _fields(before: Any, after: Any) -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        return sorted(
            name
            for name in set(before) | set(after)
            if before.get(name) != after.get(name)
        )
    return []


# A scenario's other files, named in words. Its suite index entry is never named: Save refuses an entry that differs
# from its scenario, so each real edit there is already named by the scenario's own field.
_FIELD_WORDS = {"_files": "files"}
# Fields that are bookkeeping, never a person's edit: who last edited an item, and a scenario's suite index entry.
_INTERNAL_FIELDS = frozenset({"provenance", INDEX_ENTRY})


def _shown_fields(fields: list[str]) -> list[str]:
    """The fields a person edits, in words."""
    return [
        _FIELD_WORDS.get(field, field)
        for field in fields
        if field not in _INTERNAL_FIELDS
    ]


def _summary(action: str, item: Item, fields: list[str]) -> str:
    noun = item.kind.replace("_", " ")
    # A rule's key is a hash of its text, so the text names it; a scenario reads by its name, its key when it has none.
    if item.kind == "rule":
        name = f'"{item.value}"'
    elif (
        item.kind == "scenario"
        and isinstance(item.value, dict)
        and str(item.value.get("name") or "").strip()
    ):
        name = str(item.value["name"]).strip()
    else:
        name = item.key
    shown = _shown_fields(fields)
    if action == "changed" and shown:
        return f"Change {', '.join(shown)} of {noun} {name}"
    verb = {"added": "Add", "removed": "Remove", "changed": "Change"}[action]
    return f"{verb} {noun} {name}"


# Longer values are named, not quoted.
_VALUE_SHOWN_MAX = 40


# How a declared setting's value reads, by its exact field: a share as a range of percents.
_FIELD_FORMATS = {"actor_share": "percent_range"}


def _value_said(field: str, value: Any) -> str:
    """A setting's value in words: a {min, max} range as "a-b" (as percents for a field declared so), else its text
    when short."""
    if value is None:
        return "not set"
    if isinstance(value, dict) and set(value) == {"min", "max"}:
        low, high = value["min"], value["max"]
        if all(
            isinstance(one, int | float) and not isinstance(one, bool)
            for one in (low, high)
        ):
            if (
                _FIELD_FORMATS.get(field) == "percent_range"
                and 0 <= low <= 1
                and 0 <= high <= 1
            ):
                return f"{round(low * 100)}-{round(high * 100)}%"
            return f"{low}-{high}"
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, sort_keys=True)
    )


def _file_fields(before: bytes | None, after: bytes | None) -> tuple[list[str], str]:
    """The top-level fields a JSON file's change touches, and each said in words with its old and new value when both
    are short ("actor share: 16-50% → 10-30%"); nothing when either side is not a JSON object."""
    old, new = read_json(before or b""), read_json(after or b"")
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [], ""
    fields = _fields(old, new)
    said = []
    for field in fields:
        name = field.replace("_", " ")
        was, now = (
            _value_said(field, old.get(field)),
            _value_said(field, new.get(field)),
        )
        short = len(was) <= _VALUE_SHOWN_MAX and len(now) <= _VALUE_SHOWN_MAX
        said.append(f"{name}: {was} → {now}" if short else name)
    return fields, "; ".join(said)


def _rows_said(rows: list[WorldRowCounts] | None) -> str:
    """Each table's row counts, e.g. "orders 1 row added, 2 changed"; empty when they could not be read."""
    said = []
    for table in rows or []:
        counts = [
            (table["added"], "added"),
            (table["removed"], "removed"),
            (table["changed"], "changed"),
        ]
        counts = [(count, what) for count, what in counts if count]
        if counts:
            noun = "row" if counts[0][0] == 1 else "rows"
            words = [f"{count} {what}" for count, what in counts]
            words[0] = f"{counts[0][0]} {noun} {counts[0][1]}"
            said.append(f"{table['table']} {', '.join(words)}")
    return "; ".join(said)


def _stable_key(item: Item | None) -> str:
    """The scenario key the platform keeps on a scenario's suite index entry, which a rename leaves as it was."""
    entry = (
        item.value.get(INDEX_ENTRY)
        if item is not None and isinstance(item.value, dict)
        else None
    )
    return str(entry.get("scenario_key") or "") if isinstance(entry, dict) else ""


def _renamed(value: Any) -> Any:
    """A scenario's value without what a rename alone changes: its name and its folder."""
    if not isinstance(value, dict):
        return value
    entry = value.get(INDEX_ENTRY)
    kept = {
        name: one for name, one in value.items() if name not in ("name", INDEX_ENTRY)
    }
    if isinstance(entry, dict):
        kept[INDEX_ENTRY] = {
            name: one for name, one in entry.items() if name not in ("name", "folder")
        }
    return kept


def _join_renames(
    changes: list[ReviewChange], before: Mapping[str, Item], after: Mapping[str, Item]
) -> list[ReviewChange]:
    """A scenario removed and one added whose suite index entries keep the same scenario key are one scenario renamed:
    one change, named for the rename and whatever else changed with it."""
    removed = {
        key: one
        for one in changes
        if one["kind"] == "scenario"
        and one["action"] == "removed"
        and (key := _stable_key(before.get(one["id"])))
    }
    joined: set[str] = set()
    for change in changes:
        key = _stable_key(after.get(change["id"]))
        if (
            change["kind"] != "scenario"
            or change["action"] != "added"
            or key not in removed
        ):
            continue
        old = removed.pop(key)
        was, now = before[old["id"]].value, after[change["id"]].value
        fields = _fields(_renamed(was), _renamed(now))
        shown = _shown_fields(fields)
        change["action"] = "changed"
        change["fields"] = ["name", *fields]
        change["patch"] = []
        change["base_digest"] = old["base_digest"]
        change["renamed_from"] = old["key"]
        change["summary"] = f"Rename scenario {old['key']} → {change['key']}" + (
            f"; change {', '.join(shown)}" if shown else ""
        )
        joined.add(old["id"])
    return [one for one in changes if one["id"] not in joined]


def compute_changes(
    default: Mapping[str, bytes], draft: Mapping[str, bytes]
) -> list[ReviewChange]:
    """The draft's changes against the default, one per item, in review order."""
    whole = whole_documents(default, draft)
    before, after = item_index(default, whole), item_index(draft, whole)
    changes: list[ReviewChange] = []
    for item_id in sorted(set(before) | set(after)):
        old, new = before.get(item_id), after.get(item_id)
        if old is not None and new is not None and old.digest == new.digest:
            continue
        item = new or old
        if item is None:
            continue
        action = "added" if old is None else "removed" if new is None else "changed"
        if item.raw is not None or (old is not None and old.raw is not None):
            patch: list[JsonPatchOp] = []
        elif old is None:
            patch = [{"op": "add", "path": "", "value": item.value}]
        elif new is None:
            patch = [{"op": "test", "path": "", "value": old.value}]
        else:
            patch = _tested(old.value, _patch(old.value, new.value))
        fields = _fields(old.value if old else None, new.value if new else None)
        rows = (
            world_rows(item.key, old.raw if old else None, new.raw if new else None)
            if item.kind == "world_state"
            else None
        )
        summary = _summary(action, item, fields)
        if item.kind == "file" and old is not None and new is not None:
            fields, said = _file_fields(old.raw, new.raw)
            if said:
                summary = f"Change {said} in {item.key}"
        if _rows_said(rows):
            summary = f"{summary}: {_rows_said(rows)}"
        change = ReviewChange(
            id=item_id,
            kind=item.kind,
            key=item.key,
            document=item.document,
            action=action,
            fields=fields,
            patch=patch,
            base_digest=old.digest if old else None,
            draft_digest=new.digest if new else None,
            summary=summary,
        )
        if item.kind == "world_state":
            change["rows"] = rows
        changes.append(change)
    changes = _join_renames(changes, before, after)
    changes.sort(key=lambda one: (KINDS.index(one["kind"]), one["key"]))
    return changes


# A scenario's own name is shown, never graded.
_UNGRADED_SCENARIO_FIELDS = frozenset({"name", "title"})
# Settings of a file that decide how often something joins a trial, never what any check reads.
_UNGRADED_FILE_FIELDS = {"actors.json": frozenset({"actor_share"})}


def graded(change: ReviewChange) -> bool:
    """Whether a change alters what a trial is graded on: every change except a scenario's rename and a file change
    to settings no check reads, such as how often actors join (fields the diff ignores never become changes at all)."""
    if change["kind"] == "scenario" and change["action"] == "changed":
        return not set(change.get("fields") or []) <= _UNGRADED_SCENARIO_FIELDS
    if (
        change["kind"] == "file"
        and change["key"] in _UNGRADED_FILE_FIELDS
        and change["action"] == "changed"
    ):
        fields = set(change.get("fields") or [])
        return not fields or not fields <= _UNGRADED_FILE_FIELDS[change["key"]]
    return True
