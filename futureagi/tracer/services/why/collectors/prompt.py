"""Prompt lane: new prompt versions, from Prompts and from the spans that ran
them."""

from django.db.models import Q

from model_hub.models import prompt_label
from model_hub.models.run_prompt import PromptVersion
from tracer.services.clickhouse.v2.query_builders.why_events import (
    prompt_linked_query,
    prompt_unlinked_query,
)
from tracer.services.why import lanes

FROM_PROMPTS = "from Prompts"
FROM_ATTRIBUTE = "from span attribute gen_ai.prompt.template.version"
# Spans linked at ingest to a version the project cannot see in Prompts: the
# version was deleted since, or its template is in another workspace.
FROM_LINK = "from span prompt version id, not found in Prompts"


def _pair(row) -> tuple[str, str] | None:
    """The template name and version an unlinked span sent, if any."""
    if row["version_id"] or not row["template_version"]:
        return None
    return row["template_name"], row["template_version"]


def _name(version) -> str:
    return f"{version.original_template.name} {version.template_version}"


# A version Prompts knows reads as the page names it, "Prompt v2.4"; its
# template's own name stays on the event as ``prompt_label``.
SHORT = "Prompt {}"


def _version_event(version, at, ramp=None) -> dict:
    ref = str(version.id)
    found = lanes.event(
        "prompt", ref, at, SHORT.format(version.template_version), FROM_PROMPTS, ref
    )
    found["ramp"] = ramp
    found["prompt_label"] = _name(version)
    return found


def _distinct(events: list[dict]) -> list[dict]:
    """Versions of two templates that would read the same ("Prompt v2" and
    "Prompt v2") keep their templates' names."""
    seen: dict[str, set[str]] = {}
    for event in events:
        if event.get("prompt_label"):
            seen.setdefault(event["label"], set()).add(event["prompt_label"])
    kept = []
    for event in events:
        full = event.get("prompt_label")
        if full and len(seen[event["label"]]) > 1:
            event = {**event, "label": full}
        kept.append(event)
    return kept


def _move_label(move) -> str:
    version = move.version.template_version
    if move.action == "remove":
        return f"{move.label.name} removed from {version}"
    return f"{move.label.name} → {version}"


SYSTEM_KEY = "system_key"


def _moved_by(move) -> str:
    """Where a label move was read, and who made it: "from Prompts, by Ana
    Ruiz", "from Prompts, by a system API key", or "from Prompts" when no
    one is named (the person was removed)."""
    if getattr(move, "actor_kind", "") == SYSTEM_KEY:
        return f"{FROM_PROMPTS}, by a system API key"
    actor = getattr(move, "actor", None)
    name = str(getattr(actor, "name", "") or "").strip()
    return f"{FROM_PROMPTS}, by {name}" if name else FROM_PROMPTS


def _label_moves(template_ids, start, end) -> list[dict]:
    """Label moves, read only when the label-history model is installed."""
    # Looked up by name so the type check passes whether or not that model
    # has been added yet.
    history = getattr(prompt_label, "PromptLabelEvent", None)
    if history is None:
        return []
    moves = history.objects.filter(
        version__original_template_id__in=template_ids, at__gte=start, at__lt=end
    ).select_related("version", "label", "actor")
    return [
        lanes.event(
            "prompt",
            f"label-{move.pk}",
            move.at,
            _move_label(move),
            _moved_by(move),
            ref=str(move.version_id),
        )
        for move in moves
    ]


def _template_scope(project) -> Q:
    """Templates the project's workspace sees, by the rule the Prompts
    managers apply: a workspace that is not the default one sees only its own
    templates; the default one (or a project without a workspace) sees the
    organization's default-workspace templates and those without one."""
    workspace = project.workspace
    if workspace is not None and not workspace.is_default:
        return Q(original_template__workspace_id=workspace.id)
    return Q(original_template__workspace__isnull=True) | Q(
        original_template__workspace__is_default=True,
        original_template__workspace__organization_id=project.organization_id,
    )


def _known_versions(project, linked, pairs) -> dict:
    """Versions Prompts knows: the linked ids, and the exact name and version
    pairs unlinked spans sent, from live templates of the project's
    organization that its workspace sees."""
    by_pair = Q(
        original_template__name__in={name for name, _ in pairs},
        template_version__in={version for _, version in pairs},
    )
    known = PromptVersion.no_workspace_objects.filter(
        Q(id__in=linked) | by_pair,
        _template_scope(project),
        original_template__organization_id=project.organization_id,
        original_template__deleted=False,
    ).select_related("original_template")
    return {
        str(version.id): version
        for version in known
        if str(version.id) in linked
        or (
            version.original_template is not None
            and (version.original_template.name, version.template_version) in pairs
        )
    }


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when no LLM span names a prompt) and its events.

    The ramps read from ``lanes.LOOKBACK`` before ``start``, so a version
    that already ran then is not reported as new.
    """
    since = start - lanes.LOOKBACK
    rows = [
        *run(*prompt_linked_query(project.id, since, end)),
        *run(*prompt_unlinked_query(project.id, since, end)),
    ]
    linked = {row["version_id"] for row in rows} - {""}
    pairs = {_pair(row) for row in rows} - {None}
    if not linked and not pairs:
        return "", []
    if len(linked) + len(pairs) > lanes.MAX_KEYS:
        raise lanes.TooManyKeys(f"{len(linked) + len(pairs)} prompt versions")
    versions = _known_versions(project, linked, pairs)
    # A span left unlinked when its label moved still ran a version Prompts
    # knows: count it as that version, so the move is not a new prompt.
    by_pair: dict[tuple[str, str], str] = {
        (version.original_template.name, version.template_version): key
        for key, version in versions.items()
    }
    unknown: dict[str, str] = {}

    def key_of(row) -> str:
        pair = _pair(row)
        if pair is None:
            return str(row["version_id"])
        if pair in by_pair:
            return by_pair[pair]
        key = f"attr:{pair[0]}@{pair[1]}"
        unknown[key] = f"{pair[0]} {pair[1]}"
        return key

    events = []
    for key, first, ramp in lanes.appeared(rows, key_of, start):
        if key in versions:
            events.append(_version_event(versions[key], first, ramp))
            continue
        if key in unknown:
            name, origin, ref = unknown[key], FROM_ATTRIBUTE, ""
        else:
            name, origin, ref = f"Prompt version {key}", FROM_LINK, ""
        events.append(lanes.event("prompt", key, first, name, origin, ref, ramp))
    # Versions made in Prompts during the window that no span ran yet.
    reported = {event["ref"] for event in events}
    template_ids = {version.original_template_id for version in versions.values()}
    created = PromptVersion.no_workspace_objects.filter(
        original_template_id__in=template_ids,
        is_draft=False,
        created_at__gte=start,
        created_at__lt=end,
    ).select_related("original_template")
    for version in created:
        if str(version.id) not in reported:
            events.append(_version_event(version, version.created_at))
    events = _distinct(events)
    events.extend(_label_moves(template_ids, start, end))
    if versions:
        return FROM_PROMPTS, events
    return (FROM_ATTRIBUTE if pairs else FROM_LINK), events
