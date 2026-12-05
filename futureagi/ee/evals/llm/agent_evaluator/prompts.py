"""
Prompt scaffolding strings for AgentEvaluator.

Kept here (rather than inline in evaluator.py) so the eval-runtime logic stays
focused on flow control while the prompt copy stays editable as plain strings.
Nothing in this module is mutated — every value is a constant.

Three groups:
  1. Context Reference block — one short paragraph per loaded root, explaining
     what kind of data the agent is looking at.
  2. Tool action menu + per-root traversal recipes — explain how to use the
     `explore_trace` tool and which actions are recommended for each shape.
  3. Flag → kwarg / root mapping dicts — translate the public
     ``data_injection`` flag names (snake_case + camelCase) to internal kwargs.
"""

from __future__ import annotations

# Context Reference — one short paragraph per loaded root, prepended to the
# agent's system prompt so it knows what shape its data is in.
CONTEXT_REF_BY_ROOT: dict[str, str] = {
    "trace": (
        "- **Trace**: A complete execution flow with multiple spans "
        "(operations) in a parent-child hierarchy. Use to evaluate a "
        "single end-to-end agent execution — what tools fired, what "
        "the LLM produced, where errors occurred, and total latency.\n"
    ),
    "span": (
        "- **Span**: A single operation within a trace — LLM call, "
        "tool execution, retrieval, agent step, guardrail check, etc. "
        "Each span carries input, output, status, status_message, "
        "latency, model, token usage, and span_attributes. **This is "
        "where actual conversational content (user messages, agent "
        "responses, tool I/O) lives.**\n"
    ),
    "session": (
        "- **Session**: A multi-turn interaction containing multiple "
        "traces (each trace = one agent turn or invocation). Use to "
        "evaluate consistency, goal completion, conversation "
        "coherence, repeated tool-call patterns, and agent behavior "
        "across multiple user-agent exchanges.\n"
    ),
    "call": (
        "- **Call**: One voice or chat conversation with an agent: its "
        "status, duration, ended_reason, call_summary and other call "
        "metadata. Use to evaluate how the agent handled the call. The "
        "conversation itself is under `transcript` when `keys` lists "
        "it; when it does not, the conversation reached you through "
        "the eval's inputs in the task above.\n"
    ),
    "row": (
        "- **Row**: A dataset row with columns containing the data "
        "to evaluate. Use when judging an output against structured "
        "inputs from a dataset.\n"
    ),
}


# Added to the Call reference when the loaded call carries a `harness` block: a simulated call run in a test
# environment, with what the scenario asked for and what the agent actually did. Built only from the call's
# records; the environment's own grading of the call is never part of it.
HARNESS_CALL_REF: str = (
    "- **Call `harness`**: this call was a simulated test conversation. The "
    "eval's own criteria above decide the verdict; use `harness` as evidence "
    "only where those criteria concern what the agent did or achieved, never "
    "to add requirements they do not state. The call's `transcript` holds the "
    "conversation in order (each turn's `speaker`, `text` and, when known, "
    "`at` in seconds into the call). A turn whose `speaker` is `task` is "
    "the task that started a call no person began: the agent's input, not "
    "a customer. A key ending in `_not_shown`, on the call or inside "
    "`harness`, counts entries cut for length: that list is partial, so say "
    "so rather than assume what was cut; a cut transcript marks where its "
    "gap is with a turn whose `speaker` is `omitted`. A text with "
    "`... [N chars] ...` inside it was cut in the middle: its start and its "
    "end are shown and N is its full length. A cut turn's full text is in "
    "the eval's conversation input, when one is mapped; any other cut text "
    "is shown only in part. `harness` holds:\n"
    "  - `scenario`: the test case. `situation` is what the simulated "
    "customer wanted, `persona` is who they were, `expected_outcome` is "
    "what a correct agent does in this case, `channel` is voice or chat.\n"
    "  - `sub_goals`: the names of the things this test case checks, read "
    "together with `expected_outcome`. They are not results and say nothing "
    "about whether the agent met them.\n"
    "  - `tool_calls`: the agent's recorded tool calls in order. Each has "
    "`name`, `arguments`, `result`, `ok` / `error` / `refused` for how it "
    "ended, and `at` on the transcript's clock. An action the agent claims "
    "whose recorded call was refused did not happen; for one that failed or "
    "timed out, check `world.changes` and `world.state_changes` first, since "
    "a call can fail after it wrote. A claimed "
    "action with no matching call counts as not done only when the list is "
    "complete: not when `tool_calls_not_shown` is present, and not for an "
    "agent that also acts outside its tools (a browser or its own code). "
    "If `tool_calls` is absent, the agent's actions were not recorded, so "
    "absence proves nothing. A `fault` value inside a result is a failure "
    "the test set up on purpose.\n"
    "  - `world`: the test system's records. `start` is data before the "
    "call; `changes` are records added, edited or removed during it; "
    "`state_changes` sums up each party's actions (`attempted`, `read`, "
    "`committed` = took effect, `faulted`, `refused`, `no_change` = nothing "
    "was changed); `world_actor_actions` is what other people in the test "
    "did.\n"
    "  - `workers`: present when several agents worked on the call (a "
    "coordinator handing work to others); shows which agent did what.\n"
)


