from __future__ import annotations

import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.models import (
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services.harness_design_review import _mentions
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from accounts.models.user import User

logger = structlog.get_logger(__name__)

EDITS_KEY = "design_edits"
AWAITING_APPROVAL = "awaiting_approval"
APPROVED = "approved"
CLOSED = "closed"
STATUSES = (AWAITING_APPROVAL, APPROVED, CLOSED)
OPS = ("remove", "edit")
SECTIONS = ("records", "tools", "rules", "people", "use_cases")
NAMED_SECTIONS = ("records", "tools")
MAX_RULE_CHARS = 2000
APPROVE_ANSWER = "Build this"
APPROVALS = frozenset(
    {"approve", "Build this", "Build this: Approve the design and start building"}
)
_ENDED = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_CLOSED_REPLY_CODES = frozenset(
    {"conversation_reply_target_invalid", "conversation_question_closed"}
)
_ITEM_WORDS = {
    "records": "record",
    "tools": "tool",
    "rules": "rule",
    "people": "person",
    "use_cases": "use case",
}


def _stored(job: HostedHarnessJob) -> dict[str, Any] | None:
    record = ((job.payload or {}).get("metadata") or {}).get(EDITS_KEY)
    return record if isinstance(record, dict) else None


def _write(job: HostedHarnessJob, record: dict[str, Any]) -> None:
    payload = dict(job.payload or {})
    payload["metadata"] = {**(payload.get("metadata") or {}), EDITS_KEY: record}
    job.payload = payload


def _open_question(job: HostedHarnessJob) -> dict[str, Any] | None:
    if job.state in _ENDED:
        return None
    conversation = (
        HostedHarnessConversation.no_workspace_objects.filter(job=job)
        .only("blocking_input")
        .first()
    )
    question = getattr(conversation, "blocking_input", None) or {}
    if not isinstance(question.get("design_proposal"), dict) or not question.get(
        "message_id"
    ):
        return None
    return question


def _offer(question: dict[str, Any] | None) -> dict[str, Any] | None:
    offer = (question or {}).get("design_edits")
    if (
        not isinstance(offer, dict)
        or offer.get("accepted") is not True
        or not isinstance(offer.get("proposal_digest"), str)
        or not offer["proposal_digest"]
    ):
        return None
    return offer


def _fresh(question: dict[str, Any] | None) -> dict[str, Any]:
    offer = _offer(question) or {}
    return {
        "question_id": str((question or {}).get("message_id") or "") or None,
        "proposal_digest": str(offer.get("proposal_digest") or ""),
        "edits": [],
        "status": AWAITING_APPROVAL,
    }


def _current(
    stored: dict[str, Any] | None, question: dict[str, Any] | None
) -> dict[str, Any]:
    """The edits made to the proposal the open question shows. Edits carried from a
    continued design apply once the same proposal is asked again."""
    offer = _offer(question)
    if stored is None or offer is None or question is None:
        return _fresh(question)
    asked = str(question["message_id"])
    same_question = stored.get("question_id") in (asked, None)
    if not same_question or stored.get("proposal_digest") != offer["proposal_digest"]:
        fresh = _fresh(question)
        if stored.get("refused"):
            fresh["refused"] = stored["refused"]
        return fresh
    return {**stored, "question_id": asked}


def _revision(record: dict[str, Any]) -> str:
    body = json.dumps(
        {
            "status": record.get("status") or AWAITING_APPROVAL,
            "question_id": record.get("question_id"),
            "proposal_digest": record.get("proposal_digest") or "",
            "edits": record.get("edits") or [],
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _items(question: dict[str, Any], section: str) -> list[str]:
    items = (question.get("design_proposal") or {}).get(section) or []
    return [str(item) for item in items] if isinstance(items, list) else []


def _name(item: str) -> str:
    return item.split("(", 1)[0].strip()


def _removed(edits: list[dict[str, Any]]) -> set[tuple[str, int]]:
    return {
        (edit["section"], edit["index"]) for edit in edits if edit["op"] == "remove"
    }


def _document(
    job: HostedHarnessJob,
    record: dict[str, Any],
    status: str,
    question: dict[str, Any] | None,
) -> dict[str, Any]:
    offer = _offer(question)
    return {
        "environment_id": str(job.id),
        "status": status,
        "accepted": offer is not None and status == AWAITING_APPROVAL,
        "question_id": record.get("question_id"),
        "proposal_digest": record.get("proposal_digest") or "",
        "max_rule_chars": min(
            int((offer or {}).get("max_rule_chars") or MAX_RULE_CHARS), MAX_RULE_CHARS
        ),
        "edits": record.get("edits") or [],
        "revision": _revision(record),
        "approved_at": record.get("approved_at"),
        "refused": record.get("refused"),
    }


def record_refusal(job_id: Any, refused: dict[str, Any]) -> None:
    """The builder's reason for refusing the person's approved changes, shown with the next
    question so the changes do not vanish without a word."""
    with transaction.atomic():
        job = HostedHarnessJob.objects.select_for_update().filter(id=job_id).first()
        if job is None:
            return
        stored = _stored(job)
        if stored is None:
            return
        _write(
            job,
            {
                **stored,
                "refused": {
                    "code": str(refused.get("code") or ""),
                    "message": str(refused.get("message") or ""),
                },
            },
        )
        job.save(update_fields=["payload", "updated_at"])


def edits_document(job: HostedHarnessJob) -> dict[str, Any]:
    question = _open_question(job)
    stored = _stored(job)
    if question is None:
        if stored is not None and stored.get("status") == APPROVED:
            return _document(job, stored, APPROVED, None)
        return _document(job, _fresh(None), CLOSED, None)
    record = _current(stored, question)
    return _document(job, record, AWAITING_APPROVAL, question)


def _locked(
    job: HostedHarnessJob,
) -> tuple[HostedHarnessJob, dict[str, Any], dict[str, Any]]:
    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
    question = _open_question(locked)
    stored = _stored(locked)
    if question is None:
        if stored is not None and stored.get("status") == APPROVED:
            raise HostedHarnessError(
                "design_review_closed",
                "This design was already approved",
                status_code=409,
            )
        raise HostedHarnessError(
            "design_review_changed",
            "The builder is no longer waiting on this design; look it over again",
            status_code=409,
        )
    if _offer(question) is None:
        raise HostedHarnessError(
            "design_edits_unavailable",
            "This builder can't take changes on the page; say what to change in the chat",
            status_code=409,
        )
    return locked, question, _current(stored, question)


def _validate(
    question: dict[str, Any],
    edits: list[dict[str, Any]],
    edit: dict[str, Any],
) -> None:
    offer = _offer(question) or {}
    section, index = edit["section"], edit["index"]
    offered = offer.get("sections")
    if section not in SECTIONS or (
        isinstance(offered, list) and section not in offered
    ):
        raise HostedHarnessError(
            "design_edit_invalid",
            f"{section} can't be changed on this design",
            status_code=422,
        )
    if edit["op"] == "edit" and section != "rules":
        raise HostedHarnessError(
            "design_edit_invalid",
            "Only rules can be reworded; other changes go through the builder",
            status_code=422,
        )
    items = _items(question, section)
    if not 0 <= index < len(items):
        raise HostedHarnessError(
            "design_item_not_found",
            f"No {_ITEM_WORDS[section]} at {index} in this design",
            status_code=404,
        )
    removed = _removed(edits)
    if (section, index) in removed:
        raise HostedHarnessError(
            "design_edit_invalid",
            f"That {_ITEM_WORDS[section]} is already removed",
            status_code=422,
        )
    if edit["op"] == "edit" and len(edit["text"]) > min(
        int(offer.get("max_rule_chars") or MAX_RULE_CHARS), MAX_RULE_CHARS
    ):
        raise HostedHarnessError(
            "design_edit_invalid",
            f"A rule can be at most {MAX_RULE_CHARS} characters",
            status_code=422,
        )
    if edit["op"] == "remove" and section == "use_cases":
        kept = [
            at
            for at in range(len(items))
            if ("use_cases", at) not in removed and at != index
        ]
        if not kept:
            raise HostedHarnessError(
                "design_keep_one_use_case",
                "Keep at least one use case, or there is nothing to test",
                status_code=422,
            )


def add_edit(
    job: HostedHarnessJob,
    *,
    op: str,
    section: str,
    index: int,
    text: str | None,
    user: User,
) -> HostedHarnessJob:
    """Record one change to the proposal the builder is asking about; a rule reworded
    again replaces its earlier wording."""
    with transaction.atomic():
        locked, question, record = _locked(job)
        change: dict[str, Any] = {"op": op, "section": section, "index": int(index)}
        if op == "edit":
            change["text"] = str(text or "").strip()
        edits = [
            one
            for one in record.get("edits") or []
            if not (
                op == "edit"
                and one["op"] == "edit"
                and (one["section"], one["index"]) == (section, change["index"])
            )
        ]
        _validate(question, edits, change)
        change.update(
            edit_id=uuid.uuid4().hex,
            by=str(user.pk or ""),
            at=timezone.now().isoformat(),
        )
        _write(locked, {**record, "edits": [*edits, change]})
        locked.save(update_fields=["payload", "updated_at"])
    return locked


def undo_edit(job: HostedHarnessJob, edit_id: str, *, user: User) -> HostedHarnessJob:
    with transaction.atomic():
        locked, _question, record = _locked(job)
        edits = list(record.get("edits") or [])
        at = next(
            (at for at, edit in enumerate(edits) if edit.get("edit_id") == edit_id),
            None,
        )
        if at is None:
            raise HostedHarnessError(
                "design_edit_gone",
                "This change was already undone or replaced",
                status_code=409,
            )
        undone = edits.pop(at)
        _write(locked, {**record, "edits": edits})
        locked.save(update_fields=["payload", "updated_at"])
    logger.info(
        "design_edit_undone",
        environment_id=str(job.id),
        user_id=str(user.pk or ""),
        op=undone["op"],
        section=undone["section"],
    )
    return locked


def impact(job: HostedHarnessJob, section: str, index: int) -> dict[str, Any]:
    """What else in the proposal names a record or tool, read from the proposal's own
    words; a scratch proposal says nothing more about how its tools use the records."""
    question = _open_question(job)
    if question is None:
        raise HostedHarnessError(
            "design_review_changed",
            "The builder is no longer waiting on this design; look it over again",
            status_code=409,
        )
    items = _items(question, section)
    if not 0 <= index < len(items):
        raise HostedHarnessError(
            "design_item_not_found",
            f"No {_ITEM_WORDS[section]} at {index} in this design",
            status_code=404,
        )
    removed = _removed(_current(_stored(job), question).get("edits") or [])
    name = _name(items[index])
    aliases = {name, name.replace("_", " ")}
    tools = [
        {
            "name": _name(tool),
            "reason": f"reads or changes {name}"
            if section == "records"
            else f"names {name}",
        }
        for at, tool in enumerate(_items(question, "tools"))
        if ("tools", at) not in removed
        and not (section == "tools" and at == index)
        and _mentions(tool, name)
    ]
    rules = [
        {"index": at, "text": rule}
        for at, rule in enumerate(_items(question, "rules"))
        if ("rules", at) not in removed
        and any(_mentions(rule, alias) for alias in aliases)
    ]
    return {"section": section, "index": index, "tools": tools, "rules": rules}


def _reply_edits(edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The changes as the builder takes them: one per item, a removal over a rewording."""
    chosen: dict[tuple[str, int], dict[str, Any]] = {}
    for edit in edits:
        key = (edit["section"], edit["index"])
        if edit["op"] == "remove":
            chosen[key] = {"op": "remove", "section": key[0], "index": key[1]}
        elif chosen.get(key, {}).get("op") != "remove":
            chosen[key] = {
                "op": "edit",
                "section": key[0],
                "index": key[1],
                "text": edit["text"],
            }
    return [
        chosen[key]
        for key in sorted(chosen, key=lambda one: (SECTIONS.index(one[0]), one[1]))
    ]


def _offers_approval(question: dict[str, Any]) -> bool:
    for option in question.get("options") or []:
        if isinstance(option, dict):
            if option.get("id") == "approve" or option.get("label") == APPROVE_ANSWER:
                return True
        elif str(option) in APPROVALS:
            return True
    return False


def _approver(user: User) -> dict[str, str] | None:
    if not user.pk:
        return None
    name = getattr(user, "name", "") or getattr(user, "email", "")
    return {"id": str(user.pk), "name": str(name or "")}


def _schedule(conversation_id: str, base_url: str) -> None:
    from simulate.tasks.hosted_harness_conversation import (
        schedule_conversation_runtime,
    )

    try:
        schedule_conversation_runtime(conversation_id, base_url)
    except Exception:  # noqa: BLE001 - the queued reply waits for stalled-chat recovery
        logger.warning(
            "design_edits_reply_not_scheduled",
            conversation_id=conversation_id,
            exc_info=True,
        )


def approve(
    job: HostedHarnessJob, *, user: User, revision: str, base_url: str
) -> HostedHarnessJob:
    """Answer the builder's design question with the approval and the changes made on
    the page, mapped to the positions in the proposal it asked about. Refused with 409
    when the design moved on since ``revision`` was read, or was already approved."""
    from simulate.services.hosted_harness_conversation import enqueue_message

    with transaction.atomic():
        locked, question, record = _locked(job)
        if _revision(record) != revision:
            raise HostedHarnessError(
                "design_review_changed",
                "This design changed since you opened it; look it over again and approve",
                status_code=409,
            )
        if (question.get("design_proposal") or {}).get("dependencies"):
            raise HostedHarnessError(
                "design_dependencies_open",
                "Settle what can't be built here before approving",
                status_code=409,
            )
        if not _offers_approval(question):
            raise HostedHarnessError(
                "design_approve_not_offered",
                "The builder isn't asking to approve this design yet; answer its "
                "question in the chat first",
                status_code=409,
            )
        edits = record.get("edits") or []
        try:
            conversation, message, _created = enqueue_message(
                locked,
                content=APPROVE_ANSWER,
                client_request_id=f"design-approve-{uuid.uuid4().hex}",
                kind="user_response",
                reply_to=uuid.UUID(str(question["message_id"])),
                payload=(
                    {
                        EDITS_KEY: {
                            "proposal_digest": record["proposal_digest"],
                            "edits": _reply_edits(edits),
                        }
                    }
                    if edits
                    else None
                ),
                server_payload={"_author_id": str(user.pk or "")},
            )
        except HostedHarnessError as exc:
            if exc.code not in _CLOSED_REPLY_CODES:
                raise
            raise HostedHarnessError(
                "design_review_changed",
                "The builder is no longer waiting on this design; look it over again",
                status_code=409,
            ) from exc
        _write(
            locked,
            {
                **record,
                "status": APPROVED,
                "approved_by": _approver(user),
                "approved_at": timezone.now().isoformat(),
                "reply_message_id": str(message.id),
            },
        )
        locked.save(update_fields=["payload", "updated_at"])
        conversation_id = str(conversation.id)
        transaction.on_commit(lambda: _schedule(conversation_id, base_url))
    logger.info(
        "design_edits_approved",
        environment_id=str(job.id),
        user_id=str(user.pk or ""),
        edits=len(edits),
    )
    return locked


def _change_lines(question: dict[str, Any], edits: list[dict[str, Any]]) -> str:
    lines = []
    for change in _reply_edits(edits):
        section, index = change["section"], change["index"]
        items = _items(question, section)
        item = items[index] if index < len(items) else ""
        shown = _name(item) if section in NAMED_SECTIONS else item
        if change["op"] == "edit":
            lines.append(f"- rule {index + 1} now reads: {change['text']}")
        elif section == "rules":
            lines.append(f"- remove rule {index + 1}: {shown}")
        else:
            lines.append(f"- remove {_ITEM_WORDS[section]} {shown}")
    return "Also:\n" + "\n".join(lines)


def fold_into_reply(
    job: HostedHarnessJob,
    *,
    content: str,
    reply_to: Any,
    client_request_id: str,
) -> str:
    """A chat answer to the design question while the page holds changes: an approval is
    refused, since it would build the design without them; anything else carries them as
    plain lines, and the page starts again from the builder's next proposal. Called in the
    transaction that queues the answer."""
    if reply_to is None:
        return content
    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
    sent = (
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=locked, client_request_id=client_request_id
        )
        .only("content")
        .first()
    )
    if sent is not None:
        return sent.content if sent.content.startswith(content) else content
    question = _open_question(locked)
    if question is None or str(question["message_id"]) != str(reply_to):
        return content
    record = _current(_stored(locked), question)
    edits = record.get("edits") or []
    if not edits:
        return content
    if content.strip() in APPROVALS:
        raise HostedHarnessError(
            "design_edits_pending",
            "Approve on the design page so your changes are built with it",
            status_code=409,
        )
    _write(locked, {**record, "edits": []})
    locked.save(update_fields=["payload", "updated_at"])
    logger.info(
        "design_edits_sent_with_change",
        environment_id=str(job.id),
        edits=len(edits),
    )
    return f"{content}\n\n{_change_lines(question, edits)}"


def carried_edits(job: HostedHarnessJob) -> dict[str, Any] | None:
    """The changes a parked design held, for the design that continues it; they apply
    once the builder asks about the same proposal again."""
    stored = _stored(job)
    if (
        stored is None
        or stored.get("status") != AWAITING_APPROVAL
        or not stored.get("edits")
        or not stored.get("proposal_digest")
    ):
        return None
    return {
        "question_id": None,
        "proposal_digest": stored["proposal_digest"],
        "edits": stored["edits"],
        "status": AWAITING_APPROVAL,
        "carried_from": str(job.id),
    }
