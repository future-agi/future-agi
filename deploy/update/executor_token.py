"""Policy for the code executor API token an update fills in; no file writes and no value-bearing text.

The executor refuses every request without a token of at least 32 characters, and the
backend sends the same value, so an install bin/install wrote before the token existed
answers every code eval 503 after an update. Same rules as the collector media secret
(media_secret.py): a usable value is kept, a weak one is replaced with 64 hex characters,
a shell export overrides the env file in Compose and is refused when it is weak or differs.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping

NAME = "CODE_EXECUTOR_API_TOKEN"
MIN_LENGTH = 32
_NEW = re.compile(r"[0-9a-f]{64}")

KEEP = "keep"
GENERATE = "generate"
SHELL = "shell"


class ExecutorTokenRefused(ValueError):
    """Only the variable name, never its value, may reach a diagnostic."""


def weak(value: str | None) -> bool:
    """True when `value` is absent, empty or shorter than 32 characters once trimmed (what the executor refuses)."""

    return len((value or "").strip()) < MIN_LENGTH


def decide(env: Mapping[str, str], environ: Mapping[str, str]) -> str:
    """KEEP, GENERATE or SHELL for the env file's value `env` and the shell `environ`."""

    current = (env.get(NAME) or "").strip()
    if NAME not in environ:
        return GENERATE if weak(current) else KEEP
    exported = environ.get(NAME)
    if weak(exported):
        raise ExecutorTokenRefused(
            f"unset {NAME} in the shell, or export a value of at least {MIN_LENGTH} characters; it overrides the "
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
    return (
        f"Using the {NAME} exported in your shell; {env_name} has no {NAME}, so it was left unchanged. "
        f"Put the value in {env_name} to keep code evals working when the shell is gone"
    )


def unwritten_text(kind: str, how: str) -> str:
    return (
        f"{NAME} is missing, empty or under {MIN_LENGTH} characters, and bin/update does not write it on "
        f"{kind} runs; the code executor refuses every code eval without one: {how}"
    )


def new_token() -> str:
    try:
        value = secrets.token_hex(32)
        if isinstance(value, str) and _NEW.fullmatch(value):
            return value
    except (OSError, ValueError) as exc:
        raise ExecutorTokenRefused(f"could not generate {NAME}") from exc
    raise ExecutorTokenRefused(f"could not generate {NAME}")
