"""What a reviewed save leaves on its versions: the name and summary, the proofs no accepted change touched, and
where each change came from."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from simulate.services.harness_versioning.references import ALL
from simulate.services.harness_versioning.review_items import (
    ChangeSource,
    SavedChange,
    SourceAgent,
    SourceUsed,
    UsedFile,
    item_index,
    saved_changes,
    whole_documents,
)
from simulate.services.harness_versioning.versions import _validation_status

SUMMARY_ITEMS = 5


def review_summary(changes: list[SavedChange]) -> str:
    """A saved version's summary, from what the person accepted: the first few changes and how many more."""
    accepted = [one["summary"] for one in changes if one["decision"] == "accepted"]
    head = "; ".join(accepted[:SUMMARY_ITEMS])
    more = len(accepted) - SUMMARY_ITEMS
    return head + (f"; and {more} more" if more > 0 else "")


def member_names(key: str, content: Any) -> set[str]:
    """Every name a suite member answers to, normalised: its own name and its folder. A rename keeps the scenario key
    under a new name and folder, and a suffixed key (`late-refund-2`) keeps the name and folder it was given
    (`late_refund`), so the key alone never names it the way a reviewed change does."""
    from simulate.services.harness_starting_records import scenario_token

    fields = content if isinstance(content, Mapping) else {}
    return {
        token
        for token in (
            scenario_token(fields.get("name")),
            scenario_token(fields.get("folder")),
        )
        if token
    }


def touched_members(touched: set[str], members: list[tuple[str, Any]]) -> set[str]:
    """The member keys a reviewed change reaches, from the normalised names it gives (``touched``, folder names as
    the review reads them): every member whose name or folder is one of them. A name more than one member answers
    to reaches all of them. The scenario key is only a fallback, for a name no member answers to by name or folder
    (a key kept after a rename must not reach a later scenario that took the old name)."""
    from simulate.services.harness_starting_records import scenario_token

    named = {key: member_names(key, content) for key, content in members}
    answered = {token for names in named.values() for token in names} & touched
    found = {key for key, names in named.items() if names & touched}
    unanswered = touched - answered
    return found | {key for key, _ in members if scenario_token(key) in unanswered}


def carry_untouched_proofs(
    parent: Any, version: Any, suite_version: Any, reviewed: list[SavedChange]
) -> None:
    """Scenarios no accepted change touched keep the proofs they had against the environment version this one came
    from. A graded change that may touch every scenario (a rule, a contract field, a world file) carries nothing; a
    graded change naming a scenario no member of the suite answers to (one only in an open draft) drops no carried
    proof. A change no check reads (graded false: an actor share alone, a scenario rename alone) touches nothing, as
    the warnings read it, so every proof it does not name is carried.
    """
    from simulate.models import HarnessSuiteValidation

    accepted = [
        one
        for one in reviewed
        if one["decision"] == "accepted" and one.get("graded", True)
    ]
    if (
        parent is None
        or suite_version is None
        or any(one["affects"] == ALL for one in accepted)
    ):
        return
    earlier = HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=suite_version, environment_version=parent
    ).first()
    if earlier is None or not isinstance(earlier.proofs, dict):
        return
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.versions import suite_cases

    # A change names a scenario by its folder; a proof by the member's key, the one `record_proofs` stores it under.
    # Each touched folder is read as every member answering to it (its name or folder, else its key), so a renamed or
    # suffixed-key scenario loses its proof too. A touched name nothing here answers to (a scenario only in an open
    # suite draft, or one rejected) owns no carried proof, so it drops nothing.
    touched = {
        token
        for one in accepted
        for key in one["affects"] or []
        if (token := scenario_token(key))
    }
    members = [(key, content) for key, _, content in suite_cases(suite_version)]
    # A touched name that is no member's key still drops a proof stored under that name, as a proof for a case the
    # suite no longer lists must not outlive a change to it.
    member_keys = {scenario_token(key) for key, _ in members}
    reached = {scenario_token(key) for key in touched_members(touched, members)}
    dropped = reached | (touched - member_keys)
    kept = {
        key: proof
        for key, proof in earlier.proofs.items()
        if scenario_token(key) not in dropped
    }
    if not kept:
        return
    # Read against every member of the suite, as `record_proofs` reads it: a case the parent never proved keeps the
    # carried pair short of passed, and a pair none of whose carried proofs passes reads failed.
    status = _validation_status(kept, [key for key, _ in members])
    HarnessSuiteValidation.no_workspace_objects.get_or_create(
        suite_version=suite_version,
        environment_version=version,
        defaults={
            "status": status,
            "proofs": kept,
            "job": earlier.job,
            "proved_at": earlier.proved_at,
        },
    )


