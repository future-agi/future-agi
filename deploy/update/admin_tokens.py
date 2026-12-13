"""Project the production file's admin credentials for one Compose invocation."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .envfile import EnvFileError, _definitions, _quoted, _read_text, _unescape

CURRENT = "AGENTCC_ADMIN_TOKEN"
PREVIOUS = "AGENTCC_ADMIN_TOKEN_PREVIOUS"
DIRECTORY = "FI_ADMIN_ENV_DIR"
# Group and other permission bits: the installed file is for its owner only.
SHARED_BITS = 0o077


def _interpolation_escape(match: re.Match) -> str:
    # Compose represents an escaped dollar as $$ until interpolation.
    return "$$" if match[0] == r"\$" else _unescape(match)


def _literal_token(key: str, token: str, quote: str) -> str:
    if quote == "'":
        return token
    value = token
    if quote == '"':
        quoted = _quoted(token, 0, quote, unescape=_interpolation_escape)
        if quoted is None:
            raise EnvFileError(f"unterminated {key} in the production env file")
        value, _ = quoted
    if re.search(r"\$[A-Za-z_{]", value.replace("$$", "")):
        raise EnvFileError(f"set {key} to a literal in the production env file")
    return token


def _require_owner_only(path: Path) -> None:
    # The file holds the installation's credentials, the admin tokens included.
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        raise EnvFileError(f"cannot read {path}: {exc}") from exc
    if mode & SHARED_BITS:
        raise EnvFileError(
            f"{path} is open to other users (mode {mode:04o}) and holds the "
            f"installation's credentials: run chmod 600 {path}"
        )


@contextmanager
def admin_environment(
    path: Path, environ: dict[str, str], *, installed: bool = False
) -> Iterator[dict[str, str]]:
    """The environment for one Compose call, with the receivers' env files.

    installed=True (the production Compose helper) also requires a file only
    its owner can open, and a non-empty AGENTCC_ADMIN_TOKEN in it.
    AGENTCC_ADMIN_TOKEN_PREVIOUS stays optional: empty or absent, the
    receivers accept the current token only.
    """

    if installed:
        _require_owner_only(path)
    # Preserve Compose quoting and dollar escapes. Only copy the two value
    # tokens, never adjacent definitions or the rest of the installation file.
    text = _read_text(path, path)
    values = {CURRENT: "", PREVIOUS: ""}
    entries = {entry.key: entry for entry in _definitions(text) if entry.key in values}
    # The value as Compose reads it: a quoted empty token is empty too.
    if installed and (CURRENT not in entries or not entries[CURRENT].value):
        raise EnvFileError(
            f"set {CURRENT} in {path}: the backend and gateway need the admin token"
        )
    for key, entry in entries.items():
        token = text[entry.token : entry.token_end]
        values[key] = _literal_token(key, token, entry.quote)
    shared = "".join(f"{key}={value}\n" for key, value in values.items())
    sync = f"AGENTCC_CONTROL_PLANE_TOKEN={values[CURRENT]}\n"
    with tempfile.TemporaryDirectory() as directory:
        for name, content in (("backend.env", shared), ("gateway.env", shared + sync)):
            output = Path(directory) / name
            output.touch(mode=0o600, exist_ok=False)
            output.write_bytes(content.encode("utf-8", "surrogateescape"))
        env = environ.copy()
        env.pop(CURRENT, None)
        env.pop(PREVIOUS, None)
        env[DIRECTORY] = directory
        yield env


def stable_config(model: object, directory: str | None) -> object:
    """`model` (Compose `config --format json`) without the projection path.

    Compose v2.24.7 prints each service's resolved env_file paths, and every
    Compose call projects the tokens into a new directory. Entries under
    `directory` get one fixed name instead, so the resolved model, and the
    updater's fingerprints of it, stay the same from one call to the next.
    """

    services = model.get("services") if isinstance(model, dict) else None
    if not directory or not isinstance(services, dict):
        return model
    prefixes = {os.path.join(directory, ""), os.path.join(os.path.realpath(directory), "")}

    def stable(path: object) -> object:
        for prefix in prefixes:
            if isinstance(path, str) and path.startswith(prefix):
                return "${" + DIRECTORY + "}/" + path[len(prefix):]
        return path

    def entry(item: object) -> object:
        if isinstance(item, dict) and "path" in item:
            return dict(item, path=stable(item["path"]))
        return stable(item)

    stabilised = {}
    for name, service in services.items():
        files = service.get("env_file") if isinstance(service, dict) else None
        if isinstance(files, list):
            service = dict(service, env_file=[entry(item) for item in files])
        elif isinstance(files, (str, dict)):
            service = dict(service, env_file=entry(files))
        stabilised[name] = service
    return dict(model, services=stabilised)


def main(args: list[str]) -> int:
    if args.count("--env-file") != 1 or any(a.startswith("--env-file=") for a in args):
        sys.exit("production Compose requires one --env-file PATH")
    try:
        selected = Path(args[args.index("--env-file") + 1])
    except (IndexError, ValueError):
        sys.exit("production Compose requires --env-file PATH")
    try:
        with admin_environment(selected, dict(os.environ), installed=True) as env:
            return subprocess.run(args, env=env, check=False).returncode
    except EnvFileError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
