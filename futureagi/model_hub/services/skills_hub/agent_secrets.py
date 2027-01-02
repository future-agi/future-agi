"""A model never stores a suspected secret for others.

A person may acknowledge a warning that is wrong. A model acknowledges it to get
past it, and a published version cannot be edited. So a call that comes from a
model (MCP or the in-app agent: ``Actor.agent``, ``SkillPrincipal.agent``) is
refused, at the publication itself and also where a draft or a reviewed plan is
kept: the call that completes those may come from another client.
"""

from __future__ import annotations

from collections.abc import Sequence

from model_hub.services.skills_hub.checks import _secret_matches, run_checks
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.types import FileInput


def refuse_agent_secrets(
    *,
    agent: bool,
    files: Sequence[FileInput] = (),
    texts: Sequence[str] = (),
    checks: dict | None = None,
) -> None:
    """``texts`` are what is stored beside the files: notes, a description, tags, labels."""
    if not agent:
        return
    if checks is None and files:
        checks = run_checks(list(files))
    texts = [text for text in texts if isinstance(text, str)]
    found = [
        # A value that only YAML decoding shows has no line.
        f"{item['path']} line {item['line']}" if "line" in item else item["path"]
        for item in (checks or {}).get("items", ())
        if item["code"] == "secret_suspected"
    ]
    found += ["a file name" for file in files if _secret_matches(file["path"])]
    found += [
        "the note, description, tags or labels"
        for text in texts
        if _secret_matches(text)
    ]
    if found:
        raise SkillsHubError(
            "secret_suspected",
            "This looks like a password or key: "
            f"{', '.join(dict.fromkeys(found[:5]))}. An agent cannot store it here, "
            "and acknowledge_warnings does not change that. Take it out, or ask a "
            "person to do this in the app.",
            status=422,
            detail=checks or {},
        )
