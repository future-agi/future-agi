"""A person's own edits of an environment's contract (a rule, a use case, the objective, a tool's text, a tool's
removal), written into the environment's one open draft beside chat's edits. Each edit is checked before anything is
written, makes no model call and no usage, and keeps what it replaced, so it can be undone until Save or Discard."""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services.harness_actor_drafts import draft_read
from simulate.services.harness_actor_rules import cast_records, scenario_label
from simulate.services.harness_design_contract import (
    _kept_details,
    build_proposal,
    detect_untestable_rules,
    drop_tool_links,
    numbered_items,
    require_use_case_kept,
)
from simulate.services.harness_design_review import _tools_needing
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.draft_pieces import open_draft, piece_files
from simulate.services.harness_versioning.drafts import (
    HandEditChange,
    HandEditRecord,
)
from simulate.services.harness_versioning.references import (
    scenario_uses,
    triggered_on,
)
from simulate.services.harness_versioning.review_items import (
    Item,
    _contract_items,
    _summary,
    contract_list_items,
    rule_key,
)
from simulate.services.harness_versioning.versions import suite_documents
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from accounts.models.user import User

# The most hand edits one draft lists for undo.
MAX_HAND_EDITS = 100
# The contract list each kind edits, and the details list that names its entries by text.
_LISTS = {
    "rule": ("hard_constraints", "hard_constraint_details"),
    "use_case": ("real_use_cases", "real_use_case_details"),
}
_NOUNS = {"rule": "rule", "use_case": "use case"}
_CONFLICT = "the contract or scenarios were edited elsewhere since you read them; read them again"


def edit_contract(
    environment: HostedHarnessJob,
    *,
    kind: str,
    op: str,
    key: str | None,
    text: str | None,
    tool_fields: Mapping[str, str] | None,
    user: User | None,
    expected_revision: int,
) -> dict[str, Any]:
    """Apply one hand edit to the contract in the environment's draft and return the drafts as the Save bar reads
    them. ``key`` names the target by its current text (a tool by its name). Refused, writing nothing, when the
    target is missing or ambiguous, the edit changes nothing, duplicates an entry, or leaves the contract
    inconsistent."""
    refs, environment_files, suite_files = _read(environment, expected_revision)
    ledger = _ledger(environment)
    if len(ledger) >= MAX_HAND_EDITS:
        raise HostedHarnessError(
            "hand_edits_full",
            f"This draft holds {MAX_HAND_EDITS} hand edits; save or discard it first",
            status_code=409,
        )
    contract = _contract(environment_files)
    edited, key_before, key_after, fields = _applied(
        contract, kind=kind, op=op, key=key, text=text, tool_fields=tool_fields
    )
    if kind == "rule" and key_after is not None:
        _refuse_missing_tool(environment, contract, edited, key_after)
    if kind == "tool" and op == "remove":
        _refuse_tool_in_use(str(key_before), contract, environment_files, suite_files)
    record = HandEditRecord(
        id=uuid.uuid4().hex,
        kind=kind,
        op=op,
        summary=_said(kind, op, key_before, key_after, contract, fields),
        by=str(user.pk) if user is not None and user.pk is not None else None,
        at=timezone.now().isoformat(),
        changes=_changes(contract, edited),
        list_created="hard_constraints" not in contract
        and "hard_constraints" in edited,
    )
    _write(
        environment,
        edited,
        environment_files,
        suite_files,
        refs,
        user,
        [*ledger, record],
    )
    return drafts.list_drafts(environment)


def undo_hand_edit(
    environment: HostedHarnessJob,
    edit_id: str,
    *,
    user: User | None,
    expected_revision: int,
) -> dict[str, Any]:
    """Put back exactly what one hand edit replaced, where it was, and drop it from the list. Refused
    `hand_edit_superseded` (409) when chat or a later edit changed an item it wrote since; a draft left equal to its
    default is discarded."""
    refs, environment_files, suite_files = _read(environment, expected_revision)
    ledger = _ledger(environment)
    record = next((one for one in ledger if one.get("id") == edit_id), None)
    if record is None:
        raise HostedHarnessError(
            "hand_edit_not_found",
            "That edit was already undone, or its draft was saved or discarded",
            status_code=404,
        )
    contract = _contract(environment_files)
    now = {item.id: item.digest for item in _contract_items(contract)}
    order = _order(contract)
    if any(
        now.get(one["id"]) != one["after"]
        or (one.get("length") is not None and len(order[one["kind"]]) != one["length"])
        for one in record.get("changes") or []
    ):
        raise HostedHarnessError(
            "hand_edit_superseded",
            "This was changed again since, in chat or by a later edit; undo that first, or change it by hand",
            status_code=409,
        )
    _write(
        environment,
        _restored(contract, record),
        environment_files,
        suite_files,
        refs,
        user,
        [one for one in ledger if one is not record],
    )
    return drafts.list_drafts(environment)


