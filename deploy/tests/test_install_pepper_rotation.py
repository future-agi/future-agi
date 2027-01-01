"""Exercise bin/lib/secrets.sh and bin/lib/secrets.ps1 FI_API_SECRET_PEPPER generation and rotation."""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values
from dotenv.parser import parse_stream

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "bin/lib"
CURRENT = "FI_API_SECRET_PEPPER"
RETIRED = "FI_API_SECRET_PEPPERS_RETIRED"
PUBLISHED = "local-dev-only-api-secret-pepper-replace-me"
ROTATED_NOTICE = "Rotated FI_API_SECRET_PEPPER (the previous value moved to retired)"
FRESH_NOTICE = "Generated FI_API_SECRET_PEPPER"

BASE = """# Keep this comment and unrelated settings.
SECRET_KEY=synthetic-login-secret
PG_PASSWORD=synthetic-postgres-password
MINIO_ROOT_PASSWORD=synthetic-minio-password
AGENTCC_INTERNAL_API_KEY=synthetic-gateway-key
AGENTCC_ADMIN_TOKEN=synthetic-admin-token
CH_PASSWORD=synthetic-clickhouse-password
INTEGRATION_ENCRYPTION_KEY=synthetic-existing-encryption-key
GATEWAY_POOL_MASTER_KEY=synthetic-existing-gateway-pool-key
AGENTCC_WEBHOOK_SECRET=synthetic-webhook-secret
CODE_EXECUTOR_API_TOKEN=synthetic-executor-token
AGENTCC_MCP_STATE_KEYS=synthetic-configured-mcp-state-key
FI_COLLECTOR_ADMIN_TOKEN=synthetic-collector-token
REDIS_PASSWORD=synthetic-redis-password
SQL_WORKBENCH_CH_USER=futureagi_sql_service
SQL_WORKBENCH_CH_PASSWORD=synthetic-workbench-password
"""


@pytest.fixture(params=["bash", "powershell"])
def writer(request: pytest.FixtureRequest) -> str:
    if request.param == "powershell" and shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    return str(request.param)


def seed(
    directory: Path, current: str | None = None, retired: str | None = None
) -> Path:
    content = BASE
    if current is not None:
        content += f"{CURRENT}={current}\n"
    if retired is not None:
        content += f"{RETIRED}={retired}\n"
    path = directory / ".env"
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def parsed_values(path: Path) -> dict[str, str | None]:
    with path.open(encoding="utf-8") as stream:
        assert not any(binding.error for binding in parse_stream(stream))
    return dict(dotenv_values(path, interpolate=False))


def values_from_base() -> list[str]:
    return [line.split("=", 1)[1] for line in BASE.splitlines() if "=" in line]


def run_writer(
    directory: Path,
    writer: str,
    *,
    fresh: bool = False,
    fail_generator: bool = False,
    inherited: dict[str, str] | None = None,
    distributed: bool = False,
) -> subprocess.CompletedProcess[str]:
    if writer == "bash":
        script = f"""
set -eEuo pipefail
umask 022
. '{LIB / "env.sh"}'
. '{LIB / "secrets.sh"}'
exec 3>install.log
ok() {{ printf '%s\\n' "$*"; printf '%s\\n' "$*" >&3; }}
warn() {{ printf '%s\\n' "$*" >&2; printf '%s\\n' "$*" >&3; }}
preflight_fail() {{ exit 90; }}
docker() {{ exit 91; }}
clickhouse_running_password() {{ return 1; }}
"""
        if fail_generator:
            script += "gen_secret() { return 42; }\n"
        script += f"write_secrets {int(fresh)} {int(distributed)} futureagi\n"
        command = ["bash", "-c", script]
    else:
        script = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. '{LIB / "env.ps1"}'