# Explicit-path addition for a call with a `harness` block.
HARNESS_CALL_PATH: str = (
    '  Harness path (root="call"): `get` query="harness.scenario" → '
    '`get` query="harness.sub_goals" → `get` query="transcript" → '
    '`get` query="harness.tool_calls" and query="harness.world" → '
    "`search` for an order id, amount or name the agent mentioned. One "
    "`get` returns a limited amount of text: when a read is cut, follow the "
    "reads its end suggests (a list in slices such as "
    'query="transcript[20:40]", an object one key at a time, a long text by '
    "character ranges) so every part, the end of the call included, is "
    "read. Before a verdict that depends on what a tool call did, read every "
    "part the hint names, not only the first or a few of them.\n"
)


# Roots whose content lives in spans the tool fetches on demand.
_SPAN_ROOTS = frozenset({"trace", "session", "span"})


SPAN_TOOL_HEADER: str = (
    "\n## How to Use the `explore_trace` Tool\n"
    'eval_id="{eval_id}". The tool reads the '
    "context loaded above AND fetches full span content from the "
    "database on demand. The summaries below carry only counts "
    "and metadata; for actual conversation content (user "
    "messages, agent replies, tool I/O) you MUST call "
    "`span_detail` on the relevant span_id. Metadata alone is "
    "rarely sufficient to judge quality.\n\n"
)
CONTEXT_TOOL_HEADER: str = (
    "\n## How to Use the `explore_trace` Tool\n"
    'eval_id="{eval_id}". The tool reads the context loaded above. '
    "Pass the `root` named below on every call, start with `keys`, then "
    "`get` the fields the criteria depend on.\n\n"
)


def explore_tool_header_template(roots: set[str] | frozenset[str]) -> str:
    """Which explicit-flag tool header applies: span-shaped roots need `span_detail`; a call or row is read with
    `get`."""
    return SPAN_TOOL_HEADER if roots & _SPAN_ROOTS else CONTEXT_TOOL_HEADER


def explore_tool_header(eval_id: str, roots: set[str] | frozenset[str]) -> str:
    return explore_tool_header_template(roots).format(eval_id=eval_id)


def _has_harness(data: object) -> bool:
    return (
        isinstance(data, dict)
        and isinstance(data.get("harness"), dict)
        and bool(data["harness"])
    )


def context_reference(root: str, data: object) -> str:
    """The Context Reference paragraph for one loaded root, plus the harness paragraph for a harness call."""
    text = CONTEXT_REF_BY_ROOT[root]
    if root == "call" and _has_harness(data):
        text += HARNESS_CALL_REF
    return text