# --- reading and writing the draft ------------------------------------------------------------------------------


def _read(
    environment: HostedHarnessJob, expected_revision: int
) -> tuple[dict[str, drafts.DraftRef], dict[str, bytes], dict[str, bytes]]:
    """The refs and files the edit builds on, refused while anything else may write the draft: drafts not applying,
    an update rebuilding, chat working, or a draft the default moved under (never replaced silently)."""
    drafts.require_drafts_apply(environment)
    drafts.require_no_rebuild(environment, piece="environment")
    drafts.require_chat_idle(environment)
    draft = open_draft(environment, "environment")
    if draft is not None:
        drafts.require_fresh(environment, {"environment": draft})
    return draft_read(environment, expected_revision, _CONFLICT)


def _ledger(environment: HostedHarnessJob) -> list[HandEditRecord]:
    return drafts.hand_edit_ledger(drafts.fresh_draft(environment, "environment"))


def _contract(environment_files: Mapping[str, bytes]) -> dict[str, Any]:
    try:
        contract = json.loads(environment_files.get("contract.json") or b"null")
    except ValueError:
        contract = None
    if not isinstance(contract, dict):
        raise HostedHarnessError(
            "hand_edit_target_not_found",
            "This environment's contract cannot be read; change it in chat",
            status_code=404,
        )
    return contract


def _write(
    environment: HostedHarnessJob,
    contract: dict[str, Any],
    environment_files: dict[str, bytes],
    suite_files: dict[str, bytes],
    refs: dict[str, drafts.DraftRef],
    user: User | None,
    ledger: list[HandEditRecord],
) -> None:
    files = {
        **environment_files,
        "contract.json": (json.dumps(contract, indent=2) + "\n").encode("utf-8"),
    }
    drafts.write_manual_draft(
        environment,
        archives.pack_archive(archives.compose(files, suite_files)),
        refs=refs,
        user=user,
        pieces={"environment"},
        # Checked against the scenarios: a scenario edit landing meanwhile refuses this one.
        checked=set(drafts.DRAFT_PIECES),
        conflict_message=_CONFLICT,
        hand_edits=list(ledger),
    )


# --- applying an edit ---------------------------------------------------------------------------------------------


def _applied(
    contract: dict[str, Any],
    *,
    kind: str,
    op: str,
    key: str | None,
    text: str | None,
    tool_fields: Mapping[str, str] | None,
) -> tuple[dict[str, Any], str | None, str | None, list[str]]:
    """The contract with the edit applied, the target's key before and after, and a tool's changed fields."""
    edited = copy.deepcopy(contract)
    if kind == "objective":
        before = str(contract.get("one_liner") or "")
        if text == before:
            raise _no_change()
        edited["one_liner"] = text
        return edited, before, text, []
    if kind == "tool":
        return _tool_applied(edited, op=op, name=str(key), tool_fields=tool_fields)
    field, details_field = _LISTS[kind]
    noun = _NOUNS[kind]
    entries = _list(edited, field, noun)
    if op == "add":
        _refuse_existing(entries, str(text), kind)
        edited[field] = [*entries, text]
        return edited, None, text, []
    index = _only(entries, str(key), noun)
    if op == "remove":
        kept = entries[:index] + entries[index + 1 :]
        if kind == "use_case":
            require_use_case_kept(sum(1 for one in kept if str(one).strip()))
        edited[field] = kept
        if isinstance(edited.get(details_field), list):
            edited[details_field] = _kept_details(edited[details_field], {str(key)}, {})
        return edited, key, None, []
    if text == key:
        raise _no_change()
    _refuse_existing(entries[:index] + entries[index + 1 :], str(text), kind)
    edited[field] = [*entries[:index], text, *entries[index + 1 :]]
    if isinstance(edited.get(details_field), list):
        edited[details_field] = _kept_details(
            edited[details_field], set(), {str(key): str(text)}
        )
    return edited, key, text, []


