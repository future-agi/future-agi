"""What became of a saved tool call, as a later turn reads it.

A change that the next turn takes for not made is made again, and one that it takes for
made is never made. The sentences are our own: what was saved with a call can be
somebody else's text, so it only decides which of them is said.
"""

from __future__ import annotations

import json
import re
from itertools import islice
from types import SimpleNamespace
from typing import Any

from ee.falcon_ai.toolkit.facts import Chat

READ_THE_STATE = "read the current state before you do it again"
_UNKNOWN = f"outcome unknown: {READ_THE_STATE}"
_IN_PART = f"part of it may have been done: {READ_THE_STATE}"
_MAX_CHARS = 2_000
_MAX_ANSWER_START = 300
_MAX_ANSWER_FIELDS = 200
_ERROR_FIELDS = ("error", "errors", "iserror", "errormessage", "errormessages")

# The part of a saved tool summary that is ours: how many, not what they are called.
_COUNT_IN_SUMMARY = re.compile(
    r"(?:Found \d+ docs|Result with \d+ fields|List with \d+ items)"
)
_TITLE = re.compile(r"\*\*([A-Za-z ]{1,30}):\*\*\s*")
# Why a call never ran, in the words of our own API and tools. The first that fits;
# matched against the beginning.
_NOT_RUN = tuple(
    (re.compile(pattern), said)
    for pattern, said in (
        ("Confirmation required before running", "not run, it waited for a yes"),
        (
            r"[^\n]{0,400}\(code: support_session\)|Sign in to the web app yourself",
            "not run: a support session may not do this",
        ),
        (
            r"(?:'[^']{1,100}' was not run\. )?[^.\n]{1,120} is not available on "
            r"(?:this organization's|your current) plan",
            "not run: the plan does not include it",
        ),
        (
            r"There is no tool '|Tool '[^']{1,100}' not found",
            "not run: there is no such tool",
        ),
        ("This memory was not saved", "not run: this may not be saved as a memory"),
        ("Access denied to this (?:workspace|organization)", "not run: no permission"),
        (
            r"Not run\b|Stopped before it ran|'[^']{1,100}' was not run"
            r"|Tool '[^']{1,100}' is not (?:available|enabled)",
            "not run",
        ),
    )
)
# What the host itself says about a call of a connected app. All other words are those
# of the app, and "not available on your plan" can be about a part of what it did. The
# host names the tool as only we call it, or says exactly this.
_HOST_NAMES_TOOL = (
    r"Confirmation required before running '{0}'|There is no tool '{0}'"
    r"|Not run a second time: this exact '{0}'"
    r"|(?:\*\*Permission Denied:\*\* )?(?:'{0}' was not run\.|Tool '{0}' (?:not found"
    r"|is not (?:available|enabled)|timed out after|is still running after))"
)
_HOST_SAYS = re.compile(
    r"Not run, nothing was changed: |Not run: the reply (?:reached|broke off)"
    r"|Stopped before it ran\. Nothing was changed\."
    r"|Stopped before it ended\. Its outcome is unknown\."
    r"|The database failed during this change, so its outcome is unknown\."
    r"|MCP tool call outcome is unknown because "
)
_REFUSED_ARGUMENTS = re.compile(r"Invalid parameters")
_TIMED_OUT = re.compile(
    r"\btimed[ -]?out\b|\btime-?out\b|outcome is unknown", re.IGNORECASE
)
_STOPPED = re.compile(r"Stopped before it ended")
# An answer that says it failed, although nothing marks it as an error.
_API_FAILED = re.compile(r'\{\s*"status"\s*:\s*false')
_SAYS_ERROR = re.compile(
    r"[^\w{}\[\]\"]{0,6}(?:"
    r"(?:\w+ ){0,3}(?:error|exception|failure)\s*(?:[:(\u2013\u2014-]|\d|\*|$)"
    r"|(?:an )?error (?:occurred|while|when|during|in|from|calling|creating|deleting"
    r"|executing|fetching|moving|sending|updating)\b|something went wrong"
    r"|(?:\w+ ){0,3}failed\s*(?::|to\b|with\b|because\b|\.|$)"
    r"|(?:i )?(?:could not|couldn't|cannot|can't|was unable to|unable to)\b"
    r"|you (?:do not|don't) have\b|you are not (?:allowed|authorized|permitted)"
    r"|not (?:found|allowed|authorized|permitted)\b|no permission\b|forbidden\b"
    r"|(?:un|not )authorized\b|(?:access|permission)s? denied\b|bad request\b"
    r"|invalid\b)",
    re.IGNORECASE,
)
# The same for JSON that was cut, so that it cannot be read as such.
_JSON_SAYS_ERROR = re.compile(
    r'\{[^{}\[\]]{0,200}?"(?:ok|success|status)"\s*:\s*false\b'
    r'|\{[^{}\[\]]{0,200}?"(?:is_?error|failed)"\s*:\s*true\b'
    r'|\{(?:\s*"data"\s*:\s*null\s*,)?\s*"errors?"\s*:\s*+'
    r"(?!null\b|false\b|0\b|\"\"|\[\s*\]|\{\s*\})",
    re.IGNORECASE,
)

