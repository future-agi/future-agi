"""Policy for the code executor API token an update fills in; no file writes and no value-bearing text.

The executor refuses every request without a token of at least 32 characters, and the
backend sends the same value, so an install bin/install wrote before the token existed
answers every code eval 503 after an update. A usable value is kept, a weak one is
replaced with 64 hex characters, and a shell export overrides the env file in Compose and
is refused when it is weak or differs.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from typing import Any, TextIO

from . import envfile

NAME = "CODE_EXECUTOR_API_TOKEN"
MIN_LENGTH = 32
_NEW = re.compile(r"[0-9a-f]{64}")

KEEP = "keep"
GENERATE = "generate"
SHELL = "shell"


class ExecutorTokenRefused(ValueError):
    """Only the variable name, never its value, may reach a diagnostic."""


def weak(value: str | None) -> bool:
    """True when `value` is absent, empty or shorter than 32 characters once trimmed."""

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
    """What apply says when a usable shell export is used and the env file has none: names only."""

    return (
        f"Using the {NAME} exported in your shell; {env_name} has no {NAME}, so it was left unchanged. "
        f"Put the value in {env_name} to keep code evals working when the shell is gone"
    )


def unwritten_text(kind: str, how: str) -> str:
    """Why a production or unattended run leaves a missing or weak value, and what to do: names only."""

    return (
        f"{NAME} is missing, empty or under {MIN_LENGTH} characters, and "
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


def ensure_for_apply(
    installation: Any,
    state: Any,
    *,
    out: TextIO,
    stage: bool = False,
    dry_run: bool = False,
) -> bool:
    """Ensure CODE_EXECUTOR_API_TOKEN before bin/update apply proceeds.

    - Production runs never write the env file; if missing/weak, emit one note naming deploy/setup.sh.
    - Dry runs and --stage runs never write the env file.
    - Manual non-production runs refuse weak/conflicting shell exports (raising Blocked),
      note usable shell-only exports, keep valid env values untouched, and atomically write
      a 64-hex token when absent/empty/short.
    """
    from .apply import Blocked, UpdateError, signals_as_interrupt
    from .install import PRODUCTION_ENV
    from .plan import cd_prefix
    from .receipt import secret_values

    env_name = installation.relative(installation.env_file)
    if installation.production:
        environ = installation.environ
        value = environ.get(NAME) if NAME in environ else installation.env.get(NAME)
        if weak(value):
            if env_name == PRODUCTION_ENV and not (value or "").strip():
                how = f"run `{cd_prefix(installation)}./deploy/setup.sh --skip-up` to add one"
            else:
                how = (
                    f"set a new one in {env_name} (`openssl rand -hex 32`); deploy/setup.sh "
                    "adds one only when it is missing"
                )
            out.write(unwritten_text("production", how) + "\n")
        return False

    if dry_run or stage:
        return False

    try:
        decision = decide(installation.env, installation.environ)
        if decision == SHELL:
            out.write(shell_text(env_name) + "\n")
        if decision != GENERATE:
            return False
        value = new_token()
    except ExecutorTokenRefused as exc:
        raise Blocked(f"{exc}. Nothing was changed") from None

    path = installation.env_file
    literal = {NAME: envfile.Literal(value)}
    recovery = envfile.recovery_record(path, literal)
    try:
        with signals_as_interrupt():
            envfile.write_changes(path, literal, recovery=recovery)
    except envfile.EnvCommitError as exc:
        raise UpdateError(f"{exc}. Setting {NAME} stopped before the backup") from exc
    installation.reload_env()
    state.secrets = secret_values(installation.env)
    out.write(f"Generated {NAME} in its own env commit before the backup\n")
    return True
