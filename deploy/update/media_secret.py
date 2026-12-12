"""Policy for the collector media secret an update fills in; no file writes and no value-bearing text."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping

NAME = "FI_COLLECTOR_MEDIA_SECRET"
# The starting value the compose files fall back to; the collector refuses it.
PUBLISHED = "local-dev-only-collector-media-secret-replace-me"
MIN_LENGTH = 32
_NEW = re.compile(r"[0-9a-f]{64}")

# What decide() says the update does with the env file's value.
KEEP = "keep"  # the value Compose will use is usable: nothing is written or said
GENERATE = "generate"  # absent, empty, short or published: a new value is written
SHELL = "shell"  # a usable value exported in the shell is used and the env file, which has none, is kept


class MediaSecretRefused(ValueError):
    """Only the variable name, never its value, may reach a diagnostic."""


def weak(value: str | None) -> bool:
    """True when `value` is absent, empty, shorter than 32 characters or the published starting value."""

    value = (value or "").strip()
    return len(value) < MIN_LENGTH or value == PUBLISHED


def decide(env: Mapping[str, str], environ: Mapping[str, str]) -> str:
    """KEEP, GENERATE or SHELL for the env file's value `env` and the shell `environ`.

    A value exported in the shell overrides the env file in Compose. It is
    refused only when it is weak, or when it differs from the env file's
    value; a usable export over an env file with no value is used (SHELL).
    """

    current = (env.get(NAME) or "").strip()
    if NAME not in environ:
        return GENERATE if weak(current) else KEEP
    exported = environ.get(NAME)
    if weak(exported):
        raise MediaSecretRefused(
            f"unset {NAME} in the shell, or export a value of at least {MIN_LENGTH} characters that is not the "
            "published starting value; it overrides the persisted env file"
        )
    if not current:
        return SHELL
    if exported != env.get(NAME):
        raise MediaSecretRefused(
            f"unset {NAME} in the shell, or put the exported value in the persisted env file; the two differ "
            "and the shell overrides the env file"
        )
    return KEEP


def shell_text(env_name: str) -> str:
    """What apply says when a usable shell export is used and the env file has none: names only."""

    return (
        f"Using the {NAME} exported in your shell; {env_name} has no {NAME}, so it was left unchanged. "
        f"Put the value in {env_name} to keep media offload on when the shell is gone"
    )


def unwritten_text(kind: str, how: str) -> str:
    """Why a production or unattended run leaves a missing or weak value, and what to do: names only."""

    return (
        f"{NAME} is missing, empty, under {MIN_LENGTH} characters or the published starting value, and "
        f"bin/update does not write it on {kind} runs; media offload needs one: {how}"
    )


def new_secret() -> str:
    try:
        value = secrets.token_hex(32)
        if isinstance(value, str) and _NEW.fullmatch(value):
            return value
    except (OSError, ValueError) as exc:
        raise MediaSecretRefused(f"could not generate {NAME}") from exc
    raise MediaSecretRefused(f"could not generate {NAME}")
