import asyncio
import copy
import json
import re
import time
import traceback
import uuid
from collections.abc import Callable, Coroutine, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal

import structlog
from channels.db import database_sync_to_async
from django.db import DatabaseError, OperationalError
from pydantic import ValidationError

from ai_tools.base import BaseTool, ToolContext, ToolResult, is_nested_too_deeply
from ai_tools.registry import registry as tool_registry
from ee.agent_runtime.contracts import (
    AnswerCheck,
    EngineChoice,
    EngineFault,
    Purpose,
    ReplyFlags,
    RunState,
    Toolkit,
    TurnEnded,
)
from ee.agent_runtime.tool_effects import reaches_out
from ee.agenthub.untrusted_content import data_block, neutralize
from ee.falcon_ai._compat import acts_in_organization
from ee.falcon_ai.access_change_gate import (
    PENDING_REFUSED_ACCESS_KEY,
    REFUSE,
    KnownEffects,
    _requested_change_preview,
    addresses_of_others,
    build_access_change_effects,
    format_access_change_refusal,
    is_access_change_tool,
    judge_access_change,
    merge_effect_lists,
    only_asks,
)
from ee.falcon_ai.before_asking import (
    did_the_same_in_another_way,
    orders_deletion_of,
    speaks_of_deleting,
    takes_the_place_of,
    was_ordered_by_name,
    where_it_comes_from,
    why_not_to_ask,
    writes_nothing,
)
from ee.falcon_ai.change_confirmation import (
    DONE,
    EDIT_PREFIXES,
    FOLLOW_THROUGH_NOTE,
    LABEL_CHANGES,
    NOT_MADE,
    ONE_ANSWER_CATEGORIES,
    ONE_TARGET_PREFIXES,
    QUESTION_CLOSED,
    SEARCHES_OUT,
    UNKNOWN,
    Answer,
    args_digest,
    ask_once_more,
    confirmation_question,
    end_answer,
    has_question,
    held_call_keys,
    held_follow_ups,
    hold_unasked,
    open_confirmation,
    open_question,
    orders_a_search,
    still_to_do,
    take_answer,
    takes_something_away,
    what_goes_on,
    workflow_tool_names,
)
from ee.falcon_ai.chat_metadata import ChatIsGone, change_stored_metadata
from ee.falcon_ai.context_manager import (
    REPLAYED_ASSISTANT_BLOCK_LABEL,
    ContextManager,
    PromptBudgetExceededError,
    frame_tool_result,
    is_whole_read,
    keep_stored_entries,
    summary_has_stored_content,
    without_blank_replies,
)
from ee.falcon_ai.file_text import CutFile, cut_files_note, keep_files
from ee.falcon_ai.llm_client import FalconLLMClient, operator_provider
from ee.falcon_ai.model_errors import (
    DECLINED,
    NO_ANSWER,
    NO_ROOM,
    model_error_text,
    text_for_log,
)
from ee.falcon_ai.modes import (
    IMAGINE_TOOLS,
    chosen_focus,
    detect_mode,
    drop_unentitled_tools,
    filter_tools_for_message,
    load_tools_for_mode,
)
from ee.falcon_ai.named_targets import names_here
from ee.falcon_ai.prompt_builder import (
    MAX_MEMORY_SECTION_CHARS,
    REPLAYED_BLOCK_NOTICE,
    PromptBuilder,
    _is_outside_skill,
    _is_platform_builtin_skill,
)
from ee.falcon_ai.question_text import (
    HeldCall,
    Sentence,
    may_cost,
    where_it_sends,
    write_sentences,
)
from ee.falcon_ai.read_only_role import (
    ROLE_NOTE,
    ROLE_REFUSAL,
    has_read_only_role,
    reading_tools,
    role_refusal,
)
from ee.falcon_ai.stream_buffer import RUN_SIGN_SECONDS, StreamBuffer
from ee.falcon_ai.tool_schema import tools_form
from ee.falcon_ai.tool_scope import authenticated_tool_scope, workspace_access_allowed
from ee.falcon_ai.user_content import join_user_content
from ee.licensing.activation_client import ManagedServiceError
from mcp_server.usage_helpers import REDACTED, holds_redacted_value, redact_params
from tfc.utils.redaction import redact_credential_urls

logger = structlog.get_logger(__name__)

# One call in 200 takes longer than this without a word.
SLOW_MODEL_SECONDS = 20.0
SLOW_MODEL_TEXT = "The AI model is slow right now. Falcon is still waiting for it."

SELF_CORRECTION_THRESHOLD = 3  # inject hint after this many consecutive errors
REPETITION_THRESHOLD = 3  # warn if same tool called this many times

BUILTIN_TOOL_TIMEOUT_SECONDS = 30
MCP_TOOL_TIMEOUT_SECONDS = 45  # MCP tools get more time (network calls)


def tool_timeout_seconds(tool: Any, default: float) -> float:
    """Return the wall-clock budget for a tool: its declared timeout or default."""
    declared = getattr(tool, "timeout_seconds", None)
    return default if declared is None else declared


TURN_BUDGET_NOTICE = (
    "I stopped here because this reply reached its per-turn token limit. "
    "Ask me to continue and I will pick up from what I have so far."
)
CUT_OFF_NOTICE = (
    "This answer was cut off because it reached the maximum length of one answer. "
    "Ask me to continue and I will go on from here."
)
DECLINED_NOTICE = (
    "The AI model stopped here because of its content rules, so this answer isn't "
    "complete."
)
# In place of an error: a person who asks again orders the same change twice.
NO_CLOSING_ANSWER_NOTICE = (
    "The AI model wrote no closing answer. The steps above show what was done."
)
_CUT_OFF = ("length", "max_tokens")
_DECLINED = ("refusal", "content_filter")
HIDDEN_VALUE_NOTE = (
    f"'{REDACTED}' above stands in for a hidden value. Never send this text. "
    "Send the value the user typed. If it is an id, digest or number from a tool, "
    "call that tool again."
)
# At most 200 characters, or the saved summary of the call loses the end.
HIDDEN_VALUE_REFUSAL = (
    f"Not run, nothing was changed: '{REDACTED}' only stands in for a hidden value. "
    "Use the value the user typed. If it is an id, digest or number from a tool, "
    "call that tool again. Otherwise ask the user."
)
_DATASET_APPEND_NAMESPACE = uuid.UUID("7f3b5c1e-8d9a-4b2c-9e1f-0a6d4c2b8e11")

_UUID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_UUID_IN_BACKTICKS = re.compile(rf"`{_UUID}`")
_JSON_ID_FIELD = re.compile(rf'"id"\s*:\s*"{_UUID}"')

# What a v2 chat turn is told when no further tool call can follow. Judges bring
# their own notes (``AgentLoop.note_texts``).
FINAL_NOTE = (
    "This is the last step of this turn: no tool can be called any more. Answer "
    "now from what you have read and done. Say plainly what is not finished or was "
    "not read."
)
UNREAD_INPUTS_NOTE = (
    "Not read to the end: {inputs}. Unless a search of the whole text has settled it, "
    "you do not know what stands in the rest. Then do not say that something is "
    "missing: say that this part was not read."
)
STILL_RUNNING_NOTE = (
    "This is the last step of this turn: no tool can be called any more. What you wait "
    "for is still at work and has not changed, and more looks would not hurry it. Say "
    "what is running, its present state and what is done so far, and that the user can "
    "ask you again in a few minutes."
)
SAME_AS_BEFORE = (
    " It is still at work and nothing has changed. Do not look again in this answer: go "
    "on with what does not depend on it, then tell the user its state and that they can "
    "ask you again in a few minutes."
)
REPAIR_NOTE = (
    "Your last reply could not be used. Send your complete final answer again."
)
CHECK_NOTE = (
    "Before your last answer counts, try to prove it wrong from the evidence above. "
    "Then give your answer again in the same form, another one only if the evidence "
    "says so."
)
RECONSIDER_NOTE = (
    "A second look came to another answer. Check both against the evidence, then "
    "give your final answer."
)
READ_ON_NOTE = (
    "You asked to read more before your answer counts. Those calls were not run. You "
    "can call tools again now. Read what you need, then give your final answer."
)
ONE_LOOK_UP_FAILED = (
    "This look-up failed, others did not. Use only what those returned, name only those as "
    "sources, and say what you could not look up if the answer needs it."
)
MAX_CHECK_REASON_CHARS = 2000
ANSWER_FIRST = (
    "Not asked yet, and nothing was changed: the user asked a question, and the platform's "
    "own question about this change would end your reply. Answer them first, from what you "
    "have read: what happened, and why. If the change is still the right next step, make "
    "this call again in the same reply, behind your answer."
)
# The tools that look something up outside the workspace.
_LOOK_UPS = frozenset(
    {
        "ask_docs",
        "get_docs_page",
        "search_docs",
        "search_knowledge_base",
        "web_search",
    }
)
LOOK_UP_FAILED = (
    "Nothing was looked up. Say so in your answer, before anything else. What you add from "
    "memory must be marked as such and as not checked: no code, package or function name, "
    "price or date as a fact. Name no source, because none was opened."
)
CUT_CALL_ERROR = (
    "Not run: the reply reached its length limit inside this tool call, so its "
    "arguments are not complete."
)
UNKNOWN_OUTCOME_NOTE = (
    " The change may still have been made: read the current state before you repeat it."
)

# What the saved reply says about a call that a Stop or an error cut off.
STOPPED_CALL = "Stopped before it ended. Its outcome is unknown."
STOPPED_CHANGE = (
    f"{STOPPED_CALL} Read the current state before you make this change again."
)
STOPPED_BEFORE_CALL = "Stopped before it ran. Nothing was changed."
QUESTION_NOT_STORED = (
    "Not run, nothing was changed: this needs the user's yes, and the question could not "
    "be stored because the database is busy. Tell the user, who can ask for it again."
)
QUESTION_WITHOUT_ANSWER = (
    "The database is busy, so this question could not be stored: an answer to it does not "
    "count, and nothing was changed. Please ask me again."
)
DATABASE_LOST = (
    "The database failed during this change, so its outcome is unknown."
    f"{UNKNOWN_OUTCOME_NOTE}"
)
BROKEN_CALL_ERROR = (
    "Not run: the reply broke off inside this tool call, so its arguments are "
    "incomplete. Send the call again."
)
# Our own words for a call that took too long, and nothing else in them.
_OUR_TIMEOUT = re.compile(
    r"Tool '[\w.:-]{1,128}' (?:timed out|is still running) after [\d.e+]+s"
    r"(?: while the write was still running)?"
    r"(?:; its outcome is unknown\. Retry with operation_id='[\w-]{1,64}' to reconcile "
    r"(?:the committed result )?without creating duplicate rows\.)?"
)
# Marks of a call that did not run, whatever the reason.
_DID_NOT_RUN = (
    "refused",
    "refused_access_change",
    "refused_repeat",
    "requires_confirmation",
)
# How long a Stop waits for what is paid for or has run already.
STOP_WAIT_SECONDS = 5.0
# How long a Stop waits for the bill of a reply that is over: usage and price come in a
# frame of their own behind it, and the gateway itself waits a second for them.
BILL_WAIT_SECONDS = 2.0
# Results above this are stored and cut in a thread: it takes seconds for the
# largest, and every other chat of the worker would wait.
LARGE_RESULT_CHARS = 200_000
LARGE_RESULT_VALUES = 20_000
MAX_CONNECTOR_ERROR_CHARS = 2_000
# The check for secrets takes up to 0.25 s for the longest memory that can be saved.
LONG_MEMORY_CHARS = 500
# A longer chat than this nearly fills the window of 420,000. Then there is no room for
# up to 8,000 tokens of schemas (28,000) next to the prompt and the memories.
TIGHT_CHAT_CHARS = 360_000

DESTRUCTIVE_WARNING = " (this can delete or overwrite existing data)"

# Falcon general-chat tools that discard work, ship/open PRs, publish or
# relabel skills, or start spending runs always require explicit user
# confirmation before executing.
_CONFIRM_BEFORE_RUN_TOOLS: frozenset[str] = frozenset(
    {
        "discard_evidence_import",
        "make_epoch_candidate_default",
        "open_epoch_candidate_pull_request",
        "publish_skill",
        "set_skill_label",
        "replace_skill_version_labels",
        "submit_skill_release_request",
        "launch_epoch",
        "retry_epoch",
        "start_issue_epoch",
        "run_issue_epoch",
        "submit_epoch_attempt",
    }
)


def _is_destructive_tool(tool: Any) -> bool:
    """Return True when a tool requires unconditional user confirmation."""
    if tool is None:
        return False
    if getattr(tool, "name", "") in _CONFIRM_BEFORE_RUN_TOOLS:
        return True
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("destructiveHint") is True:
        return True
    return getattr(tool, "destructive", False) is True


def _is_connector_write_tool(tool: Any) -> bool:
    """Return True when an external MCP connector tool is not explicitly read-only."""
    if tool is None or getattr(tool, "category", "") != "mcp_external":
        return False
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
        return annotations.get("destructiveHint") is True
    return True


def _is_internal_write_tool(tool: Any) -> bool:
    """Return True when an internal tool explicitly declares mutating behavior."""
    if tool is None or getattr(tool, "category", "") == "mcp_external":
        return False
    if getattr(tool, "name", "") == "submit_trace_finding":
        return False
    request = getattr(getattr(tool, "generated", None), "request", None)
    if isinstance(request, dict) and request.get("method") == "GET":
        # Opening a prompt or an annotation item prepares at most the caller's own
        # draft or reservation. That is a read to the person who asked for it.
        return False
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is False:
        return True
    if getattr(tool, "is_read_only", None) is False:
        return True
    return getattr(tool, "mutating", False) is True


def _is_own_change(tool: Any) -> bool:
    """Return True for a change inside the workspace that deletes nothing."""
    return (
        _is_internal_write_tool(tool)
        and not _is_destructive_tool(tool)
        and not is_access_change_tool(tool)
    )


def _starts_a_run(tool: Any) -> bool:
    """Return True when the catalog says the change reaches models or other systems.

    configure_dataset_evaluation runs only with run=true: _answer_covers checks that.
    """
    return reaches_out(tool)


def _requires_turn_confirmation(tool: Any, *, outside_content: bool) -> bool:
    """Return True when a tool call requires explicit user confirmation."""
    return _is_destructive_tool(tool) or (
        outside_content
        and (_is_connector_write_tool(tool) or _is_internal_write_tool(tool))
    )


# Reads that do not look like one: their request is a POST, or they carry no mark. The
# documentation is our own service, and asking it is no different from searching it.
_ALSO_READ = frozenset(
    {
        "ask_docs",
        "explore_trace_legacy",
        "query_dashboard_metrics",
        "query_dashboard_widget",
    }
)


def _only_reads(tool: Any) -> bool:
    """Return True for a read that costs nothing and sends nothing out.

    A catalog tool reads when its request is a GET. Tools without catalog marks are told
    by their name; others count as no read.
    """
    name: str = tool.name
    if name in _ALSO_READ:
        return True
    request = getattr(getattr(tool, "generated", None), "request", None)
    if isinstance(request, dict) and (method := request.get("method")):
        return bool(method == "GET")
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and "readOnlyHint" in annotations:
        return annotations["readOnlyHint"] is True and not _starts_a_run(tool)
    return name.startswith(("get_", "list_", "read_", "search_"))


def _canonical_tool_args(args: Any) -> str:
    """Canonical JSON encoding for exact tool argument matching."""
    return json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)


def _with_lists_as_lists(tool: Any, args: dict[str, Any]) -> dict[str, Any]:
    """The arguments as the tool repairs them. Models write a list as a text. Done before
    every check, so that none of them sees another call than the one that runs."""
    return tool._clean_params(args) if isinstance(tool, BaseTool) else args