# Tools of our API whose answer only says that the work has begun: an eval, a run, a
# build or a check goes on after it.
ONLY_BEGIN = frozenset(
    "add_dataset_prompt add_run_evaluation approve_environment_design "
    "change_agent_version change_dataset_column_type create_environment_agent_version create_environment_build "
    "create_eval_task create_experiment create_optimization_run create_rl_run "
    "draft_evidence_import launch_epoch recheck_environment_readiness "
    "rerun_run_evaluations resume_eval_task retry_agent_version "
    "retry_environment_agent_version retry_environment_build retry_epoch "
    "rework_scenario_starting_record run_dataset_evals run_dataset_prompts "
    "run_debug_failures run_environment run_issue_epoch run_prompt scan_agent_source "
    "set_environment_default_version start_error_cluster_analysis "
    "start_issue_epoch stop_experiment submit_epoch_attempt "
    "update_dataset_prompt update_eval_task validate_environment_drafts "
    "validate_environment_scenarios".split()
)


def _known_tool(name: str) -> Any:
    from ai_tools.registry import registry

    return registry.get(name)


def only_reads(tool_name: str) -> bool:
    """Whether a tool changes nothing. One that is not known here may."""
    from ee.agent_runtime.tool_effects import effect_of

    tool = _known_tool(tool_name) or SimpleNamespace(name=tool_name)
    return effect_of(tool) == "read"


def what_was_changed(calls: Any) -> tuple[bool, bool]:
    """Whether the calls of a reply made a change, and whether there is one of which
    nobody knows if it was made."""
    made = unknown = False
    for call in calls:
        if not isinstance(call, dict) or only_reads(str(call.get("tool_name") or "")):
            continue
        # Without a summary the chat is not asked.
        said = outcome(call, "", None, reads=False)  # type: ignore[arg-type]
        status = call.get("status")
        if READ_THE_STATE in said or status not in ("completed", "error"):
            unknown = True
        elif status == "completed":
            made = True
    return made, unknown


def outcome(call: dict[str, Any], summary: str, chat: Chat, *, reads: bool) -> str:
    """What became of a call, or "" when nothing is known about it.

    ``summary``: the saved one. It holds titles, field names or the first line of an
    answer, so it is repeated only if the chat says it already, like a name.
    """
    text = str(call.get("result_full") or call.get("result") or summary)[:_MAX_CHARS]
    status, name = call.get("status"), str(call.get("tool_name"))
    # A tool of a connected app is not known here.
    foreign = not reads and _known_tool(name) is None
    if status == "error":
        if foreign and not is_of_the_host(name, text):
            return f"failed with an error, {_IN_PART}"
        return _of_an_error(text, reads=reads)
    if status is not None and not reads:
        failed = says_that_it_failed(text) if foreign else _API_FAILED.match(text)
        if failed:
            return f"answered with an error text, {_IN_PART}"
    if summary and chat.says(summary):
        return summary
    if reads or status is None:
        count = _COUNT_IN_SUMMARY.match(summary)
        return count.group(0) if count else ""
    if name in ONLY_BEGIN:
        return "started, it may not have finished yet"
    return "done"


def is_of_the_host(name: str, text: str) -> bool:
    if _HOST_SAYS.match(text):
        return True
    names_tool = _HOST_NAMES_TOOL.replace("{0}", re.escape(name))
    return re.match(names_tool, text) is not None


def _of_an_error(text: str, *, reads: bool) -> str:
    title = _TITLE.match(text)
    kind = title.group(1) if title else ""
    text = text[title.end() :] if title else text
    for pattern, said in _NOT_RUN:
        if pattern.match(text):
            return said
    if kind == "Permission Denied":
        return "not run: no permission"
    if _STOPPED.match(text):
        return "stopped" if reads else f"started, {_UNKNOWN}"
    # "timeout: at most 60" is about an argument.
    refused = kind == "Validation Error" or _REFUSED_ARGUMENTS.match(text)
    if not refused and _TIMED_OUT.search(text):
        return "timed out" if reads else f"timed out, {_UNKNOWN}"
    return "failed with an error"


def says_that_it_failed(answer: Any) -> bool:
    """Whether the answer of a connected app tells of an error that it did not mark.

    ``answer``: its text, or the JSON value of it.
    """
    if isinstance(answer, str):
        text = answer[:_MAX_CHARS]
        if not text.lstrip().startswith("{"):
            return _SAYS_ERROR.match(text[:_MAX_ANSWER_START]) is not None
        try:
            answer = json.loads(text)
        except (ValueError, RecursionError):
            return _JSON_SAYS_ERROR.match(text[:_MAX_ANSWER_START]) is not None
    if not isinstance(answer, dict):
        return False
    fields = {
        key.lower().replace("_", ""): item
        for key, item in islice(answer.items(), _MAX_ANSWER_FIELDS)
        if isinstance(key, str)
    }
    return (
        any(fields.get(key) for key in _ERROR_FIELDS)
        or any(fields.get(key) is False for key in ("ok", "success", "status"))
        or "error" in (fields.get("object"), fields.get("type"), fields.get("status"))
        or any(_is_http_error(fields.get(key)) for key in ("status", "statuscode"))
    )


def _is_http_error(value: Any) -> bool:
    return (
        type(value) in (int, str) and re.fullmatch(r"[45]\d\d", str(value)) is not None
    )
