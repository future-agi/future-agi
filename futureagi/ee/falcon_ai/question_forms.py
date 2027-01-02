"""The sentences of tools whose own name does not say what a yes is for.

``question_text`` makes a sentence of the words of a tool and the names of what it is
about. "Archive scenario in environment refunds" is one of those: which scenario stands
only in the arguments. Here each such tool has its sentence, with places for them:

    {label}       the value of an argument, also inside another: {changes.name}
    {@skill_id}   the thing with this ID, looked up: "skill returns-guide"
    {=run_id}     its name alone
    {#rows}       how many there are: "3 rows"
    {?start_over} nothing, and only where this switch is on
    {!new_value}  nothing: the words around it say this argument
    [ ... ]       only where everything in it is given

What a call gives and its sentence does not say is found by ``left_out``. Then the exact
arguments stand open below it: a person must not agree to less than what runs.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_LABELS = "[ with the labels {labels}][, tags {tags}]"
_SHARED = "[, sharing {share_actions} with the actor that has it now]"

TOLD: dict[str, str | Callable[[dict[str, Any]], str | None]] = {
    # Datasets
    "add_dataset_rows": lambda args: _new_rows(args),
    # With the switch the rows are those that do not run.
    "run_dataset_prompts": lambda args: (
        "Run {@run_prompt_ids} on all rows{!selected_all_rows}{!row_ids}"
        + ("[ except {row_ids}]" if args.get("row_ids") else "")
        if args.get("selected_all_rows") is True
        else "Run {@run_prompt_ids} on rows {row_ids}"
    ),
    "update_dataset_cell": lambda args: (
        "Empty {@column_id}{!new_value} in row {row_id} of {@dataset_id}"
        if "new_value" in args and is_blank(args["new_value"])
        else "Set {@column_id}[ to {new_value}] in row {row_id} of {@dataset_id}"
    ),
    "create_dataset_with_columns": (
        "Create dataset {dataset_name} with columns {columns.name}"
        "[, empty rows: {number_of_rows}]"
    ),
    "add_traces_to_dataset": (
        "Copy[ {#trace_ids} ({trace_ids})][ {#span_ids} ({span_ids})]"
        "[ {#session_ids} ({session_ids})] to {@dataset_id}"
        "[, leaving out what was copied before{?bulk_sync}]"
    ),
    "delete_dataset_rows": "Delete {#row_ids} ({row_ids}) of {@dataset_id}",
    # Without preview=false it only shows what the change would do.
    "change_dataset_column_type": lambda args: (
        "Change {@column_id} of {@dataset_id} to type {new_column_type} and rewrite its "
        "values{!preview}"
        if args.get("preview") is False
        else "Show what {@column_id} of {@dataset_id} would be as type "
        "{new_column_type}, and change nothing{!preview}"
    ),
    # Annotations. Labels and scores are too much for a sentence, so they stand open
    # below it.
    "submit_annotation": "Submit an annotation of item {id} in {@queue_id}",
    "add_annotation_queue_items": lambda args: (
        "Add {#items} to {@queue_id}"
        if args.get("items")
        else "Add all items that match a filter to {@queue_id}"
    ),
    # Prompts and evaluations. Live applications read the default version.
    "create_prompt_with_text": "Create prompt {name}",
    "set_default_prompt_version": "Make version {version_name} the default of {@id}",
    "start_error_cluster_analysis": (
        "Analyze error issue {cluster_id} on trace {trace_id}"
    ),
    # Skills
    "publish_skill": lambda args: (
        f"Publish skill {{name of the skill}}{_LABELS}" if skill_name(args) else None
    ),
    "set_skill_label": "Set label {label} of {@skill_id} to version {version}",
    "replace_skill_version_labels": lambda args: (
        "Remove all labels{!labels} of version {number} of {@skill_id}"
        if args.get("labels") == []
        else "Set the labels of version {number} of {@skill_id} to {labels}"
    ),
    "submit_skill_release_request": (
        "Ask {@recipient_ids} to approve a release of {packet.subject_kind} "
        "{packet.subject_id}[ as version {packet.transition.version}]"
        "[ with the label {packet.transition.label}]"
    ),
    "update_skill_tags": lambda args: (
        "Remove all tags{!tags} of {@skill_id}"
        if args.get("tags") == []
        else "Set the tags of {@skill_id} to {tags}"
    ),
    # Agents
    "connect_agent": (
        "Connect agent {name}[ from {repository}{!kind}]"
        "[ from archive {archive_artifact_id}{!kind}][ at {ref}][, commit {commit_sha}]"
        "[, folder {subfolder}][, file {entry}][ for {@production_project_id}]"
    ),
    "scan_agent_source": "Scan the agent source[ {repository}][ at {ref}]",
    "change_agent_version": (
        "Make a new version of {@agent_id} ({kind})[ from {@source_version_id}]"
        "[, prompt {prompt}][, without {remove_names}][, detaching {detach}]"
    ),
    # Scenarios of an environment
    "archive_environment_scenario": "Archive scenario {key} in {@id}[: {reason}]",
    "restore_environment_scenario": "Restore scenario {key} in {@id}",
    "set_scenario_tags": lambda args: (
        "Remove all tags{!tags} of scenario {scenario_key} in {@environment_id}"
        if args.get("tags") == []
        else "Set the tags of scenario {scenario_key} in {@environment_id} to {tags}"
    ),
    "change_environment_scenario_tags": (
        "Change the tags of scenarios {scenario_keys} in {@environment_id}"
        "[: add {add}][: remove {remove}]"
    ),
    "rework_scenario_starting_record": (
        "Rework the starting record {key} in {table} of scenario {scenario_key} in {@id}"
        "[, at {path}]"
    ),
    "amend_environment_scenarios": lambda args: _amendments(args),
    "create_environment_build": (
        "Build an environment[ from {source.repository}][ at {source.ref}]"
        "[ for {test_focus}]"
        "[ with {scenario_count} scenarios]"
    ),
    "validate_environment_scenarios": (
        "Validate scenarios[ {keys}] in {@id}[ on {@agent_version_id}]"
        "[, environment version {=environment_version_id}]"
        "[, suite version {=suite_version_id}][, all of them again{?reprove_all}]"
    ),
    # Actors
    "create_environment_actor": lambda args: _new_actor(args),
    "update_environment_actor": (
        f"Update actor {{actor_id}} in {{@environment_id}}{_SHARED}"
    ),
    "set_environment_actor_limits": "Set the actor limits of {@id}",
    "delete_environment_actor": "Delete actor {actor_id} in {@id}",
    "accept_environment_actor_unresolved": (
        "Accept the actors of {@id} as they are for {policy}"
    ),
    # Drafts, design and versions of an environment
    "decide_environment_draft_changes": lambda args: _decisions(args),
    "discard_environment_draft": "Discard the draft of the {piece} in {@id}",
    "edit_environment_design": (
        "{op} a {kind} in the design of {@environment_id}[ ({id})][: {text}]"
    ),
    "edit_scratch_design": lambda args: _design_item(args),
    "remove_environment_design_source": (
        "Remove source {key} from the design of {@id}"
    ),
    "answer_environment_nudge": "Answer {answer} to offer {nudge_id} to rebuild {@id}",
    "set_environment_agent_policy": (
        "Set the agent version of {@id} to {policy}[, on {@version_id}]"
    ),
    "set_environment_default_version": "Make {piece} version {=version_id} the default "
    "of {@id}",
    "lock_environment_versions": (
        "Lock environment version {=environment_version_id} and suite version "
        "{=suite_version_id} of {@id}"
    ),
    "unlock_environment_version": "Unlock version {=locked_version_id} of {@id}",
    # Runs
    "run_environment": (
        "Run {@id}[ on {@agent_version_id}][ with {@persona_id}]"
        "[ on scenarios {scenario_ids}][ without scenarios {exclude_scenario_ids}]"
        "[ of split {split}][ on the {only} scenarios][ of run {source_run_id}]"
        "[, environment version {=environment_version_id}]"
        "[, suite version {=suite_version_id}][, seed {seed}]"
        "[, trials of each: {trials}][, up to {max_credits} credits]"
    ),
    "add_run_evaluation": (
        "Add evaluation {name} to run {=execution_id} of {@id}"
        "[, passed from {pass_threshold}][, as one that every run must pass{?required}]"
    ),
    "run_debug_failures": "Debug the failures of {@test_execution_id}",
    # Evidence and Epochs
    "create_evidence_import": lambda args: (
        "Import evidence into {@id} from {source_kind}[, {@dataset_id}][, {@project_id}]"
        + (
            "[, all rows except {#ids}{!selected_all_rows} ({ids})]"
            if args.get("selected_all_rows") is True
            else "[, {#ids} ({ids})]"
        )
        + "[, run {run_id}][, scenarios {scenario_keys}][, tags {tags}]"
        "[: {transcripts.name}]"
    ),
    "launch_epoch": (
        "Launch an Epoch on a run of environment {=source_run_id}, for scenarios "
        "{target_scenario_keys}, up to {budget_credits} credits[, it may change {surfaces}]"
        "[, not {locked_paths}][, scenarios {protected_scenario_keys} must stay good]"
        "[, at most {max_minutes} minutes]"
    ),
    "submit_epoch_attempt": (
        "Check your change as an Epoch on a run of environment {=source_run_id}"
        "[, up to {budget_credits} credits]"
    ),
    "stop_epoch": "Stop Epoch {id} of environment {=id}",
    "retry_epoch": "Retry Epoch {id} of environment {=id}",
    "make_epoch_candidate_default": (
        "Make candidate {=candidate_id} of Epoch {id} the default version of environment "
        "{=id}"
    ),
    "open_epoch_candidate_pull_request": (
        "Open a pull request for candidate {=candidate_id} of Epoch {id} of environment "
        "{=id}"
    ),
    "start_issue_epoch": (
        "Start an Epoch for issue {cluster_id} of {@project_id} in {@environment_id}"
        "[, {#member_ids}]"
    ),
    "run_issue_epoch": (
        "Run issue Epoch {id} on {#case_ids}, up to {budget_credits} credits"
        "[, it may change {surfaces}][, not {locked_paths}]"
        "[, at most {max_minutes} minutes]"
    ),
}
# Behind every sentence, also those made of the words of a tool: where a change goes, and
# a warning that the call accepts for the person.
ALSO = (
    "[, for project {production_project_name}]",
    "[, making a project for it{?reserve_project}]",
    "[, taking the project from the agent that has it now{?confirm_move}]",
    "[, accepting its warnings{?acknowledge_warnings}]",
    "[, starting over{?start_over}]",
    "[, all rows{?selected_all_rows}]",
)
# What a person need not know to judge a call: keys that make a repeat safe, and what the
# server compares before it writes.
QUIET = re.compile(
    r"idempotency.?key|expected_\w+|dry_run|notify_me|note|schema_version", re.I
)
# Values of a new row that the sentence says.
_MAX_CELLS = 6
_PLACE = re.compile(r"\{([@=#?!]?)([\w .]+)\}")
_OPTIONAL = re.compile(r"\[([^\[\]]*)\]")
NAME_OF_THE_SKILL = "name of the skill"


def told(tool_name: str, args: dict[str, Any]) -> str | None:
    """The sentence of this tool with its places still open, None where it has none."""
    form = TOLD.get(tool_name)
    return form(args) if callable(form) else form


def skill_name(args: dict[str, Any]) -> str:
    """The name of the skill that is published, read as the server reads it: a line
    "name: notes" may stand inside another text of the head."""
    from model_hub.services.skills_hub.checks import parse_frontmatter

    for file in args.get("files") or []:
        if isinstance(file, dict) and file.get("path") == "SKILL.md":
            head = parse_frontmatter(str(file.get("content") or ""))[0] or {}
            name = head.get("name")
            return name if isinstance(name, str) else ""
    return ""


def is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def value_at(args: dict[str, Any], place: str) -> Any:
    """What stands in the arguments at "changes.name". Of a list, every one."""
    if place == NAME_OF_THE_SKILL:
        return skill_name(args) or None
    found: Any = args
    for part in place.split("."):
        if isinstance(found, list) and part.isdecimal():
            found = found[int(part)] if int(part) < len(found) else None
        elif isinstance(found, list):
            found = [one.get(part) for one in found if isinstance(one, dict)]
        elif isinstance(found, dict):
            found = found.get(part)
        else:
            return None
    if isinstance(found, list):
        found = [one for one in found if one not in (None, "")]
    return None if found in ("", [], {}) else found


def fill(
    form: str, put: Callable[[str, str], str | None]
) -> tuple[str, set[str]] | None:
    """The sentence, and the places of the arguments it says. ``put`` says what stands at
    a place, None where nothing is given."""
    said: set[str] = set()

    def filled(text: str) -> str | None:
        parts, at, places = [], 0, set()
        for match in _PLACE.finditer(text):
            value = put(match[1], match[2])
            if value is None:
                return None
            parts += [text[at : match.start()], value]
            at = match.end()
            # How many rows there are does not say what is in them. IDs say nothing more.
            if match[1] != "#" or match[2].endswith("ids"):
                places.add(match[2])
        said.update(places)
        return "".join([*parts, text[at:]])

    whole = _OPTIONAL.sub("\0", form)
    sentence = filled(whole)
    if sentence is None:
        return None
    for optional in _OPTIONAL.findall(form):
        sentence = sentence.replace("\0", filled(optional) or "", 1)
    return sentence[:1].upper() + sentence[1:], said


def left_out(args: dict[str, Any], said: set[str], schema: Any) -> bool:
    """Whether the call gives something that its sentence does not say.

    An argument that is empty was given too: it may empty what is there. Only None, which
    models write for "nothing", and what the tool does anyway count as not given.
    """
    known = schema.get("properties") if isinstance(schema, dict) else None
    known = known if isinstance(known, dict) else {}
    places = [place.split(".") for place in said]

    def is_said(path: list[str]) -> bool:
        names = [part for part in path if not part.isdecimal()]
        for place in places:
            # "decisions.0.id" is one of them, "transcripts.name" that of each.
            own = path if any(part.isdecimal() for part in place) else names
            if own[: len(place)] == place:
                return True
        return False

    def is_told(path: list[str], value: Any) -> bool:
        if is_said(path):
            return True
        if isinstance(value, dict) and value:
            return all(is_told([*path, str(key)], one) for key, one in value.items())
        if isinstance(value, list) and value:
            return all(is_told([*path, str(at)], one) for at, one in enumerate(value))
        return False

    for name, value in args.items():
        about = known.get(name)
        default = about.get("default") if isinstance(about, dict) else None
        if value is None or QUIET.fullmatch(name) or value == default:
            continue
        if not is_told([name], value):
            return True
    return False


def _new_actor(args: dict[str, Any]) -> str | None:
    places = ("changes.name", "actor.name", "id")
    place = next((place for place in places if value_at(args, place)), None)
    if place is None:
        return None
    inside = place.partition(".")[0]
    more = "" if place == "id" else f"[ ({{id}})][, {{{inside}.role}}]"
    return f"Create actor {{{place}}}{more} in {{@environment_id}}{_SHARED}"


def _new_rows(args: dict[str, Any]) -> str | None:
    """ "Add a row to dataset tickets: ticket T-9, city left empty"."""
    rows = args.get("rows")
    if not isinstance(rows, list) or not rows:
        return None
    cells = rows[0].get("cells") if isinstance(rows[0], dict) else None
    values = []
    for at, cell in enumerate(cells if isinstance(cells, list) else []):
        if not isinstance(cell, dict) or is_blank(cell.get("column_name")):
            return None
        place = f"rows.0.cells.{at}"
        empty = is_blank(cell.get("value"))
        # The word "empty" may stand in a cell as well.
        value = f"left empty{{!{place}.value}}" if empty else f"{{{place}.value}}"
        values.append(f"{{{place}.column_name}} {value}")
    more = f", and {len(values) - _MAX_CELLS} more" if len(values) > _MAX_CELLS else ""
    what = f"{', '.join(values[:_MAX_CELLS])}{more}"
    if len(rows) > 1:
        return f"Add {{#rows}} to {{@dataset_id}}[, the first with {what}]"
    return (
        f"Add a row to {{@dataset_id}}[: {what}]"
        if what
        else "Add a row to {@dataset_id}"
    )


def _design_item(args: dict[str, Any]) -> str | None:
    """The tool counts from 0, and people from 1."""
    at = args.get("index")
    if not isinstance(at, int) or isinstance(at, bool):
        return None
    return (
        f"{{op}} number {at + 1}{{!index}} of the {{section}} in the design of {{@id}}"
        "[: {text}]"
    )


_DECIDED = {"accepted": "accept", "rejected": "reject"}


def _decisions(args: dict[str, Any]) -> str | None:
    """ "Accept actor:rita, reject all others in the draft of environment refunds"."""
    parts = []
    decisions = args.get("decisions")
    for number, one in enumerate(decisions if isinstance(decisions, list) else []):
        if not isinstance(one, dict) or one.get("decision") not in _DECIDED:
            return None
        if one.get("id"):
            what = f"{{decisions.{number}.id}}[ ({{decisions.{number}.kind}})]"
        elif one.get("kind"):
            what = f"every change of kind {{decisions.{number}.kind}}"
        else:
            what = f"every change that is left{{!decisions.{number}.remaining}}"
        does = f"{_DECIDED[one['decision']]}{{!decisions.{number}.decision}}"
        parts.append(f"{does} {what}")
    if not parts or len(parts) > 5:
        return None
    return f"{', '.join(parts)} in the draft of {{@id}}"


_AMENDS = {
    "drop": "drop",
    "set_field": "change",
    "set_persona": "change the persona of",
}


def _amendments(args: dict[str, Any]) -> str | None:
    parts = []
    changes = args.get("changes")
    for number, one in enumerate(changes if isinstance(changes, list) else []):
        if not isinstance(one, dict) or one.get("op") not in _AMENDS:
            return None
        names = "scenario" if one.get("scenario") else "scenarios"
        field = f"{{changes.{number}.field}} of " if one.get("field") else ""
        does = f"{_AMENDS[one['op']]}{{!changes.{number}.op}}"
        to = f"[ to {{changes.{number}.value}}][ to {{changes.{number}.persona}}]"
        parts.append(f"{does} {field}{{changes.{number}.{names}}}{to}")
    if not parts or len(parts) > 5:
        return None
    return f"{', '.join(parts)} in {{@id}}"
