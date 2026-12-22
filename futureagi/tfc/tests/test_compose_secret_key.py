"""Unit tests for shared Compose secrets-volume SECRET_KEY generation and loading."""

from __future__ import annotations

import stat
from unittest.mock import patch

from tfc.utils.compose_secrets import (
    ensure_secret_file,
    load_secret_key,
    main,
    read_secret_file,
)


def test_ensure_secret_file_generates_persistent_0600_hex_key(tmp_path):
    secret_path = tmp_path / "secrets" / "secret_key"

    first = ensure_secret_file(secret_path)

    assert len(first) == 64
    int(first, 16)
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600
    assert read_secret_file(secret_path) == first

    # Restart / upgrade idempotency: existing key must be preserved unchanged.
    second = ensure_secret_file(secret_path)
    assert second == first


def test_ensure_secret_file_recovers_empty_file(tmp_path):
    secret_path = tmp_path / "secret_key"
    secret_path.write_text("", encoding="utf-8")

    generated = ensure_secret_file(secret_path)

    assert len(generated) == 64
    assert read_secret_file(secret_path) == generated


def test_load_secret_key_precedence(tmp_path):
    secret_path = tmp_path / "secret_key"
    generated = ensure_secret_file(secret_path)

    # 1. Explicit SECRET_KEY always overrides SECRET_KEY_FILE (upgrades / prod).
    assert (
        load_secret_key(
            {"SECRET_KEY": "explicit-key", "SECRET_KEY_FILE": str(secret_path)},
            default="fallback-default",
        )
        == "explicit-key"
    )

    # 2. Empty/unset SECRET_KEY falls through to SECRET_KEY_FILE.
    assert (
        load_secret_key(
            {"SECRET_KEY": "", "SECRET_KEY_FILE": str(secret_path)},
            default="fallback-default",
        )
        == generated
    )
    assert (
        load_secret_key(
            {"SECRET_KEY_FILE": str(secret_path)},
            default="fallback-default",
        )
        == generated
    )

    # 3. Missing file on a writable volume is atomically generated and persisted.
    auto_path = tmp_path / "auto" / "secret_key"
    auto_generated = load_secret_key(
        {"SECRET_KEY_FILE": str(auto_path)},
        default="fallback-default",
    )
    assert len(auto_generated) == 64
    int(auto_generated, 16)
    assert read_secret_file(auto_path) == auto_generated

    # 4. Missing file on a read-only mount falls back to default.
    with patch(
        "tfc.utils.compose_secrets.ensure_secret_file",
        side_effect=OSError("read-only filesystem"),
    ):
        assert (
            load_secret_key(
                {"SECRET_KEY_FILE": str(tmp_path / "missing")},
                default="fallback-default",
            )
            == "fallback-default"
        )


def test_compose_secrets_cli_main(tmp_path):
    secret_path = tmp_path / "cli_secret_key"

    assert main([]) == 2
    assert main([str(secret_path)]) == 0
    first = read_secret_file(secret_path)
    assert len(first) == 64

    assert main([str(secret_path)]) == 0
    assert read_secret_file(secret_path) == first