def _tool_applied(
    edited: dict[str, Any],
    *,
    op: str,
    name: str,
    tool_fields: Mapping[str, str] | None,
) -> tuple[dict[str, Any], str | None, str | None, list[str]]:
    tools = _list(edited, "tools", "tool")
    names = [str(one.get("name")) if isinstance(one, dict) else None for one in tools]
    index = _only(names, name, "tool")
    if op == "remove":
        edited["tools"] = tools[:index] + tools[index + 1 :]
        drop_tool_links(edited, {name})
        return edited, name, None, []
    tool = tools[index]
    changed = {
        field: value
        for field, value in (tool_fields or {}).items()
        if str(tool.get(field) or "") != value
    }
    if not changed:
        raise _no_change()
    edited["tools"] = [*tools[:index], {**tool, **changed}, *tools[index + 1 :]]
    return edited, name, name, sorted(changed)


def _list(contract: Mapping[str, Any], field: str, noun: str) -> list[Any]:
    entries = contract.get(field)
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise HostedHarnessError(
            "hand_edit_target_not_found",
            f"This contract's {noun}s cannot be read; change them in chat",
            status_code=404,
        )
    return list(entries)


def _only(entries: list[Any], key: str, noun: str) -> int:
    found = [index for index, one in enumerate(entries) if str(one) == key]
    if not found:
        raise HostedHarnessError(
            "hand_edit_target_not_found",
            f"No {noun} {key!r} in this draft; read the contract again",
            status_code=404,
        )
    if len(found) > 1:
        raise HostedHarnessError(
            "hand_edit_target_ambiguous",
            f"Two {noun}s read {key!r}; change them in chat",
            status_code=422,
        )
    return found[0]


def _refuse_existing(entries: list[Any], text: str, kind: str) -> None:
    if any(str(one).strip().casefold() == text.strip().casefold() for one in entries):
        raise HostedHarnessError(
            f"{kind}_exists",
            f"The contract already has the {_NOUNS[kind]} {text!r}",
            status_code=422,
        )


def _no_change() -> HostedHarnessError:
    return HostedHarnessError(
        "hand_edit_no_change",
        "This leaves the contract as it is",
        status_code=422,
    )


# --- checks before writing --------------------------------------------------------------------------------------


def _tool_names(contract: Any) -> set[str]:
    return {one.key for one in contract_list_items(contract)["tool"] if one is not None}


def _refuse_missing_tool(
    environment: HostedHarnessJob,
    contract: dict[str, Any],
    edited: dict[str, Any],
    rule: str,
) -> None:
    """A rule may not name a tool this draft removed: one the saved default or the draft has that the edited
    contract does not."""
    known = _tool_names(contract)
    if drafts.fresh_draft(environment, "environment") is not None:
        saved = piece_files(environment, "environment", environment.environment_version)
        try:
            known |= _tool_names(json.loads(saved.get("contract.json") or b"{}"))
        except (ValueError, AttributeError):
            pass
    missing = sorted(known - _tool_names(edited))
    named = [
        tool
        for tool in missing
        if detect_untestable_rules([{"id": "", "text": rule}], [], removed_tools={tool})
    ]
    if named:
        raise HostedHarnessError(
            "rule_names_missing_tool",
            f"This rule names {', '.join(named)}, which this draft removed",
            status_code=422,
            details={"tools": named, "rules": [rule]},
        )


def _refuse_tool_in_use(
    name: str,
    contract: dict[str, Any],
    environment_files: dict[str, bytes],
    suite_files: dict[str, bytes],
) -> None:
    """A tool stays while a scenario calls it, an actor joins on it, another tool needs it or a rule names it."""
    cast = cast_records(environment_files)
    by_id = {str(one.get("id")): one for one in cast if isinstance(one, dict)}
    scenario_names = sorted(
        scenario_label(document)
        for document in suite_documents(suite_files)
        if name in scenario_uses(document, by_id)["tool"]
    )
    joining = [
        one for one in cast if isinstance(one, dict) and triggered_on(one) == name
    ]
    actors = sorted(str(one.get("id") or "") for one in joining)
    tools = sorted(_tools_needing(build_proposal(contract, 0)["tools"], name))
    rules = [
        str(one["text"])
        for one in detect_untestable_rules(
            [
                {"id": item_id, "text": text}
                for item_id, text in numbered_items(
                    contract.get("hard_constraints"), "rule"
                )
            ],
            [],
            removed_tools={name},
        )
    ]
    uses = {
        "scenarios": scenario_names,
        "actors": sorted(
            str(one.get("name") or one.get("id") or "") for one in joining
        ),
        "tools": tools,
        "rules": [f'"{one}"' for one in rules],
    }
    if not any(uses.values()):
        return
    said = "; ".join(
        f"{label} {', '.join(names)}" for label, names in uses.items() if names
    )
    raise HostedHarnessError(
        "tool_in_use",
        f"{name} is still used by {said}; change those first",
        status_code=422,
        details={
            "scenario_names": scenario_names,
            "tools": tools,
            "actors": actors,
            "rules": rules,
        },
    )


