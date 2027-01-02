"""ClickHouse authentication helper supporting password and rotating token-file modes."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CH_AUTH_MODE_PASSWORD = "password"
CH_AUTH_MODE_TOKEN = "token"
VALID_CH_AUTH_MODES = frozenset({CH_AUTH_MODE_PASSWORD, CH_AUTH_MODE_TOKEN})


def normalize_ch_auth_mode(raw: str | None) -> str:
    """Return validated auth mode (``password`` or ``token``), defaulting to ``password``."""
    mode = (raw or CH_AUTH_MODE_PASSWORD).strip().lower()
    if mode not in VALID_CH_AUTH_MODES:
        raise ValueError(
            f"Unsupported CH_AUTH_MODE {raw!r}; expected 'password' or 'token'."
        )
    return mode


def read_ch_token_file(token_file: str | os.PathLike[str] | None) -> str:
    """Read and strip a ClickHouse bearer/auth token from disk.

    Re-reads the file on every call so rotated mounted secrets take effect
    without restarting the worker. Error messages never include the token value.
    """
    path_str = os.fspath(token_file).strip() if token_file is not None else ""
    if not path_str:
        raise ValueError("CH_TOKEN_FILE must be set when CH_AUTH_MODE='token'.")
    path = Path(path_str)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ClickHouse token file ({type(exc).__name__})."
        ) from None
    if not token:
        raise ValueError("ClickHouse token file is empty.")
    return token


def resolve_ch_password(
    ch_settings: Mapping[str, Any] | None = None,
    *,
    auth_mode: str | None = None,
    token_file: str | os.PathLike[str] | None = None,
    password: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the ClickHouse credential for either password or token-file auth.

    When ``CH_AUTH_MODE`` is ``password`` (the default), existing ``CH_PASSWORD``
    behavior is preserved verbatim. When ``CH_AUTH_MODE`` is ``token``, the
    credential is freshly read from ``CH_TOKEN_FILE`` on each call so secret
    rotations are picked up on reconnect.
    """
    cfg = ch_settings or {}
    env_map = os.environ if env is None else env

    raw_mode = auth_mode
    if raw_mode is None:
        raw_mode = cfg.get("CH_AUTH_MODE") or env_map.get("CH_AUTH_MODE")
    mode = normalize_ch_auth_mode(raw_mode)

    if mode == CH_AUTH_MODE_TOKEN:
        resolved_file = token_file
        if resolved_file is None:
            resolved_file = cfg.get("CH_TOKEN_FILE") or env_map.get("CH_TOKEN_FILE")
        return read_ch_token_file(resolved_file)

    if password is not None:
        return password
    return str(cfg.get("CH_PASSWORD", env_map.get("CH_PASSWORD", "")) or "")
