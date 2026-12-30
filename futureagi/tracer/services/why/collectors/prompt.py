"""Prompt lane: new prompt versions, from Prompts and from the spans that ran
them. A version Prompts knows carries the lines it changed from the version
before it in its template (``diff``), as the explainer's prompt diff shows
them."""

import difflib

from django.db.models import Q

from model_hub.models import prompt_label
from model_hub.models.run_prompt import PromptVersion
from tracer.services.trajectdb.query_builders.why_events import (
    prompt_linked_query,
    prompt_unlinked_query,
    timed_rows,
)
from tracer.services.why import lanes
from tracer.utils.prompt_linking import prompt_template_scope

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


# A version's text is read for at most this many lines, its diff keeps at
# most this many changed lines, each cut to this many characters: the
# explainer shows the change, not a file, and the diff rides in every read
# of the lane and every saved explanation.
TEXT_LINES = 400
DIFF_LINES = 60
LINE_CHARS = 300


def _cut(line: str) -> str:
    return line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1] + "…"


def _text_lines(snapshot) -> list[str]:
    """A prompt version's messages as lines of text, in order: each message's
    text (a string, or its text parts), blank lines left out."""
    messages = snapshot.get("messages") if isinstance(snapshot, dict) else snapshot
    lines: list[str] = []
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) else None
        parts = content if isinstance(content, list) else [content]
        for part in parts:
            text = part.get("text") if isinstance(part, dict) else part
            if isinstance(text, str):
                lines.extend(line.rstrip() for line in text.splitlines())
    return [line for line in lines if line.strip()][:TEXT_LINES]


def version_diff(before, after) -> list[dict] | None:
    """The lines ``after`` changed from ``before`` (two prompt config
    snapshots): ``{"op": "-", "text"}`` for a line taken out and ``{"op": "+",
    "text"}`` for one put in, in order. None when nothing changed or neither
    has text."""
    old, new = _text_lines(before), _text_lines(after)
    if not old and not new:
        return None
    changed: list[dict] = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        changed.extend({"op": "-", "text": _cut(line)} for line in old[i1:i2])
        changed.extend({"op": "+", "text": _cut(line)} for line in new[j1:j2])
    return changed[:DIFF_LINES] or None


def _is_label_move(event: dict) -> bool:
    return str(event.get("id") or "").startswith("prompt:label-")


def _add_diffs(events: list[dict], template_ids) -> None:
    """Each version event Prompts knows gets the lines it changed from the
    non-draft version made before it in its template; a label move names a
    version, not a change, and gets none. Two reads: every version's id and
    time, then the texts of the versions compared."""
    versions = [e for e in events if e.get("ref") and not _is_label_move(e)]
    wanted = {event["ref"] for event in versions}
    if not wanted or not template_ids:
        return
    rows = (
        PromptVersion.no_workspace_objects.filter(
            original_template_id__in=template_ids, is_draft=False, deleted=False
        )
        .order_by("original_template_id", "created_at")
        .values_list("id", "original_template_id")
    )
    previous: dict[str, str] = {}
    last: dict = {}
    for version_id, template_id in rows:
        key = str(version_id)
        if key in wanted and template_id in last:
            previous[key] = last[template_id]
        last[template_id] = key
    if not previous:
        return
    texts: dict = dict(
        PromptVersion.no_workspace_objects.filter(
            id__in={*previous, *previous.values()}
        ).values_list("id", "prompt_config_snapshot")
    )
    texts = {str(key): value for key, value in texts.items()}
    for event in versions:
        before = previous.get(event.get("ref") or "")
        if before is not None:
            event["diff"] = version_diff(texts.get(before), texts.get(event["ref"]))


def _template_scope(project) -> Q:
    """Templates the project's workspace sees, matching the Prompts managers."""
    return prompt_template_scope(project.workspace, project.organization_id)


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


def versions_by_pair(versions) -> dict[tuple[str, str], str]:
    """``{(template name, version name): version id}`` over ``versions``: the
    version an unlinked span that sent the pair ran. A pair two of them share
    names neither, so its spans are counted as no version Prompts knows."""
    found: dict[tuple[str, str], str | None] = {}
    for version in versions:
        if version.original_template is None:
            continue
        pair = (version.original_template.name, version.template_version)
        key = str(version.id)
        found[pair] = key if found.get(pair, key) == key else None
    return {pair: key for pair, key in found.items() if key is not None}


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when no LLM span names a prompt) and its events.

    The ramps read from ``lanes.LOOKBACK`` before ``start``, so a version
    that already ran then is not reported as new.
    """
    since = start - lanes.LOOKBACK
    rows = [
        *timed_rows(run(*prompt_linked_query(project.id, since, end))),
        *timed_rows(run(*prompt_unlinked_query(project.id, since, end))),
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
    by_pair = versions_by_pair(versions.values())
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
    _add_diffs(events, template_ids)
    if versions:
        return FROM_PROMPTS, events
    return (FROM_ATTRIBUTE if pairs else FROM_LINK), events