def traversal(root: str, data: object) -> str:
    """The traversal recipe for one loaded root, plus the harness path for a harness call."""
    text = TRAVERSAL_BY_ROOT[root]
    if root == "call" and _has_harness(data):
        text += HARNESS_CALL_PATH
    return text


def explicit_path(root: str, data: object) -> str:
    """The explicit-flag quick path for one loaded root, plus the harness path for a harness call."""
    text = EXPLICIT_PATH_BY_ROOT[root]
    if root == "call" and _has_harness(data):
        text += HARNESS_CALL_PATH
    return text


# Action menu for the `explore_trace` tool. Same regardless of loaded root.
EXPLORE_TRACE_ACTIONS_MENU: str = (
    "**Use the `explore_trace` tool to read content.** "
    "The summaries above are metadata only; for real "
    "conversation content you MUST call `span_detail` on "
    "the relevant span_id.\n"
    "\n"
    "**Actions:**\n"
    "- `keys` — top-level fields\n"
    '- `get` query="path.to.field" — read a specific value\n'
    '- `search` query="text" — substring search\n'
    "- `summary` — counts, errors, latencies\n"
    '- `list_trace_spans` query="<trace_id>" — span metadata (no input/output)\n'
    '- `span_detail` query="<span_id>" — FULL span: input, output, span_attributes\n'
    "- `errors` / `slow_spans` / `span_tree` — trace-level only\n"
    "\n"
    "**Recommended traversal:**\n"
)


# Action menu when only a call and/or a row is loaded: both are read whole, so there are no spans to drill into.
CONTEXT_ACTIONS_MENU: str = (
    "**Use the `explore_trace` tool to read the loaded context.** Pass the "
    "`root` named above on every call.\n"
    "\n"
    "**Actions:**\n"
    "- `keys`: top-level fields\n"
    '- `get` query="path.to.field": read a specific value\n'
    '- `search` query="text": substring search\n'
    "\n"
    "**Recommended traversal:**\n"
)


def explore_actions_menu(roots: set[str] | frozenset[str]) -> str:
    """The action menu for the auto-context branch: the span menu only when a span-shaped root is loaded."""
    return EXPLORE_TRACE_ACTIONS_MENU if roots & _SPAN_ROOTS else CONTEXT_ACTIONS_MENU


# Closing instruction of the scaffolding. The span version stays the default when the loaded roots are unknown.
SPAN_EXPLORATION_MANDATE: str = (
    "\n## Exploration Mandate\n"
    "Drill before judging. Metadata alone (counts, IDs, "
    "latencies) never grounds a verdict when the criteria "
    "require judging actual content. For each ID that carries "
    "content the criteria depend on, call `span_detail` "
    "(or `get` for span / call / row shapes) to read the real "
    "input, output, and span_attributes, then judge from "
    "what you observed and quote it in the explanation. "
    "If a single `span_detail` fails, try the next ID; do "
    "not abandon the drill on one miss.\n"
)
CONTEXT_EXPLORATION_MANDATE: str = (
    "\n## Exploration Mandate\n"
    "Read before judging. `keys` only lists field names: `get` "
    "each field the criteria depend on and judge from what you "
    "read, quoting it in the explanation.\n"
)


def exploration_mandate(roots: set[str] | frozenset[str] | None) -> str:
    """The span mandate unless the loaded roots are known and none is span-shaped."""
    if roots is None or roots & _SPAN_ROOTS:
        return SPAN_EXPLORATION_MANDATE
    return CONTEXT_EXPLORATION_MANDATE


