"""Unit tests for shared Compose secrets-volume SECRET_KEY generation and loading."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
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


def test_ensure_secret_file_returns_winner_when_link_races(tmp_path):
    secret_path = tmp_path / "raced_secret_key"
    winner_value = "a" * 64

    def simulate_concurrent_winner(src, dst):
        Path(dst).write_text(f"{winner_value}\n", encoding="utf-8")
        raise FileExistsError(dst)

    with patch(
        "tfc.utils.compose_secrets.os.link",
        side_effect=simulate_concurrent_winner,
    ):
        resolved = ensure_secret_file(secret_path)

    assert resolved == winner_value
    assert read_secret_file(secret_path) == winner_value
    # Temporary staging files must be cleaned up after losing the race.
    leftovers = [
        p.name
        for p in tmp_path.iterdir()
        if p.name.startswith(".raced_secret_key.") and not p.name.endswith(".lock")
    ]
    assert leftovers == []


def test_ensure_secret_file_converges_across_concurrent_processes(tmp_path):
    backend_root = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": (
            f"{backend_root}{os.pathsep}{os.environ['PYTHONPATH']}"
            if os.environ.get("PYTHONPATH")
            else str(backend_root)
        ),
    }
    snippet = (
        "import sys; "
        "from tfc.utils.compose_secrets import ensure_secret_file; "
        "print(ensure_secret_file(sys.argv[1]))"
    )
    for trial in range(3):
        secret_path = tmp_path / f"trial-{trial}" / "secret_key"
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", snippet, str(secret_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(4)
        ]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, err
            results.append(out.strip())

        assert len(set(results)) == 1
        assert len(results[0]) == 64
        assert read_secret_file(secret_path) == results[0]


def test_load_secret_key_precedence_and_existing_install_preservation(tmp_path):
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