def _without_logins(value: Any) -> Any:
    """A value with no login and no secret in the addresses it holds."""
    if isinstance(value, dict):
        return {key: _without_logins(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_logins(item) for item in value]
    return redact_credential_urls(value) if isinstance(value, str) else value


def _as_shown(
    tool: Any, args: dict[str, Any], read: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The arguments as the tool reads them, for the question and for what is saved with
    it. Secrets are hidden, also in what the tool puts in itself: the user did not write
    that, and the name of its field may not tell what it is."""
    if read is None:
        read = tool.read_params(args) if isinstance(tool, BaseTool) else args
    shown: Any = redact_params(read)
    return {n: v if n in args else _without_logins(v) for n, v in shown.items()}


def _sent_args(call: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a held call, without a null that the tool leaves out."""
    args: dict[str, Any] = call.get("args") or {}
    read = call.get("read_as", args)
    return {n: v for n, v in args.items() if v is not None or n in read}


def _call_key(exec_info: dict[str, Any]) -> tuple[str, str]:
    """What tells one held call from another: the tool and its exact arguments."""
    return exec_info["tool_name"], args_digest(_canonical_tool_args(exec_info["args"]))


def _shown_tool_args(args: Any) -> str:
    """The arguments as the question shows them: exactly, and inside one code span.

    What a reader cannot see is written out, and no backtick in them ends the span.
    """
    text = json.dumps(
        args or {},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
    )
    text = "".join(
        char if char.isprintable() else json.dumps(char)[1:-1] for char in text
    )
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    pad = " " if "`" in text else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _outcome(exec_info: dict[str, Any], text: str, is_error: bool) -> str:
    """What is known of a call that the user agreed to, for whoever asks later.

    What a connected app answers does not say that it has done nothing: "Created 5 of
    10, the others are over your limit" is an error too, or is not even marked as one.
    """
    from ee.falcon_ai.toolkit.outcomes import is_of_the_host, says_that_it_failed

    name = exec_info["tool_name"]
    if is_error and ("timed out after" in text or "outcome is unknown" in text):
        return UNKNOWN
    if getattr(exec_info["tool"], "category", "") == "mcp_external":
        if is_error:
            return NOT_MADE if is_of_the_host(name, text) else UNKNOWN
        return UNKNOWN if says_that_it_failed(text) else DONE
    return NOT_MADE if is_error else DONE


def _mark_of_a_question(exec_info: dict[str, Any]) -> dict[str, bool]:
    """Tells the chat window that a call was not made but asked about."""
    return {"requires_confirmation": True} if exec_info.get("asks") else {}


async def _as_tool_error(call: Any) -> Any:
    """Await a tool's call. Whatever it raises is an error of this call only.

    ``SystemExit`` out of a tool would end the event loop, with the chats of everybody
    on it, and a ``CancelledError`` of its own would look like a Stop.
    """
    try:
        return await call
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise RuntimeError("the tool cancelled itself") from None
    except Exception:
        raise
    except BaseException as exc:
        raise RuntimeError(f"the tool ended with {type(exc).__name__}") from exc


def _is_large(*values: Any) -> bool:
    """Whether a tool result is too large for the event loop. Looks only as far as
    it must to know."""
    chars = count = 0
    left = list(values)
    while left:
        value = left.pop()
        count += 1
        if isinstance(value, str):
            chars += len(value)
        elif isinstance(value, (list, tuple, dict)):
            if len(value) > LARGE_RESULT_VALUES:
                return True
            left.extend(value.values() if isinstance(value, dict) else value)
        if chars > LARGE_RESULT_CHARS or count > LARGE_RESULT_VALUES:
            return True
    return False


_ERROR_FEED_RULE = re.compile(r'"(?:alert_)?kind":\s*"error_feed"')


def _extract_primary_entity_id(result_text: str, field: str = "id") -> str | None:
    if not result_text:
        return None
    if result_text.lstrip().startswith("{"):
        try:
            payload = json.loads(result_text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            top_level = payload.get(field)
            if isinstance(top_level, str) and re.fullmatch(_UUID, top_level):
                return top_level
    match = _JSON_ID_FIELD.search(result_text) or _UUID_IN_BACKTICKS.search(result_text)
    return match.group(1) if match else None


# A column or a widget is a part: its card leads to the whole, named in the call.
_WHOLE_OF_PART = {
    "create_dataset_column": "dataset_id",
    "create_dashboard_widget": "dashboard_pk",
}

# What the chat keeps as the message of a user who typed only the name of a skill.
SKILL_ASKED_FOR = "Help me with: "


def _typed_in(history: Any) -> list[str]:
    """What the user wrote in this chat before this message, the newest last. "" stands for
    "/weekly-report" alone: the chat keeps the name of that skill, and its author chose it.
    """
    return [
        "" if message["content"].startswith(SKILL_ASKED_FOR) else message["content"]
        for message in history or []
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    ]


class _MalformedToolArgumentsError(ValueError):
    """Streamed tool-call arguments did not decode to a JSON object."""


_NESTED_TOO_DEEPLY = (
    "Invalid tool arguments: the values are nested too deeply. "
    "Please resend the complete JSON object."
)


def _parse_tool_arguments(raw_arguments: object) -> dict[str, Any]:
    """Parse streamed tool-call arguments into a JSON object.

    Empty arguments (for parameterless tools) return ``{}``. Any malformed
    JSON or non-object JSON value raises ``_MalformedToolArgumentsError``
    instead of coercing to ``{}`` so defaulted parameters cannot run
    unintended actions.
    """
    if raw_arguments is None or raw_arguments == "":
        return {}
    if not isinstance(raw_arguments, str):
        raise _MalformedToolArgumentsError(
            "Invalid tool arguments: expected a JSON object. "
            "Please resend the complete JSON object."
        )
    try:
        parsed = json.loads(raw_arguments)
    except json.JSONDecodeError as e:
        raise _MalformedToolArgumentsError(
            f"Invalid JSON in tool arguments ({e.msg} at position {e.pos}). "
            "Please resend the complete JSON object."
        ) from e
    except RecursionError as e:
        raise _MalformedToolArgumentsError(_NESTED_TOO_DEEPLY) from e
    if not isinstance(parsed, dict):
        raise _MalformedToolArgumentsError(
            "Invalid tool arguments: expected a JSON object, "
            f"got {type(parsed).__name__}. "
            "Please resend the complete JSON object."
        )
    if is_nested_too_deeply(parsed):
        raise _MalformedToolArgumentsError(_NESTED_TOO_DEEPLY)
    return parsed


def _parse_any_arguments(raw_arguments: object) -> dict[str, Any]:
    """``_parse_tool_arguments`` for a v2 run: whatever cannot be read fails this
    call and not the run. Python refuses very long numbers and very deep nesting."""
    try:
        return _parse_tool_arguments(raw_arguments)
    except _MalformedToolArgumentsError:
        raise
    except (ValueError, RecursionError) as exc:
        raise _MalformedToolArgumentsError(
            "Invalid tool arguments: a number is too long, or the values are nested "
            "too deeply. Please resend the complete JSON object."
        ) from exc


_FALCON_DB_TOOL_MAX_WORKERS = 16
# The signs of life of runs with a yes in their hands. Python's shared pool can be full
# of calls that hang.
_SIGNS = ThreadPoolExecutor(max_workers=1, thread_name_prefix="falcon-sign")
_FALCON_DB_TOOL_EXECUTOR = ThreadPoolExecutor(
    max_workers=_FALCON_DB_TOOL_MAX_WORKERS,
    thread_name_prefix="falcon-db-tool",
)


def _falcon_ai_installed() -> bool:
    """Return True when the ``ee.falcon_ai`` Django app is installed."""
    from django.apps import apps

    return bool(apps.is_installed("ee.falcon_ai"))


def _is_stored_chat(chat: Any) -> bool:
    """Whether this is a chat of the database. Evaluations pass a stand-in, and run
    also where ``ee.falcon_ai`` is not installed."""
    if not _falcon_ai_installed():
        return False
    from ee.falcon_ai.models import Conversation

    return isinstance(chat, Conversation) and bool(chat.pk)


def _with_cut_files_note(
    user_message: Any, files: Sequence[CutFile], handles: dict[int, str] | None = None
) -> Any:
    return (
        f"{user_message}\n\n{cut_files_note(files, handles)}" if files else user_message
    )


@dataclass
class _TurnState:
    """What one turn keeps between its model calls and tool steps.

    Made inside ``AgentLoop._run``: evaluators and tests build the loop in several
    ways, and none of this outlives the turn.
    """

    user_message: Any
    send_callback: Callable[..., Coroutine[Any, Any, Any]]
    one_time_callback: Callable[..., Coroutine[Any, Any, Any]] | None
    system_prompt_override: str | None
    tools_override: list[Any] | None
    raise_on_stream_error: bool
    background_guard: Any
    skill: Any
    # What the user's message does to the held calls, and the ID under which this turn
    # has those they agreed to.
    answer: Answer
    answer_run: str
    has_outside_content: bool
    active_refused_access_effects: list[dict[str, str]]
    messages: list[dict[str, Any]]
    openai_tools: list[dict[str, Any]]
    message_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    full_content: str = ""
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    completion_card: dict[str, Any] | None = None
    model_used: str = ""
    tool_call_counter: int = 0
    budget_exhausted: bool = False
    finish_reason: str | None = None
    # What the user typed in this turn. Never a file, a page or a tool result, and
    # empty when the caller did not say which part was typed.
    typed_text: str = ""
    # What the question said of the memories it held, by the same key.
    held_memories: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    # The messages the user wrote in this chat, this one last.
    typed_chat: list[str] = field(default_factory=list)
    # What earlier or parallel turns of this chat started and no saved reply tells of.
    open_changes: list[dict[str, Any]] = field(default_factory=list)
    # Whether the provider said that the latest reply was at its end.
    reply_ended: bool = False
    # Whether the latest reply asked for tools, and whether the model declined in it.
    has_calls: bool = False
    declined: bool = False
    # Whether the person knows why there is no answer: an error was shown, or the step
    # ended with a question or a refusal of its own.
    is_told: bool = False
    # Whether this turn or an earlier message may have shown the model data of the
    # workspace. Until then a text it sends out of the platform can carry none.
    workspace_was_read: bool = False
    # The rules of a v2 run. None in a legacy run.
    host: Any = None
    # The attached files that the message shows only in part.
    cut_files: Sequence[CutFile] = ()
    # What the legacy loop told the model last, between its steps.
    last_note: str = ""

    def add_note(self, text: str) -> None:
        """Tell the model something behind the tool results (legacy loop).

        As a user message: the gateway joins a system message to the tool results
        before it, and Gemini refuses a request that ends with both in one turn
        ("Requests ending with a model turn are not supported").
        """
        self.messages.append({"role": "user", "content": text})
        self.last_note = text

    @property
    def reply(self) -> str:
        """How the message answers the open question: confirm, cancel or other."""
        return self.answer.reply

    @property
    def held_request(self) -> dict[str, Any]:
        """The request the question was asked for."""
        return self.answer.request


@dataclass
class _Silence:
    """When the model was last heard of."""

    since: float = field(default_factory=time.monotonic)


# Parts of a streamed reply the loop reads itself. Whatever else a provider sends
# (thinking blocks, signatures) goes back to it unchanged in a v2 run.
_READ_REPLY_FIELDS = frozenset({"role", "content", "tool_calls", "refusal"})
_READ_CALL_FIELDS = frozenset({"index", "id", "type", "function"})
_READ_FUNCTION_FIELDS = frozenset({"name", "arguments"})


def _keep_fields(kept: dict[str, Any], piece: dict[str, Any], read: frozenset) -> None:
    """Add the fields of one stream piece that the loop does not read itself."""
    for key, value in piece.items():
        if key in read or value is None:
            continue
        before = kept.get(key)
        if isinstance(before, str) and isinstance(value, str):
            kept[key] = before + value
        elif isinstance(before, list) and isinstance(value, list):
            kept[key] = [*before, *value]
        elif isinstance(before, dict) and isinstance(value, dict):
            kept[key] = {**before, **value}
        else:
            kept[key] = value


class AgentLoop:
    # Pure safety circuit breaker — should never be hit.
    MAX_ITERATIONS = 200
    # Token budget per turn (input + output). The model is warned at 80%; at
    # 100% the loop stops before another model call or tool batch.
    MAX_TURN_TOKENS = 500000
    # Evaluations turn the stop off and keep the 80% note: they read large
    # inputs again on every step and are bounded by their own MAX_ITERATIONS.
    STOP_AT_TURN_BUDGET = True
    # While this run has a yes in its hands: the name of the run, and its signs of life.
    _answer_run = ""
    _life: asyncio.Task | None = None

    # Which loop runs a turn, and the limits of a v2 run. Callers set them after
    # construction. They are class attributes because tests build this object
    # without ``__init__``. ``python`` is the loop below, unchanged.
    engine_choice: EngineChoice = EngineChoice()
    run_kind: str = "chat"  # or "judge"
    # Whether a reply without tool calls can be used; None accepts every text.
    answer_check: Callable[[str], AnswerCheck] | None = None
    # Whether these tool calls only listed what a judge is to judge. Then its verdict
    # is sent back once. None where there is nothing to open.
    only_listed: Callable[[list[dict[str, Any]]], bool] | None = None
    window_tokens: int = 150_000
    # What of it is held back for a reply. None: as much as a reply may have.
    output_reserve: int | None = None
    result_view_chars: int = 12_000
    max_input_tokens: int | None = None  # over all model calls of the run
    deadline_at: float | None = None  # time.monotonic()
    note_texts: dict[str, str] = {}
    # Tools and results a caller prepared; a chat turn builds its own.
    toolkit: Toolkit | None = None
    # What the run says about itself. None in a legacy run.
    run_info: dict[str, Any] | None = None
    # Reads the messages before the history the caller passes, for a long chat that
    # gets no summary.
    load_older_messages: Callable[[], Coroutine[Any, Any, list]] | None = None
    # A Stop has reached this run, which is now putting away what it has.
    stop_arrived: bool = False
    # The person's role changes nothing here (a Viewer). Set when a turn begins.
    reads_only: bool = False
    # Whether the last model call is over. What is stopped after it cuts nothing off.
    reply_over: bool = False
    # Input and output tokens of a stopped call for which no cost was reported, and
    # whether a part of them is our estimate.
    unpriced_tokens: tuple[int, int] = (0, 0)
    usage_estimated: bool = False
    # How many of those input tokens the provider read from its cache, or may have.
    cheap_input_tokens: int = 0
    # What it has said of that for the call that is running. None: nothing.
    _cached_input: int | None = None
    # The cached tools, and what the model's route makes of them.
    _cached_sent_tools: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None

    def __init__(
        self,
        tool_context: ToolContext,
        conversation,
        workspace_check: Callable[[], Coroutine[Any, Any, bool]] | None = None,
        usage_check: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    ):
        self.tool_context = tool_context
        self.conversation = conversation
        # Chat sockets pass their workspace gate. It runs before every tool
        # call, so a turn admitted before its workspace was deleted, or before
        # access ended, cannot start a tool there afterwards.
        self.workspace_check = workspace_check
        self.usage_check = usage_check
        # Set once the check refuses a tool call: the reply ends there, with no
        # further model call.
        self.workspace_ended = False
        self._budget_paused = False
        self.model_used = ""
        self.llm_client = FalconLLMClient(provider=operator_provider())
        self.prompt_builder = PromptBuilder()
        self.context_manager = ContextManager()
        self.tools = []
        self._all_tools: list[Any] = []
        self.mode = "general"
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self._cached_openai_tools: list[dict[str, Any]] | None = None
        self._budget_warned = False
        # Partial state — accessible after cancellation for saving
        self.partial_content = ""
        # Text of the last turn alone; ``partial_content`` joins all turns.
        self.final_turn_content = ""
        self.partial_tool_calls = []
        self.partial_completion_card: dict[str, Any] | None = None
        self.assistant_message_id: str | None = None
        self.conversation_deleted = False
        self._pending_dataset_appends: dict[str, dict[str, Any]] = {}
        self._confirmed_destructive_calls: set[tuple[str, str]] = set()
        self._confirmed_changes: set[str] = set()
        self._settled_calls: set[tuple[str, str]] = set()
        # What became of the calls in there.
        self._outcomes: dict[tuple[str, str], str] = {}
        # Tools only a file, a page or a colleague's skill name brought into the turn.
        self._brought_in: set[str] = set()
        # The metadata of a loop that runs without a chat.
        self._own_metadata: dict[str, Any] = {}
        self.change_record: Any = None  # the ChangeRecord of a v2 run

    async def _conversation_deleted(self):
        """Whether the chat was deleted while this turn ran (sticky once seen)."""
        if self.conversation_deleted:
            return True
        if not _falcon_ai_installed():
            return False
        from ee.falcon_ai.models import Conversation

        if not isinstance(self.conversation, Conversation):
            return False  # evaluation callers pass a stand-in, never deleted
        # Read the row, not this instance: DELETE may run in another worker.
        rows = Conversation._base_manager.filter(pk=self.conversation.pk, deleted=True)
        self.conversation_deleted = await database_sync_to_async(rows.exists)()
        return self.conversation_deleted

    def _turn_budget_reached(self):
        """True once this turn's input + output tokens reach MAX_TURN_TOKENS."""
        if not self.STOP_AT_TURN_BUDGET:
            return False
        turn_tokens = self.total_input_tokens + self.total_output_tokens
        return bool(self.MAX_TURN_TOKENS) and turn_tokens >= self.MAX_TURN_TOKENS

    async def _change_metadata(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Let ``change`` edit the holds in the chat's metadata; return what it returns.

        The row is locked and read again, because another tab may have answered a
        question since this run loaded the chat, but only where something is stored to
        answer, or something is to be stored.
        """
        chat = self.conversation
        stored = self._own_metadata if chat is None else getattr(chat, "metadata", None)
        metadata = dict(stored) if isinstance(stored, dict) else {}
        if _is_stored_chat(chat):
            try:
                result, row = await database_sync_to_async(change_stored_metadata)(
                    chat.pk, change, may_read_first=lambda row: not has_question(row)
                )
            except ChatIsGone:
                row = {}
                result = change(row)
            metadata = keep_stored_entries(metadata, row)
        else:
            metadata = copy.deepcopy(metadata)
            result = change(metadata)
        if chat is None:
            self._own_metadata = metadata
        elif metadata != (stored or {}):
            chat.metadata = metadata
        return result

    def _follow_up_changes(
        self, held: list[Any], skill: Any, host: Any = None
    ) -> list[str]:
        """Names of the further changes one answer to the held calls covers.

        The changes of the running skill, of the skills that make a held change and of
        its own kind, as far as they go on with it (``what_goes_on``), plus those the
        user already agreed to for this request. A run that
        calls models, and so costs credits, is covered only by a skill, and an edit of
        what already exists only by a question about that same edit.
        """
        own = [tool for tool in held if _is_own_change(tool)]
        held_names = {tool.name for tool in own}
        goes_on = what_goes_on(held_names)
        names = {name for name in workflow_tool_names(held_names) if goes_on(name)}
        names |= self._confirmed_changes
        if own and _is_platform_builtin_skill(skill):
            names |= set(skill.tool_names or [])
        # The question shows the settings of a held run, not those of a second one,
        # and the one prompt or run that a set_ or stop_ change is about.
        once = {
            tool.name
            for tool in own
            if _starts_a_run(tool) or tool.name.startswith(ONE_TARGET_PREFIXES)
        }
        names -= once
        held_names -= once
        labels = LABEL_CHANGES if held_names.isdisjoint(LABEL_CHANGES) else frozenset()
        kinds = {tool.category for tool in own} & ONE_ANSWER_CATEGORIES
        searches = SEARCHES_OUT & (
            {tool.name for tool in held} | self._confirmed_changes
        )
        return sorted(searches) + sorted(
            tool.name
            for tool in self._all_tools
            if _is_own_change(tool)
            # A v2 run can reach every tool. One answer still covers only what
            # the page of the question offers.
            and (host is None or host.on_page(tool))
            and (
                tool.name in names
                or (
                    tool.category in kinds
                    and (tool.name in held_names or goes_on(tool.name))
                    and not _starts_a_run(tool)
                    and tool.name not in labels
                    and (
                        tool.name in held_names
                        or not tool.name.startswith(EDIT_PREFIXES)
                    )
                )
            )
        )

    def _run_lives(self, run: str) -> bool:
        return StreamBuffer(self.conversation.pk).run_lives(run)

    async def _show_life(self, run: str) -> None:
        """Whoever answers the same question once more is told that this run is at it."""
        stream = StreamBuffer(getattr(self.conversation, "pk", None))
        while True:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(_SIGNS, stream.show_life, run)
            await asyncio.sleep(RUN_SIGN_SECONDS / 4)

    async def _end_answer(self, *, cut_off: bool = False) -> None:
        """Note once what became of the calls this run had a yes for."""
        run, self._answer_run = self._answer_run, ""
        if self._life is not None:
            self._life.cancel()
        if not run:
            return
        try:
            await self._change_metadata(
                partial(end_answer, run=run, outcomes=self._outcomes, cut_off=cut_off)
            )
        except DatabaseError as exc:
            # Then it is not known. The reply matters more.
            logger.warning("falcon_outcome_not_noted", error_type=type(exc).__name__)

    def _answer_covers(self, turn: _TurnState, tool: Any, args: Any) -> bool:
        """Whether the "yes" of this turn also covers this further change."""
        if tool.name in SEARCHES_OUT:
            return tool.name in self._confirmed_changes
        if tool.name not in self._confirmed_changes or not _is_own_change(tool):
            return False
        if turn.host is not None and (
            not turn.host.on_page(tool)
            # What it replaces must have been shown.
            or tool.name == "save_memory"
        ):
            return False
        # Attaching an evaluation with run=true starts its paid run as well.
        return not args.get("run") or "run_dataset_evals" in self._confirmed_changes

    def _waits_for_yes(
        self,
        turn: _TurnState,
        tool: Any,
        call: tuple[str, str] | None = None,
        *,
        outside_content: bool,
        own_words: bool = False,
    ) -> bool:
        """Whether a call of this tool, or this exact call, needs a yes first. A v2 run
        adds rules to today's, never fewer."""
        if tool is None:
            return False
        # Who asks a v2 chat to remember something needs no question, see ``change_waits``.
        has_own_rule = turn.host is not None and tool.name == "save_memory"
        if (
            call in self._settled_calls
            or tool.name in self._brought_in
            or (
                not has_own_rule
                and _requires_turn_confirmation(tool, outside_content=outside_content)
            )
        ):
            return True
        return turn.host is not None and (
            call in turn.host.started_before
            or turn.host.change_waits(
                tool, outside_content=outside_content, own_words=own_words
            )
        )

    @staticmethod
    def _deletes(turn: _TurnState, tool: Any) -> bool:
        return _is_destructive_tool(tool) or (
            turn.host is not None and turn.host.effect(tool) == "delete"
        )

    async def _change_refusal(
        self, turn: _TurnState, tool: Any, args: dict[str, Any]
    ) -> str | None:
        """Why a v2 run does not make this change at all, or None. No yes helps here,
        so it comes before the question."""
        if turn.host.effect(tool) == "read":
            return None
        name = tool.name
        if self.run_kind == "judge":
            return ToolResult.permission_denied(
                f"Tool '{name}' changes something, and an evaluation only reads."
            ).content
        # None and a missing field mean "not known", which is no permission.
        if getattr(self.tool_context, "support_session", None) is not False:
            from accounts.permissions import RefusesSupportSession

            logger.info("falcon_change_refused", tool=name, code="support_session")
            return ToolResult.permission_denied(
                f"'{name}' was not run. {RefusesSupportSession.message}. "
                "(code: support_session)"
            ).content
        # Asked again at every change: the plan can end while a turn runs.
        kept = await database_sync_to_async(drop_unentitled_tools)(
            [tool], self.tool_context.organization
        )
        if not kept:
            logger.info("falcon_change_refused", tool=name, code="not_in_plan")
            return ToolResult.permission_denied(
                f"'{name}' was not run. It is not available on this organization's plan."
            ).content
        if name == "save_memory":
            from ee.falcon_ai.memory import memory_write_refusal

            if (
                len(str(args.get("key"))) + len(str(args.get("value")))
                > LONG_MEMORY_CHARS
            ):
                return await asyncio.to_thread(memory_write_refusal, args)
            return memory_write_refusal(args)
        return None

    @database_sync_to_async
    def _load_held_skill(self, skill_id: str) -> Any:
        from ee.falcon_ai.views_skills import usable_skill

        return usable_skill(
            self.tool_context.organization, self.tool_context.workspace, skill_id
        )

    def _judge_access_change(
        self, turn: _TurnState, name: str, args: dict[str, Any]
    ) -> tuple[list[dict[str, str]], str, list[str]]:
        """Who becomes what, what is done with it (see ``judge_access_change``), and the
        addresses in the order if it is for none of them."""
        effects = build_access_change_effects(
            name, args, self.tool_context, self._tool_named(name)
        )
        here = []
        try:
            here = names_here(effects, self.tool_context)
        except DatabaseError as exc:
            # Then only an address or an ID tells who is meant.
            logger.warning("falcon_names_not_read", error_type=type(exc).__name__)
        earlier = turn.typed_chat[:-1]
        verdict = judge_access_change(
            turn.typed_text,
            effects,
            turn.active_refused_access_effects,
            outside_content=turn.has_outside_content,
            earlier=earlier,
            here=here,
        )
        typed = addresses_of_others(
            turn.typed_text, effects, earlier=earlier, here=here
        )
        return effects, verdict, typed

    def _read_pending_refused_access_changes(self) -> list[dict[str, str]]:
        chat = self.conversation
        metadata = (
            self._own_metadata if chat is None else getattr(chat, "metadata", None)
        )
        if not isinstance(metadata, dict):
            return []
        pending = metadata.get(PENDING_REFUSED_ACCESS_KEY)
        if not isinstance(pending, list):
            return []
        return [
            {str(k): str(v) for k, v in item.items()}
            for item in pending
            if isinstance(item, dict)
        ]

    async def _write_pending_refused_access_changes(
        self, added: list[dict[str, str]]
    ) -> None:
        """Remember refused access changes."""

        def store(metadata: dict[str, Any]) -> None:
            stored = metadata.pop(PENDING_REFUSED_ACCESS_KEY, None)
            kept = [e for e in stored if isinstance(e, dict)] if stored else []
            there = {_canonical_tool_args(effect) for effect in kept}
            kept += [
                dict(effect)
                for effect in added
                if _canonical_tool_args(effect) not in there
            ]
            if kept:
                metadata[PENDING_REFUSED_ACCESS_KEY] = kept

        await self._change_metadata(store)

    @staticmethod
    def _apply_precontent_to_last_user_message(
        messages, precontent_blocks, file_images
    ):
        """Attach precontent and case media to the last user message; text-only stays a string so per-message truncation still applies."""
        if not (file_images or precontent_blocks):
            return
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
                continue
            msg["content"] = join_user_content(
                msg["content"], precontent_blocks, file_images
            )
            return

    def _tools_as_openai_format(self):
        """Convert tools to OpenAI function calling format (cached after first call)."""
        if self._cached_openai_tools is not None:
            return self._cached_openai_tools
        result = []
        for tool in self.tools:
            schema = tool.input_schema
            params = (
                schema
                if schema.get("properties")
                else {"type": "object", "properties": {}}
            )
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": params,
                    },
                }
            )
        self._cached_openai_tools = result
        return result

    def _sent_tools(self) -> list[dict[str, Any]]:
        """The tools as the model's route sends them, for everything that counts them."""
        tools = self._tools_as_openai_format()
        known = self._cached_sent_tools
        if known is None or known[0] is not tools:
            as_sent = getattr(self.llm_client, "tools_as_sent", None)
            known = (tools, as_sent(tools) if as_sent else tools)
            self._cached_sent_tools = known
        return known[1]

    @database_sync_to_async
    def _load_memories(self):
        """Load workspace memories for the prompt builder.

        Memories belong to one workspace. None are loaded without a workspace
        or when the user cannot access it.
        """
        if not _falcon_ai_installed():
            return []
        from ee.falcon_ai.models import FalconMemory
        from ee.falcon_ai.tool_scope import authenticated_tool_scope

        user = self.tool_context.user
        workspace = self.tool_context.workspace
        try:
            if user is None or workspace is None:
                return []
            if not user.can_access_workspace(workspace):
                return []
            with authenticated_tool_scope(self.tool_context):
                memories = FalconMemory.objects.filter(
                    organization=self.tool_context.organization,
                    workspace=workspace,
                ).values("key", "value")[:20]
                return list(memories)
        except Exception:
            return []

    @database_sync_to_async
    def _load_mcp_tools_sync(self):
        """Load MCP connector tools (sync, called via database_sync_to_async)."""
        from ee.falcon_ai.mcp_tools import (
            disambiguate_mcp_tool_names,
            load_gateway_mcp_tools,
            load_mcp_tools,
        )

        with authenticated_tool_scope(self.tool_context):
            falcon_tools = load_mcp_tools(
                organization=self.tool_context.organization,
                workspace=self.tool_context.workspace,
                user=self.tool_context.user,
            )
            gateway_tools = load_gateway_mcp_tools(
                organization=self.tool_context.organization,
                workspace=self.tool_context.workspace,
                user=self.tool_context.user,
            )
            return disambiguate_mcp_tool_names([*falcon_tools, *gateway_tools])

    async def _load_mcp_tools(self):
        """Load external MCP connector tools for this org/workspace."""
        try:
            return await self._load_mcp_tools_sync()
        except Exception as e:
            logger.warning("Failed to load MCP tools: %s", e)
            return []

    async def run(
        self,
        user_message,
        history_messages,
        send_callback,
        context_page="",
        context_info=None,
        file_images=None,
        precontent_blocks=None,
        skill=None,
        system_prompt_override=None,
        tools_override=None,
        raise_on_stream_error: bool = False,
        one_time_callback=None,
        pending_updates=None,
        initial_outside_content: bool = False,
        typed_message: str | None = None,
        confirmation: dict[str, str] | None = None,
        question_seen: str | None = None,
        cut_files: Sequence[CutFile] = (),
    ):
        from ee.falcon_ai._compat import analysis_transport_scope

        guard = getattr(self.tool_context, "background_analysis", None)
        with analysis_transport_scope(guard):
            try:
                return await self._run(
                    user_message,
                    history_messages,
                    send_callback,
                    context_page,
                    context_info,
                    file_images,
                    precontent_blocks,
                    skill,
                    system_prompt_override,
                    tools_override,
                    raise_on_stream_error=raise_on_stream_error,
                    one_time_callback=one_time_callback,
                    pending_updates=pending_updates,
                    initial_outside_content=initial_outside_content,
                    typed_message=typed_message,
                    confirmation=confirmation,
                    question_seen=question_seen,
                    cut_files=cut_files,
                )
            except asyncio.CancelledError:
                self.stop_arrived = True
                raise
            finally:
                # After a Stop or an error. A run that came to its end has done it.
                await asyncio.shield(self._end_answer(cut_off=True))

    async def _run(
        self,
        user_message,
        history_messages,
        send_callback,
        context_page="",
        context_info=None,
        file_images=None,
        precontent_blocks=None,
        skill=None,
        system_prompt_override=None,
        tools_override=None,
        raise_on_stream_error: bool = False,
        one_time_callback=None,
        pending_updates=None,
        initial_outside_content: bool = False,
        typed_message: str | None = None,
        confirmation: dict[str, str] | None = None,
        question_seen: str | None = None,
        cut_files: Sequence[CutFile] = (),
    ):
        """Execute the agent loop with mode detection, parallel tool execution, and retry.

        Args:
            typed_message: What the user typed, when ``user_message`` also carries
                attached or fetched text, or the name of a skill. Only this answers a
                held change, orders an access change and, with the page, picks the mode.
            confirmation: A click on a button under a question: its ``question_id``
                and the ``answer``, confirm or cancel. The text is not read then.
            question_seen: The id of the question on the screen of the person who
                typed. Their "yes" answers no other one.
            cut_files: The attached files that ``user_message`` shows only in part.
            one_time_callback: If provided, receives a tool's ``one_time_display``
                as a ``tool_call_result`` event for the live client only. That
                text is never added to model input, ``send_callback`` events or
                the returned tool call log. Without it the text is dropped.
            system_prompt_override: If provided, replaces the default PromptBuilder
                system prompt. Used by AgentEvaluator to inject eval-specific instructions.
            tools_override: If provided, replaces the mode-detected tools list.
                Used by AgentEvaluator to restrict available tools.
        """

        from ee.falcon_ai._compat import current_guard

        background_guard = (
            getattr(self.tool_context, "background_analysis", None) or current_guard()
        )
        if background_guard is not None:
            self.tool_context = await background_guard.checkpoint()
        self.tool_context.require_foreground_execution()
        from ai_tools.tools.tracing.render_widget import drawn_widgets

        self.tool_context.drawn_widgets = drawn_widgets(
            (context_info or {}).get("widgets")
        )

        self.reads_only = await database_sync_to_async(has_read_only_role)(
            self.tool_context
        )

        # Evaluate any pending destructive-tool confirmation strictly from this
        # explicit user message (never from tool-role results appended mid-loop).
        typed = user_message if typed_message is None else typed_message
        turn_has_outside_content = bool(
            initial_outside_content or file_images or precontent_blocks
        ) or summary_has_stored_content(self.conversation)
        run_id = str(uuid.uuid4())
        answer = await self._change_metadata(
            lambda metadata: take_answer(
                metadata,
                typed,
                run=run_id,
                click=confirmation,
                seen=question_seen,
                lives=self._run_lives,
            )
        )
        self._outcomes = {}
        if answer.agreed:
            self._answer_run = run_id
            self._life = asyncio.create_task(self._show_life(run_id))
        if answer.reply == "closed":
            return await self._say_without_model(answer.told, send_callback)
        if answer.reply == "elsewhere":
            return await self._show_open_question(answer, send_callback)
        active_refused_access_effects = self._read_pending_refused_access_changes()
        reply = answer.reply
        held_request = answer.request
        # Exact calls with a yes that did not run yet.
        self._confirmed_destructive_calls = held_call_keys(answer.agreed)
        # Further changes this "yes" covers, by tool name.
        self._confirmed_changes = held_follow_ups(answer.agreed)
        # Exact calls that need a new "yes" even before anything was read: what the user
        # did not agree to so far, what another tab is running, and what this turn ran.
        self._settled_calls = set(answer.waiting)
        # Tools that only text the user did not type has brought into this run.
        self._brought_in = set()
        if answer.wanted_more or any(
            call.get("outside_content", True) for call in answer.calls
        ):
            # This turn goes on with the one that asked, whatever the reply says. What
            # was read there may still steer it, so another change is asked about too.
            turn_has_outside_content = True
        # A skill comes with one message only. Its request goes on after the "yes".
        if (
            skill is None
            and tools_override is None
            and background_guard is None
            and reply == "confirm"
            and held_request.get("skill_id")
        ):
            skill = await self._load_held_skill(held_request["skill_id"])
        if skill is not None and _is_outside_skill(
            skill, getattr(self.tool_context.user, "id", None)
        ):
            # A colleague wrote its steps, so the user is asked before a change.
            turn_has_outside_content = True

        # 0. Cluster-RCA delegation. When the cluster-rca skill is active on the
        # first turn, hand off to the dedicated cluster-analysis agent: it streams
        # its own investigation over this socket and caches the synthesis. Falcon
        # answers the follow-up turns (which arrive without the skill) against that
        # synthesis. Falls through to the normal loop if no cluster is in context.
        # First exchange = no assistant turn yet. (The user's message is already
        # saved to history by the consumer before we get here, so we can't test
        # `not history_messages` — check for a prior assistant reply instead. One that
        # was stopped or failed before its first word is none.)
        _is_first_turn = not any(
            m.get("role") == "assistant"
            for m in without_blank_replies(history_messages)
        )
        if (
            background_guard is None
            and tools_override is None
            and skill is not None
            and getattr(skill, "slug", None) == "cluster-rca"
            and _is_first_turn
        ):
            from ee.agenthub.cluster_rca.falcon_bridge import run_cluster_rca

            rca_result = await run_cluster_rca(
                tool_context=self.tool_context,
                context_info=context_info,
                user_message=user_message,
                send_callback=send_callback,
                workspace_check=self.workspace_check,
            )
            if rca_result is not None:
                if rca_result.get("workspace_unavailable") is True:
                    self.workspace_ended = True
                return rca_result

        if self.engine_choice.v2 and background_guard is None:
            return await self._run_v2(
                _TurnState(
                    user_message=user_message,
                    send_callback=send_callback,
                    one_time_callback=one_time_callback,
                    system_prompt_override=system_prompt_override,
                    tools_override=tools_override,
                    raise_on_stream_error=raise_on_stream_error,
                    background_guard=None,
                    skill=skill,
                    answer=answer,
                    answer_run=run_id,
                    has_outside_content=turn_has_outside_content,
                    active_refused_access_effects=active_refused_access_effects,
                    messages=[],
                    openai_tools=[],
                    typed_text=(
                        typed_message
                        if typed_message is not None
                        else ("" if initial_outside_content else user_message)
                    ),
                    cut_files=cut_files,
                ),
                history_messages,
                context_page=context_page,
                context_info=context_info,
                file_images=file_images,
                precontent_blocks=precontent_blocks,
                pending_updates=pending_updates,
            )

        # Before a summary takes the place of the older ones.
        typed_before = _typed_in(history_messages)

        # 1. Detect mode and load tools
        self.mode = detect_mode(context_page, typed)
        focus = chosen_focus(self.mode, context_info)
        # Plan verdicts for tools the model calls by name, kept for this run only.
        self._entitlement_verdicts: dict[str, bool] = {}
        confirmed_names = {
            name for name, _ in self._confirmed_destructive_calls
        } | self._confirmed_changes
        if background_guard is not None:
            from ee.falcon_ai._compat import background_tools

            # Neither a mode, a skill nor tools_override may broaden this job.
            self.tools = list(background_tools(tool_registry, self.tool_context))
        elif tools_override is not None:
            self.tools = tools_override
        else:
            mode_tools = load_tools_for_mode(self.mode, active_skill=skill, focus=focus)
            # A plain "yes" or "call it B" names no topic, so the page alone picks its
            # mode. Offer the tools of the held request again, or it cannot be finished.
            offered = {tool.name for tool in mode_tools}
            held_mode = held_request.get("mode")
            if held_mode and held_mode not in (self.mode, "imagine"):
                for tool in load_tools_for_mode(held_mode):
                    if tool.name not in offered:
                        mode_tools.append(tool)
                        offered.add(tool.name)
            # Text the user did not type may name another topic: an attached file, a
            # page, the name of a skill. Its tools are offered as well, or "import
            # this" finds none, but it lifts no hold: from outside text, what is more
            # than a plain read waits for a yes.
            suggested_mode = detect_mode(context_page, user_message)
            further = [tool_registry.get(name) for name in sorted(confirmed_names)]
            if suggested_mode != self.mode:
                further += load_tools_for_mode(suggested_mode)
            for tool in further:
                if tool is None or tool.name in offered:
                    continue
                mode_tools.append(tool)
                offered.add(tool.name)
                if turn_has_outside_content and not _only_reads(tool):
                    self._brought_in.add(tool.name)
            if orders_a_search(typed):
                self._brought_in -= SEARCHES_OUT
            if self.reads_only:
                mode_tools = reading_tools(mode_tools)
            # Entitlement checks may query the database, so run them off the loop.
            self.tools = await database_sync_to_async(drop_unentitled_tools)(
                mode_tools,
                self.tool_context.organization,
            )

        # Background analysis never discovers connectors or acquires OAuth state.
        if tools_override is None and background_guard is None:
            mcp_tools = await self._load_mcp_tools()
            if self.reads_only:
                mcp_tools = reading_tools(mcp_tools)
            if mcp_tools:
                seen = {t.name for t in self.tools}
                # Fail closed on any colliding MCP wrapper names instead of
                # silently letting the newest connector win.
                mcp_name_counts: dict[str, int] = {}
                for mt in mcp_tools:
                    mcp_name_counts[mt.name] = mcp_name_counts.get(mt.name, 0) + 1
                for mt in mcp_tools:
                    if mcp_name_counts.get(mt.name, 0) > 1:
                        logger.warning(
                            "falcon_ai_mcp_tool_name_collision",
                            tool_name=mt.name,
                        )
                        continue
                    if mt.name not in seen:
                        self.tools.append(mt)
                        seen.add(mt.name)

        # Two-tier tool system (like Claude Code):
        # Tier 1: Always-loaded tools — sent to API in every request
        # Tier 2: Deferred tools — only names in system prompt, loaded via tool_search
        total_tools_available = len(self.tools)
        if background_guard is None:
            self._all_tools = list(self.tools)  # Interactive tool_search only

        # Extract recent tool names for continuity
        recent_tool_names = set(confirmed_names)
        if self.mode == "imagine":
            recent_tool_names |= IMAGINE_TOOLS
        for msg in without_blank_replies(history_messages)[-6:]:
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("tool_name"):
                    recent_tool_names.add(tc["tool_name"])

        # Filter to ~40 active tools (sent to API with full schemas)
        if background_guard is None:
            self.tools = filter_tools_for_message(
                self.tools,
                f"{user_message} {focus}" if focus else user_message,
                recent_tool_names,
                max_tools=40,
            )
        self._cached_openai_tools = None

        # Send mode_detected event
        await send_callback(
            {
                "type": "mode_detected",
                "data": {
                    "mode": self.mode,
                    "tool_count": len(self.tools),
                    "total_tools_available": total_tools_available,
                },
            }
        )

        # 2. Build system prompt
        if system_prompt_override:
            system_prompt = system_prompt_override
        else:
            # Default: use PromptBuilder
            memories = await self._load_memories()
            workspace = self.tool_context.workspace
            workspace_name = (
                workspace.display_name or workspace.name if workspace else None
            )
            user_email = self.tool_context.user.email

            ctx_info = context_info or {}
            context_str = context_page
            if ctx_info.get("entity_type") and ctx_info.get("entity_id"):
                context_str += (
                    f" (viewing {ctx_info['entity_type']} ID: {ctx_info['entity_id']})"
                )
            if ctx_info.get("path"):
                context_str += f" at {ctx_info['path']}"
            if focus:
                context_str += (
                    f". For this question the user chose the {focus} context: "
                    f"look there as well, and keep drawing the answer here"
                )

            # Imagine mode: append instruction from frontend context
            extra = ctx_info.get("extra") or {}
            if extra.get("instruction"):
                context_str += f"\n\n## Mode Instructions\n{extra['instruction']}"
            if self.mode == "imagine":
                from ee.falcon_ai.toolkit.page_context import widgets_note

                shown = widgets_note(self.tool_context.drawn_widgets)
                context_str += f"\n\n## Widgets in the view\n{shown}" if shown else ""

            base_system_prompt = self.prompt_builder.build(
                mode=self.mode,
                skill=skill,
                memories=[],
                tools=self.tools,
                context=context_str,
                workspace_name=workspace_name,
                user_email=user_email,
            )
            memory_char_budget = self.context_manager.memory_char_budget(
                base_system_prompt=base_system_prompt,
                history=history_messages,
                user_message=user_message,
                context_summary=self.conversation.context_summary,
            )
            system_prompt = self.prompt_builder.build(
                mode=self.mode,
                skill=skill,
                memories=memories,
                tools=self.tools,
                context=context_str,
                workspace_name=workspace_name,
                user_email=user_email,
                memory_char_budget=memory_char_budget,
                user_id=getattr(self.tool_context.user, "id", None),
            )
            if self.reads_only:
                system_prompt += f"\n\n{ROLE_NOTE}"

        # 3. Context compaction — multi-tier: light strip or full LLM summarization
        (
            self.conversation,
            history_messages,
        ) = await self.context_manager.compact_if_needed(
            self.conversation,
            history_messages,
            self.llm_client,
            pending_updates=pending_updates,
            load_older=self.load_older_messages,
        )
        if summary_has_stored_content(self.conversation):
            turn_has_outside_content = True
        self._count_summary_usage()

        # 4. Build messages with context management
        try:
            messages = self.context_manager.prepare_messages(
                system_prompt,
                history_messages,
                _with_cut_files_note(user_message, cut_files),
                context_summary=self.conversation.context_summary,
            )
        except PromptBudgetExceededError as exc:
            error_msg = str(exc)
            await send_callback({"type": "error", "data": {"error": error_msg}})
            return {
                "id": str(uuid.uuid4()),
                "content": error_msg,
                "tool_calls": [],
                "model": "",
                "input_tokens": 0,
                "output_tokens": 0,
            }

        self._apply_precontent_to_last_user_message(
            messages,
            precontent_blocks,
            file_images,
        )
        self._show_held_calls(messages, answer.agreed)

        # No mid-conversation system messages — causes 400 errors with Anthropic API.
        # Tool-use reasoning guidance is in the main system prompt instead.

        openai_tools = self._tools_as_openai_format()
        turn = _TurnState(
            user_message=user_message,
            send_callback=send_callback,
            one_time_callback=one_time_callback,
            system_prompt_override=system_prompt_override,
            tools_override=tools_override,
            raise_on_stream_error=raise_on_stream_error,
            background_guard=background_guard,
            skill=skill,
            answer=answer,
            answer_run=run_id,
            has_outside_content=turn_has_outside_content,
            active_refused_access_effects=active_refused_access_effects,
            messages=messages,
            openai_tools=openai_tools,
            typed_text=typed,
            typed_chat=[*typed_before, typed],
        )
        self.assistant_message_id = turn.message_id
        consecutive_errors = 0
        repetition_warned = set()

        for iteration in range(self.MAX_ITERATIONS):
            if not await self._before_model_call(turn, iteration):
                break

            streamed = await self._stream_model(turn)
            if streamed is None:
                break
            current_content, tool_calls_accumulator = streamed

            # If LLM returned nothing (no text and no tool calls), break to prevent empty iterations
            if not current_content and not tool_calls_accumulator:
                break

            # If no tool calls, we're done
            if not tool_calls_accumulator:
                break

            # Usage is drained: the call that reached the budget keeps its
            # text and billing, but its tool calls are not dispatched.
            if self._turn_budget_reached():
                turn.budget_exhausted = True
                break
            # Nor any tool calls, if the chat was deleted during the model call.
            if await self._conversation_deleted():
                break

            # Build assistant message with tool calls for conversation.
            # rstrip: some upstreams reject trailing whitespace in history.
            _content = current_content.rstrip() if current_content else ""
            turn.messages.append(
                {
                    "role": "assistant",
                    "content": _content or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc["arguments"],
                            },
                        }
                        for tc in tool_calls_accumulator.values()
                    ],
                }
            )

            tool_call_items = list(tool_calls_accumulator.items())
            iteration_errors = await self._execute_step(
                turn, tool_call_items, iteration
            )
            if iteration_errors is None:
                turn.is_told = True
                break

            # Self-correction: track consecutive errors
            if iteration_errors == len(tool_call_items):
                consecutive_errors += 1
            else:
                consecutive_errors = 0

            if consecutive_errors >= SELF_CORRECTION_THRESHOLD:
                # Deduplicate: skip if the last note already has a hint
                if "consecutive tool call failures" in turn.last_note:
                    consecutive_errors = 0
                else:
                    # Build a helpful hint with available tool names
                    available_tools = ", ".join(t.name for t in self.tools[:30])
                    turn.add_note(
                        "STOP: You have had multiple consecutive tool call failures. "
                        "You MUST try a DIFFERENT tool or DIFFERENT parameters. "
                        "Do NOT call the same tool with the same approach again.\n\n"
                        f"Available tools you can use: {available_tools}\n\n"
                        "Common tools: list_datasets, list_eval_templates, whoami, "
                        "list_projects, search_traces, get_usage_overview, "
                        "list_experiments, list_prompt_templates.\n\n"
                        "If you cannot complete the task, explain what went wrong "
                        "and ask the user for help."
                    )
                    consecutive_errors = 0  # reset after hint

            # Repetition detection: warn if same tool called too many times
            tool_name_counts = {}
            for log_entry in turn.tool_log:
                tn = log_entry["tool_name"]
                tool_name_counts[tn] = tool_name_counts.get(tn, 0) + 1
            for tn, count in tool_name_counts.items():
                # Once per tool, the first time its count reaches the threshold
                # (a parallel batch can jump past it).
                if count >= REPETITION_THRESHOLD and tn not in repetition_warned:
                    repetition_warned.add(tn)
                    turn.add_note(
                        f"NOTE: You have called '{tn}' {count} times. "
                        "Avoid calling the same tool repeatedly — summarize "
                        "the data you already have and move on. If you need "
                        "more details, explain what you found so far and ask "
                        "the user if they want you to continue."
                    )

            # max_tokens means the model's output was truncated — don't continue the loop
            if turn.finish_reason == "max_tokens":
                logger.warning(
                    "falcon_ai_max_tokens_hit",
                    conversation_id=str(self.conversation.id),
                    iteration=iteration + 1,
                )
                break

        return await self._finish_turn(turn, pending_updates)

    def _count_summary_usage(self) -> None:
        """Fold summary completion token usage into turn totals exactly once."""
        summary_in = int(getattr(self.llm_client, "_simple_input_tokens", 0) or 0)
        summary_out = int(getattr(self.llm_client, "_simple_output_tokens", 0) or 0)
        if summary_in or summary_out:
            self.total_input_tokens += summary_in
            self.total_output_tokens += summary_out
            self.llm_client._simple_input_tokens = 0
            self.llm_client._simple_output_tokens = 0

    def _show_held_calls(
        self, messages: list[dict[str, Any]], agreed: list[dict[str, Any]]
    ) -> None:
        """Repeat the confirmed calls in full on the last reply of the history."""
        # History cuts a long reply, and with it the arguments of a held call.
        # Show them uncut, or the repeat never matches what was confirmed.
        last_reply = next(
            (m for m in reversed(messages) if m["role"] == "assistant"), None
        )
        if self._confirmed_destructive_calls and last_reply:
            held_calls = "\n".join(
                f"{item.get('tool_name')}: {_canonical_tool_args(item.get('args'))}"
                for item in agreed
            )
            last_reply["content"] += "\n\nExact held calls:\n" + data_block(
                REPLAYED_ASSISTANT_BLOCK_LABEL, neutralize(held_calls)
            )
            if self._confirmed_changes:
                last_reply["content"] += f"\n\n{FOLLOW_THROUGH_NOTE}"
            # Outside the block, whose text the model is told not to act on.
            if any(holds_redacted_value(item.get("args")) for item in agreed):
                last_reply["content"] += f"\n\n{HIDDEN_VALUE_NOTE}"

    # ── v2 ──

    async def _run_v2(
        self,
        turn: _TurnState,
        history_messages,
        *,
        context_page,
        context_info,
        file_images,
        precontent_blocks,
        pending_updates,
    ) -> dict[str, Any]:
        """One chat turn or one judgement by the rules of ``_TurnHost``.

        What comes before (guards, confirmations, skill, cluster-rca) and after it
        (notice, completion card, title) is the code of the legacy loop.
        """
        from ee.agent_runtime.run_record import RunRecord
        from tfc.middleware.workspace_context import get_current_organization

        # An eval task has no user, so its context names no organization.
        organization = self.tool_context.organization or get_current_organization()
        record = RunRecord(
            self.engine_choice,
            surface="eval" if self.run_kind == "judge" else "chat",
            organization_id=getattr(organization, "id", None),
        )
        self.run_info = record.info
        turn.held_memories = {
            (held["tool_name"], held["args_digest"]): held["memory"]
            for held in turn.answer.agreed
            if held.get("memory")
        }
        outcome = "error"
        error: str | None = None
        try:
            try:
                await self._prepare_v2(
                    turn,
                    history_messages,
                    context_page=context_page,
                    context_info=context_info,
                    file_images=file_images,
                    precontent_blocks=precontent_blocks,
                    pending_updates=pending_updates,
                )
                outcome = await self._drive_v2(turn, record)
                turn.host.keep_what_was_read()
            except PromptBudgetExceededError as exc:
                outcome, error = "input_too_large", "input_too_large"
                message = str(exc)
                await turn.send_callback({"type": "error", "data": {"error": message}})
                turn.full_content = turn.full_content or message
                self.partial_content = self.final_turn_content = turn.full_content
                await self._end_answer()
                # No title: it would send the same question once more.
                result = self._turn_result(turn, None)
            else:
                result = await self._finish_turn(turn, pending_updates)
            return {**result, "run_info": self.run_info}
        except asyncio.CancelledError:
            if outcome == "error":
                # Later only the title was stopped. The answer was complete.
                outcome = "stopped"
            raise
        except Exception as exc:
            outcome = "error"
            error = _error_code(exc)
            raise
        finally:
            # The title is a model call too.
            self._note_usage(record.info)
            record.close(outcome, error)

    def _note_usage(self, info: dict[str, Any]) -> None:
        info["input_tokens"] = self.total_input_tokens
        info["output_tokens"] = self.total_output_tokens
        info["cost"] = getattr(self.llm_client, "_gateway_cost", 0) or 0

    async def _chat_toolkit(
        self, turn: _TurnState, history_messages, context_page, focus
    ) -> Toolkit:
        """Everything the plan covers, and which of it today's mode would offer.

        Two lists that are easy to mix up. ``page`` decides what every request on
        that page starts with. ``page_tools`` also follows the words of the message
        and decides which changes need a yes.
        """
        from ee.falcon_ai.memory import SearchMemoryTool
        from ee.falcon_ai.toolkit import chat_toolkit

        page_tools = load_tools_for_mode(
            self.mode, active_skill=turn.skill, focus=focus
        )
        held_mode = turn.held_request.get("mode")
        if held_mode and held_mode not in (self.mode, "imagine"):
            page_tools += load_tools_for_mode(held_mode)
        # The name of a skill brings the tools of its topic, as in the legacy loop. Text
        # from outside does not: what it asks for waits for a yes.
        named_mode = detect_mode(context_page, turn.user_message)
        if named_mode != self.mode and not turn.has_outside_content:
            page_tools += load_tools_for_mode(named_mode)
        # The confirmed tools are offered, but not as tools of the page: another
        # call of one of them still needs its own yes.
        recent = sorted(
            {name for name, _ in self._confirmed_destructive_calls}
            | self._confirmed_changes
        )
        if held_name := turn.held_request.get("tool_name"):
            recent.append(held_name)
        most = ContextManager.MAX_MESSAGE_CHARS
        texts = [
            str(message.get("content") or "")[:most] for message in history_messages
        ]
        # In a tight window a search finds these again.
        if len(turn.user_message) + sum(map(len, texts)) <= TIGHT_CHAT_CHARS:
            recent += [
                call["tool_name"]
                for message in without_blank_replies(history_messages)[-6:]
                for call in message.get("tool_calls") or []
                if isinstance(call, dict) and call.get("tool_name")
            ]
        mcp_tools = await self._load_mcp_tools()
        # Connector tools come from this run's own list only.
        catalogue = [
            tool
            for tool in tool_registry.list_all()
            if getattr(tool, "category", "") != "mcp_external"
        ]
        if self.reads_only:
            page_tools, catalogue = reading_tools(page_tools), reading_tools(catalogue)
            mcp_tools = reading_tools(mcp_tools)
        # Plan features are read from the database.
        toolkit: Toolkit = await database_sync_to_async(chat_toolkit)(
            tool_context=self.tool_context,
            catalogue_tools=catalogue,
            page_tools=page_tools,
            mcp_tools=mcp_tools,
            recent_names=recent,
            search_memory=SearchMemoryTool(),
            page=context_page,
        )
        return toolkit

    async def _chat_system_prompts(
        self, turn: _TurnState, history_messages, context_page, context_info
    ) -> tuple[list[str], Any]:
        """The prompt, then without the memories on top, then without the tool index as
        well, and what was recalled. When the window is tight, what v2 has added gives
        way before anything that the old loop shows."""
        from ee.falcon_ai.memory import recall
        from ee.falcon_ai.prompt_builder_v2 import PromptBuilderV2
        from ee.falcon_ai.toolkit.page_context import page_context

        page, holds_free_text = page_context(
            {"page": context_page, **(context_info or {})}
        )
        if holds_free_text:
            # Anybody can send a link, so its text is as foreign as a file.
            turn.has_outside_content = True
        workspace = self.tool_context.workspace
        toolkit = self.toolkit  # None for a caller who allows no tool at all

        def build(memories, budget=None, more=(), asked_for=(), index=""):
            return PromptBuilderV2().build(
                mode=self.mode,
                skill=turn.skill,
                memories=memories,
                tools=toolkit.offered if toolkit else [],
                context="",
                workspace_name=(
                    workspace.display_name or workspace.name if workspace else None
                ),
                user_email=self.tool_context.user.email,
                memory_char_budget=budget,
                more_memories=more,
                asked_for=asked_for,
                user_id=getattr(self.tool_context.user, "id", None),
                index_text=index,
                page=page,
            )

        # As much room as the old loop finds for them: its count of the chat, and a
        # prompt that is shorter than its own.
        as_today = ContextManager()
        as_today.MAX_HISTORY_TOKENS = self._most_prompt_tokens()
        budget = as_today.memory_char_budget(
            base_system_prompt=build([]) + self._open_changes_note(turn),
            history=history_messages,
            user_message=turn.user_message,
            context_summary=self.conversation.context_summary,
        )
        recalled = await recall(
            self.tool_context,
            turn.user_message,
            min(MAX_MEMORY_SECTION_CHARS, budget),
            use_omega=self.engine_choice.name == "omega",
        )
        today, more, asked_for = recalled.entries, recalled.more(), recalled.asked_for
        index = toolkit.index_text() if toolkit else ""
        return [
            build(today, budget, more, asked_for, index),
            build(today, budget, index=index),
            build(today, budget),
        ], recalled

    async def _prepare_v2(
        self,
        turn: _TurnState,
        history_messages,
        *,
        context_page,
        context_info,
        file_images,
        precontent_blocks,
        pending_updates,
    ) -> None:
        """Tools, prompt and history: everything before the first model call."""
        self.assistant_message_id = turn.message_id
        # The same list: a reply that is cut off is saved with what has run.
        self.partial_tool_calls = turn.tool_log
        self.context_manager = ContextManager(profile="v2")
        self.llm_client.provider_features = "v2"
        # By the page and the typed words. The mode decides which changes need no
        # yes, so the words of a file or a fetched page must not choose it.
        self.mode = detect_mode(context_page, turn.typed_text)
        if turn.tools_override is None:
            self.toolkit = await self._chat_toolkit(
                turn,
                history_messages,
                context_page,
                chosen_focus(self.mode, context_info),
            )
        elif self.toolkit is None and turn.tools_override:
            from ee.falcon_ai.toolkit import judge_toolkit

            self.toolkit = judge_toolkit(tools=turn.tools_override)
        # Without a tool there is nothing to read on in either.
        self.tools = self.toolkit.offered if self.toolkit else []
        self._all_tools = self.toolkit.all_tools if self.toolkit else []
        self._cached_openai_tools = None

        await turn.send_callback(
            {
                "type": "mode_detected",
                "data": {
                    "mode": self.mode,
                    "tool_count": len(self.tools),
                    "total_tools_available": len(self._all_tools),
                },
            }
        )

        recent_messages = history_messages
        if self.run_kind != "judge":
            turn.typed_chat = [*_typed_in(recent_messages), turn.typed_text]
        prompts, recalled = [turn.system_prompt_override or ""], None
        if not turn.system_prompt_override:
            prompts, recalled = await self._chat_system_prompts(
                turn, history_messages, context_page, context_info
            )
        # What older messages may take, should the chat get no summary: what is left next
        # to the prompt, the question with its files and the tools. Else they would push
        # out the memories and the tool index.
        reserve = self.llm_client.max_tokens + self.window_tokens // 4
        room = min(self._most_prompt_tokens(), self.window_tokens - reserve)
        room -= self.context_manager.estimate_messages_tokens(
            [{"content": prompts[0]}, {"content": turn.user_message}]
        )
        compacting = asyncio.ensure_future(
            self.context_manager.compact_if_needed(
                self.conversation,
                history_messages,
                self.llm_client,
                pending_updates=pending_updates,
                load_older=self.load_older_messages,
                history_room=room,
            )
        )
        try:
            self.conversation, history_messages = await asyncio.shield(compacting)
        except asyncio.CancelledError:
            self.stop_arrived = True
            # The summary is a paid call, and a Stop does not reach it. Wait a moment
            # for its bill.
            done, _ = await asyncio.wait({compacting}, timeout=STOP_WAIT_SECONDS)
            if not done:
                compacting.cancel()
                logger.warning(
                    "falcon_stopped_summary_not_counted",
                    conversation_id=str(self.conversation.id),
                )
            self._count_summary_usage()
            raise
        if summary_has_stored_content(self.conversation):
            turn.has_outside_content = True
        self._count_summary_usage()
        # What is outside content before the first tool ran is a file, a page, a
        # summary or a colleague's text, and never a result of the web.
        turn.workspace_was_read = (
            turn.has_outside_content
            or await self._workspace_was_read_before(recent_messages)
        )

        note = "" if self.run_kind == "judge" else self._open_changes_note(turn)
        if self.reads_only:
            note = f"\n\n{ROLE_NOTE}{note}"
        prompts = [f"{prompt}{note}" for prompt in prompts]
        if self.tools and REPLAYED_BLOCK_NOTICE not in prompts[0]:
            # From the start, so that the prompt does not change with the first result.
            prompts = [f"{prompt}\n\n{REPLAYED_BLOCK_NOTICE}" for prompt in prompts]
        # ``read_result`` goes on where the message stops showing a file.
        handles = keep_files(turn.cut_files, self._hold_file) if self.toolkit else {}
        turn.messages, given_up = self._v2_messages(
            prompts,
            history_messages,
            _with_cut_files_note(turn.user_message, turn.cut_files, handles),
        )
        if self.run_info is not None:
            if given_up:
                # The window was tight. 1: the memories on top, 2: the tool index as
                # well, 3: what v2 adds to the replies of this chat.
                self.run_info["gave_up"] = given_up
            if recalled is not None:
                if given_up:
                    recalled = replace(recalled, asked=[], matched=[])
                self.run_info["memory"] = recalled.record()
        self._apply_precontent_to_last_user_message(
            turn.messages, precontent_blocks, file_images
        )
        self._show_what_was_read(turn, recent_messages)
        self._show_held_calls(turn.messages, turn.answer.agreed)

    def _hold_file(self, name: str, content: str) -> str:
        results: Any = self.toolkit.results if self.toolkit else None
        handle: str = results.hold(name, content, max_chars=0, kind="file").handle
        return handle

    def _show_what_was_read(self, turn: _TurnState, history) -> None:
        """Say on the last reply what its tools returned.

        The answer to a question goes on with the turn that asked, so it gets the
        results themselves. Any other message gets their handles: what is read again
        counts as read in this turn, for the rules on changes as well.
        """
        from ee.agent_runtime.transcript import message_tokens, schema_tokens
        from ee.falcon_ai.toolkit.read_before import read_before, still_readable

        last_reply = next(
            (m for m in reversed(turn.messages) if m["role"] == "assistant"), None
        )
        if last_reply is None or self.toolkit is None or self.run_kind == "judge":
            return
        if not turn.answer.calls or turn.reply == "cancel":
            text = still_readable(
                history, self.toolkit.results, "\n".join(turn.typed_chat)
            )
            last_reply["content"] += f"\n\n{text}" if text else ""
            return
        free = (
            self.window_tokens
            - self.llm_client.max_tokens
            - schema_tokens(self._sent_tools())
            - sum(message_tokens(message) for message in turn.messages)
        )
        # Most of what is free belongs to the results of this turn.
        text = read_before(history, int(free / 4 * ContextManager.CHARS_PER_TOKEN))
        if text:
            last_reply["content"] += f"\n\n{text}"
            turn.has_outside_content = True

    def _open_changes_note(self, turn: _TurnState) -> str:
        """What the model has to know before it changes anything in this chat."""
        from ee.agent_runtime.change_record import changes_note, open_changes

        turn.open_changes = open_changes(getattr(self.conversation, "metadata", None))
        note = changes_note(turn.open_changes, "\n".join(turn.typed_chat))
        return f"\n\n{note}" if note else ""

    async def _workspace_was_read_before(self, recent_messages) -> bool:
        """Whether an earlier message of this chat may hold data of the workspace.

        Asks the saved messages of the whole chat: ``recent_messages`` ends after some
        of them. A summary does not say where its text came from, so it counts.
        """
        from ee.agent_runtime.policy import may_hold_workspace_data

        if self.conversation.context_summary or may_hold_workspace_data(
            recent_messages
        ):
            return True
        if not _is_stored_chat(self.conversation):
            return False
        from ee.falcon_ai.models import Message

        saved = Message.no_workspace_objects.filter(
            conversation_id=self.conversation.pk
        ).values("role", "content", "tool_calls", "files", "model_used")
        try:
            return may_hold_workspace_data(await database_sync_to_async(list)(saved))
        except Exception:
            logger.exception("falcon_earlier_messages_unreadable")
            return True

    def _most_prompt_tokens(self) -> int:
        """What the prompt and the chat may take next to the schemas of the tools."""
        from ee.agent_runtime.transcript import schema_tokens

        most = self.window_tokens - schema_tokens(self._sent_tools())
        if self.run_kind == "judge":
            return most
        return min(most, ContextManager.MAX_HISTORY_TOKENS)

    def _v2_messages(
        self, prompts: list[str], history, user_message
    ) -> tuple[list[dict], int]:
        """The prefix, and how many steps back from the first of ``prompts`` it took.

        The first way in which the whole chat fits, with room for tool results or, for a
        long question, without. The last way is the shortest prompt with what the old
        loop makes of this chat, and there the oldest history gives way as well.
        """
        ways = [(self.context_manager, prompt) for prompt in prompts]
        if self.run_kind != "judge":
            ways.append((ContextManager(), prompts[-1]))
        most = self._most_prompt_tokens()
        for_results = self.llm_client.max_tokens + self.window_tokens // 4
        summary = self.conversation.context_summary
        whole = len(history or []) + 2 + bool(summary)
        shorter = None
        for step, (manager, prompt) in enumerate(ways):
            for limit in (min(most, self.window_tokens - for_results), most):
                manager.MAX_HISTORY_TOKENS = limit
                try:
                    messages = manager.prepare_messages(
                        prompt, history, user_message, context_summary=summary
                    )
                except PromptBudgetExceededError as exc:
                    too_large = exc
                    continue
                if len(messages) == whole:
                    return messages, step
                shorter = messages, step
        if shorter is not None:
            return shorter
        if self.run_kind == "judge":
            raise _input_too_large() from too_large
        raise too_large

    async def _drive_v2(self, turn: _TurnState, record) -> str:
        """Run the turn to its last model call; returns how it ended."""
        from ee.agent_runtime.omega_driver import drive_with_takeover
        from ee.agent_runtime.python_driver import PythonDriver

        host = turn.host = _TurnHost(self, turn, record.info)
        # Filled by the driver, also when the run is stopped or ends with a question.
        driver: dict[str, Any] = {}
        try:
            if self.MAX_ITERATIONS == 1:
                # One call: there is no next step to decide.
                record.info["engine"] = "python_v2"
                await PythonDriver().drive(host)
            else:
                await drive_with_takeover(host, self.engine_choice, driver)
        except TurnEnded as ended:
            return ended.reason
        except _ReplyBrokenError:
            return "model_error"
        finally:
            record.add_driver(driver)
        turn.budget_exhausted = (
            record.info["finish"] == "turn_budget" and not host.answered_in_full
        )
        self.final_turn_content, ending = host.result()
        return ending

    async def _finish_turn(self, turn: _TurnState, pending_updates) -> dict[str, Any]:
        """What follows the last model call, and the data to save."""
        self.reply_over = True
        await self._end_answer()
        if turn.budget_exhausted:
            logger.warning(
                "falcon_ai_turn_token_budget_reached",
                conversation_id=str(getattr(self.conversation, "id", "")),
                turn_tokens=self.total_input_tokens + self.total_output_tokens,
            )
            # Keep the completed work and tell the user why the reply ended.
            notice = ("\n\n" if turn.full_content else "") + TURN_BUDGET_NOTICE
            turn.full_content += notice
            self.partial_content = turn.full_content
            await turn.send_callback(
                {
                    "type": "text_delta",
                    "data": {"delta": notice, "message_id": turn.message_id},
                }
            )
        else:
            await self._say_how_it_ended(turn)

        # Send completion card if we have one
        if (
            turn.completion_card
            and not self.workspace_ended
            and not self.conversation_deleted
        ):
            await turn.send_callback(
                {
                    "type": "completion",
                    "data": {
                        "message_id": turn.message_id,
                        "completion_card": turn.completion_card,
                    },
                }
            )

        # Auto-generate title for new conversations. A title is a model call,
        # so none once the workspace check, turn token budget, credit budget
        # pause, or chat deletion has ended the reply.
        title = None
        if (
            not self.workspace_ended
            and not self._budget_paused
            and not self._turn_budget_reached()
            and not self.conversation_deleted
        ):
            title_allowed = True
            if self.usage_check is not None:
                title_check = await self.usage_check()
                if title_check is not None and not getattr(
                    title_check, "allowed", True
                ):
                    title_allowed = False
            if title_allowed:
                title = await self._maybe_generate_title(
                    turn.user_message,
                    turn.full_content,
                    turn.send_callback,
                    pending_updates=pending_updates,
                )

        return self._turn_result(turn, title)

    async def _say_how_it_ended(self, turn: _TurnState) -> None:
        """A chat's reply that was cut off, or that holds no answer, says so."""
        if (
            self.run_kind == "judge"
            or turn.system_prompt_override
            or turn.background_guard is not None
            or turn.is_told
            or self.workspace_ended
            or self.conversation_deleted
            or self._budget_paused
            or turn.finish_reason in ("confirmation_required", "tool_budget_exceeded")
        ):
            return
        was_cut = turn.finish_reason in _CUT_OFF
        notice = CUT_OFF_NOTICE if was_cut else ""
        if turn.finish_reason in _DECLINED and self.final_turn_content.strip():
            notice = DECLINED_NOTICE
        if notice and turn.full_content.strip():
            await self._add_notice(turn, notice)
            return
        # Of a legacy reply with tool calls, the text is no answer.
        has_answer = self.final_turn_content.strip() and (
            turn.host is not None or not turn.has_calls
        )
        if has_answer:
            return
        text = DECLINED if turn.declined else NO_ROOM if was_cut else NO_ANSWER
        logger.warning(
            "falcon_reply_without_an_answer",
            conversation_id=str(getattr(self.conversation, "id", "")),
            model=turn.model_used,
            finish_reason=turn.finish_reason,
        )
        # An error invites to ask again. It is only for a reply with nothing in it.
        has_changed = self._may_have_changed_something(turn)
        if has_changed or turn.full_content.strip() or turn.completion_card:
            declined = turn.declined and not has_changed
            await self._add_notice(
                turn, DECLINED_NOTICE if declined else NO_CLOSING_ANSWER_NOTICE
            )
            return
        await turn.send_callback({"type": "error", "data": {"message": text}})

    async def _add_notice(self, turn: _TurnState, notice: str) -> None:
        """Put a word of ours behind the reply, on the page and in what is saved."""
        delta = f"\n\n{notice}" if turn.full_content.strip() else notice
        turn.full_content += delta
        self.partial_content = turn.full_content
        data = {"delta": delta, "message_id": turn.message_id}
        await turn.send_callback({"type": "text_delta", "data": data})

    def _may_have_changed_something(self, turn: _TurnState) -> bool:
        """Whether a step of this turn made a change, started a run or drew a widget, or
        may have: of a call that timed out nobody knows."""
        from ee.agent_runtime.tool_effects import effect_of

        for entry in turn.tool_log:
            name = entry["tool_name"]
            tool = self._tool_named(name)
            if entry.get("requires_confirmation") or (
                name != "render_widget" and effect_of(tool) == "read"
            ):
                continue
            outcome = _outcome(
                {"tool_name": name, "tool": tool},
                entry["result_full"],
                entry["status"] == "error",
            )
            if outcome != NOT_MADE and not writes_nothing(tool, entry["params"]):
                return True
        return False

    def _turn_result(self, turn: _TurnState, title: str | None) -> dict[str, Any]:
        """Data for saving."""
        return {
            "id": turn.message_id,
            "content": turn.full_content,
            "tool_calls": turn.tool_log,
            "completion_card": turn.completion_card,
            "model_used": turn.model_used,
            "mode": self.mode,
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "title": title,
            "finish_reason": turn.finish_reason,
        }

    async def _usage_paused(self, turn: _TurnState) -> bool:
        """Whether the organization may not start another model call now."""
        if self.usage_check is None:
            return False
        check = await self.usage_check()
        if check is None or getattr(check, "allowed", True):
            return False
        self._budget_paused = True
        turn.finish_reason = "budget_paused"
        await turn.send_callback(
            {
                "type": "error",
                "data": {
                    "error": getattr(check, "reason", None) or "Usage limit exceeded",
                    "error_code": getattr(check, "error_code", ""),
                    "conversation_id": str(self.conversation.id),
                },
            }
        )
        return True

    async def _before_model_call(self, turn: _TurnState, iteration: int) -> bool:
        """What precedes every model call; False when the reply ends here."""
        # Hard stop: no new model request once the turn budget is spent.
        if self._turn_budget_reached():
            turn.budget_exhausted = True
            return False
        # A deleted chat starts no further model calls.
        if iteration and await self._conversation_deleted():
            return False
        if iteration > 0 and await self._usage_paused(turn):
            return False
        if turn.background_guard is not None:
            self.tool_context = await turn.background_guard.checkpoint()
        # Force wrap-up when approaching the limit
        # Token-budget-based warning — more natural than iteration count
        turn_tokens = self.total_input_tokens + self.total_output_tokens
        budget_used = turn_tokens / self.MAX_TURN_TOKENS if self.MAX_TURN_TOKENS else 0
        if budget_used > 0.8 and not getattr(self, "_budget_warned", False):
            self._budget_warned = True
            logger.warning(
                "falcon_ai_approaching_token_budget",
                conversation_id=str(self.conversation.id),
                turn_tokens=turn_tokens,
                budget_pct=round(budget_used * 100),
            )
            turn.add_note(
                "Note: You are approaching the token budget for this turn. "
                "Finish any in-progress work, then summarize results for the user."
            )

        # Send iteration_start event
        await turn.send_callback(
            {
                "type": "iteration_start",
                "data": {
                    "message_id": turn.message_id,
                    "iteration": iteration + 1,
                    "max_iterations": self.MAX_ITERATIONS,
                },
            }
        )

        # Truncate tool results in messages to manage context window
        turn.messages = self.context_manager.truncate_messages(turn.messages)

        # Account for serialized tool definitions alongside messages in the
        # prompt budget; refuse oversized MCP connector definitions rather
        # than submitting an over-budget request.
        turn.openai_tools = self._tools_as_openai_format()
        if turn.openai_tools:
            # What the model gets is longer than what a connector wrote: each type is
            # written out where it is used.
            estimate = self.context_manager.estimate_tools_tokens
            message_tokens = self.context_manager.estimate_messages_tokens(
                turn.messages
            )
            sent = self._sent_tools()
            combined_tokens = message_tokens + estimate(sent)
            max_ctx = getattr(self.context_manager, "MAX_CONTEXT_TOKENS", 150000)
            if combined_tokens > max_ctx:
                # Kept for the turn, so that the start of its requests stays the same.
                sent = tools_form(turn.openai_tools, short=True)
                self._cached_openai_tools = turn.openai_tools = sent
                self._cached_sent_tools = None
                combined_tokens = message_tokens + estimate(sent)
            if combined_tokens > max_ctx:
                oversized_mcp = [
                    t
                    for t in self.tools
                    if getattr(t, "category", "") == "mcp_external"
                ]
                if oversized_mcp:
                    sizes = {
                        tool["function"]["name"]: len(json.dumps(tool, default=str))
                        for tool in sent
                    }
                    offender = max(oversized_mcp, key=lambda t: sizes.get(t.name, 0))
                    connector = getattr(offender, "_connector", None)
                    conn_name = getattr(connector, "name", "external connector")
                    remote_name = getattr(offender, "_remote_tool_name", offender.name)
                    err_msg = (
                        f"Connector '{conn_name}' tool '{remote_name}' definition "
                        f"exceeds the chat prompt budget ({combined_tokens} > {max_ctx} tokens)."
                    )
                    await turn.send_callback(
                        {
                            "type": "error",
                            "data": {
                                "error": err_msg,
                                "conversation_id": str(self.conversation.id),
                            },
                        }
                    )
                    turn.finish_reason = "tool_budget_exceeded"
                    return False
        return True

    async def _stream_model(
        self,
        turn: _TurnState,
        *,
        tool_choice: str | None = None,
        extra: dict[Any, dict[str, Any]] | None = None,
    ) -> tuple[str, dict] | None:
        """One streamed reply: its text and tool calls, or None when it broke.

        ``extra`` receives the provider fields that are not read here: those of the
        reply under None, those of a tool call under its index.
        """
        # Stream LLM response with retry
        tool_calls_accumulator: dict[int, dict[str, Any]] = {}
        current_content = ""
        # v2: what a step says does not run into what the step before it said.
        gap = ""
        if turn.host is not None and turn.full_content.strip():
            gap = "" if turn.full_content.endswith("\n\n") else "\n\n"
        self.final_turn_content = ""
        turn.finish_reason = None
        turn.reply_ended = False
        turn.has_calls = turn.declined = False
        counted = (self.total_input_tokens, self.total_output_tokens)
        cost = getattr(self.llm_client, "_gateway_cost", 0)
        self._cached_input = None
        begun = False

        # Debug: log message structure for eval debugging
        if turn.system_prompt_override:
            msg_summary = []
            for m in turn.messages:
                role = m.get("role", "?")
                content = m.get("content", "")
                if isinstance(content, list):
                    types = [b.get("type", "?") for b in content if isinstance(b, dict)]
                    msg_summary.append(f"{role}:[{','.join(types)}]")
                else:
                    msg_summary.append(f"{role}:text({len(str(content))})")
            logger.info(
                "agent_eval_llm_call",
                messages=msg_summary,
                tools_count=len(turn.openai_tools) if turn.openai_tools else 0,
            )

        silence = _Silence()
        try:
            # Close the stream in this task on any early exit.
            async with (
                self._telling_of(silence, turn),
                aclosing(
                    self.llm_client.stream_with_retry(
                        turn.messages,
                        turn.openai_tools if turn.openai_tools else None,
                        # Named only when there is one: a legacy call stays as it was.
                        **({"tool_choice": tool_choice} if tool_choice else {}),
                    )
                ) as stream,
                aclosing(self._with_its_bill(stream, turn)) as pieces,
            ):
                async for chunk in pieces:
                    begun = True
                    silence.since = time.monotonic()
                    if chunk.get("restarted"):
                        # The reply broke off and is asked for again. Nothing of
                        # it is part of the next one, a finished tool call neither.
                        if current_content:
                            await self._take_back_text(turn)
                        tool_calls_accumulator, current_content = {}, ""
                        if extra is not None:
                            extra.clear()
                        turn.reply_ended = False
                        if getattr(self.llm_client, "names_price", False) is True:
                            # The price will be that of the new one alone.
                            self.total_input_tokens, self.total_output_tokens = counted
                            self._cached_input = None
                        continue
                    choices = chunk.get("choices", [])
                    if not choices:
                        self._count_usage(chunk)
                        continue
                    delta = choices[0].get("delta", {})
                    turn.finish_reason = choices[0].get("finish_reason")
                    turn.reply_ended = turn.reply_ended or bool(turn.finish_reason)
                    turn.declined = (
                        turn.declined
                        or turn.finish_reason in _DECLINED
                        or bool(delta.get("refusal"))
                    )
                    turn.model_used = chunk.get("model", turn.model_used)
                    self.model_used = turn.model_used

                    self._count_usage(chunk)

                    # Handle text content
                    if delta.get("content"):
                        text = delta["content"]
                        shown = text if current_content else gap + text
                        current_content += text
                        await turn.send_callback(
                            {
                                "type": "text_delta",
                                "data": {
                                    "delta": shown,
                                    "message_id": turn.message_id,
                                },
                            }
                        )

                    # Handle tool calls
                    if delta.get("tool_calls"):
                        for tc in delta["tool_calls"]:
                            idx = tc.get("index", 0)
                            if idx not in tool_calls_accumulator:
                                tool_calls_accumulator[idx] = {
                                    "id": tc.get("id", ""),
                                    "name": "",
                                    "arguments": "",
                                }
                            if tc.get("function", {}).get("name"):
                                tool_calls_accumulator[idx]["name"] = tc["function"][
                                    "name"
                                ]
                            if tc.get("function", {}).get("arguments"):
                                tool_calls_accumulator[idx]["arguments"] += tc[
                                    "function"
                                ]["arguments"]
                    if extra is not None:
                        _keep_fields(
                            extra.setdefault(None, {}), delta, _READ_REPLY_FIELDS
                        )
                        for tc in delta.get("tool_calls") or []:
                            kept = extra.setdefault(tc.get("index", 0), {})
                            _keep_fields(kept, tc, _READ_CALL_FIELDS)
                            _keep_fields(
                                kept.setdefault("function", {}),
                                tc.get("function") or {},
                                _READ_FUNCTION_FIELDS,
                            )

                    # Drain trailing usage chunks before starting tool execution.
                    if turn.finish_reason == "tool_calls":
                        continue
                    # stop / end_turn / max_tokens — continue draining
                    # the stream so we capture the trailing usage chunk
                    # (sent by stream_options.include_usage).
                    if turn.finish_reason in ("stop", "end_turn", "max_tokens"):
                        continue
        except asyncio.CancelledError:
            self.stop_arrived = True
            if begun:
                self._keep_stopped_reply(
                    turn,
                    gap + current_content if current_content else "",
                    tool_calls_accumulator,
                    counted,
                    cost,
                )
            raise
        except ManagedServiceError:
            self._keep_shown_text(turn, gap, current_content)
            raise
        except Exception as e:
            if turn.raise_on_stream_error:
                raise
            self._keep_shown_text(turn, gap, current_content)
            turn.is_told = True
            error_detail = str(e)
            # Extract response body from httpx errors for debugging
            if hasattr(e, "response") and e.response is not None:
                try:
                    error_detail += f" | body: {e.response.text[:500]}"
                except Exception:
                    pass
            # The ``str(e)`` of several exception types (e.g.
            # ``httpx.RemoteProtocolError``) is empty, which makes
            # "llm_stream_error error=" useless. Surface the type
            # and repr too so the failure mode is debuggable from
            # logs alone.
            logger.error(
                "llm_stream_error",
                error=text_for_log(error_detail),
                exc_type=type(e).__name__,
                exc_repr=text_for_log(repr(e)[:500]),
            )
            await turn.send_callback(
                {"type": "error", "data": {"message": model_error_text(e)}}
            )
            return None

        if turn.background_guard is not None:
            self.tool_context = await turn.background_guard.checkpoint()
        turn.full_content += gap + current_content if current_content else ""
        self.partial_content = turn.full_content
        self.final_turn_content = current_content
        self.partial_tool_calls = turn.tool_log
        turn.has_calls = bool(tool_calls_accumulator)
        return current_content, tool_calls_accumulator

    def _count_usage(self, chunk: dict[str, Any]) -> None:
        """Add the tokens that a chunk reports, if it does."""
        usage = chunk.get("usage")
        if not usage:
            return
        self.total_input_tokens += usage.get("prompt_tokens", 0)
        self.total_output_tokens += usage.get("completion_tokens", 0)
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if isinstance(cached, int):
            self._cached_input = max(cached, self._cached_input or 0)

    async def _with_its_bill(self, stream, turn: _TurnState):
        """The chunks of ``stream``. Behind the end of a reply only its usage and price
        still come, at once. A Stop in that moment waits for them: what the reply really
        cost is better than any estimate."""
        waits = getattr(self.tool_context, "interactive_falcon_socket", False) is True
        step: asyncio.Future[Any] | None = None
        is_read = False
        try:
            while True:
                if waits and turn.reply_ended:
                    step = asyncio.ensure_future(anext(stream, None))
                    chunk = await asyncio.shield(step)
                    step = None
                else:
                    chunk = await anext(stream, None)
                if chunk is None:
                    is_read = True
                    return
                yield chunk
        finally:
            task = asyncio.current_task()
            is_stopped = task is not None and task.cancelling() > 0
            if waits and turn.reply_ended and is_stopped and not is_read:
                self.stop_arrived = True
                await self._read_bill(stream, step)

    async def _read_bill(self, stream, step: asyncio.Future[Any] | None) -> None:
        async def rest():
            chunk = await step if step is not None else await anext(stream, None)
            while chunk is not None:
                self._count_usage(chunk)
                chunk = await anext(stream, None)

        reading = asyncio.ensure_future(rest())
        try:
            await asyncio.wait({reading}, timeout=BILL_WAIT_SECONDS)
        finally:
            # Nothing may still read the stream when it is closed.
            reading.cancel()
            await asyncio.wait({reading})
            if not reading.cancelled() and (error := reading.exception()):
                logger.warning("falcon_bill_not_read", error_type=type(error).__name__)

    async def _take_back_text(self, turn: _TurnState) -> None:
        """The page shows the start of a reply that now begins anew."""
        if getattr(self.tool_context, "interactive_falcon_socket", False) is True:
            data = {"message_id": turn.message_id, "content": turn.full_content}
            await turn.send_callback({"type": "reply_restarted", "data": data})

    def _keep_shown_text(self, turn: _TurnState, gap: str, text: str) -> None:
        """The text of a reply that broke off stays above the word about the error."""
        if text:
            turn.full_content += gap + text
            self.partial_content = turn.full_content

    @asynccontextmanager
    async def _telling_of(self, silence: _Silence, turn: _TurnState):
        """While the model is asked: tell the person of a chat when it keeps them
        waiting, once for every silence."""
        if getattr(self.tool_context, "interactive_falcon_socket", False) is not True:
            yield
            return

        async def watch():
            told = None
            while True:
                heard = getattr(self.llm_client, "heard_at", 0.0)
                since = max(silence.since, heard if isinstance(heard, float) else 0.0)
                left = since + SLOW_MODEL_SECONDS - time.monotonic()
                if left <= 0 and told != since:
                    told = since
                    data = {"message_id": turn.message_id, "message": SLOW_MODEL_TEXT}
                    await turn.send_callback({"type": "model_slow", "data": data})
                await asyncio.sleep(max(left, 1.0))

        watcher = asyncio.create_task(watch())
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.wait({watcher})

    def _keep_stopped_reply(
        self,
        turn: _TurnState,
        shown: str,
        calls: dict[int, dict[str, Any]],
        counted: tuple[int, int],
        cost: float,
    ) -> None:
        """A Stop came while the model was writing. Its text is on the screen, so it is
        part of the reply, and the provider bills what it read and wrote.

        ``counted`` and ``cost`` are the totals from before this call. Most providers
        report the usage at the end, which a stopped call does not reach; what they
        did not report is estimated from the request and the text, and rather too low:
        a Stop may not cost more than the whole answer. For the same reason all input of
        which nobody said that it was fresh counts as read from the provider's cache,
        where the price of the whole answer would have come from the gateway.
        """
        self.partial_content = turn.full_content + shown
        if self.run_kind == "judge" or turn.system_prompt_override:
            return  # An evaluation counts only what was reported.
        manager = self.context_manager
        if self.total_input_tokens == counted[0]:
            self.cheap_input_tokens = manager.fewest_tokens(
                turn.openai_tools,
                *(
                    m.get(key)
                    for m in turn.messages
                    for key in ("content", "tool_calls")
                ),
            )
            self.total_input_tokens += self.cheap_input_tokens
            self.usage_estimated = True
        elif getattr(self.llm_client, "names_price", False) is True:
            read = self.total_input_tokens - counted[0]
            cached = self._cached_input
            self.cheap_input_tokens = read if cached is None else min(cached, read)
        written = manager.fewest_tokens(
            shown, *(f"{call['name']}{call['arguments']}" for call in calls.values())
        )
        # Claude reports one or two tokens with the first event of a reply.
        if (missing := counted[1] + written - self.total_output_tokens) > 0:
            self.total_output_tokens += missing
            self.usage_estimated = True
        if self.usage_estimated and self.run_info is not None:
            self.run_info["usage_estimated"] = True
        if getattr(self.llm_client, "_gateway_cost", 0) == cost:
            self.unpriced_tokens = (
                self.total_input_tokens - counted[0],
                self.total_output_tokens - counted[1],
            )

    async def _execute_step(
        self, turn: _TurnState, tool_call_items: list, iteration: int
    ) -> int | None:
        """Run every tool call of one reply through the gates.

        Returns how many failed, or None when the reply ends with this step.
        """
        tool_executions: list[dict[str, Any]] = []
        malformed_calls: list[dict[str, Any]] = []

        for idx, tc in tool_call_items:
            tool_name = tc["name"]
            try:
                if turn.host is not None and (cut := turn.host.cut_off(idx)):
                    raise _MalformedToolArgumentsError(cut)
                parse = (
                    _parse_tool_arguments if turn.host is None else _parse_any_arguments
                )
                args = parse(tc["arguments"])
            except _MalformedToolArgumentsError as e:
                error_text = str(e)
                logger.warning(
                    "falcon_malformed_tool_arguments",
                    tool=tool_name,
                    error=error_text,
                )
                malformed_calls.append(
                    {
                        "idx": idx,
                        "tc": tc,
                        "tool_name": tool_name,
                        "error": error_text,
                    }
                )
                continue

            unentitled_or_unknown = False
            refusal = None
            named = args
            if turn.host is not None:
                # Only this run's list: a connector tool is never looked up by
                # name in the global registry.
                tool = turn.host.find(tool_name)
                named = args = _with_lists_as_lists(tool, args)
                if tool is not None:
                    # Before every check, so that they all see the name it will have.
                    named, args = args, await turn.host.name_memory(tool, args)
                    refusal = await self._change_refusal(
                        turn, tool, args
                    ) or turn.host.second_text(tool_name, args, tool_executions)
            elif turn.tools_override is not None:
                # With an override, both active and deferred tools come from
                # the caller's allowlist (never the global tool_registry).
                tool = next((t for t in self.tools if t.name == tool_name), None)
                if (
                    turn.background_guard is None
                    and not tool
                    and hasattr(self, "_all_tools")
                ):
                    tool = next(
                        (t for t in self._all_tools if t.name == tool_name), None
                    )
                    if tool:
                        self.tools.append(tool)
                        self._cached_openai_tools = None
            else:
                # Resolve tool calls strictly from this turn's allowed active
                # and deferred tools (the current mode), never from the global
                # registry, so calls outside the allowlist cannot run.
                tool = next((t for t in self.tools if t.name == tool_name), None)
                # Deferred tool loading: if not in active tools, check full list
                deferred = False
                if (
                    turn.background_guard is None
                    and not tool
                    and hasattr(self, "_all_tools")
                ):
                    tool = next(
                        (t for t in self._all_tools if t.name == tool_name), None
                    )
                    deferred = tool is not None
                if tool and not await self._entitled(tool):
                    tool = None
                    unentitled_or_unknown = True
                elif not tool:
                    reg_tool = tool_registry.get(tool_name)
                    if reg_tool is None or not await self._entitled(reg_tool):
                        unentitled_or_unknown = True
                if tool and deferred:
                    # Auto-load the deferred tool into active list
                    self.tools.append(tool)
                    self._cached_openai_tools = None
            if turn.host is None:
                named = args = _with_lists_as_lists(tool, args)
            # A held call comes back to the model with its secrets filtered. A
            # repeat of that copy would save the filter text as the secret.
            can_be_held = self._waits_for_yes(turn, tool, outside_content=True)
            if can_be_held and holds_redacted_value(args):
                logger.warning("falcon_hidden_value_sent_back", tool=tool_name)
                malformed_calls.append(
                    {
                        "idx": idx,
                        "tc": tc,
                        "tool_name": tool_name,
                        "error": HIDDEN_VALUE_REFUSAL,
                    }
                )
                continue
            tool_executions.append(
                {
                    "idx": idx,
                    "tc": tc,
                    "tool_name": tool_name,
                    "tool": tool,
                    "args": args,
                    "unentitled_or_unknown": unentitled_or_unknown,
                    "refused": refusal,
                    "renamed_from": None if named is args else named["key"],
                    "memory": await turn.host.about_memory(tool, args)
                    if turn.host is not None and refusal is None
                    else {},
                }
            )

        # Reject malformed tool calls before queuing or dispatching tools
        iteration_errors = 0
        for bad_call in malformed_calls:
            turn.tool_call_counter += 1
            call_id = f"tc_{turn.tool_call_counter}"
            step = turn.tool_call_counter
            error_text = bad_call["error"]
            iteration_errors += 1
            result_summary = self._build_result_summary(
                bad_call["tool_name"], error_text, True
            )
            await turn.send_callback(
                {
                    "type": "tool_call_result",
                    "data": {
                        "message_id": turn.message_id,
                        "call_id": call_id,
                        "tool_name": bad_call["tool_name"],
                        "status": "error",
                        "result_summary": result_summary,
                        "result_full": error_text[:2000],
                        "step": step,
                    },
                }
            )
            turn.tool_log.append(
                {
                    "call_id": call_id,
                    "tool_name": bad_call["tool_name"],
                    "tool_description": f"Execute {bad_call['tool_name']}",
                    "params": {},
                    "status": "error",
                    "result_summary": result_summary,
                    "result_full": error_text[:2000],
                    "step": step,
                }
            )
            content_for_llm = self._clean_error_message(error_text)
            if turn.host is not None:
                turn.host.answer(bad_call["idx"], content_for_llm)
                continue
            truncated_result = self.context_manager.truncate_result(content_for_llm)
            turn.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": bad_call["tc"]["id"],
                    "content": truncated_result,
                }
            )

        # Send tool_call_start events for all tools
        for exec_info in tool_executions:
            turn.tool_call_counter += 1
            exec_info["call_id"] = f"tc_{turn.tool_call_counter}"
            exec_info["step"] = turn.tool_call_counter
            tool_description = (
                exec_info["tool"].description
                if exec_info["tool"]
                else f"Execute {exec_info['tool_name']}"
            )
            exec_info["tool_description"] = tool_description

            safe_params: Any = redact_params(exec_info["args"])
            if exec_info["refused"] and exec_info["tool_name"] == "save_memory":
                # The refused text may be the secret itself.
                safe_params = dict.fromkeys(safe_params, REDACTED)
            exec_info["safe_params"] = safe_params
            await turn.send_callback(
                {
                    "type": "tool_call_start",
                    "data": {
                        "message_id": turn.message_id,
                        "call_id": exec_info["call_id"],
                        "tool_name": exec_info["tool_name"],
                        "tool_description": tool_description,
                        "params": safe_params,
                        "step": exec_info["step"],
                    },
                }
            )

        # Who has access never changes without our own question. What the user never spoke
        # of is refused, and stays so for a later "yes".
        newly_refused_access_effects: list[dict[str, str]] = []
        for exec_info in tool_executions:
            if (
                exec_info["tool"] is None
                or exec_info["refused"]
                or not is_access_change_tool(exec_info["tool"], exec_info["tool_name"])
                # Used up below, once, as for any other call. It stays among the refused
                # ones: a server of an earlier version would run it again.
                or _call_key(exec_info) in self._confirmed_destructive_calls
            ):
                continue
            refused_before = KnownEffects(turn.active_refused_access_effects)
            effects, verdict, typed = await database_sync_to_async(
                self._judge_access_change
            )(turn, exec_info["tool_name"], exec_info["args"])
            if verdict == REFUSE:
                exec_info["refused_access_change"] = format_access_change_refusal(
                    exec_info["tool"],
                    exec_info["tool_name"],
                    exec_info["args"],
                    follow_up=any(effect in refused_before for effect in effects),
                    typed=typed,
                )
            else:
                exec_info["asked_access_change"] = effects
            # A wrong person beside the right one in an invitation was no wish of a text
            # from outside, and the right one may be asked about at once.
            if turn.has_outside_content:
                newly_refused_access_effects = merge_effect_lists(
                    newly_refused_access_effects, effects
                )

        if newly_refused_access_effects:
            turn.active_refused_access_effects = merge_effect_lists(
                turn.active_refused_access_effects, newly_refused_access_effects
            )
            await self._write_pending_refused_access_changes(
                newly_refused_access_effects
            )

        # Server-side confirmation gate for destructive tools and, once the turn
        # carries outside content, every other change: suspend execution and
        # persist the exact proposed call until a subsequent user turn
        # explicitly confirms it. That answer also covers the further changes
        # the question named, except those that delete or leave the workspace.
        suspended_destructive_calls: list[dict[str, Any]] = []
        # Those that go back to the model without a question.
        sent_back: list[dict[str, Any]] = []
        step_calls: set[tuple[str, str]] = set()
        for exec_info in tool_executions:
            tool = exec_info["tool"]
            memory = exec_info["memory"]
            own_words = memory.get("free", False)
            call_key = _call_key(exec_info)
            asked_access = exec_info.get("asked_access_change")
            confirmed = call_key in self._confirmed_destructive_calls and (
                turn.host is None or turn.host.is_as_shown(call_key, memory)
            )
            if (
                exec_info["refused"]
                or exec_info.get("refused_access_change")
                or (
                    not confirmed
                    and not asked_access
                    and not self._waits_for_yes(
                        turn,
                        tool,
                        call_key,
                        outside_content=True,
                        own_words=own_words,
                    )
                )
            ):
                continue
            if confirmed or (
                call_key not in self._settled_calls
                and self._answer_covers(turn, tool, exec_info["args"])
                # One that was started before, and may have been made, is asked about.
                and (turn.host is None or call_key not in turn.host.started_before)
            ):
                # Use up the answer even when this turn holds no outside
                # content yet, so a repeat of the same call is held again.
                self._confirmed_destructive_calls.discard(call_key)
                self._settled_calls.add(call_key)
                step_calls.add(call_key)
                exec_info["settled_call"] = call_key
                self._outcomes[call_key] = UNKNOWN
                continue
            if writes_nothing(tool, exec_info["args"]):
                # A dry run changes nothing. It is how the model finds out what a person
                # would have to agree to.
                continue
            if call_key in step_calls:
                # One answer, one run: the other copy runs in this very step.
                exec_info["refused_repeat"] = True
                continue
            if not asked_access and not self._waits_for_yes(
                turn,
                tool,
                call_key,
                outside_content=turn.has_outside_content
                or (turn.host is not None and turn.host.only_answers),
                own_words=own_words,
            ):
                continue
            refusal = await database_sync_to_async(why_not_to_ask)(
                tool, self._as_the_tool_gets_them(exec_info), self.tool_context
            )
            if refusal is not None:
                # No yes helps here, and the model can correct it at once.
                exec_info["refused"] = refusal.content
                exec_info["refused_by_tool"] = True
                sent_back.append(exec_info)
                continue
            exec_info["requires_confirmation"] = True
            safe_params = exec_info.get("safe_params", redact_params(exec_info["args"]))
            if any(
                call_key == (held["tool_name"], held["args_digest"])
                for held in suspended_destructive_calls
            ):
                continue
            suspended_destructive_calls.append(
                {
                    "tool_name": exec_info["tool_name"],
                    "args": safe_params,
                    "args_digest": call_key[1],
                    "final": self._deletes(turn, tool)
                    or takes_something_away(exec_info["tool_name"]),
                }
            )
            if (
                turn.has_outside_content
                and suspended_destructive_calls[-1]["final"]
                and not self._is_an_order(turn, exec_info["tool_name"])
            ):
                suspended_destructive_calls[-1]["unasked"] = where_it_comes_from(
                    turn.tool_log
                )
            # The model has to repeat ``args``. The question is about what they become.
            read = (
                tool.read_params(exec_info["args"])
                if isinstance(tool, BaseTool)
                else exec_info["args"]
            )
            shown = _as_shown(tool, exec_info["args"], read)
            if _canonical_tool_args(shown) != _canonical_tool_args(safe_params):
                suspended_destructive_calls[-1]["read_as"] = shown
            if (sends_to := where_it_sends(read)) is not None:
                suspended_destructive_calls[-1]["sends_to"] = sends_to
            if memory:
                suspended_destructive_calls[-1]["memory"] = {
                    fact: memory[fact] for fact in ("asked", "replaces")
                }

        if (
            suspended_destructive_calls
            and turn.host is not None
            # A search that waits for a yes may be the way to the answer.
            and any(
                exec_info.get("requires_confirmation")
                and turn.host.effect(exec_info["tool"]) != "read"
                for exec_info in tool_executions
            )
            and turn.host.owes_an_answer()
        ):
            suspended_destructive_calls = []
            for exec_info in tool_executions:
                if exec_info.pop("requires_confirmation", None):
                    exec_info["refused"] = ANSWER_FIRST
                    sent_back.append(exec_info)
        if sent_back:
            # If the turn ends here, the next one must not make the change without a
            # question: what was read in this one may have chosen it.
            marks = [
                {
                    "tool_name": exec_info["tool_name"],
                    "args_digest": _call_key(exec_info)[1],
                    "mode": self.mode,
                }
                for exec_info in sent_back
            ]
            await self._change_metadata(partial(hold_unasked, calls=marks))
        follow_ups: list[str] = []
        shown_calls: list[dict[str, Any]] = []
        given_up: list[dict[str, Any]] = []
        if suspended_destructive_calls:
            # What the user agreed to and what did not run yet is asked about again,
            # with the rest: whatever may run on a yes stands in the open question.
            not_run = [
                call
                for call in turn.answer.agreed
                if held_call_keys([call]) & self._confirmed_destructive_calls
            ]
            if not_run:
                still_open = await self._change_metadata(
                    partial(still_to_do, calls=not_run, run=turn.answer_run)
                )
                # One that is asked about anew, because what it replaces has changed,
                # stands there already.
                given_up = [
                    call
                    for call in still_open
                    if any(
                        takes_the_place_of(
                            new, call, self._tool_named(new["tool_name"])
                        )
                        for new in suspended_destructive_calls
                    )
                ]
                still_open = [call for call in still_open if call not in given_up]
                asked_anew = held_call_keys(suspended_destructive_calls)
                suspended_destructive_calls += [
                    call
                    for call in still_open
                    if not held_call_keys([call]) & asked_anew
                ]
            held_tools = [
                tool
                for call in suspended_destructive_calls
                if (tool := self._tool_named(call["tool_name"])) is not None
            ]
            shown_calls = await self._describe_calls(suspended_destructive_calls, turn)
            follow_ups = self._follow_up_changes(held_tools, turn.skill, turn.host)
            # What the turn after the "yes" needs to finish this request.
            same_request = turn.reply == "confirm" or turn.held_request.get(
                "tool_name"
            ) in {tool.name for tool in held_tools}
            earlier = turn.held_request if same_request else {}
            held_context: dict[str, Any] = {
                "mode": earlier.get("mode") or self.mode,
                "follow_ups": follow_ups,
            }
            skill_id = getattr(turn.skill, "id", None) or earlier.get("skill_id")
            if skill_id is not None:
                held_context["skill_id"] = str(skill_id)
            # Nobody was asked yet: the question follows when the other calls of
            # this step are done, and a Stop may come before.
            unasked = [{**call, **held_context} for call in suspended_destructive_calls]
            try:
                await self._change_metadata(partial(hold_unasked, calls=unasked))
            except OperationalError as exc:
                logger.warning("falcon_question_not_held", error=str(exc)[:200])
                suspended_destructive_calls = []
                for exec_info in tool_executions:
                    if exec_info.pop("requires_confirmation", None):
                        exec_info["refused"] = QUESTION_NOT_STORED
            for exec_info in tool_executions:
                if exec_info.get("requires_confirmation"):
                    await turn.send_callback(
                        {
                            "type": "confirmation_required",
                            "data": {
                                "message_id": turn.message_id,
                                "call_id": exec_info["call_id"],
                                "tool_name": exec_info["tool_name"],
                                "params": exec_info.get(
                                    "safe_params", redact_params(exec_info["args"])
                                ),
                                "step": exec_info["step"],
                            },
                        }
                    )

        if turn.host is not None:
            turn.host.step_calls = tool_executions
            await turn.host.record_changes()

        # Execute all tool calls in parallel
        async def _run_tool(exec_info):
            if turn.background_guard is not None:
                self.tool_context = await turn.background_guard.checkpoint()
            if exec_info["refused"]:
                return exec_info["refused"], True
            if exec_info.get("refused_access_change"):
                return exec_info["refused_access_change"], True
            if exec_info.get("refused_repeat"):
                return (
                    f"Not run a second time: this exact '{exec_info['tool_name']}' "
                    f"call already runs in this step. Change its parameters if you "
                    f"need another one.",
                    True,
                )
            if exec_info.get("requires_confirmation"):
                proposed_args = json.dumps(
                    exec_info.get("safe_params", redact_params(exec_info["args"]))
                    or {},
                    sort_keys=True,
                    default=str,
                )
                warning = (
                    DESTRUCTIVE_WARNING
                    if self._deletes(turn, exec_info["tool"])
                    else ""
                )
                exec_info["asks"] = proposed_args
                return (
                    f"Confirmation required before running "
                    f"'{exec_info['tool_name']}' with parameters {proposed_args}"
                    f"{warning}. No changes were made.",
                    True,
                )
            if exec_info["tool"]:
                refusal = await self._workspace_refusal()
                if refusal is not None:
                    self.workspace_ended = True
                    return refusal.content, True
                budget: float = self.BUILTIN_TOOL_TIMEOUT_SECONDS
                try:
                    tool = exec_info["tool"]
                    from ee.falcon_ai._compat import background_tool_denial

                    denial = background_tool_denial(tool, self.tool_context)
                    if denial is not None:
                        return denial.content, denial.is_error
                    exec_info["started"] = True
                    if turn.host is not None and tool.name == "save_memory":
                        turn.host.note_who_asked(exec_info)
                    # MCP tools: use async path directly (no thread pool blocking)
                    if hasattr(tool, "async_execute"):
                        budget = tool_timeout_seconds(
                            tool, self.MCP_TOOL_TIMEOUT_SECONDS
                        )
                        (
                            content,
                            is_err,
                            one_time_display,
                        ) = await self._dispatch_mcp_tool(
                            tool,
                            exec_info["tool_name"],
                            exec_info["args"],
                        )
                        exec_info["one_time_display"] = one_time_display
                        return content, is_err
                    else:
                        # Built-in tools: run in thread pool with write reconciliation
                        budget = tool_timeout_seconds(
                            tool, self.BUILTIN_TOOL_TIMEOUT_SECONDS
                        )
                        (
                            content,
                            is_err,
                            one_time_display,
                        ) = await self._dispatch_builtin_tool(
                            tool,
                            exec_info["tool_name"],
                            exec_info["args"],
                            # Passed only when a v2 run keeps the full payload.
                            **({"capture": exec_info} if turn.host is not None else {}),
                        )
                        exec_info["one_time_display"] = one_time_display
                        if exec_info["renamed_from"] and not is_err:
                            content += (
                                f"\nIts name is '{exec_info['args']['key']}', made of the "
                                f"user's words, and not '{exec_info['renamed_from']}'. "
                                "Use this name to change or delete it."
                            )
                        return content, is_err
                except TimeoutError:
                    return (
                        f"Tool '{exec_info['tool_name']}' timed out after {budget:g}s",
                        True,
                    )
            elif turn.host is not None:
                return turn.host.missing_tool_text(exec_info["tool_name"]), True
            elif turn.tools_override is not None:
                name = exec_info["tool_name"]
                refusal = ToolResult.permission_denied(
                    f"Tool '{name}' is not enabled for this run."
                )
                return refusal.content, refusal.is_error
            elif (
                self.reads_only
                and (known := tool_registry.get(exec_info["tool_name"])) is not None
                and not reading_tools([known])
            ):
                return ToolResult.permission_denied(ROLE_REFUSAL).content, True
            else:
                # Suggest similar tools from the current mode to help the
                # model self-correct.
                suggestions = self._find_similar_tools(exec_info["tool_name"])
                if exec_info.get("unentitled_or_unknown"):
                    hint = f"Tool '{exec_info['tool_name']}' not found."
                else:
                    hint = (
                        f"Tool '{exec_info['tool_name']}' is not available in "
                        f"'{self.mode}' mode."
                    )
                if suggestions:
                    hint += f" Did you mean: {', '.join(suggestions)}?"
                return hint, True

        if turn.background_guard is not None:
            # A revoked background job must not launch remaining siblings or
            # feed a terminal authorization outcome back to the model.
            results = []
            for ei in tool_executions:
                results.append(await _run_tool(ei))
        else:
            for ei in tool_executions:
                ei["task"] = asyncio.ensure_future(_run_tool(ei))
            results = await asyncio.gather(
                *[ei["task"] for ei in tool_executions],
                return_exceptions=True,
            )
        if turn.host is not None:
            await turn.host.record_outcomes()

        # Process results and send tool_call_result events
        ran = [
            ei
            for ei in tool_executions
            if not ei.get("requires_confirmation")
            and not ei.get("refused_access_change")
            and not ei["refused"]
            and ei.get("tool") is not None
        ]
        if any(turn.host is None or turn.host.brings_outside_content(ei) for ei in ran):
            turn.has_outside_content = True
        if turn.host is not None:
            turn.host.note_what_was_read(ran)
        for exec_info, result in zip(tool_executions, results, strict=False):
            if isinstance(result, Exception):
                logger.error(
                    "tool_execution_exception",
                    tool=exec_info["tool_name"],
                    error=str(result),
                    traceback=traceback.format_exception(
                        type(result), result, result.__traceback__
                    ),
                )
                result_text = self._sanitize_tool_exception(result).content
                is_error = True
            else:
                result_text, is_error = result
                timed_out = f"Tool '{exec_info['tool_name']}' timed out after"
                settled_call = exec_info.get("settled_call")
                if (
                    is_error
                    and settled_call is not None
                    and not result_text.startswith(timed_out)
                ):
                    # Refused, so nothing was changed: the same call may be
                    # tried again within the changes the user agreed to. After
                    # a timeout it may have been, so that repeat is held.
                    self._settled_calls.discard(settled_call)
                if settled_call is not None:
                    self._outcomes[settled_call] = _outcome(
                        exec_info, result_text, is_error
                    )
                self._note_done_otherwise(turn, exec_info, is_error)

            if is_error:
                iteration_errors += 1

            result_summary = await self._result_summary(
                exec_info["tool_name"], result_text, is_error
            )

            # Re-verify workspace access before delivering any tool result
            # or one-time credential; access can end while a tool is running
            # or between credential issuance and delivery.
            can_deliver = await self._recheck_workspace_access()
            if can_deliver:
                await turn.send_callback(
                    {
                        "type": "tool_call_result",
                        "data": {
                            "message_id": turn.message_id,
                            "call_id": exec_info["call_id"],
                            "tool_name": exec_info["tool_name"],
                            "status": "error" if is_error else "completed",
                            "result_summary": result_summary,
                            "result_full": result_text[:2000],
                            "step": exec_info["step"],
                            **_mark_of_a_question(exec_info),
                        },
                    }
                )

            # One-time text (e.g. a new credential) replaces the result
            # shown for this call on the live client only. It never joins
            # the model messages, the replayable events or the saved log.
            # Never sent once workspace access has ended.
            one_time_display = exec_info.get("one_time_display")
            if (
                can_deliver
                and one_time_display
                and not is_error
                and turn.one_time_callback
                and await self._recheck_workspace_access()
            ):
                await turn.one_time_callback(
                    {
                        "type": "tool_call_result",
                        "data": {
                            "message_id": turn.message_id,
                            "call_id": exec_info["call_id"],
                            "tool_name": exec_info["tool_name"],
                            "status": "completed",
                            "result_summary": result_summary,
                            "result_full": one_time_display,
                            "step": exec_info["step"],
                        },
                    }
                )

            turn.tool_log.append(
                self._log_entry(exec_info, result_text, is_error, result_summary)
            )

            # Emit widget_render event for render_widget tool calls
            if (
                can_deliver
                and exec_info["tool_name"] == "render_widget"
                and not is_error
            ):
                try:
                    widget_data = json.loads(result_text)
                    widget_event = {
                        "type": "widget_render",
                        "data": {
                            "message_id": turn.message_id,
                            "action": widget_data.get("action", "add"),
                        },
                    }
                    if "widget" in widget_data:
                        widget_event["data"]["widget"] = widget_data["widget"]
                    if "widgets" in widget_data:
                        widget_event["data"]["widgets"] = widget_data["widgets"]
                    await turn.send_callback(widget_event)
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass

            if turn.host is not None and turn.host.did_not_run(exec_info):
                quoted = turn.host.quoted(exec_info)
                turn.host.answer(exec_info["idx"], result_text, quoted)
                continue

            # Clean error messages before sending to LLM, then truncate.
            # Exact span reads and whole prompts keep the wider exact-read budget.
            content_for_llm, note = result_text, ""
            if is_error:
                if turn.host is not None:
                    note, result_text = turn.host.note_apart(exec_info, result_text)
                    result_text = turn.host.bounded_error(exec_info, result_text)
                # Our own refusal is read to its end: what works stands there.
                content_for_llm = exec_info.get(
                    "refused_access_change"
                ) or self._clean_error_message(result_text)
            if turn.host is not None:
                if not is_error and exec_info["tool_name"].startswith("create_"):
                    self._show_what_was_made(turn, exec_info, result_text)
                facts = await turn.host.answer_with_result(
                    exec_info, content_for_llm, is_error, note
                )
                if facts:
                    turn.tool_log[-1]["facts"] = facts
                continue
            result_limit = (
                self.context_manager.MAX_EXACT_RESULT_CHARS
                if not is_error
                and is_whole_read(exec_info["tool_name"], exec_info.get("args"))
                else None
            )
            truncated_result = self.context_manager.truncate_result(
                content_for_llm, max_chars=result_limit
            )
            turn.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": exec_info["tc"]["id"],
                    "content": frame_tool_result(truncated_result),
                }
            )
            if (
                turn.messages
                and turn.messages[0].get("role") == "system"
                and REPLAYED_BLOCK_NOTICE not in turn.messages[0].get("content", "")
            ):
                base_sys = turn.messages[0].get("content", "")
                turn.messages[0]["content"] = (
                    f"{base_sys}\n\n{REPLAYED_BLOCK_NOTICE}"
                    if base_sys
                    else REPLAYED_BLOCK_NOTICE
                )

            # Check for completion card
            if not is_error and exec_info["tool_name"].startswith("create_"):
                self._show_what_was_made(turn, exec_info, result_text)

        # A refused tool call means the workspace can no longer be used:
        # the reply ends with the refusal, before any further model call.
        if self.workspace_ended:
            logger.info(
                "falcon_reply_ended_workspace_unavailable",
                conversation_id=str(self.conversation.id),
                iteration=iteration + 1,
            )
            return None

        if suspended_destructive_calls:
            confirmation_prompt = confirmation_question(
                [shown["line"] for shown in shown_calls],
                follow_ups,
                again=bool(turn.answer.calls) and turn.reply == "other",
                held=[call["tool_name"] for call in suspended_destructive_calls],
            )
            # Stream the question as reply text: chat clients show only that,
            # and what they show must equal the saved message.
            question = ("\n\n" if turn.full_content else "") + confirmation_prompt
            turn.full_content += question
            self.partial_content = turn.full_content
            self.final_turn_content = confirmation_prompt
            await turn.send_callback(
                {
                    "type": "text_delta",
                    "data": {
                        "delta": question,
                        "message_id": turn.message_id,
                    },
                }
            )
            # The question is on the screen. From here on an answer counts.
            held_context["outside_content"] = turn.has_outside_content
            asked = [{**call, **held_context} for call in suspended_destructive_calls]
            try:
                await self._change_metadata(
                    partial(
                        open_question,
                        calls=asked,
                        shown=shown_calls,
                        message_id=turn.message_id,
                        run=turn.answer_run,
                        outcomes=self._outcomes,
                        carried=not_run,
                        given_up=given_up,
                    )
                )
            except OperationalError as exc:
                logger.warning("falcon_question_not_stored", error=str(exc)[:200])
                note = f"\n\n{QUESTION_WITHOUT_ANSWER}"
                turn.full_content += note
                self.partial_content = turn.full_content
                self.final_turn_content += note
                await turn.send_callback(
                    {
                        "type": "text_delta",
                        "data": {"delta": note, "message_id": turn.message_id},
                    }
                )
                turn.finish_reason = "stop"
                return None
            self._answer_run = ""
            await self._send_buttons(turn.send_callback)
            turn.finish_reason = "confirmation_required"
            return None
        return iteration_errors

    def _is_an_order(self, turn: _TurnState, tool_name: str) -> bool:
        """Whether the user may have ordered this deletion: now or just before, or in the
        skill of their own that runs. Older messages count by name (``_ordered_before``)."""
        skill = turn.skill
        return speaks_of_deleting(tool_name, *turn.typed_chat[-2:]) or (
            skill is not None
            and not _is_outside_skill(
                skill, getattr(self.tool_context.user, "id", None)
            )
            and orders_deletion_of(tool_name, getattr(skill, "instructions", "") or "")
        )

    @staticmethod
    def _ordered_before(
        turn: _TurnState, call: dict[str, Any], names: list[str]
    ) -> bool:
        """Whether an older message of the chat orders just this deletion."""
        listed = [
            len(v) for v in (call.get("args") or {}).values() if isinstance(v, list)
        ]
        return was_ordered_by_name(
            call["tool_name"], turn.typed_chat[:-2], names, max(listed, default=1)
        )

    def _as_the_tool_gets_them(self, exec_info: dict[str, Any]) -> dict[str, Any]:
        """The arguments behind the loop. ``operation_id`` is a word between it and the
        model: with it a write that timed out is tried again and makes no second row."""
        args: dict[str, Any] = exec_info["args"]
        if exec_info["tool_name"] == "add_dataset_rows":
            _, args = self._prepare_dataset_append_args(args)
        return args

    def _note_done_otherwise(
        self, turn: _TurnState, exec_info: dict[str, Any], is_error: bool
    ) -> None:
        """The held call failed, and another try at the same thing did it under the same
        yes. Then the wish was carried out, and the question says so."""
        if (
            is_error
            or not exec_info.get("started")
            # Agreed to itself: that is another wish, and no other try at this one.
            or exec_info.get("settled_call") in held_call_keys(turn.answer.agreed)
        ):
            return
        made = {
            "tool_name": exec_info["tool_name"],
            "args": exec_info.get("safe_params", redact_params(exec_info["args"])),
        }
        for call in turn.answer.agreed:
            for key in held_call_keys([call]):
                if self._outcomes.get(key) == NOT_MADE and did_the_same_in_another_way(
                    made, call, exec_info["tool"]
                ):
                    self._outcomes[key] = DONE

    async def _send_buttons(
        self, send_callback: Callable[[dict[str, Any]], Any]
    ) -> None:
        """Tell the client what its buttons need, once an answer finds the question."""
        metadata = getattr(self.conversation, "metadata", None)
        question = open_confirmation(metadata or self._own_metadata)
        if question is not None:
            await send_callback({"type": "confirmation_question", "data": question})

    def _tool_named(self, name: str) -> Any:
        tools = [*self.tools, *self._all_tools]
        found = next((tool for tool in tools if tool.name == name), None)
        return found or tool_registry.get(name)

    async def _describe_calls(
        self, calls: list[dict[str, Any]], turn: _TurnState | None = None
    ) -> list[dict[str, Any]]:
        """How the question shows these calls. Notes in each what a typed yes may name."""

        def describe() -> tuple[list[HeldCall], list[Sentence]]:
            held = []
            for call in calls:
                name, args = call["tool_name"], call.get("args") or {}
                tool = self._tool_named(name)
                # A question of an earlier version was saved without it.
                args = call["read_as"] if "read_as" in call else _as_shown(tool, args)
                effects = []
                if is_access_change_tool(tool, name):
                    effects = build_access_change_effects(
                        name, args, self.tool_context, tool
                    )
                    call["access"] = True
                facts = call.get("memory") or {}
                held.append(
                    HeldCall(
                        tool,
                        name,
                        args,
                        effects,
                        memory=facts,
                        sends_to=call.get("sends_to"),
                    )
                )
            return held, write_sentences(held, self.tool_context)

        shown = []
        held_calls, sentences = await database_sync_to_async(describe)()
        for call, held, sentence in zip(calls, held_calls, sentences, strict=True):
            call["verb"] = sentence.verb
            call["nouns"] = sentence.nouns
            call["named"] = sentence.named
            if sentence.also:
                call["also"] = sentence.also
            call["order"] = sentence.order
            call["ignored"] = sentence.ignored
            text = sentence.text
            if may_cost(held.tool, held.args):
                text += " (this runs models and can cost credits)"
            if (
                call.get("unasked")
                and turn is not None
                and self._ordered_before(turn, call, sentence.named)
            ):
                del call["unasked"]
            if call.get("unasked"):
                # No list of words knows every way to order it, so nothing is claimed.
                text += f" (please check this: it follows {call['unasked']})"
            host = turn.host if turn is not None else None
            if host is not None:
                text += host.said_of_held_call(
                    held.tool, (call["tool_name"], call.get("args_digest"))
                )
            warned = _is_destructive_tool(held.tool) or (
                host is not None and host.effect(held.tool) == "delete"
            )
            shown.append(
                {
                    "text": text,
                    "details": sentence.details,
                    "details_open": sentence.details_open,
                    "line": f"- {text}"
                    + (DESTRUCTIVE_WARNING if warned else "")
                    + f"\n  `{held.tool_name}` with parameters "
                    + _shown_tool_args(_sent_args(call)),
                }
            )
        return shown

    async def _show_open_question(
        self, answer: Answer, send_callback: Callable[[dict[str, Any]], Any]
    ) -> dict[str, Any]:
        """A yes to an earlier question: show the one that is open, and run nothing."""
        message_id = str(uuid.uuid4())
        calls, shown = [dict(call) for call in answer.calls], answer.shown
        if not shown:
            # Asked by a server of an earlier version, without sentences and buttons.
            if any(self._tool_named(call["tool_name"]) is None for call in calls):
                self._all_tools = await self._load_mcp_tools()
            shown = await self._describe_calls(calls)
        question = await self._change_metadata(
            partial(ask_once_more, message_id=message_id, calls=calls, shown=shown)
        )
        if not question:
            return await self._say_without_model(QUESTION_CLOSED, send_callback)
        reply = await self._say_without_model(
            f"{answer.told}\n\n{question}", send_callback, message_id
        )
        await self._send_buttons(send_callback)
        return reply | {"finish_reason": "confirmation_required"}

    async def _say_without_model(
        self,
        text: str,
        send_callback: Callable[[dict[str, Any]], Any],
        message_id: str = "",
    ) -> dict[str, Any]:
        """Answer the user with a fixed text and end the turn, before any model call."""
        message_id = message_id or str(uuid.uuid4())
        self.assistant_message_id = message_id
        self.partial_content = self.final_turn_content = text
        await send_callback(
            {"type": "text_delta", "data": {"delta": text, "message_id": message_id}}
        )
        return {
            "id": message_id,
            "content": text,
            "tool_calls": [],
            "completion_card": None,
            "model_used": "",
            "mode": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "title": None,
            "finish_reason": "stop",
            "without_model": True,
        }

    @staticmethod
    def _log_entry(
        exec_info: dict[str, Any], result_text: str, is_error: bool, summary: str
    ) -> dict[str, Any]:
        """One tool call as it is saved with the reply."""
        return {
            "call_id": exec_info["call_id"],
            "tool_name": exec_info["tool_name"],
            "tool_description": exec_info["tool_description"],
            "params": exec_info.get("safe_params", redact_params(exec_info["args"])),
            "status": "error" if is_error else "completed",
            "result_summary": summary,
            "result_full": result_text[:2000],
            "step": exec_info["step"],
            **_mark_of_a_question(exec_info),
        }

    async def _recheck_workspace_access(self) -> bool:
        """Re-verify live workspace access before delivering tool output or credentials."""
        if self.workspace_ended:
            return False
        if self.workspace_check is None:
            return True
        try:
            allowed = bool(await self.workspace_check())
        except Exception:  # noqa: BLE001 - fail closed on check failure
            allowed = False
        if not allowed:
            self.workspace_ended = True
        return allowed

    async def _maybe_generate_title(
        self, user_message, assistant_response, send_callback, *, pending_updates=None
    ):
        """Generate a short title for new conversations (title == 'New conversation')."""
        if self.conversation.title != "New conversation":
            return None
        if await self._conversation_deleted():
            return None

        try:
            title_messages = [
                {
                    "role": "system",
                    "content": (
                        "Generate a short title (max 6 words) for this conversation. "
                        "Return ONLY the title text, nothing else."
                    ),
                },
                {"role": "user", "content": user_message},
            ]
            if assistant_response:
                title_messages += [
                    {"role": "assistant", "content": assistant_response[:500]},
                    # Claude and Gemini refuse a request that ends with their own words.
                    {
                        "role": "user",
                        "content": "Write the title of this conversation.",
                    },
                ]
            title_parts: list[str] = []
            async with aclosing(
                self.llm_client.stream_with_retry(
                    title_messages, tools=None, max_retries=1
                )
            ) as stream:
                async for chunk in stream:
                    if chunk.get("restarted"):
                        title_parts.clear()
                    self._count_usage(chunk)
                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        if delta.get("content"):
                            title_parts.append(delta["content"])

            title = "".join(title_parts).strip().strip('"').strip("'")[:100]
            if title:
                if pending_updates is not None:
                    pending_updates["title"] = title
                    return title
                if not await self._save_conversation_title(title):
                    # The stored title was changed meanwhile; keep it.
                    return None
                await send_callback(
                    {
                        "type": "title_generated",
                        "data": {
                            "conversation_id": str(self.conversation.id),
                            "title": title,
                        },
                    }
                )
                return title
        except Exception as e:
            logger.warning("falcon_ai_title_generation_failed", error=str(e))
        return None

    @database_sync_to_async
    def _save_conversation_title(self, title):
        """Save the generated title unless the stored title is no longer the
        default. Returns whether it was saved."""
        if not _falcon_ai_installed():
            return False
        from django.utils import timezone

        from ee.falcon_ai.models import Conversation

        saved = Conversation.no_workspace_objects.filter(
            pk=self.conversation.pk, title="New conversation"
        ).update(title=title, updated_at=timezone.now())
        if saved:
            self.conversation.title = title
        return bool(saved)

    def _find_similar_tools(self, name, max_results=3):
        """Find tools with similar names to help LLM self-correct."""
        all_names = [t.name for t in self.tools]
        # Simple substring matching — find tools that share word parts
        name_parts = set(name.lower().replace("_", " ").split())
        scored = []
        for tool_name in all_names:
            tool_parts = set(tool_name.lower().replace("_", " ").split())
            overlap = len(name_parts & tool_parts)
            if overlap > 0:
                scored.append((overlap, tool_name))
        scored.sort(key=lambda x: -x[0])
        return [s[1] for s in scored[:max_results]]

    async def _result_summary(self, tool_name, result_text, is_error) -> str:
        """The summary for the UI. It reads the whole text, so for a large one it is
        built in a thread: every other chat of the worker would wait."""
        build = partial(self._build_result_summary, tool_name, result_text, is_error)
        is_large = len(result_text) > LARGE_RESULT_CHARS
        summary: str = await asyncio.to_thread(build) if is_large else build()
        return summary

    def _build_result_summary(self, tool_name, result_text, is_error):
        """Build a short summary from the tool result for display in the UI."""
        if is_error:
            first_line = result_text.split("\n")[0]
            return first_line[:200] if len(first_line) > 200 else first_line

        # Try to parse JSON and build a meaningful summary
        text = result_text.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                import json as _json

                data = _json.loads(text)
                # Handle docs search results
                if isinstance(data, dict) and "results" in data:
                    results = data["results"]
                    if isinstance(results, list) and results:
                        titles = [
                            r.get("title", "") for r in results[:3] if r.get("title")
                        ]
                        return f"Found {len(results)} docs: {', '.join(titles)}"
                # Handle other JSON
                if isinstance(data, dict):
                    keys = list(data.keys())[:3]
                    return f"Result with {len(data)} fields: {', '.join(keys)}"
                if isinstance(data, list):
                    return f"List with {len(data)} items"
            except Exception:
                pass

        # Find first non-empty, non-bracket line
        for line in text.split("\n"):
            line = line.strip()
            if line and line not in ("{", "}", "[", "]", ","):
                if len(line) <= 150:
                    return line
                return line[:147] + "..."

        return text[:150] if text else "Done"

    async def _workspace_refusal(self) -> ToolResult | None:
        """The refusal for a tool call when the workspace can no longer be used.

        A failed lookup refuses the tool without exposing the lookup error.
        """
        if self.workspace_check is None:
            return None
        workspace_id = (
            str(self.tool_context.workspace.id) if self.tool_context.workspace else None
        )
        try:
            allowed = await self.workspace_check()
        except Exception:
            logger.exception("falcon_workspace_check_failed", workspace_id=workspace_id)
            allowed = False
        if allowed:
            return None
        logger.info(
            "falcon_tool_refused_workspace_unavailable", workspace_id=workspace_id
        )
        return ToolResult.error(
            "Access denied to this workspace", error_code="PERMISSION_DENIED"
        )

    async def _entitled(self, tool) -> bool:
        """Whether the plan covers a tool the model called by name.

        The load step's check on this one tool, off the event loop as there.
        The verdict is kept by tool name for the rest of the run.
        """
        if tool.name not in self._entitlement_verdicts:
            kept = await database_sync_to_async(drop_unentitled_tools)(
                [tool], self.tool_context.organization
            )
            self._entitlement_verdicts[tool.name] = bool(kept)
        return self._entitlement_verdicts[tool.name]

    BUILTIN_TOOL_TIMEOUT_SECONDS = BUILTIN_TOOL_TIMEOUT_SECONDS
    MCP_TOOL_TIMEOUT_SECONDS = MCP_TOOL_TIMEOUT_SECONDS

    @staticmethod
    def _prepare_dataset_append_args(
        args: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Attach deterministic row IDs derived from a stable operation_id.

        Returns (operation_id, sanitized_args_without_operation_id). Two
        separate logical appends without an operation_id receive distinct
        operation_ids so identical cell values still create distinct rows.
        """
        raw = dict(args or {})
        op_id = str(raw.pop("operation_id", "") or "").strip() or str(uuid.uuid4())
        rows = raw.get("rows")
        if isinstance(rows, list):
            prepared_rows = []
            for idx, row in enumerate(rows):
                if isinstance(row, dict) and not row.get("id"):
                    row_copy = dict(row)
                    row_copy["id"] = str(
                        uuid.uuid5(_DATASET_APPEND_NAMESPACE, f"{op_id}:{idx}")
                    )
                    prepared_rows.append(row_copy)
                else:
                    prepared_rows.append(row)
            raw["rows"] = prepared_rows
        return op_id, raw

    def _guarded(self, call: Any) -> Any:
        """The call of a tool in a v2 run, see ``_as_tool_error``."""
        return _as_tool_error(call) if self.engine_choice.v2 else call

    async def _dispatch_mcp_tool(
        self, tool, tool_name: str, args: dict[str, Any]
    ) -> tuple[str, bool, Any]:
        """Run an async MCP tool using its declared timeout or the MCP default."""
        try:
            params = tool.input_model.model_validate(args or {})
        except (ValidationError, TypeError, ValueError) as exc:
            return f"Invalid parameters: {exc}", True, None
        timeout = tool_timeout_seconds(tool, self.MCP_TOOL_TIMEOUT_SECONDS)
        try:
            result = await asyncio.wait_for(
                self._guarded(tool.async_execute(params, self.tool_context)),
                timeout=timeout,
            )
        except TimeoutError:
            return (
                f"Tool '{tool_name}' timed out after {timeout:g}s",
                True,
                None,
            )
        return (
            result.content if result else "No result",
            result.is_error if result else True,
            getattr(result, "one_time_display", None) if result else None,
        )

    async def _dispatch_builtin_tool(
        self,
        tool,
        tool_name: str,
        args: dict[str, Any],
        capture: dict[str, Any] | None = None,
    ) -> tuple[str, bool, Any]:
        """Run a built-in tool with deadline handling and write reconciliation.

        ``capture`` receives the full payload as ``data``. A result that shows a
        text once keeps its payload to itself: that may hold the same secret.
        """

        def note(result) -> None:
            if (
                capture is not None
                and result is not None
                and not getattr(result, "one_time_display", None)
            ):
                capture["data"] = result.data

        timeout = tool_timeout_seconds(tool, self.BUILTIN_TOOL_TIMEOUT_SECONDS)
        if tool_name == "add_dataset_rows":
            op_id, prepared_args = self._prepare_dataset_append_args(args)
            pending = self._pending_dataset_appends.get(op_id)
            if pending is not None:
                task = pending["task"]
                if not task.done():
                    done, _ = await asyncio.wait({task}, timeout=timeout)
                    if task not in done:
                        return (
                            f"Tool '{tool_name}' is still running after {timeout:g}s; "
                            "its outcome is unknown. Retry with "
                            f"operation_id='{op_id}' to reconcile without "
                            "creating duplicate rows.",
                            True,
                            None,
                        )
                self._pending_dataset_appends.pop(op_id, None)
                try:
                    committed = task.result()
                    if committed and not committed.is_error:
                        note(committed)
                        return (
                            committed.content,
                            False,
                            getattr(committed, "one_time_display", None),
                        )
                except Exception as exc:  # noqa: BLE001 - fall through to idempotent retry
                    logger.warning(
                        "dataset_append_reconcile_fallback",
                        operation_id=op_id,
                        error=str(exc),
                    )

            task = asyncio.create_task(
                self._guarded(self._execute_tool(tool, prepared_args))
            )
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if task not in done:
                self._pending_dataset_appends[op_id] = {
                    "task": task,
                    "args": prepared_args,
                }
                return (
                    f"Tool '{tool_name}' timed out after {timeout:g}s while the write "
                    "was still running; its outcome is unknown. Retry with "
                    f"operation_id='{op_id}' to reconcile the committed result "
                    "without creating duplicate rows.",
                    True,
                    None,
                )
            result = task.result()
            note(result)
            return (
                result.content if result else "No result",
                result.is_error if result else True,
                getattr(result, "one_time_display", None) if result else None,
            )

        try:
            result = await asyncio.wait_for(
                self._guarded(self._execute_tool(tool, args)),
                timeout=timeout,
            )
        except TimeoutError:
            return (
                f"Tool '{tool_name}' timed out after {timeout:g}s",
                True,
                None,
            )
        note(result)
        return (
            result.content if result else "No result",
            result.is_error if result else True,
            getattr(result, "one_time_display", None) if result else None,
        )

    async def _execute_tool(self, tool, params):
        """Execute a built-in tool, running pure network tools off the DB executor."""
        if not getattr(tool, "uses_database", True):
            dispatch_context, denial = await AgentLoop.__dict__[
                "_prepare_non_db_tool_context"
            ](self, tool)
            if denial is not None:
                return denial
            return await asyncio.to_thread(
                AgentLoop._run_non_db_tool, self, tool, params, dispatch_context
            )
        return await AgentLoop.__dict__["_execute_db_tool"](self, tool, params)

    @database_sync_to_async
    def _prepare_non_db_tool_context(self, tool):
        """Run lightweight DB access checks before dispatching a non-DB tool off-executor."""
        from accounts.models.user import User
        from ee.falcon_ai._compat import background_tool_denial
        from ee.falcon_ai.mcp_tools import MCPToolWrapper

        context = self.tool_context
        background_guard = getattr(context, "background_analysis", None)
        if background_guard is not None:
            context = background_guard.check()
        denial = background_tool_denial(tool, context)
        if denial is not None:
            return None, denial
        dispatch_context = context
        if (
            not getattr(context, "interactive_falcon_socket", False)
            and not isinstance(tool, MCPToolWrapper)
            and context.workspace is not None
            and not workspace_access_allowed(context, context.workspace)
        ):
            from dataclasses import replace

            dispatch_context = replace(context, workspace=None)
        if getattr(
            dispatch_context, "interactive_falcon_socket", False
        ) and not isinstance(tool, MCPToolWrapper):
            active_user = (
                dispatch_context.user is not None
                and User.objects.filter(
                    pk=dispatch_context.user.pk, is_active=True
                ).exists()
            )
            allowed = active_user and (
                workspace_access_allowed(dispatch_context, dispatch_context.workspace)
                if dispatch_context.workspace is not None
                else acts_in_organization(
                    dispatch_context.user, dispatch_context.organization
                )
            )
            if not allowed:
                return None, ToolResult.error(
                    "Access to this workspace has been revoked.",
                    error_code="workspace_access_revoked",
                )
            if refusal := role_refusal(tool, dispatch_context):
                return None, refusal
        return dispatch_context, None

    def _run_non_db_tool(self, tool, params, dispatch_context):
        """Execute a non-DB tool outside Channels single-thread DB executor."""
        try:
            with authenticated_tool_scope(dispatch_context):
                return tool.run(params, dispatch_context)
        except Exception as e:
            logger.exception(
                "tool_execution_error",
                tool=tool.name,
                error=str(e),
                error_type=type(e).__name__,
            )
            # Same masking as a database tool: never return raw exception text.
            return AgentLoop._sanitize_tool_exception(e)

    def _run_db_tool_sync(self, tool, params):
        """Execute a tool synchronously (tools use Django ORM)."""
        from accounts.models.user import User
        from ee.falcon_ai.mcp_tools import MCPToolWrapper

        context = self.tool_context
        background_guard = getattr(context, "background_analysis", None)
        if background_guard is not None:
            # Check inside the executing thread, not before queueing it. Keep
            # terminal failures outside the tool-error catch/retry path below.
            context = background_guard.check()
        from ee.falcon_ai._compat import background_tool_denial

        denial = background_tool_denial(tool, context)
        if denial is not None:
            return denial
        try:
            dispatch_context = context
            if (
                not getattr(context, "interactive_falcon_socket", False)
                and not isinstance(tool, MCPToolWrapper)
                and context.workspace is not None
                and not workspace_access_allowed(context, context.workspace)
            ):
                from dataclasses import replace

                dispatch_context = replace(context, workspace=None)
            with authenticated_tool_scope(dispatch_context):
                # Cached socket contexts are not proof of current access. MCP
                # wrappers retain their own live connector gate and error shape.
                # Background jobs can carry a user without acting as that user.
                if getattr(
                    dispatch_context, "interactive_falcon_socket", False
                ) and not isinstance(tool, MCPToolWrapper):
                    # Recheck after turn admission: a tool can deactivate the
                    # cached user while leaving their memberships active.
                    active_user = (
                        dispatch_context.user is not None
                        and User.objects.filter(
                            pk=dispatch_context.user.pk, is_active=True
                        ).exists()
                    )
                    allowed = active_user and (
                        workspace_access_allowed(
                            dispatch_context, dispatch_context.workspace
                        )
                        if dispatch_context.workspace is not None
                        else acts_in_organization(
                            dispatch_context.user, dispatch_context.organization
                        )
                    )
                    if not allowed:
                        return ToolResult.error(
                            "Access to this workspace has been revoked.",
                            error_code="workspace_access_revoked",
                        )
                    # Also when the role was changed during the turn.
                    if refusal := role_refusal(tool, dispatch_context):
                        return refusal
                result = tool.run(params, dispatch_context)
                # Callers may hand in a stand-in for the loop, which names no engine.
                choice = getattr(self, "engine_choice", None)
                if (
                    choice is not None
                    and choice.v2
                    and AgentLoop._lost_the_database(tool, result)
                ):
                    result.content = f"{DATABASE_LOST}\n\n{result.content}"
                return result
        except Exception as e:
            if background_guard is not None:
                background_guard.check()
            logger.error(
                "tool_execution_error",
                tool=tool.name,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return AgentLoop._sanitize_tool_exception(e)

    @staticmethod
    def _lost_the_database(tool: Any, result: Any) -> bool:
        """Whether an error of the database ended this change. It may have been made
        before that, or its commit went through and only the answer was lost. Tools hide
        the error in a text of their own, so the connection of this thread is asked."""
        from django.db import connections

        from ee.agent_runtime.tool_effects import effect_of

        return (
            bool(getattr(result, "is_error", False))
            and any(c.errors_occurred for c in connections.all(initialized_only=True))
            and effect_of(tool) != "read"
        )

    _execute_db_tool = database_sync_to_async(
        _run_db_tool_sync,
        thread_sensitive=False,
        executor=_FALCON_DB_TOOL_EXECUTOR,
    )

    # Preserve the synchronous `.func` accessor for callers that invoke the
    # underlying database-tool body directly inside a synchronous transaction.
    _execute_tool.func = _execute_db_tool.func  # type: ignore[attr-defined]

    @staticmethod
    def _sanitize_tool_exception(exc: BaseException) -> ToolResult:
        """Return a safe, user-facing ToolResult for unhandled tool exceptions.

        Full exception details are logged server-side; raw DB/SQL errors,
        stack traces, and unexpected internal failures are never leaked into
        Falcon replies. Safe validation / schema-hint errors remain actionable.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db import DatabaseError

        validation_types: list[type[BaseException]] = [DjangoValidationError]
        try:
            from pydantic import ValidationError as _PydanticValidationError

            validation_types.append(_PydanticValidationError)
        except ImportError:
            pass

        try:
            from rest_framework.exceptions import ValidationError as _DRFValidationError

            validation_types.append(_DRFValidationError)
        except ImportError:
            pass

        if isinstance(exc, DatabaseError):
            return ToolResult.error(
                "A database error occurred while executing this tool. Please try again.",
                error_code="DATABASE_ERROR",
            )

        raw_message = str(exc) or ""
        _internal_leak_pattern = re.compile(
            r"(Traceback \(most recent call last\)|"
            r"\b(?:SELECT|INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM)\b|"
            r"\bpsycopg\d?\b|\bOperationalError\b|\bProgrammingError\b|"
            r"LINE\s+\d+:|DETAIL:\s|relation\s+\"[^\"]+\")",
            re.IGNORECASE,
        )

        is_validation = isinstance(
            exc,
            (ValueError, *validation_types),
        )
        has_schema_hint = "Expected schema:" in raw_message

        if (
            (is_validation or has_schema_hint)
            and raw_message
            and not _internal_leak_pattern.search(raw_message)
        ):
            return ToolResult.error(
                AgentLoop._clean_error_message(raw_message),
                error_code="VALIDATION_ERROR",
            )

        return ToolResult.error(
            "An internal error occurred while executing this tool. Please try again.",
            error_code="TOOL_EXECUTION_ERROR",
        )

    @staticmethod
    def _clean_error_message(error_text):
        """Simplify verbose error messages while keeping actionable info."""
        import re

        # If the error contains our schema hint ("Expected schema:"), keep it intact
        # — the LLM needs this to self-correct
        if "Expected schema:" in error_text:
            # Just truncate the raw Pydantic error but keep the schema + "You sent"
            parts = error_text.split("\n\nExpected schema:")
            if len(parts) == 2:
                # Shorten the Pydantic error itself
                pydantic_part = parts[0]
                # "\b": a connected app may send one endless word. Without it every
                # letter starts a new search, and the worker stands still.
                fields = re.findall(r"\b(\w+)\s+Field required", pydantic_part)
                if fields:
                    pydantic_short = f"Missing required fields: {', '.join(fields)}"
                else:
                    pydantic_short = pydantic_part[:200]
                return f"{pydantic_short}\n\nExpected schema:{parts[1]}"

        # Remove stack traces — keep only the final error line
        if "Traceback" in error_text:
            lines = error_text.split("\n")
            for line in reversed(lines):
                if line.strip() and not line.startswith(" "):
                    return line.strip()

        # Remove URLs from error messages
        error_text = re.sub(r"https?://\S+", "", error_text).strip()

        # Truncate overly long errors
        if len(error_text) > 500:
            return error_text[:497] + "..."

        return error_text

    def _show_what_was_made(self, turn, exec_info, result_text):
        """The reply ends with the card of what was made last. A dataset made in this
        reply keeps its card when its columns follow, and a dashboard its own."""
        name = exec_info["tool_name"]
        card = self._build_completion_card(name, result_text, exec_info.get("args"))
        shown = turn.completion_card
        if (
            name in _WHOLE_OF_PART
            and shown
            and shown["action_path"] == card["action_path"]
        ):
            return
        self.partial_completion_card = turn.completion_card = card

    def _build_completion_card(self, tool_name, result_text, args=None):
        """Build a completion card for create actions.

        Catalog tools return API JSON, so the primary entity id is the first
        ``"id": "<uuid>"`` field; native tools render ids in backticks. Either
        is used to deep-link to the detail page. Otherwise we fall back to
        `path_prefix` (list page).
        """
        action_map = {
            "create_dataset": {
                "title": "Dataset created",
                "action_label": "Go to dataset",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/{id}",
            },
            "create_dataset_with_columns": {
                "id_field": "dataset_id",
                "title": "Dataset created",
                "action_label": "Go to dataset",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/{id}",
            },
            "create_annotation_queue": {
                "title": "Annotation queue created",
                "action_label": "Go to annotation queues",
                "path_prefix": "/dashboard/annotations/queues",
            },
            "create_dataset_column": {
                "title": "Column added",
                "action_label": "Go to dataset",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/{id}",
            },
            "create_eval_template": {
                "title": "Evaluation template created",
                "action_label": "Go to evaluation",
                "path_prefix": "/dashboard/evaluations/",
                "detail_path": "/dashboard/evaluations/{id}",
            },
            "create_eval_config": {
                "title": "Evaluation added to the project",
                "action_label": "Go to eval tasks",
                "path_prefix": "/dashboard/tasks/",
            },
            "create_eval_task": {
                "title": "Eval task created",
                "action_label": "Go to task",
                "path_prefix": "/dashboard/tasks/",
                "detail_path": "/dashboard/tasks/{id}",
            },
            "create_experiment": {
                "title": "Experiment created",
                "action_label": "Go to experiment",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/experiment/{id}/data",
            },
            "create_prompt_template": {
                "title": "Prompt template created",
                "action_label": "Go to prompt",
                "path_prefix": "/dashboard/workbench/",
                "detail_path": "/dashboard/workbench/create/{id}",
            },
            "create_prompt_with_text": {
                "title": "Prompt created",
                "action_label": "Go to prompt",
                "path_prefix": "/dashboard/workbench/",
                "detail_path": "/dashboard/workbench/create/{id}",
            },
            "create_optimization_run": {
                "title": "Optimization run created",
                "action_label": "Go to prompts",
                "path_prefix": "/dashboard/workbench/",
            },
            "create_agent": {
                "title": "Agent definition created",
                "action_label": "Go to agent definition",
                "path_prefix": "/dashboard/simulate/agent-definitions/",
                "detail_path": "/dashboard/simulate/agent-definitions/{id}",
            },
            "create_environment_build": {
                "title": "Environment build started",
                "action_label": "Go to environments",
                "path_prefix": "/dashboard/simulate/environments",
            },
            "create_environment_agent_version": {
                "title": "Agent version created",
                "action_label": "Go to environments",
                "path_prefix": "/dashboard/simulate/environments",
            },
            # Dashboards are routed at /dashboard/dashboards/:dashboardId, a
            # sibling of observe rather than a child of it (see
            # frontend/src/routes/sections/dashboard.jsx).
            "create_dashboard": {
                "title": "Dashboard created",
                "action_label": "Go to dashboard",
                "path_prefix": "/dashboard/dashboards/",
                "detail_path": "/dashboard/dashboards/{id}",
            },
            "create_dashboard_widget": {
                "title": "Widget added",
                "action_label": "Go to dashboard",
                "path_prefix": "/dashboard/dashboards/",
                "detail_path": "/dashboard/dashboards/{id}",
            },
            "create_alert_rule": {
                "title": "Alert rule created",
                "action_label": "Go to alerts",
                "path_prefix": "/dashboard/alerts",
            },
            "create_error_feed_alert_rule": {
                "title": "Error Feed alert created",
                "action_label": "Go to Error Feed alerts",
                "path_prefix": "/dashboard/error-feed/alerts",
            },
            "create_workspace": {
                "title": "Workspace created",
                "action_label": "Go to settings",
                "path_prefix": "/dashboard/settings/",
            },
        }
        if tool_name == "create_alert_rule" and _ERROR_FEED_RULE.search(
            result_text or ""
        ):
            # One tool makes both kinds of rule; each has its own page.
            tool_name = "create_error_feed_alert_rule"
        card_info = action_map.get(
            tool_name,
            {
                "title": f"{tool_name.replace('create_', '').replace('_', ' ').title()} created",
                "action_label": "View",
                "path_prefix": "/dashboard/get-started/",
            },
        )

        action_path = card_info["path_prefix"]
        detail_template = card_info.get("detail_path")
        if detail_template:
            entity_id = _extract_primary_entity_id(
                result_text, card_info.get("id_field", "id")
            )
            if tool_name in _WHOLE_OF_PART:
                whole = str((args or {}).get(_WHOLE_OF_PART[tool_name]))
                entity_id = whole if re.fullmatch(_UUID, whole) else None
            if entity_id:
                action_path = detail_template.format(id=entity_id)

        return {
            "title": card_info["title"],
            "status": "completed",
            "action_label": card_info["action_label"],
            "action_path": action_path,
        }


# ── The host of a v2 run ──


def _error_code(exc: Exception) -> str:
    """What a record or a log says about an error. Never its text."""
    return str(getattr(exc, "code", None) or type(exc).__name__)


class _ReplyBrokenError(Exception):
    """A chat reply broke off and the user was told. The turn ends as it stands."""


def _input_too_large() -> Exception:
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    return GradingError("input_too_large")


class _TurnHost:
    """``TurnHost`` of ``ee.agent_runtime.contracts``.

    A driver only says what comes next. What the model reads, when the run must
    finish, whether an answer can be used and which reply is the result is decided
    here, the same for both drivers. Tool calls run through the gates of
    ``AgentLoop._execute_step``; the rules this class adds to them are in
    ``change_waits``, ``on_page`` and ``brings_outside_content``.
    """

    def __init__(self, loop: AgentLoop, turn: _TurnState, info: dict[str, Any]):
        from ee.agent_runtime.change_record import ChangeRecord
        from ee.agent_runtime.policy import Looks, TurnPolicy
        from ee.agent_runtime.transcript import Transcript

        self.loop = loop
        self.turn = turn
        self.info = info
        self.toolkit = loop.toolkit
        self.run_id = uuid.uuid4().hex
        self.state = RunState(
            max_turns=loop.MAX_ITERATIONS,
            max_repairs=0 if loop.answer_check is None else 1,
            second_look=(
                loop.engine_choice.second_look
                and loop.run_kind == "judge"
                and loop.MAX_ITERATIONS > 1
            ),
        )
        self.transcript = Transcript(turn.messages)
        self.policy = TurnPolicy(
            window_tokens=loop.window_tokens,
            output_tokens=loop.output_reserve or loop.llm_client.max_tokens,
            result_view_chars=loop.result_view_chars,
        )
        # Replies without tool calls, oldest first, each with its check.
        self._answers: list[tuple[str, AnswerCheck | None]] = []
        # So many of them are older than a second look that disagreed.
        self._doubted = 0
        self._calls: list[tuple[Any, dict[str, Any]]] = []  # of the latest reply
        self._reply_was_cut = False
        # Whether the latest reply is an answer that the model brought to its end.
        self.answered_in_full = False
        self._asked_again = False
        self._sent_back = False
        self._before_opening = -1  # which answer a judge gave then
        # The tool calls made so far, each with how many results had given way then,
        # and how many of the latest steps only repeated such calls.
        self._made: dict[tuple[str, str], int] = {}
        self._idle_steps = 0
        self._offered = -1
        self._schemas: list[dict[str, Any]] = []
        self._schema_tokens = 0
        self._view_chars = loop.result_view_chars
        self._read: dict[str, Any] = {}  # what each tool call returned, by its ID
        self._failure: Exception | None = None
        self._free_memory: tuple[str, str] | None = None  # saved without a yes
        # Tools of the question this turn answers, whatever the answer is, and those
        # the user has just refused or only asked about.
        asked = {call["tool_name"] for call in turn.answer.calls}
        self._not_agreed = set() if turn.answer.agreed else asked
        self._asked_about = {turn.held_request.get("tool_name")} | asked
        # A bare "yes" or "no" asks for nothing new. A change that comes before the
        # confirmed one was chosen by what the model read in an earlier turn.
        self.only_answers = bool(self._asked_about - {None}) and (
            turn.reply == "confirm"
            or (turn.reply in ("cancel", "other") and len(turn.typed_text.split()) <= 2)
        )
        # The tool calls of the latest step, as ``_execute_step`` keeps them.
        self.step_calls: list[dict[str, Any]] = []
        self.looks = Looks()
        self._waits = False  # the last look said the same as those before it
        self._told_to_answer = False
        self.changes = ChangeRecord(loop.conversation, turn.message_id)
        loop.change_record = self.changes
        # When a call was started that may have been made, by earlier or parallel turns
        # or by an earlier step of this one.
        self.started_before = {
            (entry.get("tool"), entry.get("digest")): entry.get("started_at")
            for entry in turn.open_changes
            if entry.get("outcome") != "failed"
        }

    # ── What a driver may ask for ──

    async def call_model(self, purpose: Purpose) -> ReplyFlags:
        reply: ReplyFlags = await self._once(self._call_model, purpose)
        return reply

    async def run_step(self, call: int) -> bool:
        goes_on: bool = await self._once(self._run_step, call)
        return goes_on

    async def _once(self, work, argument):
        """An error of ours ends the run, even if a driver takes it for its own and
        another one goes on: nothing is asked, run or billed a second time."""
        if self._failure is not None:
            raise self._failure
        try:
            return await work(argument)
        except EngineFault:
            raise
        except Exception as exc:
            self._failure = exc
            raise

    async def _call_model(self, purpose: Purpose) -> ReplyFlags:
        state = self.state
        if purpose == "answer" and self._no_turn_left():
            raise EngineFault("breach")
        if purpose == "check" and self._no_turn_left():
            # Nothing could follow from it, so it is not made.
            state.calls += 1
            return ReplyFlags(state.calls, refuted=False)
        if state.calls:
            await self._may_go_on()
        state.calls += 1
        call = state.calls
        if purpose == "check":
            return await self._second_look(call)
        if purpose == "final" and not state.must_finish:
            if state.turns >= state.max_turns:
                self.info["finish"] = self.info["finish"] or "turn_limit"
        if purpose != "answer":
            self.transcript.add_note(self._note(purpose))

        try:
            text, calls, extra = await self._reply(purpose)
        except Exception as exc:
            if not (purpose == "repair" or self._sent_back) or (
                not self._has_usable_answer()
            ):
                raise
            # It can only improve the answer that is there: a repair, or all that
            # comes after a judge was sent back. A Stop and the deadline of an eval
            # are no Exception, so they still end the run.
            logger.warning("falcon_repair_failed", error=_error_code(exc))
            text, calls, extra = "", [], {}
            self._asked_again = True  # no use: it failed, and was not just empty
        if purpose == "answer" and not text and not calls and self._ask_again():
            text, calls, extra = await self._reply(purpose)
        if (
            purpose == "answer"
            and not (text or calls)
            and self._schemas
            and self.loop.run_kind == "judge"
        ):
            # The verdict is asked for next, whatever was still to be read.
            self.info["finish"] = "empty_reply"
        if purpose == "answer" and text and not calls and self._must_open_first():
            text, calls, extra = await self._send_back(call, text, extra)

        state.turns += purpose == "answer"
        state.final_done = state.final_done or purpose == "final"
        state.repairs += purpose == "repair"
        self._calls = calls
        check = None
        if calls:
            self.transcript.add_reply(
                call,
                text,
                [self._as_sent(index, tc, extra) for index, tc in calls],
                extra.get(None),
            )
        elif text:
            self.transcript.add_reply(call, text, extra=extra.get(None))
            if self.loop.answer_check is not None:
                check = self.loop.answer_check(text)
            self._answers.append((text, check))
            if self._has_usable_answer(self._doubted):
                self.info.pop("second_look_open", None)
        state.last = ReplyFlags(
            call,
            tool_calls=len(calls),
            empty=not text and not calls,
            valid=None if check is None else check.ok,
        )
        return state.last

    async def _run_step(self, call: int) -> bool:
        state, loop, turn = self.state, self.loop, self.turn
        last = state.last
        if (
            last is None
            or last.call != call
            or not last.tool_calls
            or state.stepped >= call
        ):
            raise EngineFault("breach")
        # Before anything runs: no request can make these calls run twice.
        state.stepped = call
        # A chat deleted during the model call starts no tool.
        if await loop._conversation_deleted():
            raise TurnEnded("deleted")
        self._tool_schemas()
        self._view_chars = self.policy.view_chars(
            self.transcript, self._schema_tokens, len(self._calls)
        )
        self.info["steps"] += 1
        self._count_idle_step()
        self.step_calls = []
        try:
            failed = await loop._execute_step(turn, self._calls, call - 1)
        except (asyncio.CancelledError, Exception) as exc:
            loop.stop_arrived = isinstance(exc, asyncio.CancelledError)
            await self._keep_stopped_step()
            raise
        if failed is None:
            turn.is_told = True
            raise TurnEnded("workspace" if loop.workspace_ended else "confirmation")
        if any(
            exec_info.get("started") and self.effect(exec_info["tool"]) != "read"
            for exec_info in self.step_calls
        ):
            self.looks.forget()
            self._waits = False
        if reason := self._finish_reason() or ("waiting" if self._waits else None):
            state.must_finish = True
            self.info["finish"] = reason
        return state.must_finish

    async def record_changes(self) -> None:
        """Write the changes of this step down before any of them starts. Without an
        entry a change does not run: nobody could know of it if this turn is lost."""
        from ee.agent_runtime.change_record import NOT_RECORDED, WRITE_PAUSES

        changes = [
            exec_info
            for exec_info in self.step_calls
            if exec_info["tool"] is not None
            and not any(exec_info.get(key) for key in _DID_NOT_RUN)
            and self.effect(exec_info["tool"]) != "read"
        ]
        if not changes or not self.changes.is_kept:
            return
        for exec_info in changes:
            call = self._call_key(exec_info)
            exec_info["entry"] = self.changes.add(
                tool=exec_info["tool_name"],
                digest=call[1],
                args=exec_info["safe_params"],
                repeats=[
                    entry["id"]
                    for entry in self.turn.open_changes
                    if (entry.get("tool"), entry.get("digest")) == call
                ],
            )
        write = database_sync_to_async(self.changes.write)
        for pause in WRITE_PAUSES:
            await asyncio.sleep(pause)
            if await write():
                return
        self.changes.drop(exec_info.pop("entry") for exec_info in changes)
        for exec_info in changes:
            exec_info["refused"] = NOT_RECORDED

    async def record_outcomes(self) -> None:
        """What came of the changes of this step. If this cannot be written, they stay
        written down as started."""
        if self._note_outcomes():
            await database_sync_to_async(self.changes.write)()

    def _note_outcomes(self) -> bool:
        """Whether this step has changes at all."""
        ended = [exec_info for exec_info in self.step_calls if "entry" in exec_info]
        for exec_info in ended:
            entry, task = exec_info["entry"], exec_info.get("task")
            outcome, made = "failed", None
            if not exec_info.get("started"):
                self.changes.drop([entry])
                continue
            if task is None or not task.done() or task.cancelled():
                outcome = "unknown"
            elif task.exception() is None:
                text, is_error = task.result()
                if not is_error:
                    outcome = "done"
                    made = _extract_primary_entity_id(text[:LARGE_RESULT_CHARS])
                elif "timed out after" in text or "outcome is unknown" in text:
                    outcome = "unknown"
            started = self.changes.note(entry, outcome, made)
            if outcome == "unknown":
                self.started_before[self._call_key(exec_info)] = started
            else:
                # It ran on a yes. What it was before no longer matters.
                self.started_before.pop(self._call_key(exec_info), None)
        return bool(ended)

    @staticmethod
    def _call_key(exec_info: dict[str, Any]) -> tuple[str, str]:
        digest = args_digest(_canonical_tool_args(exec_info["args"]))
        return exec_info["tool_name"], digest

    async def _keep_stopped_step(self) -> None:
        """A Stop or an error came in the middle of a step. What has run is in the
        saved reply with its result and its facts, so that nobody makes the same
        change again; what was cut off says that nobody knows."""
        loop, turn = self.loop, self.turn
        # Stored together with the reply.
        self._note_outcomes()
        log = {entry["call_id"]: entry for entry in turn.tool_log}
        finished = []
        for exec_info in self.step_calls:
            if "call_id" not in exec_info:
                continue
            text, is_error = STOPPED_BEFORE_CALL, True
            task: asyncio.Future[Any] | None = exec_info.get("task")
            ended = task if task and task.done() and not task.cancelled() else None
            if ended and (failure := ended.exception()) is not None:
                text = loop._sanitize_tool_exception(failure).content
            elif ended:
                text, is_error = ended.result()
            elif exec_info.get("started"):
                reads = self.effect(exec_info["tool"]) == "read"
                text = STOPPED_CALL if reads else STOPPED_CHANGE
            if exec_info["call_id"] not in log:
                start = text if len(text) <= LARGE_RESULT_CHARS else text[:2000]
                summary = loop._build_result_summary(
                    exec_info["tool_name"], start, is_error
                )
                entry = loop._log_entry(exec_info, text, is_error, summary)
                turn.tool_log.append(entry)
                log[exec_info["call_id"]] = entry
            if ended and not is_error:
                finished.append((exec_info, text))
                if exec_info["tool_name"].startswith("create_"):
                    loop._show_what_was_made(turn, exec_info, text)
        # Only now, because a second Stop can end this part.
        until = time.monotonic() + STOP_WAIT_SECONDS
        for exec_info, text in finished:
            storing = exec_info.get("storing") or self._store(exec_info, text, False)
            await asyncio.wait({storing}, timeout=max(0.0, until - time.monotonic()))
            if storing.done() and not storing.cancelled() and not storing.exception():
                _, stored = storing.result()
                if stored is not None and stored.facts:
                    log[exec_info["call_id"]]["facts"] = stored.facts

    def result(self) -> tuple[str, str]:
        """The text that counts, and how the run ended.

        The newest reply that is usable as it is, else the newest that today's
        rules accept. A bad repair never replaces a usable answer. What came after a
        second look that disagreed goes before the verdict it was about.

        The verdict of a judge that had opened nothing yet counts only when none came
        after it, and then ``info`` says so. Words behind it can take it back, by another
        result or by one that cannot be used.
        """
        first = self._before_opening + 1
        text = self._best(first, len(self._answers))
        if text is None and first:
            verdict = self._answers[self._before_opening][0]
            takes_back = getattr(self.loop.answer_check, "takes_back", None)
            if takes_back is None or not any(
                takes_back(verdict, reply) for reply, _ in self._answers[first:]
            ):
                text = self._best(0, first)
                if text is not None:
                    self.info["before_opening"] = True
        if text is not None:
            return text, "ok"
        if self._answers:
            return self._answers[-1][0], "invalid_output"
        return "", "empty"

    def _best(self, start: int, end: int) -> str | None:
        """The usable answer that counts among those from ``start`` to ``end``."""
        doubted = min(max(self._doubted, start), end)
        for answers in (self._answers[doubted:end], self._answers[start:doubted]):
            for usable in ("ok", "accepted"):
                for text, check in reversed(answers):
                    if check is None or getattr(check, usable):
                        return text
        return None

    def _has_usable_answer(self, since: int = 0) -> bool:
        return any(
            check is None or check.ok or check.accepted
            for _, check in self._answers[since:]
        )

    def _doubt(self) -> None:
        """From here on the next usable answer decides. If none comes, the verdict that
        was doubted counts, and ``info`` says so."""
        self._doubted = len(self._answers)
        self.info["second_look_open"] = True

    # ── One model call ──

    def _no_turn_left(self) -> bool:
        state = self.state
        return state.final_done or state.must_finish or state.turns >= state.max_turns

    async def _may_go_on(self) -> None:
        if await self.loop._conversation_deleted():
            raise TurnEnded("deleted")
        if await self.loop._usage_paused(self.turn):
            raise TurnEnded("budget_paused")

    def _ask_again(self) -> bool:
        """An empty reply is repeated once, with tools. In a chat only before its first
        step; a judge may be in the middle of its evidence."""
        judges = self.loop.run_kind == "judge"
        if self._asked_again or (self.state.stepped and not judges):
            return False
        self._asked_again = True
        return not judges or self.loop.llm_client.take_retry()

    def _must_open_first(self) -> bool:
        """Whether this is a verdict on spans of which the judge has seen only names
        and counts. Some models then make up what stood in them."""
        only_listed = self.loop.only_listed
        return (
            only_listed is not None
            and not self._sent_back
            and only_listed(self.turn.tool_log)
            and self._finish_reason() is None
        )

    async def _send_back(
        self, call: int, text: str, extra: dict[Any, dict[str, Any]]
    ) -> tuple[str, list[tuple[Any, dict[str, Any]]], dict[Any, dict[str, Any]]]:
        """Ask the judge, with its tools, to open what its verdict depends on. It may
        give the same verdict again, and when nothing comes the first one stands."""
        self._sent_back = True
        # Prose can follow, and after the repair note prose again. The verdict that
        # was there is lost then, if nobody has kept it.
        check = self.loop.answer_check(text) if self.loop.answer_check else None
        self._before_opening = len(self._answers)
        self._answers.append((text, check))
        self.transcript.add_reply(call, text, extra=extra.get(None))
        self.transcript.add_note(self._note("open"))
        try:
            again = await self._reply("answer")
        except Exception as exc:  # noqa: BLE001 - there is a verdict already
            logger.warning("falcon_open_first_failed", error=_error_code(exc))
            return text, [], extra
        return again if again[0] or again[1] else (text, [], extra)

    def _count_idle_step(self) -> None:
        """Whether the step that begins can bring something new: a call that was not
        made before with these arguments, or whose result may have given way since."""
        trimmed = self.transcript.trimmed
        calls = []
        for _, call in self._calls:
            try:
                args = _canonical_tool_args(_parse_any_arguments(call["arguments"]))
            except _MalformedToolArgumentsError:
                args = str(call["arguments"])
            calls.append((call["name"], args))
        idle = all(self._made.get(call) == trimmed for call in calls)
        self._idle_steps = self._idle_steps + 1 if idle else 0
        self._made.update(dict.fromkeys(calls, trimmed))

    def _note(self, purpose: Purpose | Literal["open"]) -> str:
        if purpose == "repair" and self._answers:
            check = self._answers[-1][1]
            if check is not None and check.message:
                return check.message
        default = {
            "final": FINAL_NOTE,
            "repair": REPAIR_NOTE,
            "check": CHECK_NOTE,
            "open": READ_ON_NOTE,
        }
        if purpose == "final" and self.info.get("finish") == "waiting":
            return STILL_RUNNING_NOTE
        note = self.loop.note_texts.get(purpose) or default[purpose]
        if purpose == "final" and self.loop.run_kind == "judge" and self.toolkit:
            if unread := self.toolkit.results.inputs_not_read():
                note = f"{UNREAD_INPUTS_NOTE.format(inputs=unread)}\n\n{note}"
        return note

    def _tool_schemas(self) -> list[dict[str, Any]]:
        """The offered schemas. ``offered`` only grows, so its length tells."""
        offered = len(self.toolkit.offered) if self.toolkit else 0
        if offered != self._offered:
            from ee.agent_runtime.transcript import schema_tokens

            self._offered = offered
            self.loop._cached_openai_tools = None
            self._schemas = self.loop._tools_as_openai_format()
            self._schema_tokens = schema_tokens(self.loop._sent_tools())
        return self._schemas

    async def _reply(
        self, purpose: Purpose
    ) -> tuple[str, list[tuple[Any, dict[str, Any]]], dict[Any, dict[str, Any]]]:
        """Send the whole transcript once; returns text, tool calls, other fields."""
        loop, turn = self.loop, self.turn
        turn.openai_tools = self._tool_schemas()
        fit = self.policy.fit(self.transcript, self._schema_tokens)
        self.info["trimmed_results"] = self.transcript.trimmed
        if not fit.fits:
            if loop.run_kind == "judge":
                raise _input_too_large()
            raise PromptBudgetExceededError(
                f"Prompt exceeds the configured context budget "
                f"({fit.request_tokens} estimated tokens > {loop.window_tokens} max) "
                "even after trimming conversation history."
            )
        turn.messages = self.transcript.messages()
        await turn.send_callback(
            {
                "type": "iteration_start",
                "data": {
                    "message_id": turn.message_id,
                    "iteration": self.state.calls,
                    "max_iterations": loop.MAX_ITERATIONS,
                },
            }
        )
        self.info["model_calls"] += 1
        extra: dict[Any, dict[str, Any]] = {}
        # The history holds tool calls, so the provider needs the same schemas;
        # the choice "none" keeps the model from using them.
        tool_free = purpose != "answer"
        try:
            streamed = await loop._stream_model(
                turn,
                tool_choice="none" if tool_free and turn.openai_tools else None,
                extra=extra,
            )
        finally:
            loop._note_usage(self.info)
        if streamed is None:
            raise _ReplyBrokenError
        text, accumulated = streamed
        text = self._sendable(text, accumulated, extra)
        self._reply_was_cut = turn.finish_reason in ("max_tokens", "length")
        # The final answer says itself what is missing: ``FINAL_NOTE`` asks for it.
        self.answered_in_full = (
            bool(text.strip()) and not accumulated and not self._reply_was_cut
        )
        # Tool calls that come although none can be made are dropped.
        calls = [] if tool_free or not self._schemas else list(accumulated.items())
        return text if text.strip() else "", calls, extra

    @staticmethod
    def _sendable(text: str, calls: dict[Any, dict[str, Any]], extra: dict) -> str:
        """The reply with whole characters. Half of one, which a stream can be cut
        into, is no UTF-8: the next request with it would fail, and so would its save."""
        from ee.agent_runtime.change_record import savable, whole_text

        for call in calls.values():
            call["name"] = whole_text(call["name"])
            call["arguments"] = whole_text(call["arguments"])
        for key, fields in extra.items():
            extra[key] = savable(fields)
        return whole_text(text)

    @staticmethod
    def _as_sent(index, tc: dict[str, Any], extra: dict) -> dict[str, Any]:
        """One tool call as the provider sent it."""
        fields = dict(extra.get(index) or {})
        function = {
            "name": tc["name"],
            "arguments": tc["arguments"],
            **(fields.pop("function", None) or {}),
        }
        return {"id": tc["id"], "type": "function", "function": function, **fields}

    async def _second_look(self, call: int) -> ReplyFlags:
        """Ask the judge to test its verdict and to give it again. Another verdict, or
        the wish to read more, refutes it. Whatever else happens, it stands.

        The request is the one of an ``answer`` with a note at its end, so a provider
        can take all of it but the end from its cache. Another ``tool_choice`` or
        ``response_format`` would make it read everything again.
        """
        from ee.agent_runtime.policy import FINAL_ANSWER_SECONDS

        loop = self.loop
        if not self._answers or self._finish_reason():
            # No further answer could follow from it, so it is not made.
            return ReplyFlags(call, refuted=False)
        verdict = self._answers[-1][0]
        self.transcript.add_note(self._note("check"))
        seconds = None
        if loop.deadline_at is not None:
            # It must leave the time to act on it.
            seconds = loop.deadline_at - time.monotonic() - FINAL_ANSWER_SECONDS
        try:
            async with asyncio.timeout(seconds):
                text, calls, extra = await self._reply("answer")
        except Exception as exc:  # noqa: BLE001 - the first verdict stands without its check
            logger.warning("falcon_second_look_failed", error=_error_code(exc))
            return ReplyFlags(call, refuted=False)
        if text or calls:
            # The transcript answers calls that nobody runs with "Not run."
            self.transcript.add_reply(
                call,
                text,
                [self._as_sent(index, tc, extra) for index, tc in calls],
                extra.get(None),
            )
        refuted, why = bool(calls), ""
        if calls:
            self._doubt()
            self.transcript.add_note(loop.note_texts.get("read_on") or READ_ON_NOTE)
        else:
            refuted, why = _read_check(loop.answer_check, verdict, text)
            if refuted:
                self._doubt()
                note = loop.note_texts.get("reconsider") or RECONSIDER_NOTE
                # The reason was written after reading outside content.
                self.transcript.add_note(
                    f"{note}\n\n{data_block('second_look', neutralize(why))}"
                )
        return ReplyFlags(call, empty=not (text or calls), refuted=refuted)

    def _finish_reason(self) -> str | None:
        from ee.agent_runtime.policy import finish_reason

        loop = self.loop
        self._tool_schemas()
        fit = self.policy.fit(self.transcript, self._schema_tokens)
        self.info["trimmed_results"] = self.transcript.trimmed
        spent = loop.total_input_tokens + loop.total_output_tokens
        has_budget = loop.STOP_AT_TURN_BUDGET and loop.MAX_TURN_TOKENS
        return finish_reason(
            fit,
            reply_was_cut=self._reply_was_cut,
            turn_tokens_left=loop.MAX_TURN_TOKENS - spent if has_budget else None,
            input_tokens_left=(
                None
                if loop.max_input_tokens is None
                else loop.max_input_tokens - loop.total_input_tokens
            ),
            seconds_left=(
                None
                if loop.deadline_at is None
                else loop.deadline_at - time.monotonic()
            ),
            idle_steps=self._idle_steps if loop.run_kind == "judge" else None,
        )

    # ── Tool calls: called by ``AgentLoop._execute_step`` ──

    def find(self, name: str) -> Any | None:
        """A tool of this run by its exact name, offered or not."""
        if self.toolkit is None:
            return None
        tool = next((t for t in self.toolkit.all_tools if t.name == name), None)
        if tool is not None:
            # Called from the index: its schema comes with the next request.
            self.toolkit.offer(tool)
        return tool

    def cut_off(self, index) -> str | None:
        """What to answer when the reply ended inside this call, else None. Only the
        last one can be incomplete, and one without any arguments must not run on its
        defaults."""
        if index != self._calls[-1][0]:
            return None
        if self._reply_was_cut:
            error = CUT_CALL_ERROR
        elif not self.turn.reply_ended:
            # The stream closed in good order, and nobody said that this was all.
            error = BROKEN_CALL_ERROR
        else:
            return None
        arguments = self._calls[-1][1]["arguments"]
        try:
            _parse_any_arguments(arguments)
        except _MalformedToolArgumentsError:
            return error
        return None if arguments else error

    @staticmethod
    def effect(tool: Any) -> str:
        from ee.agent_runtime.tool_effects import effect_of

        return effect_of(tool)

    def on_page(self, tool: Any) -> bool:
        """Whether today's mode would offer the tool. It always adds the connectors."""
        return getattr(tool, "category", "") == "mcp_external" or (
            self.toolkit is not None and tool.name in self.toolkit.page_tool_names
        )

    def said_of_held_call(self, tool: Any, call: tuple[str, Any]) -> str:
        """What the question adds to the sentence of a held call in a v2 run."""
        said = ""
        if tool is not None and self.sends_text_out(tool) and not may_cost(tool, {}):
            # Our own evals, runs and builds are marked alike, and keep the text here.
            said = " (this sends its text out of the platform)"
        if started := self.started_before.get(call):
            said += (
                f" (this chat started exactly this before, at {started}, and it may have "
                "been made)"
            )
        return said

    async def name_memory(self, tool: Any, args: dict[str, Any]) -> dict[str, Any]:
        """The arguments of a call, and for a memory that this message asks for with a
        name of the user's own words.

        A model names it as it likes, and that is no reason to ask them. A name that a
        memory has already stays: that one would be replaced, or says the same.
        """
        from ee.agent_runtime.policy import is_asked_memory, memory_name

        if tool.name != "save_memory" or set(args) != {"key", "value"}:
            return args
        memory = args["key"], args["value"]
        if not is_asked_memory(self.turn.typed_text, *memory):
            return args
        name = memory_name(self.turn.typed_text, *memory)
        if name == args["key"] or await self._saved_memory(args["key"]) is not None:
            return args
        return {**args, "key": name}

    async def about_memory(self, tool: Any, args: dict[str, Any]) -> dict[str, Any]:
        """What the gate and its question need to know of a memory to be saved. It
        steers every later chat of the workspace, so its words must come from the user.

        ``free``: this message asks to remember it and says it, and nothing is replaced.
        That needs no yes, once in a turn. ``asked``: the user has asked for it, maybe in
        other words, so with their yes it is theirs. ``replaces``: what would go away.
        """
        from ee.agent_runtime.policy import (
            is_about_request,
            is_asked_memory,
            memory_name,
        )

        if tool is None or tool.name != "save_memory":
            return {}
        # Both are text: ``memory_write_refusal`` has let nothing else through.
        memory = args["key"], args["value"]
        said = set(args) == {"key", "value"} and is_asked_memory(
            self.turn.typed_text, *memory
        )
        saved = await self._saved_memory(args["key"])
        is_the_same = saved is not None and saved.get("value") == args["value"]
        replaces = None if is_the_same else saved
        free = (
            said
            and replaces is None
            # The look of ``name_memory`` may have failed, and this one not.
            and (is_the_same or memory_name(self.turn.typed_text, *memory) == memory[0])
            and self._free_memory in (None, memory)
        )
        self._free_memory = memory if free else self._free_memory
        # The request may stand one message back: "Under which name?"
        typed = self.turn.typed_chat[-2:]
        asked = said or any(is_about_request(text, *memory) for text in typed)
        return {"free": free, "asked": asked, "replaces": replaces}

    def is_as_shown(
        self, call_key: tuple[str, str], memory: dict[str, Any] | None
    ) -> bool:
        """Whether a yes is one to what this call would replace now. Somebody may have
        changed the saved text after the question, or saved the first one."""
        now = (memory or {}).get("replaces")
        # What cannot be read now is compared when it is written.
        return not now or now == self.turn.held_memories.get(call_key, {}).get(
            "replaces"
        )

    def note_who_asked(self, exec_info: dict[str, Any]) -> None:
        """Tells ``save_memory`` which text the user was shown as the one that goes away,
        and whether they have asked for this memory: ``recall`` has places for such a
        one. Without a yes to it only their own words count."""
        context, args = self.loop.tool_context, exec_info["args"]
        memory = args["key"], args["value"]
        held = self.turn.held_memories.get(exec_info.get("settled_call", ("", "")), {})
        shown = (held.get("replaces") or {}).get("value")
        context.replaced_memories = {
            **(context.replaced_memories or {}),
            memory: shown,
        }
        if exec_info["memory"].get("free") or held.get("asked"):
            context.asked_memories = (context.asked_memories or frozenset()) | {memory}

    @staticmethod
    def second_text(
        tool_name: str, args: dict[str, Any], step: list[dict[str, Any]]
    ) -> str | None:
        """Why a step does not save two texts under one name: both would run, and chance
        would decide which one stays."""
        for other in step:
            if (
                tool_name == other["tool_name"] == "save_memory"
                and not other["refused"]
                and other["args"]["key"] == args["key"]
                and other["args"]["value"] != args["value"]
            ):
                return ToolResult.error(
                    "Not saved: this step already saves another text under this name. "
                    "Put both into one text, or give this one another name."
                ).content
        return None

    async def _saved_memory(self, key: str) -> dict[str, Any] | None:
        """The memory of this name. An empty one when that cannot be found out."""
        context = self.loop.tool_context

        def read() -> dict[str, Any] | None:
            from ee.falcon_ai.models import FalconMemory
            from ee.falcon_ai.workspace_scope import scoped_workspace

            saved = FalconMemory.all_objects.filter(
                workspace=scoped_workspace(context), key=key, deleted=False
            )
            one = saved.values("value", "source").first()
            return one and {"value": one["value"], "asked": one["source"] == "user"}

        try:
            found: dict[str, Any] | None = await database_sync_to_async(read)()
            return found
        except Exception:
            logger.exception("falcon_memory_not_compared")
            return {}

    def change_waits(
        self, tool: Any, *, outside_content: bool, own_words: bool = False
    ) -> bool:
        """The rules a v2 run adds to ``_requires_turn_confirmation``.

        Every tool can be reached here, and many hand-written ones carry no mark of
        their own, so ``tool_effects`` says what each of them does.
        """
        from ee.agent_runtime.policy import NOT_HELD_AFTER_READING, says_it_changes

        if tool is None:
            return False
        effect, on_page = self.effect(tool), self.on_page(tool)
        if effect == "read":
            # The answer changes nothing, but planted text may have chosen the
            # question, to carry data of the workspace out. So it matters whether
            # there is any, and not ``outside_content``: web research on its own may
            # go on. A yes covers the text that was shown, not another one of the
            # same tool, and after a no the page is no reason to send one. Whoever types
            # the order to search the web needs no question.
            if tool.name in SEARCHES_OUT and orders_a_search(self.turn.typed_text):
                return False
            if on_page:
                return tool.name in self._not_agreed and self.sends_text_out(tool)
            return says_it_changes(tool) or (
                (self.turn.workspace_was_read or tool.name in self._asked_about)
                and self.sends_text_out(tool)
            )
        if effect == "delete" or not on_page:
            return True
        if effect == "access":
            # These have a gate of their own, which always asks.
            return False
        if tool.name in NOT_HELD_AFTER_READING:
            return tool.name in self._not_agreed
        if tool.name == "save_memory":
            return not own_words
        return outside_content

    def owes_an_answer(self) -> bool:
        """Whether the user only asked something and has read nothing yet. Said once: a
        model that has no more to say may ask for the change then."""
        turn = self.turn
        if (
            self._told_to_answer
            or turn.answer.calls
            or turn.full_content.strip()
            or not only_asks(turn.typed_text)
        ):
            return False
        self._told_to_answer = True
        return True

    @staticmethod
    def sends_text_out(tool: Any) -> bool:
        from ee.agent_runtime.policy import sends_text_out

        return sends_text_out(tool)

    @staticmethod
    def brings_outside_content(exec_info: dict[str, Any]) -> bool:
        """Our own tool descriptions are not outside content. A connector's are."""
        tool = exec_info["tool"]
        if tool.name == "tool_search" and tool.category != "mcp_external":
            return (exec_info.get("data") or {}).get("connector_tools") is not False
        return True

    def note_what_was_read(self, ran: list[dict[str, Any]]) -> None:
        from ee.agent_runtime.policy import reads_workspace

        if any(reads_workspace(exec_info["tool_name"]) for exec_info in ran):
            self.turn.workspace_was_read = True

    def missing_tool_text(self, name: str) -> str:
        if self.turn.tools_override is not None:
            return ToolResult.permission_denied(
                f"Tool '{name}' is not enabled for this run."
            ).content
        known = tool_registry.get(name) if self.loop.reads_only else None
        if known is not None and not reading_tools([known]):
            return ToolResult.permission_denied(ROLE_REFUSAL).content
        if name in getattr(self.toolkit, "not_in_plan", ()):
            return f"Tool '{name}' is not available on this organization's plan."
        near_names = getattr(self.toolkit, "near_names", None)
        near = near_names(name) if near_names else self.loop._find_similar_tools(name)
        hint = f" Did you mean: {', '.join(near)}?" if near else ""
        return f"There is no tool '{name}'.{hint}"

    @staticmethod
    def bounded_error(exec_info: dict[str, Any], text: str) -> str:
        """The start and the end of a connector's long error text. The clean-up that
        follows reads all of it, and no thread helps with that: a search lets nothing
        else run."""
        tool = exec_info["tool"]
        if (
            getattr(tool, "category", "") != "mcp_external"
            or len(text) <= MAX_CONNECTOR_ERROR_CHARS
        ):
            return text
        half = MAX_CONNECTOR_ERROR_CHARS // 2
        return f"{text[:half]}\n{text[-half:]}"

    @staticmethod
    def did_not_run(exec_info: dict[str, Any]) -> bool:
        """Whether a call came to no tool. What it is answered with is then ours."""
        return not exec_info.get("started") or any(
            exec_info.get(key) for key in _DID_NOT_RUN
        )

    @staticmethod
    def quoted(exec_info: dict[str, Any]) -> str:
        """The part of such an answer that repeats the call. The model may have it from
        a page or from a customer's record."""
        asked: str | None = exec_info.get("asks")
        if asked:
            return asked
        if exec_info.get("refused_access_change"):
            return _requested_change_preview(exec_info["tool"], exec_info["args"])
        if exec_info.get("refused_by_tool"):
            # It may repeat a value of the call.
            text: str = exec_info["refused"]
            return text
        name: str = exec_info["tool_name"]
        if exec_info["tool"] is None and not re.fullmatch(r"[\w.:-]{1,128}", name):
            return name
        return ""

    def answer(self, index, text: str, quoted: str = "") -> None:
        """Our own words as the result of a tool call that did not run.

        They stand outside the frame: the prompt tells the model not to act on what is
        inside one. Only ``quoted`` is framed, and everything if it is not found.
        """
        ours, theirs, rest = text.partition(quoted) if quoted else (text, "", "")
        if quoted and not theirs:
            ours, theirs = "", text
        framed = frame_tool_result(theirs) if theirs else ""
        self.transcript.answer(
            self._position(index), f"{neutralize(ours)}{framed}{neutralize(rest)}"
        )

    def note_apart(self, exec_info: dict[str, Any], text: str) -> tuple[str, str]:
        """What we add to the error of a tool that ran, and that error alone."""
        if text.startswith(DATABASE_LOST):
            return DATABASE_LOST, text.removeprefix(DATABASE_LOST).lstrip()
        if (
            "timed out after" in text
            and "outcome is unknown" not in text
            and self.effect(exec_info["tool"]) != "read"
        ):
            return UNKNOWN_OUTCOME_NOTE.strip(), text
        if exec_info["tool_name"] not in _LOOK_UPS:
            return "", text
        return ONE_LOOK_UP_FAILED if self._has_looked_up() else LOOK_UP_FAILED, text

    def _has_looked_up(self) -> bool:
        """Whether a look-up of this turn, or another one of this step, has answered."""
        before = {
            call["tool_name"]
            for call in self.turn.tool_log
            if call["status"] == "completed"
        }
        beside = {
            exec_info["tool_name"]
            for exec_info in self.step_calls
            if (task := exec_info.get("task")) is not None
            and task.done()
            and not task.cancelled()
            and task.exception() is None
            and not task.result()[1]
        }
        return not _LOOK_UPS.isdisjoint(before | beside)

    def _note_look(self, exec_info: dict[str, Any], text: str, is_error: bool) -> str:
        """What the model is told when it looks at something at work once more, and it is
        where it was. The third such look is the last one of the answer."""
        from ee.agent_runtime.policy import MAX_SAME_LOOKS

        tool = exec_info["tool"]
        if (
            is_error
            or self.loop.run_kind == "judge"
            or self.effect(tool) != "read"
            or tool is getattr(self._results, "read_tool", None)
        ):
            return ""
        data = exec_info.get("data")
        whole = text
        if data is not None and not _is_large(text, data):
            whole = json.dumps(data, ensure_ascii=False, default=str)
        looks = self.looks.note(self._call_key(exec_info), whole)
        self._waits = self._waits or looks > MAX_SAME_LOOKS
        return SAME_AS_BEFORE if looks > 1 else ""

    def keep_what_was_read(self) -> None:
        """Save what the next turns may need of the results of this one."""
        from ee.falcon_ai.toolkit.read_before import keep

        if self.loop.run_kind != "judge":
            keep(self.turn.tool_log, self._read)

    def _position(self, index) -> int:
        return next(n for n, (known, _) in enumerate(self._calls) if known == index)

    @property
    def _results(self) -> Any:
        """The store of this run. Its ``repeat_of`` and ``read_tool`` are optional."""
        assert self.toolkit is not None  # one of its tools has run
        return self.toolkit.results

    def _store(
        self, exec_info: dict[str, Any], text: str, is_error: bool
    ) -> asyncio.Future[Any]:
        """Keep a result, or find that the model has just read the same one: a future
        of (handle, None) or (None, the stored result). A Stop does not end it."""
        call = {
            "tool": exec_info["tool"],
            "args": exec_info["args"],
            "content": text,
            "data": None if is_error else exec_info.get("data"),
        }
        results = self._results

        def work():
            repeat_of = getattr(results, "repeat_of", None)
            known = repeat_of(**call) if repeat_of and not is_error else None
            if known and self.transcript.shows(known):
                return known, None
            return None, results.add(
                **call, is_error=is_error, max_chars=self._view_chars
            )

        storing: asyncio.Future[Any]
        if _is_large(text, call["data"]):
            storing = asyncio.ensure_future(asyncio.to_thread(work))
        else:
            storing = asyncio.get_running_loop().create_future()
            try:
                storing.set_result(work())
            except Exception as exc:  # noqa: BLE001 - given to whoever waits for the result
                storing.set_exception(exc)
        exec_info["storing"] = storing
        return storing

    async def answer_with_result(
        self, exec_info: dict[str, Any], text: str, is_error: bool, note: str = ""
    ) -> dict[str, Any]:
        """Give the model its view of a result and keep the rest; returns the facts.
        ``note`` is what we say to it, outside the frame like all of our own words."""
        tool = exec_info["tool"]
        position = self._position(exec_info["idx"])
        below = f"\n{note}" if note else ""
        same = self._note_look(exec_info, text, is_error)
        try:
            known, stored = await asyncio.shield(self._store(exec_info, text, is_error))
        except Exception:
            # The tool has run. Its result must not be lost over how it is shown.
            logger.exception("falcon_result_store_failed", tool=tool.name)
            shown = self.loop.context_manager.truncate_result(
                text, max_chars=self._view_chars
            )
            self.transcript.answer(position, frame_tool_result(shown) + below)
            return {}
        if known:
            self.transcript.answer(
                position, f"Same as {known}, read again just now.{same}", same_as=known
            )
            return {}
        # A part read with ``read_result`` shows a result, it is not that result.
        is_reading = tool is getattr(self._results, "read_tool", None)
        is_ours = is_error and _OUR_TIMEOUT.fullmatch(text)
        self.transcript.answer(
            position,
            (text if is_ours else frame_tool_result(stored.view)) + below + same,
            receipt=frame_tool_result(stored.receipt) + below,
            handle=None if is_reading else stored.handle,
        )
        if tool.name != "tool_search":
            from ee.falcon_ai.toolkit.read_before import Read

            self._read[exec_info["call_id"]] = Read(stored.handle, stored.view)
        facts: dict[str, Any] = stored.facts
        return facts


def _read_check(answer_check: Any, verdict: str, text: str) -> tuple[bool, str]:
    """Whether the reply to a second look gives another verdict, and its reasons.

    When two verdicts are the same only the judge's own check can tell. One that
    does not compare them leaves the first verdict as it is.
    """
    compare = getattr(answer_check, "another_verdict", None)
    reasons = compare(verdict, text) if compare is not None else None
    return reasons is not None, (reasons or "")[:MAX_CHECK_REASON_CHARS]
