"""Generate and load persistent secrets on a shared Compose secrets volume."""

from __future__ import annotations

import os
import secrets
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path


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
    keep the same key. New or empty files are written atomically with mode 0600.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    existing = read_secret_file(target)
    if existing:
        return existing

    value = secrets.token_hex(num_bytes)
    payload = f"{value}\n"
    try:
        fd = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError:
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
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return value

    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    return value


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
