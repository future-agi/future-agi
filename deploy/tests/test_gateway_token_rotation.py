"""AGENTCC_ADMIN_TOKEN / AGENTCC_INTERNAL_API_KEY replacement on upgrades.

The LLM gateway refuses to start on either credential when it is or contains
a default published in this repository (publishedAdminTokens in
agentcc-gateway/internal/config/admin_token.go). bin/install
(bin/lib/secrets.sh and bin/lib/secrets.ps1, which read
bin/lib/published-gateway-tokens.txt) and bin/update
(deploy/update/gateway_tokens.py) replace such a value, and an empty one on
Distributed, where Compose falls back to the published default.

These tests keep the four copies of the published list equal, run one case
table against the shell, PowerShell and Python rules, and exercise
write_secrets and the updater step. No value is ever printed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import pytest
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.tests.test_update_apply import BACKUP, UpdaterCase  # noqa: E402
from deploy.update import gateway_tokens  # noqa: E402
from deploy.update.apply import Blocked, Updater  # noqa: E402
from deploy.update.contracts import ReasonCode  # noqa: E402
from deploy.update.envfile import read_env  # noqa: E402
from deploy.update.orchestrator import GuardRefused  # noqa: E402
from deploy.update.receipt import secret_values  # noqa: E402
from deploy.update.settings import load_settings  # noqa: E402

LIB = ROOT / "bin/lib"
DATA_FILE = LIB / "published-gateway-tokens.txt"
GO_POLICY = ROOT / "agentcc-gateway/internal/config/admin_token.go"
DJANGO_POLICY = ROOT / "futureagi/agentcc/admin_token.py"
ADMIN = "AGENTCC_ADMIN_TOKEN"
INTERNAL = "AGENTCC_INTERNAL_API_KEY"
NAMES = (ADMIN, INTERNAL)
HEX64 = re.compile(r"[0-9a-f]{64}")
NOTICE = "Generated a new {}"
OPERATOR_ADMIN = "9f2c4e7a1b8d3f6e0a5c2b9d4e7f1a3c6b8d0e2f4a6c8e1b3d5f7a9c2e4b6d8f"
OPERATOR_INTERNAL = "a-long-passphrase-for-your-org-that-nobody-guesses-81f3"
PLACEHOLDER = "CHANGEME-set-by-bin-install"
# Contains a published default in another case: the gateway refuses it too.
PADDED = "Prod-AGENTCC-ADMIN-SECRET-2026-0001"


def go_published() -> tuple[str, ...]:
    text = GO_POLICY.read_text(encoding="utf-8")
    block = re.search(
        r"^var publishedAdminTokens = \[\]string\{\n(.*?)^\}", text, re.M | re.S
    )
    assert block, f"{GO_POLICY.name} no longer declares publishedAdminTokens"
    return tuple(re.findall(r'^\s*"([^"]*)",', block.group(1), re.M))


def django_published() -> tuple[str, ...]:
    text = DJANGO_POLICY.read_text(encoding="utf-8")
    block = re.search(r"^PUBLISHED_ADMIN_TOKENS = \(\n(.*?)^\)", text, re.M | re.S)
    assert block, f"{DJANGO_POLICY.name} no longer declares PUBLISHED_ADMIN_TOKENS"
    return tuple(re.findall(r'^\s*"([^"]*)",', block.group(1), re.M))


def file_published() -> tuple[str, ...]:
    lines = DATA_FILE.read_text(encoding="utf-8").splitlines()
    return tuple(line for line in lines if line and not line.startswith("#"))


# --------------------------------------------------------------------------
# The published list: one policy, four copies
# --------------------------------------------------------------------------


def test_every_copy_of_the_published_list_equals_the_gateway_list() -> None:
    expected = go_published()
    assert len(expected) >= 7, expected
    assert file_published() == expected
    assert gateway_tokens.PUBLISHED == expected
    assert django_published() == expected


def test_the_published_list_is_lower_case_and_needs_no_escaping() -> None:
    for entry in file_published():
        assert entry == entry.lower() == entry.strip(), entry
        assert not entry.startswith("#"), entry
        # Matched as a literal substring by bash [[ == *"$entry"* ]].
        assert not set(entry) & set("*?[]\\'\"$`"), entry


def test_both_installers_read_the_shared_file() -> None:
    for name in ("secrets.sh", "secrets.ps1"):
        assert DATA_FILE.name in (LIB / name).read_text(encoding="utf-8"), name


# --------------------------------------------------------------------------
# One rule: the shell, PowerShell and Python decide alike
# --------------------------------------------------------------------------

RULE_CASES = (
    ("", True, True),
    ("", False, False),
    (PLACEHOLDER, False, True),
    (PLACEHOLDER, True, True),
    (PADDED, False, True),
    ("x" * 8 + "local-dev-only-shared-secret-replace-me", True, True),
    ("LOCAL-DEV-ONLY-ADMIN-TOKEN-REPLACE-ME", False, True),
    (OPERATOR_ADMIN, True, False),
    (OPERATOR_ADMIN, False, False),
    (OPERATOR_INTERNAL, True, False),
    *((entry, False, True) for entry in go_published()),
)


def shell_rule(value: str, distributed: bool) -> bool:
    script = (
        '. "$1/bin/lib/env.sh"\n. "$1/bin/lib/secrets.sh"\n'
        'gateway_token_replaceable "$2" "$3"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script, "-", str(ROOT), value, str(int(distributed))],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr
    return result.returncode == 0


def power_shell_rule(value: str, distributed: bool) -> bool:
    script = (
        f". '{LIB / 'env.ps1'}'; . '{LIB / 'secrets.ps1'}'\n"
        "if (Test-ReplaceableGatewayToken $env:RULE_VALUE "
        f"${str(distributed).lower()}) {{ exit 0 }} else {{ exit 1 }}\n"
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
        env={
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
            "RULE_VALUE": value,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode in (0, 1), result.stdout + result.stderr
    return result.returncode == 0


@pytest.mark.parametrize(("value", "distributed", "replaced"), RULE_CASES)
def test_the_shell_and_python_rules_agree(
    value: str, distributed: bool, replaced: bool
) -> None:
    assert gateway_tokens.replaced(value, distributed=distributed) is replaced
    assert shell_rule(value, distributed) is replaced


@pytest.mark.parametrize(("value", "distributed", "replaced"), RULE_CASES)
def test_the_power_shell_rule_agrees(
    value: str, distributed: bool, replaced: bool
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    if not value:
        # Windows cannot hold an empty environment variable; covered below.
        pytest.skip("an empty value cannot travel through the environment")
    assert power_shell_rule(value, distributed) is replaced


def test_unset_counts_as_empty_in_python() -> None:
    assert gateway_tokens.replaced(None, distributed=True) is True
    assert gateway_tokens.replaced(None, distributed=False) is False


# --------------------------------------------------------------------------
# bin/install: write_secrets (bash and PowerShell)
# --------------------------------------------------------------------------

BASE = """# Keep this comment and unrelated settings.
SECRET_KEY=synthetic-login-secret
PG_PASSWORD=synthetic-postgres-password
MINIO_ROOT_PASSWORD=synthetic-minio-password
CH_PASSWORD=synthetic-clickhouse-password
FI_API_SECRET_PEPPER=synthetic-operator-pepper-0123456789abcdef
INTEGRATION_ENCRYPTION_KEY=synthetic-existing-encryption-key
GATEWAY_POOL_MASTER_KEY=synthetic-existing-gateway-pool-key
AGENTCC_WEBHOOK_SECRET=synthetic-webhook-value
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


