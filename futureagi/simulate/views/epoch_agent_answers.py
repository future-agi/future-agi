"""What an agent reads of Epochs, evidence imports and Debug failures.

An agent calls the same views as the web app, through MCP or as the in-app agent. The web
app draws every field; an agent pays for each one, and MCP cuts an answer at 64 KB. So an
agent gets the same facts without the ones only a page draws. Nothing here is served to
the web app, the CLI or the SDKs."""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from mcp_server.response_limits import MAX_RESPONSE_BYTES
from simulate.selectors.agent_fix_outside import both_ends

# The conversations of one import, in bytes, shared by its cases: enough to tell the cases
# apart. Every case stays listed, since only a listed case can be added to the suite.
CONVERSATIONS_BYTES = 20_000
TURN_CHARS = 600
LINE_CHARS = 1_900
# A coding agent's brief, in bytes. Its targets are all listed; its failures share what the
# rest leaves, and one with less than FAILURE_BYTES would not say how the call ended.
BRIEF_BYTES = 48_000
BRIEF_FILES_BYTES = 12_000
FAILURE_BYTES = 1_200
REASON_CHARS = 400
# An import can hold thousands of cases. The ones to act on come first, so what is left out
# is what was dealt with; above CASES_BYTES each is only its SHORT_CASE.
CASES_BYTES = 48_000
SHORT_CASE = ("id", "status", "reason", "source_id", "name", "scenario_name")
CASE_ORDER = ("drafted", "duplicate", "blocked", "pending", "queued", "unavailable")
# The calls that failed one way read alike; the way itself lists every one of them.
FINDINGS_PER_CLUSTER = 3
EXCERPTS_PER_FINDING = 2
EXCERPT_CHARS = 400
FINDINGS_BYTES = 30_000
# The goals, ways and one-offs of a diagnosis. A run of hundreds of calls names each call
# under its goal and again under its way: above DIAGNOSIS_BYTES a list shows only the
# first of its calls, as many as the largest of CALLS_SHOWN that fits.
DIAGNOSIS_BYTES = 26_000
CALLS_SHOWN = (20, 5, 2)

Row = dict[str, Any]


def from_agent(request: Any) -> bool:
    """Whether the call came through MCP or from the in-app agent."""
    return getattr(request, "mcp_response", False) is True


def fits_an_answer(text: bytes) -> bool:
    """Whether MCP returns ``text`` whole."""
    shown = json.dumps(text.decode(errors="replace"), ensure_ascii=False)
    return len(shown.encode()) <= MAX_RESPONSE_BYTES


def epoch_page(page: Mapping[str, Any]) -> Row:
    """A page of Epochs, one short row each: get_epoch has the rest."""
    return {
        key: page[key]
        for key in ("count", "next", "previous", "total_pages", "current_page")
    } | {"results": [_epoch_row(one) for one in page["results"]]}


def _epoch_row(epoch: Mapping[str, Any]) -> Row:
    report, request = epoch["report"] or {}, epoch["request"]
    winner_id = report.get("winner_candidate_id")
    winner: Mapping[str, Any] = next(
        (one for one in epoch["candidates"] if str(one["id"]) == str(winner_id)), {}
    )
    return {
        "id": epoch["id"],
        "number": epoch["number"],
        "mode": epoch["mode"],
        "state": epoch["state"],
        "step": epoch["step"],
        "environment_id": epoch["environment_id"],
        "environment_name": epoch["environment"]["name"],
        "agent_name": epoch["agent"]["name"],
        "source_run_id": epoch["source_run_id"],
        "source_run_number": epoch["source_run_number"],
        "issue": epoch["issue"],
        "target_count": len(request["target_scenario_keys"]),
        "candidate_count": len(epoch["candidates"]),
        "winner_candidate_id": winner_id,
        "pull_request_url": winner.get("pull_request_url") or None,
        "failure": epoch["failure"],
        "budget_credits": request["budget_credits"],
        "spent_credits": epoch["spent_credits"],
        "retryable": epoch["retryable"],
        "continuable": epoch["continuable"],
        "closed_as": epoch["closed_as"],
        "created_at": epoch["created_at"],
        "finished_at": epoch["finished_at"],
    }


def _size(value: Any) -> int:
    return len(json.dumps(value, default=str, ensure_ascii=False).encode())