. '{LIB / "secrets.ps1"}'
function Ok {{ param($m) Write-Output $m; Add-Content install.log $m }}
function Warn {{ param($m) Write-Output $m; Add-Content install.log $m }}
function Fail-Preflight {{ throw 'Unexpected preflight' }}
function docker {{ throw 'Docker must not run' }}
function Get-ClickHouseRunningPassword {{ return $null }}
"""
        if fail_generator:
            script += "function New-HexSecret { throw 'Generator failed' }\n"
        script += f"Write-Secrets ${str(fresh).lower()} ${str(distributed).lower()} futureagi\n"
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script]
    return subprocess.run(
        command,
        cwd=directory,
        env={
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")},
            **(inherited or {}),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def assert_rotated(
    directory: Path,
    result: subprocess.CompletedProcess[str],
    *,
    retired: str = PUBLISHED,
) -> dict[str, str | None]:
    assert result.returncode == 0, result.stderr
    path = directory / ".env"
    after = parsed_values(path)
    pepper_val = after.get(CURRENT) or ""
    assert re.fullmatch(r"[0-9a-f]{64}", pepper_val), "new 32-byte hex pepper missing"
    assert after.get(RETIRED) == retired
    assert path.read_text(encoding="utf-8").startswith(BASE)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    output = (
        result.stdout
        + result.stderr
        + (directory / "install.log").read_text(encoding="utf-8")
    )
    assert ROTATED_NOTICE in result.stdout
    for secret in [pepper_val, *retired.split(","), *values_from_base()]:
        assert secret not in output, "secret value was logged"
    return after


@pytest.mark.parametrize(
    ("current", "expected_retired"),
    [
        (None, PUBLISHED),
        ("", PUBLISHED),
        (PUBLISHED, PUBLISHED),
        ("CHANGEME-api-secret-pepper", "CHANGEME-api-secret-pepper"),
    ],
    ids=["unset", "empty", "published-default", "changeme-placeholder"],
)
def test_upgrade_rotates_weak_pepper_and_retires_previous(
    tmp_path: Path, writer: str, current: str | None, expected_retired: str
) -> None:
    seed(tmp_path, current)
    assert_rotated(
        tmp_path, run_writer(tmp_path, writer, fresh=False), retired=expected_retired
    )


@pytest.mark.parametrize(
    "custom",
    [
        "a" * 64,
        PUBLISHED.upper(),
        PUBLISHED + "-custom",
        "#operator-pepper",
    ],
    ids=["random", "different-case", "suffix", "leading-hash"],
)
def test_upgrade_preserves_custom_pepper_untouched(
    tmp_path: Path, writer: str, custom: str
) -> None:
    path = seed(tmp_path, custom, "existing-retired")
    before, modified = path.read_bytes(), path.stat().st_mtime_ns
    result = run_writer(tmp_path, writer, fresh=False)
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == modified
    assert ROTATED_NOTICE not in result.stdout + result.stderr
    assert custom not in result.stdout + result.stderr


def test_upgrade_rerun_is_idempotent(tmp_path: Path, writer: str) -> None:
    path = seed(tmp_path, PUBLISHED)
    assert_rotated(tmp_path, run_writer(tmp_path, writer, fresh=False))
    before, modified = path.read_bytes(), path.stat().st_mtime_ns
    result = run_writer(tmp_path, writer, fresh=False)
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == modified
    assert ROTATED_NOTICE not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("retired", "expected"),
    [
        ("", PUBLISHED),
        ("first,second", f"first,second,{PUBLISHED}"),
        (f"first,{PUBLISHED},second", f"first,{PUBLISHED},second"),
        (f"first,{PUBLISHED},first,{PUBLISHED},second", f"first,{PUBLISHED},second"),
        (f" first , , {PUBLISHED} , second ,", f"first,{PUBLISHED},second"),
    ],
    ids=["empty", "append", "already-retired", "dedupe", "whitespace"],
)
def test_upgrade_preserves_and_dedupes_existing_retired_peppers(
    tmp_path: Path, writer: str, retired: str, expected: str
) -> None:
    seed(tmp_path, PUBLISHED, retired)
    assert_rotated(
        tmp_path, run_writer(tmp_path, writer, fresh=False), retired=expected
    )


@pytest.mark.parametrize(
    "current", [None, "", PUBLISHED, "CHANGEME-set-by-bin-install"]
)
def test_fresh_install_generates_without_retiring_default(
    tmp_path: Path, writer: str, current: str | None
) -> None:
    path = seed(tmp_path, current)
    result = run_writer(tmp_path, writer, fresh=True)
    assert result.returncode == 0, result.stderr
    after = parsed_values(path)
    pepper_val = after.get(CURRENT) or ""
    assert re.fullmatch(r"[0-9a-f]{64}", pepper_val)
    assert not after.get(RETIRED)
    assert FRESH_NOTICE in result.stdout
    assert pepper_val not in result.stdout + result.stderr
    # Re-running after fresh install is a no-op.
    before, modified = path.read_bytes(), path.stat().st_mtime_ns
    again = run_writer(tmp_path, writer, fresh=False)
    assert again.returncode == 0, again.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == modified


def test_shell_export_of_weak_pepper_or_retired_refuses_without_modifying_env(
    tmp_path: Path, writer: str
) -> None:
    path = seed(tmp_path, PUBLISHED)
    before = path.read_bytes()
    res1 = run_writer(tmp_path, writer, fresh=False, inherited={CURRENT: PUBLISHED})
    assert res1.returncode != 0
    assert path.read_bytes() == before
    res2 = run_writer(tmp_path, writer, fresh=False, inherited={RETIRED: "old-val"})
    assert res2.returncode != 0
    assert path.read_bytes() == before


def test_generator_failure_leaves_env_unchanged(tmp_path: Path, writer: str) -> None:
    path = seed(tmp_path, PUBLISHED)
    before = path.read_bytes()
    result = run_writer(tmp_path, writer, fresh=False, fail_generator=True)
    assert result.returncode != 0
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "extra",
    [
        "EXTRA_NOTE: hello\n",
        'CLICKHOUSE_PASSWORD="line1\nline2"\n',
        'OTHER="x" ANOTHER=1\n',
    ],
    ids=["colon-line", "multiline-quoted", "after-closing-quote"],
)
def test_compose_valid_unrelated_lines_preserve_custom_and_rotate_weak_pepper(
    tmp_path: Path, writer: str, extra: str
) -> None:
    custom = "b" * 64
    path = tmp_path / ".env"
    custom_text = BASE + extra + f"{CURRENT}={custom}\n"
    path.write_text(custom_text, encoding="utf-8")
    path.chmod(0o600)
    res_custom = run_writer(tmp_path, writer, fresh=False)
    assert res_custom.returncode == 0, res_custom.stderr
    assert path.read_text(encoding="utf-8") == custom_text

    weak_text = BASE + extra + f"{CURRENT}={PUBLISHED}\n"
    path.write_text(weak_text, encoding="utf-8")
    path.chmod(0o600)
    res_weak = run_writer(tmp_path, writer, fresh=False)
    assert res_weak.returncode == 0, res_weak.stderr
    after_text = path.read_text(encoding="utf-8")
    assert extra in after_text
    assert re.search(rf"(?m)^{CURRENT}=[0-9a-f]{{64}}$", after_text)
    assert re.search(rf"(?m)^{RETIRED}='?{re.escape(PUBLISHED)}'?$", after_text)


@pytest.mark.parametrize(
    "bad_line",
    [
        f"{CURRENT}=${{OTHER_PEPPER}}\n",
        f'{CURRENT}="escaped\\pepper"\n',
        f"{CURRENT}='unclosed-pepper\n",
    ],
    ids=["interpolation", "double-quote-escape", "unclosed-quote"],
)
def test_unsafe_pepper_definition_refuses_without_modifying_env(
    tmp_path: Path, writer: str, bad_line: str
) -> None:
    path = tmp_path / ".env"
    content = BASE + bad_line
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    before = path.read_bytes()
    res = run_writer(tmp_path, writer, fresh=False)
    assert res.returncode != 0
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "weak",
    ["short", "x" * 31],
    ids=["short", "31-chars"],
)
def test_fresh_install_replaces_short_pepper_without_retiring(
    tmp_path: Path, writer: str, weak: str
) -> None:
    path = seed(tmp_path, weak)
    result = run_writer(tmp_path, writer, fresh=True)
    assert result.returncode == 0, result.stderr
    after = parsed_values(path)
    pepper_val = after.get(CURRENT) or ""
    assert re.fullmatch(r"[0-9a-f]{64}", pepper_val)
    assert len(pepper_val) >= 32
    assert not after.get(RETIRED)
    assert FRESH_NOTICE in result.stdout
    assert pepper_val not in result.stdout + result.stderr
    # Re-running after fresh install is byte-for-byte idempotent.
    before, modified = path.read_bytes(), path.stat().st_mtime_ns
    again = run_writer(tmp_path, writer, fresh=True)
    assert again.returncode == 0, again.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == modified


@pytest.mark.parametrize(
    ("fresh", "distributed", "stored", "generated"),
    [
        (True, False, "", True),
        (True, True, "", True),
        (False, True, "", True),
        # Its start script keeps the key in use on the data volume, and a key
        # in .env would win over that one.
        (False, False, "", False),
        # A placeholder never encrypted anything.
        (False, False, "CHANGEME-encryption-key", True),
    ],
    ids=[
        "fresh-standalone",
        "fresh-distributed",
        "existing-distributed",
        "existing-standalone",
        "existing-standalone-placeholder",
    ],
)
def test_an_existing_standalone_install_never_gets_a_new_encryption_key(
    tmp_path: Path,
    writer: str,
    fresh: bool,
    distributed: bool,
    stored: str,
    generated: bool,
) -> None:
    name = "INTEGRATION_ENCRYPTION_KEY"
    path = seed(tmp_path, "a" * 64)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            f"{name}=synthetic-existing-encryption-key\n", f"{name}={stored}\n"
        ),
        encoding="utf-8",
    )
    result = run_writer(tmp_path, writer, fresh=fresh, distributed=distributed)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    key = parsed_values(path).get(name) or ""
    if generated:
        assert len(base64.urlsafe_b64decode(key)) == 32
        assert f"Generated {name}" in output
        assert key not in output
    else:
        assert key == ""
        assert f"Generated {name}" not in output
        assert "/data/.integration-encryption-key" in output


@pytest.mark.parametrize(
    "custom",
    ["c" * 32, "d" * 64],
    ids=["exact-32-chars", "64-chars"],
)
def test_fresh_install_preserves_custom_32_plus_char_pepper_idempotently(
    tmp_path: Path, writer: str, custom: str
) -> None:
    path = seed(tmp_path, custom)
    before, modified = path.read_bytes(), path.stat().st_mtime_ns
    result = run_writer(tmp_path, writer, fresh=True)
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == modified
    assert FRESH_NOTICE not in result.stdout + result.stderr
    assert custom not in result.stdout + result.stderr


def test_fresh_install_refuses_short_shell_exported_pepper_and_accepts_32_plus(
    tmp_path: Path, writer: str
) -> None:
    path = seed(tmp_path, None)
    before = path.read_bytes()
    short_res = run_writer(
        tmp_path, writer, fresh=True, inherited={CURRENT: "too-short-shell-pepper"}
    )
    assert short_res.returncode != 0
    assert path.read_bytes() == before
    assert "too-short-shell-pepper" not in short_res.stdout + short_res.stderr

    ok_pepper = "e" * 32
    ok_res = run_writer(tmp_path, writer, fresh=True, inherited={CURRENT: ok_pepper})
    assert ok_res.returncode == 0, ok_res.stderr
    assert path.read_bytes() == before
    assert ok_pepper not in ok_res.stdout + ok_res.stderr
