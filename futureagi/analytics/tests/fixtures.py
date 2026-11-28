"""Shared pytest fixtures for PostHog identity tests."""

import pytest


@pytest.fixture
def posthog_legacy_snapshot(tmp_path, monkeypatch):
    """Install a synthetic, immutable list of previously verified alias owners."""

    def install(*users):
        path = tmp_path / "legacy-aliases.tsv"
        rows = "".join(f"{u.id}\t{u.email}\n" for u in users)
        staged = tmp_path / "next.tsv"
        staged.write_text(rows, encoding="utf-8")
        staged.replace(path)
        monkeypatch.setenv("POSTHOG_LEGACY_ALIAS_FILE", str(path))
        return path

    return install
