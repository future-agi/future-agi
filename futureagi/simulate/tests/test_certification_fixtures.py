"""Archive fixture fingerprinting, staging, verification, and CLI tests."""

from __future__ import annotations

import io
import json
from unittest.mock import patch

import pytest
from django.core.management import call_command
from minio.error import S3Error

from simulate.services.certification_fixtures import (
    compute_directory_fingerprint,
    fixture_exists,
    fixture_object_key,
    stage_fixture_from_dir,
    unpack_fixture_tarball,
    upload_staged_fixture,
)


def _make_sample_fixture(tmp_path):
    root = tmp_path / "sample-agent"
    root.mkdir()
    (root / "agent.py").write_text("print('hello cert')\n")
    (root / "pyproject.toml").write_text('[project]\nname = "sample"\n')
    # Dotfiles other than .env/.DS_Store MUST be preserved verbatim across pack/unpack.
    (root / ".env.example").write_text("OPENAI_API_KEY=replace-me\n")
    # Ignored artifacts that must not affect the fingerprint
    (root / ".env").write_text("OPENAI_API_KEY=do-not-pack\n")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "agent.cpython-312.pyc").write_bytes(b"\x00\x01")
    return root


def test_fingerprint_ignores_env_and_pycache_and_round_trips_tarball(tmp_path):
    root = _make_sample_fixture(tmp_path)
    fp, count, total_bytes = compute_directory_fingerprint(root)
    assert len(fp) == 64
    assert count == 3
    assert total_bytes > 0

    stored: dict[str, bytes] = {}

    class _FakeOrg:
        id = "org-111"

    def _put(key, data, length, content_type=""):
        raw = data.read()
        assert len(raw) == length
        stored[key] = raw

    with patch(
        "simulate.services.certification_fixtures.put_private_object", side_effect=_put
    ):
        meta = stage_fixture_from_dir(_FakeOrg(), root, fp)

    assert meta["source_fingerprint"] == fp
    assert meta["files"] == 3
    key = fixture_object_key("org-111", fp)
    assert key.startswith("harness-sources/org-111/certification-fixtures/")
    assert key in stored
    members = unpack_fixture_tarball(stored[key])
    assert [name for name, _ in members] == [
        ".env.example",
        "agent.py",
        "pyproject.toml",
    ]


def test_stage_refuses_tampered_fingerprint(tmp_path):
    root = _make_sample_fixture(tmp_path)

    class _FakeOrg:
        id = "org-111"

    with pytest.raises(ValueError, match="fingerprint mismatch"):
        stage_fixture_from_dir(_FakeOrg(), root, "0" * 64)


def test_upload_staged_fixture_verifies_fingerprint_and_calls_store_source_archive(
    tmp_path,
):
    root = _make_sample_fixture(tmp_path)
    fp, _, _ = compute_directory_fingerprint(root)
    stored: dict[str, bytes] = {}

    class _FakeOrg:
        id = "org-222"

    def _put(key, data, length, content_type=""):
        stored[key] = data.read()

    class _FakeResponse:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self, amt=None):
            return self._payload if amt is None else self._payload[:amt]

        def close(self):
            return None

    with patch(
        "simulate.services.certification_fixtures.put_private_object", side_effect=_put
    ):
        stage_fixture_from_dir(_FakeOrg(), root, fp)

    captured = {}

    def _fake_store(org, files, paths, name):
        captured["org"] = org
        captured["paths"] = list(paths)
        captured["name"] = name
        return {"source_id": "src-archive-999", "source_fingerprint": fp}

    with (
        patch(
            "simulate.services.certification_fixtures.get_private_object",
            side_effect=lambda k: _FakeResponse(stored[k]),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.store_source_archive",
            side_effect=_fake_store,
        ),
    ):
        archive_id = upload_staged_fixture(_FakeOrg(), "sample-agent", fp)

    assert archive_id == "src-archive-999"
    assert captured["paths"] == [".env.example", "agent.py", "pyproject.toml"]
    assert captured["name"] == "sample-agent"

    # Tampering one byte inside a stored file must fail verification before store_source_archive.
    from simulate.services.certification_fixtures import pack_fixture_tarball

    tampered_tarball = pack_fixture_tarball(
        [
            (".env.example", b"OPENAI_API_KEY=replace-me\n"),
            ("agent.py", b"print('hello TAMPERED')\n"),
            ("pyproject.toml", b'[project]\nname = "sample"\n'),
        ]
    )
    with patch(
        "simulate.services.certification_fixtures.get_private_object",
        side_effect=lambda _k: _FakeResponse(tampered_tarball),
    ):
        with pytest.raises(ValueError, match="fingerprint mismatch"):
            upload_staged_fixture(_FakeOrg(), "sample-agent", fp)

    # Mismatched fingerprint returned by store_source_archive must also raise.
    with (
        patch(
            "simulate.services.certification_fixtures.get_private_object",
            side_effect=lambda k: _FakeResponse(stored[k]),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.store_source_archive",
            return_value={"source_id": "src-bad", "source_fingerprint": "f" * 64},
        ),
    ):
        with pytest.raises(
            ValueError, match="store_source_archive fingerprint mismatch"
        ):
            upload_staged_fixture(_FakeOrg(), "sample-agent", fp)


def test_fixture_exists_handles_missing_object():
    class _FakeOrg:
        id = "org-333"

    err = S3Error(None, "NoSuchKey", "not found", "/k", "req", "host")
    with patch(
        "simulate.services.certification_fixtures.stat_private_object", side_effect=err
    ):
        assert fixture_exists(_FakeOrg(), "a" * 64) is False

    with patch(
        "simulate.services.certification_fixtures.stat_private_object",
        return_value=object(),
    ):
        assert fixture_exists(_FakeOrg(), "a" * 64) is True


def test_print_fingerprints_cli(tmp_path):
    (tmp_path / "archive_agents" / "demo-agent").mkdir(parents=True)
    (tmp_path / "archive_agents" / "demo-agent" / "main.py").write_text("x = 1\n")
    out = io.StringIO()
    call_command(
        "certification_archive_fixture",
        "--from-dir",
        str(tmp_path),
        "--print-fingerprints",
        stdout=out,
    )
    parsed = json.loads(out.getvalue())
    assert "demo-agent" in parsed
    assert parsed["demo-agent"]["path"] == "archive_agents/demo-agent"
    assert len(parsed["demo-agent"]["source_fingerprint"]) == 64


def test_fixture_packing_skips_symlinked_files_and_directories(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("do-not-pack\n")
    outside_dir = outside / "linked_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.txt").write_text("also-do-not-pack\n")

    root = _make_sample_fixture(tmp_path)
    (root / "link_file.txt").symlink_to(outside_secret)
    (root / "link_dir").symlink_to(outside_dir, target_is_directory=True)

    fp, count, _ = compute_directory_fingerprint(root)
    assert count == 3

    stored: dict[str, bytes] = {}

    class _FakeOrg:
        id = "org-444"

    def _put(key, data, length, content_type=""):
        stored[key] = data.read()

    with patch(
        "simulate.services.certification_fixtures.put_private_object", side_effect=_put
    ):
        stage_fixture_from_dir(_FakeOrg(), root, fp)

    members = unpack_fixture_tarball(stored[fixture_object_key("org-444", fp)])
    assert [name for name, _ in members] == [
        ".env.example",
        "agent.py",
        "pyproject.toml",
    ]
