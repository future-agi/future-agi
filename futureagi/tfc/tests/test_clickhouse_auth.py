"""Unit tests for ClickHouse password and rotating token-file authentication."""

from __future__ import annotations

import pytest

from tfc.utils.clickhouse_auth import (
    CH_AUTH_MODE_PASSWORD,
    CH_AUTH_MODE_TOKEN,
    normalize_ch_auth_mode,
    read_ch_token_file,
    resolve_ch_password,
)


@pytest.mark.unit
class TestClickHouseAuth:
    def test_default_mode_is_password(self):
        assert normalize_ch_auth_mode(None) == CH_AUTH_MODE_PASSWORD
        assert normalize_ch_auth_mode("") == CH_AUTH_MODE_PASSWORD
        assert normalize_ch_auth_mode("PASSWORD") == CH_AUTH_MODE_PASSWORD
        assert normalize_ch_auth_mode(" token ") == CH_AUTH_MODE_TOKEN

    def test_invalid_mode_raises(self):
        with pytest.raises(ValueError, match="Unsupported CH_AUTH_MODE"):
            normalize_ch_auth_mode("kerberos")

    def test_password_mode_preserves_static_password(self):
        cfg = {"CH_AUTH_MODE": "password", "CH_PASSWORD": "static-pw"}
        assert resolve_ch_password(cfg, env={}) == "static-pw"
        assert resolve_ch_password({}, env={"CH_PASSWORD": "env-pw"}) == "env-pw"

    def test_token_mode_reads_and_reloads_rotated_token_file(self, tmp_path):
        token_path = tmp_path / "ch-token"
        token_path.write_text("  first-secret-token\n", encoding="utf-8")

        cfg = {"CH_AUTH_MODE": "token", "CH_TOKEN_FILE": str(token_path)}
        assert resolve_ch_password(cfg, env={}) == "first-secret-token"

        token_path.write_text("second-rotated-token\n", encoding="utf-8")
        assert resolve_ch_password(cfg, env={}) == "second-rotated-token"

    def test_token_mode_missing_or_empty_file_fails_without_leaking(self, tmp_path):
        with pytest.raises(ValueError, match="CH_TOKEN_FILE must be set"):
            resolve_ch_password({"CH_AUTH_MODE": "token"}, env={})

        missing = tmp_path / "does-not-exist"
        with pytest.raises(RuntimeError, match="Failed to read ClickHouse token file"):
            read_ch_token_file(missing)

        empty = tmp_path / "empty-token"
        empty.write_text("   \n", encoding="utf-8")
        with pytest.raises(ValueError, match="empty"):
            read_ch_token_file(empty)

    def test_get_v2_config_resolves_token_file_and_rotation(self, tmp_path, settings):
        from tracer.services.clickhouse.v2 import get_v2_config

        token_path = tmp_path / "v2-token"
        token_path.write_text("v2-initial-token\n", encoding="utf-8")
        settings.CLICKHOUSE_V2 = {
            "CH25_HOST": "127.0.0.1",
            "CH25_HTTP_PORT": 8123,
            "CH25_TCP_PORT": 9000,
            "CH25_USER": "default",
            "CH25_PASSWORD": "ignored-in-token-mode",
            "CH25_AUTH_MODE": "token",
            "CH25_TOKEN_FILE": str(token_path),
            "CH25_DATABASE": "futureagi",
        }
        assert get_v2_config()["password"] == "v2-initial-token"

        token_path.write_text("v2-rotated-token\n", encoding="utf-8")
        assert get_v2_config()["password"] == "v2-rotated-token"