# --- the record of an edit, and its undo ------------------------------------------------------------------------


def _said(
    kind: str,
    op: str,
    key_before: str | None,
    key_after: str | None,
    contract: Mapping[str, Any],
    fields: list[str],
) -> str:
    """The edit in words, as the review names its changes where it says them as one."""
    if kind == "rule" and op != "edit":
        text = str(key_after if op == "add" else key_before)
        action = "added" if op == "add" else "removed"
        return _summary(action, Item("rule", rule_key(text), "contract.json", text), [])
    if kind in _NOUNS:
        noun = _NOUNS[kind]
        if op == "edit":
            return f'Reword {noun} "{key_before}" to "{key_after}"'
        verb = "Add" if op == "add" else "Remove"
        return f'{verb} {noun} "{key_after if op == "add" else key_before}"'
    if kind == "objective":
        return f'Reword objective to "{key_after}"'
    tool = next(
        (
            one
            for one in contract.get("tools") or []
            if isinstance(one, dict) and str(one.get("name")) == key_before
        ),
        {},
    )
    item = Item("tool", str(key_before), "contract.json", tool)
    return _summary("removed" if op == "remove" else "changed", item, fields)


def _order(contract: Mapping[str, Any]) -> dict[str, list[str | None]]:
    """The item ids of the tool and rule lists, in order; None for an entry that is no item."""
    return {
        kind: [one.id if one is not None else None for one in entries]
        for kind, entries in contract_list_items(contract).items()
    }


def _changes(before: dict[str, Any], after: dict[str, Any]) -> list[HandEditChange]:
    """Every contract item the edit wrote, by the review's own item ids and digests."""
    was = {item.id: item for item in _contract_items(before)}
    now = {item.id: item for item in _contract_items(after)}
    order, lengths = _order(before), {k: len(v) for k, v in _order(after).items()}
    changes: list[HandEditChange] = []
    for item_id in sorted(set(was) | set(now)):
        old, new = was.get(item_id), now.get(item_id)
        if old is not None and new is not None and old.digest == new.digest:
            continue
        either = old if old is not None else new
        if either is None:
            continue
        ids = order.get(either.kind, [])
        index = ids.index(item_id) if old is not None and item_id in ids else None
        changes.append(
            HandEditChange(
                id=item_id,
                kind=either.kind,
                key=either.key,
                had=old is not None,
                before=copy.deepcopy(old.value) if old is not None else None,
                index=index,
                length=lengths.get(either.kind)
                if old is not None and new is None
                else None,
                after=new.digest if new is not None else None,
            )
        )
    return changes


def _restored(contract: dict[str, Any], record: HandEditRecord) -> dict[str, Any]:
    """The contract with each item the edit wrote put back as it was, at the position it held."""
    restored = copy.deepcopy(contract)
    fields = {"tool": "tools", "rule": "hard_constraints"}
    lists = {kind: list(restored.get(field) or []) for kind, field in fields.items()}
    returning: list[HandEditChange] = []
    for change in record.get("changes") or []:
        kind = change["kind"]
        if kind not in fields:
            if change["had"]:
                restored[change["key"]] = copy.deepcopy(change["before"])
            else:
                restored.pop(change["key"], None)
            continue
        # Only a list the edit wrote is written back, and it is one list from here on.
        restored[fields[kind]] = entries = lists[kind]
        at = _at(restored, kind, change["id"])
        if at is None:
            if change["had"]:
                returning.append(change)
        elif change["had"]:
            entries[at] = copy.deepcopy(change["before"])
        else:
            del entries[at]
    for change in sorted(returning, key=lambda one: one["index"] or 0):
        entries = lists[change["kind"]]
        entries.insert(
            min(change["index"] or 0, len(entries)), copy.deepcopy(change["before"])
        )
    if record.get("list_created") and not restored.get("hard_constraints"):
        restored.pop("hard_constraints", None)
    return restored


def _at(contract: Mapping[str, Any], kind: str, item_id: str) -> int | None:
    ids = _order(contract)[kind]
    return ids.index(item_id) if item_id in ids else None
