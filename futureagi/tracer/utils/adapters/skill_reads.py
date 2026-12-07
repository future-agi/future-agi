"""Unverified skill reads: a host tool call that read a file under a skill.

A Read, Skill or loadSkill tool call on ``skills/<name>/`` is reported by the
host, not verified, so it is marked with three flat strings and nothing else:

* ``fi.external.skill_read.evidence``: always ``agent_read_unverified``;
* ``fi.external.skill_read.name``: the skill's name, never the path;
* ``fi.external.skill_read.tool``: the tool that was called.

The marker never writes a ``fi.skill.*``, ``fi.skills.*`` or ``fi.context.*``
key and never names a span ``skill.load``. A verified load is a ``skill.load``
span with a catalogued version, so no reader of verified loads counts an
unverified read. A span already named ``skill.load`` is never marked.

No Django import: adapters run on every ingested span.
"""

from __future__ import annotations

import json
import re
from typing import Any

UNVERIFIED_EVIDENCE = "agent_read_unverified"
MARKER_PREFIX = "fi.external.skill_read."
EVIDENCE_KEY = "fi.external.skill_read.evidence"
NAME_KEY = "fi.external.skill_read.name"
TOOL_KEY = "fi.external.skill_read.tool"

# The Hub's skill-name grammar and length (NAME_RE and MAX_NAME in the skills
# Hub limits module), copied because that module reads Django settings at
# import. A test keeps the two equal.
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
MAX_SKILL_NAME = 64
MAX_ARGUMENTS_BYTES = 65536
MAX_PATH_BYTES = 4096

READ_TOOL = "Read"
SKILL_TOOLS = frozenset({"Skill", "loadSkill"})
_PATH_ARGUMENTS = ("file_path", "path")
_NAME_ARGUMENTS = ("skill", "name")
_SEPARATOR_RE = re.compile(r"[/\\]")
_LOAD_SPAN_NAME = "skill.load"
_MARKABLE_LEVELS = frozenset({"DEBUG", "DEFAULT", "WARNING"})


def _within(value: Any, limit: int) -> bool:
    """True for a non-empty string of at most ``limit`` UTF-8 bytes, no NUL."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def _skill_name(value: str) -> str | None:
    """``value`` when it is a Hub-style skill name, else None.

    The name must also hold a letter, so an all-digit value such as a phone
    number is never kept, and must not be a JSON literal (``true``, ``null``,
    ``1e5``), which stored span attributes would decode to another type.
    """
    if (
        len(value) > MAX_SKILL_NAME
        or not _SKILL_NAME_RE.fullmatch(value)
        or not any("a" <= char <= "z" for char in value)
    ):
        return None
    try:
        json.loads(value)
    except ValueError:
        return value
    return None


def skill_name_from_path(path: Any) -> str | None:
    """The skill name in a path under ``skills/<name>/``, or None.

    ``/`` and ``\\`` both separate segments. Empty and ``.`` segments are
    dropped, and any ``..`` segment rejects the whole path. The name is the
    segment after the last ``skills`` segment that is followed by a name and at
    least one more segment, so ``skills/<name>/`` alone, with no file, is not a
    read.
    """
    if not _within(path, MAX_PATH_BYTES):
        return None
    segments = [part for part in _SEPARATOR_RE.split(path) if part not in {"", "."}]
    if ".." in segments:
        return None
    for index in range(len(segments) - 3, -1, -1):
        if segments[index] == "skills":
            return _skill_name(segments[index + 1])
    return None


def _arguments(value: Any) -> dict | None:
    """Tool arguments as a dict: a dict as sent, or a bounded JSON object."""
    if isinstance(value, dict):
        return value
    if not _within(value, MAX_ARGUMENTS_BYTES):
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _first_string(arguments: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = arguments.get(key)
        if isinstance(value, str):
            return value
    return None


def unverified_skill_read(tool: Any, arguments: Any) -> dict[str, str]:
    """The unverified skill-read marker for one tool call, or ``{}``.

    Read takes the first string of ``file_path`` and ``path``, which must be a
    path under ``skills/<name>/``. Skill and loadSkill take the first string of
    ``skill`` and ``name``: a path when it holds a separator, else a bare name.
    Tool names match exactly; every other tool is ignored.
    """
    if not isinstance(tool, str) or (tool != READ_TOOL and tool not in SKILL_TOOLS):
        return {}
    parsed = _arguments(arguments)
    if parsed is None:
        return {}
    if tool == READ_TOOL:
        name = skill_name_from_path(_first_string(parsed, _PATH_ARGUMENTS))
    else:
        value = _first_string(parsed, _NAME_ARGUMENTS)
        if value is None:
            name = None
        elif _SEPARATOR_RE.search(value):
            name = skill_name_from_path(value)
        else:
            name = _skill_name(value)
    if name is None:
        return {}
    return {EVIDENCE_KEY: UNVERIFIED_EVIDENCE, NAME_KEY: name, TOOL_KEY: tool}


def _markable_status(status: Any) -> bool:
    """True for an unset or OK span status; ERROR or an unknown value is not."""
    if status is None:
        return True
    if not isinstance(status, str):
        return False
    return status.upper().removeprefix("STATUS_CODE_") in {"", "UNSET", "OK"}


def _has_output(value: Any) -> bool:
    """False when the output is missing or JSON ``null``."""
    if value is None:
        return False
    return not (isinstance(value, str) and value.strip(" \t\n\r") == "null")


def langfuse_skill_read(
    attributes: dict[str, Any], *, span_name: Any, status: Any
) -> dict[str, str]:
    """The marker for a Langfuse tool observation, or ``{}``.

    Reads raw ``langfuse.*`` values, so call it before the adapter strips them.
    The observation must be a ``tool`` whose span name is Read, Skill or
    loadSkill, must not be at ERROR level or have ERROR status, and must have
    output that is not null, as Langfuse requires before it counts a skill
    load. The tool arguments are the observation's input.
    """
    if span_name == _LOAD_SPAN_NAME or not _markable_status(status):
        return {}
    observation_type = attributes.get("langfuse.observation.type")
    if not isinstance(observation_type, str) or observation_type.lower() != "tool":
        return {}
    level = attributes.get("langfuse.observation.level") or "DEFAULT"
    if not isinstance(level, str) or level.upper() not in _MARKABLE_LEVELS:
        return {}
    if not _has_output(attributes.get("langfuse.observation.output")):
        return {}
    return unverified_skill_read(
        span_name, attributes.get("langfuse.observation.input")
    )


def otel_genai_skill_read(
    attributes: dict[str, Any], *, span_name: Any, status: Any
) -> dict[str, str]:
    """The marker for an OTel GenAI tool execution, or ``{}``.

    Call it after the adapter has resolved the span kind into
    ``gen_ai.span.kind``. The span must execute a tool (``execute_tool``, or
    kind TOOL) named Read, Skill or loadSkill in ``gen_ai.tool.name``, and must
    have neither ERROR status nor ``error.type``. The tool arguments are
    ``gen_ai.tool.call.arguments``. Output is not required: the conventions make
    the tool result opt-in content.
    """
    if span_name == _LOAD_SPAN_NAME or not _markable_status(status):
        return {}
    if "error.type" in attributes:
        return {}
    operation = attributes.get("gen_ai.operation.name")
    executes_tool = isinstance(operation, str) and operation.lower() == "execute_tool"
    if not executes_tool and attributes.get("gen_ai.span.kind") != "TOOL":
        return {}
    return unverified_skill_read(
        attributes.get("gen_ai.tool.name"),
        attributes.get("gen_ai.tool.call.arguments"),
    )
