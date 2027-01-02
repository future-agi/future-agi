"""Calls that fit the inputs of v1.68.3, which keep working for one release.

An agent reads the inputs of a tool from the server on every connection, and corrects
itself when a call is refused. A script with a fixed call can do neither. So a call
that the present inputs refuse runs as in v1.68.3 if it was right there, and the
answer says what to change. No input is ignored: each one reaches the API as before.

To end this, delete this module, ``catalog/inputs_v1_68_3.json`` and the one use in
``api_executor``. ``list_eval_configs``, ``list_knowledge_bases`` and
``get_knowledge_base`` are not in the file, because they call another route now.
"""

from __future__ import annotations

import json
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any

from mcp_server.generated_registry import GeneratedTool

EARLIER_INPUTS_PATH = Path(__file__).parent / "catalog" / "inputs_v1_68_3.json"


@cache
def earlier_inputs() -> dict[str, dict[str, Any]]:
    """Input schema, request parameters and, if needed, answer of each changed tool."""
    inputs: dict[str, dict[str, Any]] = json.loads(
        EARLIER_INPUTS_PATH.read_text(encoding="utf-8")
    )
    return inputs


def with_earlier_inputs(
    tool: GeneratedTool, arguments: dict[str, Any]
) -> GeneratedTool | None:
    """The tool with its inputs of v1.68.3, or None if the call was wrong there too."""
    earlier = earlier_inputs().get(tool.name)
    if earlier is None:
        return None
    before = replace(
        tool,
        input_schema=earlier["inputSchema"],
        request={**tool.request, "parameters": earlier["parameters"]},
        # The pages of get_dataset need the cursor that its answer leaves out now.
        response={**tool.response, **earlier.get("response", {})},
    )
    return before if before.validator.is_valid(arguments) else None


def _listed(parts: list[str]) -> str:
    return " and ".join(part for part in (", ".join(parts[:-1]), parts[-1]) if part)


def earlier_inputs_notice(tool: GeneratedTool, arguments: dict[str, Any]) -> str:
    """What to change in a call that only fits the inputs of v1.68.3."""
    offered = tool.input_schema.get("properties", {})
    gone = [name for name in arguments if name not in offered]
    missing = [
        name for name in tool.input_schema.get("required", ()) if name not in arguments
    ]
    refused = {
        str(error.absolute_path[0])
        for error in tool.validator.iter_errors(arguments)
        if error.absolute_path
    }
    changes = []
    if gone:
        changes.append(f"leave out {', '.join(gone)}")
    if missing:
        changes.append(f"send {', '.join(missing)}")
    if refused:
        names = ", ".join(sorted(refused))
        changes.append(f"change {names} to what the tool takes now")
    notice = (
        f"This call fits the inputs that {tool.name} had in v1.68.3. It was accepted, "
        f"but a later release will refuse it. To keep it working, {_listed(changes)}."
    )
    if tool.name == "run_prompt" and "is_run" in missing:
        notice += (
            " Without is_run nothing was run, only saved: send false to save, or "
            '"prompt" to call the model.'
        )
    return notice


def with_notice(result: Any, notice: str) -> dict[str, Any]:
    """Add the notice beside the answer. A text or a list is sent as ``result``."""
    answer = result if isinstance(result, dict) else {"result": result}
    return {**answer, "_mcp": {**(answer.get("_mcp") or {}), "notice": notice}}
