"""Generate and load persistent secrets on a shared Compose secrets volume."""

from __future__ import annotations

import fcntl
import os
import secrets
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

# The SECRET_KEY that Distributed Compose used up to v1.68 when none was set.
# Installs from then hold rows written under it (authenticator secrets, Context
# credential hashes, provider keys), and those must stay readable. Only for such
# rows: a session, link or token signed with it is refused like any other whose
# key has changed. Standalone Compose still uses it when SECRET_KEY is empty; an
# install that then sets its own key keeps these rows too.
FORMER_COMPOSE_SECRET_KEY = "local-dev-only-not-for-production-replace-me"


def read_secret_file(path: str | Path) -> str:
    """Return the stripped secret from ``path``, or ``""`` if missing/empty."""
    target = Path(path)
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_secret_file(path: str | Path, *, num_bytes: int = 32) -> str:
    """Ensure ``path`` holds a persistent hex secret; return its value.

    Existing non-empty files are preserved unchanged so restarts and upgrades
    keep the same key. New files are populated into a mode-0600 sibling temp
    file, flushed, and published with ``os.link`` so concurrent starters never
    observe a 0-byte target file and always converge on the exact winning key.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    existing = read_secret_file(target)
    if existing:
        return existing

    value = secrets.token_hex(num_bytes)
    payload = f"{value}\n"
    lock_path = target.parent / f".{target.name}.lock"

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = read_secret_file(target)
            if existing:
                return existing

            tmp_fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}."
            )
            try:
                os.fchmod(tmp_fd, 0o600)
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(tmp_name, target)
                except FileExistsError:
                    winner = read_secret_file(target)
                    if winner:
                        return winner
                    os.replace(tmp_name, target)
                except OSError:
                    # Fallback for filesystems that do not support hard links;
                    # the sibling lockfile already serializes concurrent writers.
                    os.replace(tmp_name, target)
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

            winner = read_secret_file(target)
            if not winner:
                raise OSError(f"Failed to persist secret file {target}")
            return winner
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def load_secret_key(
    env: Mapping[str, str] | None = None,
    *,
    default: str = "",
) -> str:
    """Resolve Django SECRET_KEY: explicit env var > SECRET_KEY_FILE > default.

    When ``SECRET_KEY_FILE`` is set and the file is missing or empty, atomically
    generate and persist a 32-byte hex key if the volume is writable; read-only
    mounts fall back to ``default`` if not yet initialized.
    """
    source = os.environ if env is None else env
    explicit = (source.get("SECRET_KEY") or "").strip()
    if explicit:
        return explicit

    secret_file = (source.get("SECRET_KEY_FILE") or "").strip()
    if secret_file:
        from_file = read_secret_file(secret_file)
        if from_file:
            return from_file
        try:
            return ensure_secret_file(secret_file)
        except OSError:
            pass

    return default


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stderr.write(
            "usage: python -m tfc.utils.compose_secrets <secret-file> [...]\n"
        )
        return 2
    for raw_path in args:
        ensure_secret_file(raw_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
