"""Policy for the code executor API token an update fills in; no file writes and no value-bearing text.

The code executor and backend require a non-empty CODE_EXECUTOR_API_TOKEN, so an install
written before the token existed gets a 64-character hex value generated on apply. Any
existing non-empty value is kept untouched (even if shorter than 32 characters, since
external or file-backed executors may already use it). A shell export overrides the env
file in Compose and is refused only when empty/blank or when it differs from a non-empty
persisted env file value.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping

NAME = "CODE_EXECUTOR_API_TOKEN"
_NEW = re.compile(r"[0-9a-f]{64}")

KEEP = "keep"
GENERATE = "generate"
SHELL = "shell"


class ExecutorTokenRefused(ValueError):
    """Only the variable name, never its value, may reach a diagnostic."""


def missing(value: str | None) -> bool:
    """True when `value` is absent or empty once trimmed."""

    return not (value or "").strip()


def decide(env: Mapping[str, str], environ: Mapping[str, str]) -> str:
    """KEEP, GENERATE or SHELL for the env file's value `env` and the shell `environ`."""

    current = (env.get(NAME) or "").strip()
    if NAME not in environ:
        return GENERATE if not current else KEEP
    exported = environ.get(NAME)
    if missing(exported):
        raise ExecutorTokenRefused(
            f"unset {NAME} in the shell, or export a non-empty value; it overrides the "
            "persisted env file"
        )
    if not current:
        return SHELL
    if exported != env.get(NAME):
        raise ExecutorTokenRefused(
            f"unset {NAME} in the shell, or put the exported value in the persisted env file; the two differ "
            "and the shell overrides the env file"
        )
    return KEEP


def shell_text(env_name: str) -> str:
    """What apply says when a usable shell export is used and the env file has none: names only."""

    return (
        f"Using the {NAME} exported in your shell; {env_name} has no {NAME}, so it was left unchanged. "
        f"Put the value in {env_name} to keep code evals working when the shell is gone"
    )


def unwritten_text(kind: str, how: str) -> str:
    """Why a production or unattended run leaves a missing value, and what to do: names only."""

    return (
        f"{NAME} is missing or empty, and "
        f"bin/update does not write it on {kind} runs; custom code evals need one: {how}"
    )


def new_token() -> str:
    try:
        value = secrets.token_hex(32)
        if isinstance(value, str) and _NEW.fullmatch(value):
            return value
    except Exception:
        pass
    raise ExecutorTokenRefused(f"could not generate {NAME}")
