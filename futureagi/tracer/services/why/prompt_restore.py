"""What Restore offers on a completed explanation whose cause is a prompt
version Prompts knows: the version's template, the version that caused the
change, and the version Restore makes the template's default again.

The earlier version is the newest non-draft version of the same template
created before the cause, among the versions the project sees in Prompts
(compare's rule: live templates of the project's organization that its
workspace sees). A label move is not a new version, so it is never offered;
nor is a cause the snapshot does not name by a version id, nor one that moved
the number because it ran less (``explain.ran_less``): the version before it
is what brought the number down.

The plan is read live, never saved with the snapshot: whether a version is
the default can change after the explanation was written.
"""

from typing import Any, TypedDict
from uuid import UUID

from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services.why import compare, explain

PROMPT = "prompt"
# A label move's event key, as the prompt lane names it ("label-<pk>").
LABEL_MOVE = "label-"


class PromptVersionRef(TypedDict):
    id: str
    version: str
    is_default: bool


class PromptRestore(TypedDict):
    template_id: str
    template_name: str
    cause: PromptVersionRef
    restore: PromptVersionRef


def _uuid(value: Any) -> UUID | None:
    """``value`` as a UUID, or None for anything else (an attribute key, an
    empty ref)."""
    if not isinstance(value, str | UUID) or not str(value):
        return None
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _cause_event(result: Any) -> dict | None:
    """The event the snapshot names as its cause, or None."""
    if not isinstance(result, dict):
        return None
    lead = result.get("cause_event_id")
    events = result.get("events")
    if not isinstance(lead, str) or not lead or not isinstance(events, list):
        return None
    for event in events:
        if isinstance(event, dict) and event.get("id") == lead:
            return event
    return None


def _label_move(event_id: str) -> bool:
    """Whether the event is a label moving to a version, not a new version:
    its id is ``prompt:label-<pk>:<time>``."""
    _, _, key = event_id.partition(":")
    return event_id.startswith(LABEL_MOVE) or key.startswith(LABEL_MOVE)


def _ref(version: Any) -> PromptVersionRef:
    return {
        "id": str(version.id),
        "version": str(version.template_version),
        "is_default": bool(version.is_default),
    }


def plan(explanation: WhyExplanation) -> PromptRestore | None:
    """The template, the cause and the version to restore, or None when the
    explanation is not completed, its cause is not a prompt version the
    project sees, or that template has no earlier non-draft version."""
    if explanation.status != COMPLETED:
        return None
    event = _cause_event(explanation.result)
    if event is None or event.get("kind") != PROMPT:
        return None
    if _label_move(str(event.get("id") or "")):
        return None
    comparisons = explanation.result.get("comparisons") or {}
    if explain.ran_less(comparisons.get(event["id"])):
        return None
    ref = _uuid(event.get("ref"))
    if ref is None:
        return None
    visible = compare._versions(explanation.project).filter(deleted=False)
    cause = visible.filter(id=ref).select_related("original_template").first()
    if cause is None or cause.original_template is None:
        return None
    previous = (
        visible.filter(
            original_template_id=cause.original_template_id,
            is_draft=False,
            created_at__lt=cause.created_at,
        )
        .exclude(id=cause.id)
        .order_by("-created_at")
        .first()
    )
    if previous is None:
        return None
    template = cause.original_template
    return {
        "template_id": str(template.id),
        "template_name": str(template.name or ""),
        "cause": _ref(cause),
        "restore": _ref(previous),
    }