# Per-root traversal recipe. Appended after the action menu, one per loaded root.
TRAVERSAL_BY_ROOT: dict[str, str] = {
    "trace": (
        "- Trace: your loaded context already includes a "
        "`spans` list with each span's `id`, `name`, "
        "`observation_type`, and `status`. Call `span_detail` "
        'query="<id>" directly on every span whose '
        "input/output you need to read. Do NOT skip drilling "
        "just because the per-span metadata looks small.\n"
    ),
    "session": (
        "- Session: your loaded context already includes "
        "`traces[N].spans[M]` with concrete span IDs. For each "
        "trace you care about, iterate its `spans` list and "
        'call `span_detail` query="<id>" to read the actual '
        "user messages and agent responses. Drill into "
        "multiple traces if judging multi-turn behavior. "
        "NEVER conclude content is missing without calling "
        "`span_detail` on the span IDs already provided.\n"
    ),
    "span": (
        '- Span: `keys` → `get` query="input" or "output" → '
        "`search` for specific text patterns.\n"
    ),
    "call": (
        '- Call: `keys` → `get` query="call_summary" / '
        '"ended_reason" (and "transcript" when `keys` lists it) '
        "→ `search` for specific phrases.\n"
    ),
    "row": ('- Row: `keys` → `get` query="<column_name>" → `search`\n'),
}


# Per-root quick path used in the explicit-flag branch (concise version,
# distinct from TRAVERSAL_BY_ROOT which is the verbose recipe).
EXPLICIT_PATH_BY_ROOT: dict[str, str] = {
    "span": (
        '  Path: `keys` → `get` query="input" / '
        '"output" / "span_attributes" → `search` for '
        "specific phrases. Span input/output is right here, "
        "no further drill needed.\n"
    ),
    "call": (
        '  Path: `keys` → `get` query="call_summary" / '
        '"ended_reason" (and "transcript" when `keys` lists it) '
        "→ `search` for specific phrases. Without a `transcript` "
        "key, the conversation is in the eval's inputs above.\n"
    ),
    "row": (
        '  Path: `keys` → `get` query="<column_name>" → '
        "`search` for specific text. Dataset row columns "
        "are at the top level of the loaded context.\n"
    ),
}


# Large-data fallback message (when a full_row blob is loaded into the
# explore_trace store because it's too big to inline in the prompt).
# Caller formats with .format(eval_id=...).
LARGE_DATA_EXPLORATION_TEMPLATE: str = (
    "## Data Available for Exploration\n"
    "The data is available via the `explore_trace` tool.\n"
    'Use `eval_id: "{eval_id}"` with these actions:\n'
    "- `summary` — get a high-level overview\n"
    "- `errors` — find error spans\n"
    "- `slow_spans` — find performance bottlenecks\n"
    "- `search` — search for specific patterns\n"
    "- `span_detail` — zoom into a specific span\n"
    "- `span_tree` — see the execution hierarchy\n"
    "Start with `summary` to understand the data, then drill down as needed.\n\n"
)


# Explicit data_injection flag → eval-kwarg mapping. Both snake_case and
# camelCase keys are accepted so payloads from either FE surface resolve.
EXPLICIT_FLAG_TO_KWARG: dict[str, str] = {
    "span_context": "span_context",
    "spanContext": "span_context",
    "trace_context": "trace_context",
    "traceContext": "trace_context",
    "session_context": "session_context",
    "sessionContext": "session_context",
    "call_context": "call_context",
    "callContext": "call_context",
    "dataset_row": "row_context",
    "datasetRow": "row_context",
    "full_row": "row_context",
    "fullRow": "row_context",
}


# Explicit data_injection flag → context root name.
EXPLICIT_FLAG_TO_ROOT: dict[str, str] = {
    "span_context": "span",
    "spanContext": "span",
    "trace_context": "trace",
    "traceContext": "trace",
    "session_context": "session",
    "sessionContext": "session",
    "call_context": "call",
    "callContext": "call",
    "dataset_row": "row",
    "datasetRow": "row",
    "full_row": "row",
    "fullRow": "row",
}