def store_revalidate_keys(version: Any, suite_version: Any) -> bool:
    """Keep, on each accepted graded change of ``version``, the keys of the suite's members its folder names reach
    now. A later suite Save can rename a member, but its key stays, so the run warning still lists it. Returns whether
    ``version.documents`` changed."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.versions import suite_cases

    documents = version.documents
    found = documents.get("review_changes") if isinstance(documents, Mapping) else None
    if suite_version is None or not isinstance(found, list):
        return False
    members = [(key, content) for key, _, content in suite_cases(suite_version)]
    entries: list[Any] = []
    changed = False
    for one in found:
        if (
            isinstance(one, Mapping)
            and one.get("decision") != "rejected"
            and one.get("graded") is True
        ):
            tokens = {scenario_token(name) for name in one.get("revalidate") or []}
            keys = sorted(touched_members(tokens, members))
            if keys:
                one = {**one, "revalidate_keys": keys}
                changed = True
        entries.append(one)
    if changed:
        version.documents = {**documents, "review_changes": entries}
    return changed


def name_saved(activated: Mapping[str, tuple[Any, bool]], *, name: str) -> None:
    """Give each version a save created the person's name and, when it was reviewed, a summary of what they
    accepted. A version the save reused keeps what it had."""
    for version, created in activated.values():
        if not created:
            continue
        fields: list[str] = []
        if name:
            version.name, fields = name[:80], [*fields, "name"]
        reviewed = saved_changes(version.documents)
        if reviewed:
            version.summary, fields = (
                review_summary(reviewed)[:1024],
                [
                    *fields,
                    "summary",
                ],
            )
            if version.__class__.__name__ == "HarnessEnvironmentVersion":
                if store_revalidate_keys(version, version.job.suite_version):
                    fields = [*fields, "documents"]
                carry_untouched_proofs(
                    version.parent, version, version.job.suite_version, reviewed
                )
        if fields:
            version.save(update_fields=[*fields, "updated_at"])


SOURCES_PER_CHANGE = 20


def _file_name(file_id: str) -> str:
    """The last part of a file's path or address, without a query or fragment; the id itself when it has none."""
    return re.split(r"[\\/]", re.split(r"[?#]", file_id, maxsplit=1)[0])[-1] or file_id


def record_sources(
    provenance: dict[str, list[ChangeSource]] | None,
    before: Mapping[str, bytes],
    after: Mapping[str, bytes],
    *,
    origin: str,
    user: Any,
    revision: int,
    at: str,
    message_id: str = "",
    used_files: list[UsedFile] | None = None,
) -> dict[str, list[ChangeSource]]:
    """Where each change came from: every item this write moved gets one source (who, through what, at which draft
    revision), appended to the sources it already had. A retried write at the same revision adds nothing. A chat
    write names the person's message it answered (`message_id`); a file import names each file and row it read
    (`used_files`, each `{"file_id", "row", "name"}`, the row ``None`` for a whole file and the name, when not given,
    the last part of the file's path)."""
    out = {key: list(value) for key, value in (provenance or {}).items()}
    whole = whole_documents(before, after)
    old, new = item_index(before, whole), item_index(after, whole)
    moved = sorted(
        item_id
        for item_id in set(old) | set(new)
        if (old[item_id].digest if item_id in old else None)
        != (new[item_id].digest if item_id in new else None)
    )
    person = str(getattr(user, "id", "") or "") if user is not None else ""
    if message_id:
        # A chat change belongs to the person whose message it answered, made through the harness.
        agent = SourceAgent(kind="harness", on_behalf_of=person)
        used = [SourceUsed(kind="message", id=message_id)]
    else:
        used = []
        agent = (
            SourceAgent(kind="user", user_id=person)
            if user is not None
            else SourceAgent(kind="harness")
        )
    used = [
        *used,
        *(
            SourceUsed(
                kind="file",
                id=str(one["file_id"]),
                row=one.get("row"),
                name=str(one.get("name") or _file_name(str(one["file_id"]))),
            )
            for one in used_files or []
            if one.get("file_id")
        ),
    ]
    source = ChangeSource(origin=origin, agent=agent, at=at, draft_revision=revision)
    if used:
        source["used"] = list(used)
    for item_id in moved:
        listed = out.setdefault(item_id, [])
        if any(one.get("draft_revision") == revision for one in listed):
            continue
        listed.append(source)
        del listed[:-SOURCES_PER_CHANGE]
    return out