def _that_fit(rows: Sequence[Any], room: int) -> list[Any]:
    """The first of ``rows`` that fit in ``room`` bytes together."""
    kept = []
    for row in rows:
        room -= _size(row) + 2
        if room < 0:
            break
        kept.append(row)
    return kept


def coding_agent_brief(brief: Mapping[str, Any]) -> Row:
    """The brief with each conversation as its lines (MCP keeps only the start of one text
    over 2,000 characters), cut to fit an answer: the failures and files left out are
    counted."""
    files = _that_fit(brief["files"], BRIEF_FILES_BYTES)
    failures = brief["failures"]
    shown: Row = {
        **brief,
        "files": files,
        "files_left_out": len(brief["files"]) - len(files),
        "failures": [],
        "failures_left_out": 0,
    }
    room = max(FAILURE_BYTES, BRIEF_BYTES - _size(shown))
    kept = failures[: room // FAILURE_BYTES]
    shown["failures"] = [_failure(one, room // len(kept)) for one in kept]
    shown["failures_left_out"] = len(failures) - len(kept)
    return shown


def _failure(failure: Mapping[str, Any], room: int) -> Row:
    """A failure in about ``room`` bytes, its conversation cut in the middle."""
    row = {
        **failure,
        "reasons": {
            goal: both_ends(reason, REASON_CHARS)
            for goal, reason in failure["reasons"].items()
        },
        "transcript": [],
    }
    room = max(FAILURE_BYTES // 2, room - _size(row))
    text = failure["transcript"]
    lines = _lines(text)
    # A character can take several bytes, so the cut is by the size it comes to.
    while (size := _size(lines)) > room and len(text) > 100:
        text = both_ends(text, min(len(text) - 1, len(text) * room // size))
        lines = _lines(text)
    return {**row, "transcript": lines}


def _lines(text: str) -> list[str]:
    return [both_ends(line, LINE_CHARS) for line in text.split("\n")]


def evidence_import(shown: Mapping[str, Any]) -> Row:
    """An evidence import, its texts redacted before they got here (import_bundle). While
    its cases are being drafted it is read again and again, so it has no conversations."""
    cases = sorted(
        shown["cases"],
        key=lambda case: (
            CASE_ORDER.index(case["status"])
            if case["status"] in CASE_ORDER
            else len(CASE_ORDER)
        ),
    )
    room = 0 if shown["drafting"] else CONVERSATIONS_BYTES // max(1, len(cases))
    rows = [_case(case, room) for case in cases]
    if _size(rows) > CASES_BYTES:
        rows = [{key: row[key] for key in SHORT_CASE if row[key]} for row in rows]
        rows = _that_fit(rows, CASES_BYTES)
    redaction = shown["redaction"]
    return {
        **shown,
        "case_count": len(cases),
        "cases_left_out": len(cases) - len(rows),
        "cases_by_status": dict(Counter(case["status"] for case in cases)),
        "cases": rows,
        "redaction": {key: redaction[key] for key in ("method", "reason", "total")},
    }


def _case(case: Mapping[str, Any], room: int) -> Row:
    parts = ("transcript", "tool_calls", "labels", "expected_outcome")
    row = {
        key: case[key]
        for key in (
            "id",
            "status",
            "reason",
            "source_id",
            "name",
            "scenario_key",
            "scenario_name",
            "new_checks",
            "duplicate_of",
            "changed_since_import",
            "source_available",
            "started_at",
        )
    }
    row["missing"] = [part for part in parts if case[part]["status"] == "missing"]
    turns = [
        {"role": turn["role"], "text": both_ends(turn["text"], TURN_CHARS)}
        for turn in case["transcript"]["turns"]
    ]
    calls = [
        {
            key: both_ends(call[key], TURN_CHARS)
            if isinstance(call[key], str)
            else True
            for key in ("name", "input", "output", "error", "failed")
            if call[key]
        }
        for call in case["tool_calls"]["calls"]
    ]
    # What was said tells a case better than what was called.
    said, turns_left_out = _first_and_last(turns, room * 2 // 3 if calls else room)
    called, calls_left_out = _first_and_last(calls, max(0, room - _bytes(said)))
    row["transcript"] = {
        "status": case["transcript"]["status"],
        "reason": case["transcript"]["reason"],
        "turns": said,
        "turns_left_out": turns_left_out,
    }
    if calls:
        row["tool_calls"] = {
            "status": case["tool_calls"]["status"],
            "calls": called,
            "calls_left_out": calls_left_out,
        }
    if room and case["labels"]["labels"]:
        row["labels"] = [
            {
                "name": label["name"],
                "value": both_ends(label["value"], TURN_CHARS)
                if isinstance(label["value"], str)
                else label["value"],
                "notes": both_ends(label["notes"], TURN_CHARS),
            }
            for label in case["labels"]["labels"]
        ]
    if room and case["expected_outcome"]["text"]:
        row["expected_outcome"] = both_ends(
            case["expected_outcome"]["text"], TURN_CHARS
        )
    return row


def _bytes(rows: Sequence[Mapping[str, Any]]) -> int:
    return sum(
        len(key) + len(str(value).encode()) + 6
        for row in rows
        for key, value in row.items()
    )


def _first_and_last(rows: list[Row], room: int) -> tuple[list[Row], int]:
    """The rows that fit in ``room`` bytes, a quarter of it for the first ones and the
    rest for the last ones, and how many were left out. With any room, never none."""
    if not room:
        return [], len(rows)
    if _bytes(rows) <= room:
        return rows, 0
    head: list[Row] = []
    left = room // 4
    for row in rows:
        left -= _bytes([row])
        if left < 0:
            break
        head.append(row)
    tail: list[Row] = []
    left = room - _bytes(head)
    for row in reversed(rows[len(head) :]):
        left -= _bytes([row])
        if left < 0 and tail:
            break
        tail.append(row)
    kept = head + tail[::-1]
    return kept, len(rows) - len(kept)


def debug_failures(state: Mapping[str, Any]) -> Row:
    """A run's diagnosis: every goal and way it broke, and a few findings of each cluster
    as examples, with the end of what each one quotes. The first of every cluster comes
    before a second of any, so what does not fit is one more of the same. Of a large run,
    a list of calls holds the first ones and its count is beside it."""
    seen: Counter[str] = Counter()
    ranked: list[tuple[int, int, Row]] = []
    for position, finding in enumerate(state["findings"]):
        cluster = finding["cluster"]
        rank = 0
        if cluster is not None:
            rank = seen[cluster["id"]]
            seen[cluster["id"]] += 1
            if rank >= FINDINGS_PER_CLUSTER:
                continue
        row = {
            **{key: value for key, value in finding.items() if key != "cluster"},
            "cluster_id": cluster["id"] if cluster else None,
            "evidence": [
                {
                    "call_execution_id": one["call_execution_id"],
                    "excerpt": both_ends(one["excerpt"], EXCERPT_CHARS),
                }
                for one in finding["evidence"][:EXCERPTS_PER_FINDING]
            ],
        }
        ranked.append((rank, position, row))
    kept: list[tuple[int, Row]] = []
    room = FINDINGS_BYTES
    for _, position, row in sorted(ranked, key=lambda one: one[:2]):
        room -= _size(row)
        if room < 0:
            break
        kept.append((position, row))
    return {
        **_diagnosis(state),
        "findings": [row for _, row in sorted(kept, key=lambda one: one[0])],
        "finding_count": len(state["findings"]),
    }


def _diagnosis(state: Mapping[str, Any]) -> Row:
    """What broke, without the findings, in about DIAGNOSIS_BYTES: every goal and way
    stays, then the one-offs that fit."""
    whole = {key: value for key, value in state.items() if key != "findings"}
    shown = whole
    for most in CALLS_SHOWN:
        if _size(shown) <= DIAGNOSIS_BYTES:
            return shown
        shown = _fewer_calls(whole, most)
    for name in ("eval_disagreements", "one_offs"):
        over = _size(shown) - DIAGNOSIS_BYTES
        rows = shown.get(name) or []
        if over > 0 and rows:
            shown[name] = _that_fit(rows, max(0, _size(rows) - over))
            shown[f"{name}_left_out"] = len(rows) - len(shown[name])
    return shown


def _fewer_calls(value: Any, most: int) -> Any:
    """``value`` with at most ``most`` ids in each list of calls, and how many there are
    beside a list that was cut (``call_count`` for ``call_ids``)."""
    if isinstance(value, list):
        return [_fewer_calls(one, most) for one in value]
    if not isinstance(value, Mapping):
        return value
    shown: Row = {}
    for key, one in value.items():
        if key.endswith("call_ids") and isinstance(one, list) and len(one) > most:
            shown[key] = one[:most]
            shown[f"{key.removesuffix('_ids')}_count"] = len(one)
        else:
            shown[key] = _fewer_calls(one, most)
    return shown
