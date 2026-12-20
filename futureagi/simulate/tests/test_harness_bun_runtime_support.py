"""Regression tests for Bun preflight refusal and unsupported-runtime build diagnosis."""

from __future__ import annotations

import io
import tarfile

import pytest

from simulate.services.harness_build_diagnosis import diagnose_build_failure
from simulate.services.harness_source_inspection import (
    ALK_SUPPORTED_LANGUAGES,
    blocker_error_message,
    inspect_source,
)


def _tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_alk_supported_languages_excludes_bun() -> None:
    assert "bun" not in ALK_SUPPORTED_LANGUAGES
    assert {"python", "node"}.issubset(ALK_SUPPORTED_LANGUAGES)


@pytest.mark.parametrize(
    "files",
    [
        {
            "bun.lock": b"# bun lock\n",
            "repo/bunfig.toml": b"[install]\n",
        },
        {
            "bun.lock": b"# bun lock\n",
            "repo/package.json": b'{"name": "bun-agent", "scripts": {"start": "bun run index.ts"}}\n',
            "repo/index.ts": b"console.log('hello');\n",
        },
    ],
    ids=["bun-only", "bun-with-package-json"],
)
def test_bun_only_repo_blocks_preflight_source_language(
    files: dict[str, bytes],
) -> None:
    inspection = inspect_source(_tar_gz_bytes(files))
    lang_findings = [f for f in inspection.findings if f.id == "source.language"]
    assert len(lang_findings) == 1
    finding = lang_findings[0]
    assert finding.status == "block"
    assert finding.reason_code == "language_unsupported"
    assert finding.attribution == "outside_scope"
    assert finding.fields.get("language") == "Bun"
    assert "Bun" in blocker_error_message(finding)


@pytest.mark.parametrize(
    ("files", "expected_lang"),
    [
        (
            {
                "repo/pyproject.toml": b'[project]\nname = "py-agent"\n',
                "repo/app.py": b"def handler(msg): return msg\n",
            },
            "python",
        ),
        (
            {
                "repo/package.json": b'{"name": "node-agent"}\n',
                "package-lock.json": b"{}\n",
                "repo/index.js": b"console.log('ok');\n",
            },
            "node",
        ),
    ],
    ids=["python", "node"],
)
def test_python_and_node_repos_pass_preflight_source_language(
    files: dict[str, bytes], expected_lang: str
) -> None:
    inspection = inspect_source(_tar_gz_bytes(files))
    lang_findings = [f for f in inspection.findings if f.id == "source.language"]
    assert len(lang_findings) == 1
    assert lang_findings[0].status == "pass"
    assert expected_lang in lang_findings[0].fields.get("languages", [])


def test_dual_node_lockfile_and_bun_lock_repo_passes_preflight() -> None:
    files = {
        "repo/package.json": b'{"name": "dual-agent"}\n',
        "package-lock.json": b"{}\n",
        "bun.lock": b"# bun lock\n",
        "repo/index.ts": b"console.log('ok');\n",
    }
    inspection = inspect_source(_tar_gz_bytes(files))
    lang_findings = [f for f in inspection.findings if f.id == "source.language"]
    assert len(lang_findings) == 1
    assert lang_findings[0].status == "pass"
    assert "node" in lang_findings[0].fields.get("languages", [])


def test_runtime_bun_toolchain_missing_diagnoses_as_environment_not_agent_code() -> (
    None
):
    diagnosis = diagnose_build_failure(
        {
            "code": "runtime_bun_toolchain_missing",
            "message": "Bun toolchain is not installed in the build sandbox.",
            "details": {"process_logs": "build/build_failed: bun: command not found"},
        }
    )
    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert diagnosis["code"] == "runtime_bun_toolchain_missing"
    assert "bun" in diagnosis["title"].lower()
    assert "agent code" not in diagnosis["title"].lower()


def test_runtime_unsupported_diagnoses_as_environment_not_agent_code() -> None:
    diagnosis = diagnose_build_failure(
        {
            "code": "runtime_unsupported",
            "message": "Unsupported runtime requested by repository.",
        }
    )
    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert diagnosis["code"] == "runtime_unsupported"
    assert "unsupported" in diagnosis["title"].lower()


def test_nested_subfolder_with_root_bun_lock_blocks_source_language() -> None:
    archive = _tar_gz_bytes(
        {
            "bun.lock": b"# bun lock\n",
            "agent/index.ts": b"console.log('hi');\n",
        }
    )
    inspection = inspect_source(archive, subfolder="agent")
    lang_finding = next(f for f in inspection.findings if f.id == "source.language")
    assert lang_finding.status == "block"
    assert lang_finding.reason_code == "language_unsupported"
    assert lang_finding.fields.get("language") == "Bun"


def test_nested_subfolder_with_root_bun_and_node_lockfile_passes() -> None:
    archive = _tar_gz_bytes(
        {
            "bun.lock": b"# bun lock\n",
            "package-lock.json": b"{}\n",
            "agent/index.ts": b"console.log('hi');\n",
        }
    )
    inspection = inspect_source(archive, subfolder="agent")
    lang_finding = next(f for f in inspection.findings if f.id == "source.language")
    assert lang_finding.status == "pass"
    assert "node" in lang_finding.fields["languages"]