def seed(directory: Path, lines: str = "") -> Path:
    path = directory / ".env"
    path.write_text(BASE + lines, encoding="utf-8")
    path.chmod(0o600)
    return path


def run_writer(
    directory: Path,
    writer: str,
    *,
    fresh: bool = False,
    distributed: bool = False,
    inherited: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    if writer == "bash":
        script = f"""
set -eEuo pipefail
umask 022
. '{LIB / "env.sh"}'
. '{LIB / "secrets.sh"}'
ok() {{ printf '%s\\n' "$*"; }}
warn() {{ printf '%s\\n' "$*" >&2; }}
preflight_fail() {{ exit 90; }}
docker() {{ exit 91; }}
clickhouse_running_password() {{ return 1; }}
write_secrets {int(fresh)} {int(distributed)} futureagi
"""
        command = ["bash", "-c", script]
    else:
        script = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. '{LIB / "env.ps1"}'
. '{LIB / "secrets.ps1"}'
function Ok {{ param($m) Write-Output $m }}
function Warn {{ param($m) Write-Output $m }}
function Fail-Preflight {{ throw 'Unexpected preflight' }}
function docker {{ throw 'Docker must not run' }}
function Get-ClickHouseRunningPassword {{ return $null }}
Write-Secrets ${str(fresh).lower()} ${str(distributed).lower()} futureagi
"""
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
        timeout=60,
        check=False,
    )


def values(directory: Path) -> dict[str, str | None]:
    return dict(dotenv_values(directory / ".env", interpolate=False))


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def assert_replaced(directory, result, names, old=()):
    assert result.returncode == 0, output(result)
    after = values(directory)
    for name in names:
        assert HEX64.fullmatch(after.get(name) or ""), name
        assert NOTICE.format(name) in output(result), name
        assert after[name] not in output(result), name
    for value in old:
        assert value not in output(result)
    return after


def test_an_old_distributed_install_gets_both(tmp_path: Path, writer: str) -> None:
    # Made before the installer generated them: .env has neither, or both
    # empty after the example merge, and Compose used the published defaults.
    for lines in ("", f"{ADMIN}=\n{INTERNAL}=\n"):
        seed(tmp_path, lines)
        result = run_writer(tmp_path, writer, distributed=True)
        first = assert_replaced(tmp_path, result, NAMES)
        assert first[ADMIN] != first[INTERNAL]
        assert (tmp_path / ".env").read_text(encoding="utf-8").startswith(BASE)

        again = run_writer(tmp_path, writer, distributed=True)
        assert again.returncode == 0, output(again)
        assert values(tmp_path) == first
        assert "Generated a new" not in output(again)


def test_standalone_keeps_empty_keys_its_start_script_fills(
    tmp_path: Path, writer: str
) -> None:
    for lines in ("", f"{ADMIN}=\n{INTERNAL}=\n"):
        path = seed(tmp_path, lines)
        before = path.read_bytes()
        result = run_writer(tmp_path, writer)
        assert result.returncode == 0, output(result)
        assert path.read_bytes() == before
        assert "Generated a new" not in output(result)


def test_published_placeholder_and_padded_values_are_replaced(
    tmp_path: Path, writer: str
) -> None:
    for distributed in (False, True):
        for admin, internal in (
            ("local-dev-only-admin-token-replace-me", PLACEHOLDER),
            (PADDED, "fi-internal-dev-key-change-in-prod"),
            ("agentcc-admin-secret", "local-dev-only-shared-secret-replace-me"),
        ):
            seed(tmp_path, f"{ADMIN}={admin}\n{INTERNAL}={internal}\n")
            result = run_writer(tmp_path, writer, distributed=distributed)
            assert_replaced(tmp_path, result, NAMES, old=(admin, internal))


def test_a_fresh_install_replaces_a_published_value_too(
    tmp_path: Path, writer: str
) -> None:
    seed(tmp_path, f"{ADMIN}=agentcc-admin-secret\n{INTERNAL}={OPERATOR_INTERNAL}\n")
    result = run_writer(tmp_path, writer, fresh=True, distributed=True)
    after = assert_replaced(tmp_path, result, (ADMIN,), old=("agentcc-admin-secret",))
    assert after[INTERNAL] == OPERATOR_INTERNAL


def test_operator_values_are_kept_byte_for_byte(tmp_path: Path, writer: str) -> None:
    for distributed in (False, True):
        path = seed(
            tmp_path, f"{ADMIN}={OPERATOR_ADMIN}\n{INTERNAL}={OPERATOR_INTERNAL}\n"
        )
        before = path.read_bytes()
        result = run_writer(tmp_path, writer, distributed=distributed)
        assert result.returncode == 0, output(result)
        assert path.read_bytes() == before
        assert "Generated a new" not in output(result)


def test_a_refused_shell_export_stops_without_writing(
    tmp_path: Path, writer: str
) -> None:
    path = seed(tmp_path)
    before = path.read_bytes()
    result = run_writer(
        tmp_path, writer, distributed=True, inherited={ADMIN: "agentcc-admin-secret"}
    )
    assert result.returncode != 0
    assert f"unset {ADMIN}" in output(result) or f"Env:{ADMIN}" in output(result)
    assert "agentcc-admin-secret" not in output(result)
    assert path.read_bytes() == before


def test_a_refused_second_key_shell_export_does_not_partially_rewrite_first_key(
    tmp_path: Path, writer: str
) -> None:
    path = seed(tmp_path, f"{ADMIN}={PLACEHOLDER}\n")
    before = path.read_bytes()
    result = run_writer(
        tmp_path,
        writer,
        distributed=True,
        inherited={INTERNAL: "fi-internal-dev-key-change-in-prod"},
    )
    assert result.returncode != 0
    assert f"unset {INTERNAL}" in output(result) or f"Env:{INTERNAL}" in output(result)
    assert "fi-internal-dev-key-change-in-prod" not in output(result)
    assert "Generated a new" not in output(result)
    assert path.read_bytes() == before


def test_an_unwritable_second_key_does_not_partially_rewrite_first_key(
    tmp_path: Path, writer: str
) -> None:
    path = seed(
        tmp_path,
        f'{ADMIN}={PLACEHOLDER}\n{INTERNAL}="{PLACEHOLDER}\nsecond-line"\n',
    )
    before = path.read_bytes()
    result = run_writer(tmp_path, writer, distributed=True)
    assert result.returncode != 0
    assert INTERNAL in output(result)
    assert "Generated a new" not in output(result)
    assert path.read_bytes() == before


def test_an_operator_shell_export_wins_and_the_file_keeps_its_key(
    tmp_path: Path, writer: str
) -> None:
    seed(tmp_path)
    result = run_writer(
        tmp_path, writer, distributed=True, inherited={ADMIN: OPERATOR_ADMIN}
    )
    after = assert_replaced(tmp_path, result, (INTERNAL,))
    assert ADMIN not in after
    assert OPERATOR_ADMIN not in output(result)


def test_an_interpolated_value_is_left_alone(tmp_path: Path) -> None:
    path = seed(
        tmp_path, f"{ADMIN}=${{ADMIN_FROM_ELSEWHERE}}\n{INTERNAL}={OPERATOR_INTERNAL}\n"
    )
    before = path.read_bytes()
    result = run_writer(tmp_path, "bash", distributed=True)
    assert result.returncode == 0, output(result)
    assert path.read_bytes() == before
    assert f"{ADMIN} in .env holds a $" in output(result)


# --------------------------------------------------------------------------
# bin/update: deploy/update/gateway_tokens.py and the apply step
# --------------------------------------------------------------------------


class GatewayTokensPolicyTests(unittest.TestCase):
    def test_pending_names_follow_the_rule_and_skip_shell_exports(self):
        self.assertEqual(gateway_tokens.pending({}, {}, distributed=True), list(NAMES))
        self.assertEqual(gateway_tokens.pending({}, {}, distributed=False), [])
        env = {ADMIN: PADDED, INTERNAL: OPERATOR_INTERNAL}
        for distributed in (False, True):
            self.assertEqual(
                gateway_tokens.pending(env, {}, distributed=distributed), [ADMIN]
            )
        self.assertEqual(
            gateway_tokens.pending({}, {ADMIN: OPERATOR_ADMIN}, distributed=True),
            [INTERNAL],
        )

    def test_a_shell_export_the_rule_replaces_is_refused_by_name_only(self):
        with self.assertRaises(gateway_tokens.GatewayTokensRefused) as caught:
            gateway_tokens.pending(
                {ADMIN: OPERATOR_ADMIN}, {INTERNAL: PLACEHOLDER}, distributed=False
            )
        self.assertIn(INTERNAL, str(caught.exception))
        self.assertNotIn(PLACEHOLDER, str(caught.exception))
        self.assertNotIn(OPERATOR_ADMIN, str(caught.exception))

    def test_new_tokens_are_64_hex(self):
        self.assertRegex(gateway_tokens.new_token(), HEX64)


class GatewayTokensUpdaterTests(UpdaterCase):
    def with_lines(self, extra: str = "", mode: str = "standalone") -> None:
        """Rebuild the world without either credential, then add these lines."""

        self.build(mode)
        text = self.env_bytes().decode("utf-8")
        text = re.sub(rf"(?m)^(?:{ADMIN}|{INTERNAL})=.*\n", "", text) + extra
        self.env_path.write_bytes(text.encode("utf-8"))
        self.original = self.env_bytes()
        self.inst.reload_env()
        self.state.secrets = secret_values(read_env(self.env_path))

    def run_apply(self, *, stage=False, dry_run=False, updater=None):
        plan = self.plan()
        return (updater or self.updater()).apply(
            lambda _history: plan,
            {"version": plan["target_version"]},
            allow_no_backup=False,
            backup_command=BACKUP,
            dry_run=dry_run,
            stage=stage,
        )

    def guarded(self):
        owner = self
        owner.boundaries = []

        class Guard:
            def validate(self, boundary, context):
                owner.boundaries.append(boundary)

        settings = load_settings(
            self.root, {"FUTURE_AGI_UPDATE_BACKUP_COMMAND": BACKUP}, environ={}
        )
        return Updater(
            self.inst,
            settings,
            self.state,
            out=self.out,
            readiness=self.ready,
            hook_runner=self.hook,
            automation_guard=Guard(),
            guard_context=lambda engine: "locked",
        )

    def test_a_distributed_install_without_them_gets_both_after_the_backup(self):
        self.with_lines(mode="distributed")
        self.apply()
        env = read_env(self.env_path)
        for name in NAMES:
            self.assertRegex(env[name], HEX64)
            self.assertNotIn(env[name], self.out.getvalue())
            self.assertNotIn(env[name].encode(), self.hook.observed[0]["env"])
            self.assertNotIn(env[name], str(self.last_receipt()))
        self.assertIn(f"Set {ADMIN} and {INTERNAL} to new values", self.out.getvalue())
        self.assertEqual(self.last_receipt()["status"], "succeeded")

        first = {name: env[name] for name in NAMES}
        self.out.seek(0)
        self.out.truncate(0)
        self.apply(self.plan(target="v1.2.0"))
        self.assertEqual({name: self.env_value(name) for name in NAMES}, first)
        self.assertNotIn("to new values", self.out.getvalue())

    def test_standalone_keeps_empty_keys_and_replaces_a_published_one(self):
        self.with_lines()
        self.apply()
        env = read_env(self.env_path)
        self.assertNotIn(ADMIN, env)
        self.assertNotIn(INTERNAL, env)
        self.assertNotIn("to new values", self.out.getvalue())

        self.with_lines(f"{ADMIN}=local-dev-only-admin-token-replace-me\n")
        self.apply()
        env = read_env(self.env_path)
        self.assertRegex(env[ADMIN], HEX64)
        self.assertNotIn(INTERNAL, env)
        self.assertNotIn("local-dev-only-admin-token-replace-me", self.out.getvalue())

    def test_operator_values_are_kept_byte_for_byte(self):
        self.with_lines(
            f"{ADMIN}={OPERATOR_ADMIN}\n{INTERNAL}={OPERATOR_INTERNAL}\n",
            mode="distributed",
        )
        self.apply()
        self.assertEqual(
            self.env_bytes(), self.with_versions(self.plan()["env_changes"])
        )
        self.assertNotIn("to new values", self.out.getvalue())

    def test_dry_run_and_stage_write_nothing(self):
        published = f"{ADMIN}=local-dev-only-admin-token-replace-me\n"
        self.with_lines(published)
        self.run_apply(dry_run=True)
        self.assertEqual(self.env_bytes(), self.original)
        self.with_lines(published)
        self.run_apply(stage=True)
        env = read_env(self.env_path)
        self.assertEqual(env[ADMIN], "local-dev-only-admin-token-replace-me")
        self.assertNotIn(INTERNAL, env)
        self.assertNotIn("to new values", self.out.getvalue())

    def test_a_refused_shell_export_blocks_before_anything_changes(self):
        self.with_lines(mode="distributed")
        self.inst.environ[ADMIN] = "agentcc-admin-secret"
        with self.assertRaises(Blocked) as caught:
            self.apply()
        self.assertIn(ADMIN, str(caught.exception))
        self.assertNotIn("agentcc-admin-secret", str(caught.exception))
        self.assertEqual(self.env_bytes(), self.original)

    def test_unattended_runs_refuse_with_required_env_missing(self):
        self.with_lines(f"{ADMIN}={PLACEHOLDER}\n")
        with self.assertRaises(GuardRefused) as caught:
            self.apply(updater=self.guarded())
        self.assertEqual(caught.exception.reason_code, ReasonCode.REQUIRED_ENV_MISSING)
        self.assertEqual(self.env_bytes(), self.original)

    def test_unattended_runs_with_operator_values_go_ahead(self):
        self.with_lines(f"{ADMIN}={OPERATOR_ADMIN}\n")
        self.apply(updater=self.guarded())
        self.assertEqual(self.last_receipt()["status"], "succeeded")
        self.assertEqual(self.env_value(ADMIN), OPERATOR_ADMIN)

    def test_production_is_left_to_deploy_setup(self):
        self.with_lines(f"{ADMIN}=agentcc-admin-secret\n", mode="production")
        updater = self.updater()
        self.inst.environ[INTERNAL] = "agentcc-admin-secret"
        self.assertIsNone(updater._gateway_tokens_refusal())
        self.assertFalse(updater._set_gateway_tokens())
        self.assertEqual(self.env_bytes(), self.original)
