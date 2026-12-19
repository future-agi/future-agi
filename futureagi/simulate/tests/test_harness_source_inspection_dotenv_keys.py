"""Unit tests for detecting env key names from .env and .env.* files without reading values."""

from __future__ import annotations

import io
import tarfile

from simulate.services.harness_source_inspection import (
    finding_to_preflight_check,
    inspect_source,
)


def _tarball(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=path)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _finding(result, finding_id: str):
    for finding in result.findings:
        if finding.id == finding_id:
            return finding
    raise AssertionError(f"Missing finding {finding_id}")


def test_detects_key_names_from_dotenv_variants_without_exposing_values() -> None:
    secret_dev = "super-secret-dev-value-9876543210"
    secret_local = "sk-liveLocalSecretValue1234567890abcdef"
    secret_plain = "sk-livePlainSecretValue1234567890abcdef"
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "main.py": "print('hello')\n",
            ".env": f"PLAIN_DOTENV_KEY={secret_plain}\n",
            ".env.dev": f"# dev config\nexport DEV_SERVICE_TOKEN={secret_dev}\n",
            ".env.local": f'LOCAL_API_KEY = "{secret_local}"\n',
            ".env.example": "EXAMPLE_WEBHOOK_URL=https://example.test\n",
            ".env.sample": "SAMPLE_CLIENT_ID=\n",
        }
    )

    result = inspect_source(archive)

    assert result.env_reads["PLAIN_DOTENV_KEY"] == ((".env", 1),)
    assert result.env_reads["DEV_SERVICE_TOKEN"] == ((".env.dev", 2),)
    assert result.env_reads["LOCAL_API_KEY"] == ((".env.local", 1),)
    assert result.env_reads["EXAMPLE_WEBHOOK_URL"] == ((".env.example", 1),)
    assert result.env_reads["SAMPLE_CLIENT_ID"] == ((".env.sample", 1),)

    env_finding = _finding(result, "source.env_reads")
    assert env_finding.status == "warn"
    assert set(env_finding.fields["names"]) == {
        "PLAIN_DOTENV_KEY",
        "DEV_SERVICE_TOKEN",
        "LOCAL_API_KEY",
        "EXAMPLE_WEBHOOK_URL",
        "SAMPLE_CLIENT_ID",
    }

    sec_finding = _finding(result, "source.secret_in_repo")
    assert sec_finding.status == "pass"

    rendered = f"{result!r} {finding_to_preflight_check(env_finding)!r}"
    for secret in (secret_dev, secret_local, secret_plain):
        assert secret not in rendered


def test_excludes_non_env_files_and_binary_dotenv_variants() -> None:
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "main.py": "print('hello')\n",
            ".envrc": "export DIRENV_ONLY_KEY=abc\n",
            ".env.gpg": "ENCRYPTED_GPG_KEY=abc\n",
            ".env.enc": "ENCRYPTED_ENC_KEY=abc\n",
            ".env.local": b"BINARY_KEY=abc\x00def\n",
            ".env.staging": "STAGING_API_KEY=placeholder\n",
        }
    )

    result = inspect_source(archive)

    assert set(result.env_reads) == {"STAGING_API_KEY"}
    assert result.env_reads["STAGING_API_KEY"] == ((".env.staging", 1),)


def test_dotenv_keys_filter_ignored_and_harness_provided_vars() -> None:
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "main.py": "print('hello')\n",
            ".env.dev": (
                "PATH=/usr/bin\n"
                "DATABASE_URL=postgres://localhost/app\n"
                "ALK_RUN_ID=run-1\n"
                "STRIPE_SECRET_KEY=placeholder\n"
            ),
        }
    )

    result = inspect_source(archive)
    env_finding = _finding(result, "source.env_reads")
    assert env_finding.status == "warn"
    assert env_finding.fields["names"] == ["STRIPE_SECRET_KEY"]


def test_dotenv_keys_respect_subfolder_scope() -> None:
    archive = _tarball(
        {
            "agents/support/pyproject.toml": '[project]\nname = "support"\n',
            "agents/support/main.py": "print('support')\n",
            "agents/support/.env.dev": "SUPPORT_API_KEY=placeholder\n",
            "agents/billing/.env.local": "BILLING_API_KEY=placeholder\n",
        }
    )

    result = inspect_source(archive, subfolder="agents/support")

    assert set(result.env_reads) == {"SUPPORT_API_KEY"}
    assert result.env_reads["SUPPORT_API_KEY"] == (("agents/support/.env.dev", 1),)
