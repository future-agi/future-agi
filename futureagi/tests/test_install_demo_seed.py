"""The installers give the first admin the demo workspace a new sign-up gets.

Right after create_user makes (or finds) the account captured at the prompt or
from FAGI_ADMIN_*, bin/install and bin/install.ps1 run
``manage.py seed_demo_workspace --admin-email <that account> --wait 120`` in the
app service. The command changes the database, so it runs only in explicit
local mode: the installer passes the caller's NO_STARTUP_DB_MUTATIONS through
(false when unset) and never the operator pair (SERVICE_TYPE=bootstrap,
STARTUP_DB_MUTATION_MODE=operator). A caller who sets it to anything but false
gets the command's own refusal and one skip line. Any other failure prints one
warning with a re-run command that names --first-admin, never the account's
address, and the install goes on.

No Docker: the bash cases run bin/install's own lines, extracted as written
(the output helpers, the seed function and its call site), against a stub
`docker` on PATH that imitates the command's authorization gate. The
PowerShell installer is checked as text (pwsh is not needed).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "bin" / "install"
INSTALL_PS1 = ROOT / "bin" / "install.ps1"

# Synthetic address only: no such account exists anywhere.
EMAIL = "nobody@example.invalid"
RERUN = (
    "docker compose exec -T -e NO_STARTUP_DB_MUTATIONS=false app python manage.py "
    "seed_demo_workspace --first-admin --wait 120"
)
OPERATOR_PAIR = ("SERVICE_TYPE", "STARTUP_DB_MUTATION_MODE")

# The stub `docker`: records each call's arguments and its stdin, then answers
# `compose exec ... seed_demo_workspace` like the command does. The gate first:
# any NO_STARTUP_DB_MUTATIONS but "false" is refused. Then STUB_SEED decides:
# ok (exit 0) or fail (no such account, exit 1). It echoes its arguments, the
# address included, to stdout and stderr, so a leak of either shows.
STUB_DOCKER = r"""#!/usr/bin/env bash
set -u
printf '%s\n' "$*" >>"$STUB_CALLS"
cat >>"$STUB_STDIN"
mode=""
prev=""
for arg in "$@"; do
  if [[ "$prev" == -e && "$arg" == NO_STARTUP_DB_MUTATIONS=* ]]; then
    mode="${arg#NO_STARTUP_DB_MUTATIONS=}"
  fi
  prev="$arg"
done
echo "stub docker $*"
echo "stub docker $*" >&2
if [[ "$mode" != false ]]; then
  echo "CommandError: Database changes are not authorized in this process." >&2
  exit 1
fi
case "${STUB_SEED:-ok}" in
  ok) echo "Demo workspace seeded: completed"; exit 0 ;;
  *) echo "CommandError: No active user has the email address given with --admin-email." >&2; exit 1 ;;
esac
"""


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _one(pattern: str, text: str, what: str) -> str:
    matches = re.findall(pattern, text)
    assert len(matches) == 1, f"expected exactly one {what}, found {len(matches)}"
    return matches[0]


def _shell_function(text: str) -> str:
    return _one(
        r"(?ms)^seed_demo_workspace_for_admin\(\) \{.*?^\}$",
        text,
        "seed_demo_workspace_for_admin function",
    )


def _shell_call_site(text: str) -> str:
    return _one(
        r'(?m)^  if \[\[ "\$ACCOUNT_STATE" == "\$ACCOUNT_CREATED" \|\| '
        r'"\$ACCOUNT_STATE" == "\$ACCOUNT_EXISTS" \]\]; then\n'
        r'    seed_demo_workspace_for_admin "\$USER_EMAIL"\n'
        r"  fi$",
        text,
        "seed call site",
    )


def _ps_function(text: str) -> str:
    return _one(
        r"(?ms)^function Invoke-DemoWorkspaceSeed \{$.*?^\}$",
        text,
        "Invoke-DemoWorkspaceSeed function",
    )


# ---------------- (a) where and how the installers seed ----------------


def test_bin_install_seeds_right_after_create_user_with_the_admin_email() -> None:
    text = _text(INSTALL)
    function = _shell_function(text)
    call_site = _shell_call_site(text)

    block = _one(
        r"(?ms)^# -+ create captured user -+\n.*?^fi$", text, "create user block"
    )
    assert call_site in block
    # After create_user has run and its outcome is known, before the block ends.
    assert block.index("manage.py create_user") < block.index(call_site)
    assert block.index('ACCOUNT_STATE="$ACCOUNT_FAILED"') < block.index(call_site)
    assert block.rstrip().endswith(call_site + "\nfi")
    # Defined before it is called; the call is the only one.
    assert text.index(function) < text.index(call_site)
    assert text.count("seed_demo_workspace_for_admin ") == 1

    command = _one(
        r"(?ms)^  \$DC exec .*?--wait 120 </dev/null >/dev/null 2>&1$",
        function,
        "seed exec",
    )
    assert '-e "NO_STARTUP_DB_MUTATIONS=${seed_mode}"' in command
    assert '"$APP_SVC" python manage.py seed_demo_workspace' in command
    assert '--admin-email "$seed_email" --wait 120' in command
    assert 'local seed_mode="${NO_STARTUP_DB_MUTATIONS:-false}"' in function
    assert 'local seed_email="$1"' in function
    for name in OPERATOR_PAIR:
        assert name not in function
    # No errexit or ERR trap while it runs, restored afterwards, as for
    # create_user and the harness versions backfill.
    assert function.index("set +eE\n  trap - ERR") < function.index(command)
    assert function.index(command) < function.index(
        "trap 'on_err $LINENO' ERR\n  set -eE"
    )
    # The re-run command is defined once and names --first-admin, no address.
    assert function.count("local seed_rerun=") == 1
    assert "--first-admin --wait 120" in function
    assert "-e NO_STARTUP_DB_MUTATIONS=false $APP_SVC" in function


def test_install_ps1_seeds_right_after_create_user_with_the_admin_email() -> None:
    text = _text(INSTALL_PS1)
    function = _ps_function(text)
    block = _one(
        r"(?ms)^# ---- create user ----\nif \(\$UserEmail\) \{$.*?^\}$",
        text,
        "create user block",
    )
    call_site = (
        "  if ($AccountState -eq $AccountCreated -or $AccountState -eq $AccountExists) {\n"
        "    Invoke-DemoWorkspaceSeed $UserEmail\n"
        "  }"
    )
    assert call_site in block
    assert block.index("manage.py create_user") < block.index(call_site)
    assert block.index("$AccountState = $AccountFailed") < block.index(call_site)
    assert block.rstrip().endswith(call_site + "\n}")
    assert text.index(function) < text.index(block)
    assert text.count("Invoke-DemoWorkspaceSeed $") == 1

    assert (
        '& $DcCmd @DcArgs exec -T -e "NO_STARTUP_DB_MUTATIONS=$seedMode" '
        "$AppService python manage.py seed_demo_workspace `\n"
        "      --admin-email $Email --wait 120 2>&1"
    ) in function
    assert (
        "$seedMode = if ($env:NO_STARTUP_DB_MUTATIONS) "
        "{ $env:NO_STARTUP_DB_MUTATIONS } else { 'false' }"
    ) in function
    for name in OPERATOR_PAIR:
        assert name not in function
    # Output discarded; stderr is not an error while it runs.
    assert "$null = & $DcCmd" in function
    assert "$ErrorActionPreference = 'Continue'" in function
    assert function.count("$seedRerun = ") == 1
    assert "--first-admin --wait 120" in function
    assert "$seedMode -cne 'false'" in function
    assert "Demo workspace seed skipped: NO_STARTUP_DB_MUTATIONS is set." in function
    # Every line it prints is value-free: no address, no mode value.
    for line in re.findall(r"(?m)^\s*(?:Ok|Say|Warn) .*$", function):
        assert "$Email" not in line and "$seedMode" not in line


def test_the_seed_runs_only_once_an_account_was_captured() -> None:
    # No captured address (skipped, or FAGI_ADMIN_* unset): no create_user and
    # no seed; a hand-run create_user records the sign-up seed itself.
    text = _text(INSTALL)
    block = _one(
        r"(?ms)^# -+ create captured user -+\n.*?^fi$", text, "create user block"
    )
    assert block.splitlines()[1] == 'if [[ -n "$USER_EMAIL" ]]; then'
    ps_block = _one(
        r"(?ms)^# ---- create user ----\nif \(\$UserEmail\) \{$.*?^\}$",
        _text(INSTALL_PS1),
        "create user block",
    )
    assert "Invoke-DemoWorkspaceSeed" in ps_block


# ---------------- (b), (c) bin/install's lines, run ----------------


def _harness(tmp_path: Path) -> Path:
    text = _text(INSTALL)
    helpers = [
        _one(rf"(?m)^{name}\(\) .*$", text, f"{name} helper")
        for name in ("say", "step", "ok", "warn")
    ]
    script = "\n".join(
        [
            "set -eEuo pipefail",
            'BOLD="" BLUE="" GREEN="" YELLOW="" RESET="" DIM=""',
            'exec 3>>"$INSTALL_LOG"',
            *helpers,
            'on_err() { echo "ON_ERR line $1" >&2; exit 99; }',
            "trap 'on_err $LINENO' ERR",
            'DC="docker compose"',
            "APP_SVC=app",
            'readonly ACCOUNT_CREATED="created"',
            'readonly ACCOUNT_EXISTS="exists"',
            'readonly ACCOUNT_FAILED="failed"',
            _shell_function(text),
            'if [[ -n "$USER_EMAIL" ]]; then',
            _shell_call_site(text),
            "fi",
            'if [[ $- == *e* ]]; then echo "ERREXIT_RESTORED"; fi',
            'echo "AFTER_SEED"',
            "exit 0",
        ]
    )
    path = tmp_path / "harness.sh"
    path.write_text(script + "\n", encoding="utf-8")
    return path


def _run(
    tmp_path: Path,
    *,
    seed: str = "ok",
    state: str = "created",
    email: str = EMAIL,
    mode: str | None = None,
) -> tuple[subprocess.CompletedProcess, list[str], str, str]:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    stub = stub_dir / "docker"
    stub.write_text(STUB_DOCKER, encoding="utf-8")
    stub.chmod(0o755)
    calls = tmp_path / "calls"
    stdin_seen = tmp_path / "stdin"
    log = tmp_path / "install.log"
    calls.touch()
    stdin_seen.touch()
    env = {
        "PATH": f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "STUB_CALLS": str(calls),
        "STUB_STDIN": str(stdin_seen),
        "STUB_SEED": seed,
        "INSTALL_LOG": str(log),
        "USER_EMAIL": email,
        "ACCOUNT_STATE": state,
    }
    if mode is not None:
        env["NO_STARTUP_DB_MUTATIONS"] = mode
    result = subprocess.run(
        ["bash", str(_harness(tmp_path))],
        env=env,
        input="installer input that the seed must not read\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return (
        result,
        calls.read_text(encoding="utf-8").splitlines(),
        stdin_seen.read_text(encoding="utf-8"),
        log.read_text(encoding="utf-8") if log.exists() else "",
    )


def _assert_went_on(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stderr
    assert "ON_ERR" not in result.stderr
    assert result.stdout.splitlines()[-2:] == ["ERREXIT_RESTORED", "AFTER_SEED"]


def _assert_seed_call(calls: list[str], mode: str) -> None:
    assert calls == [
        f"compose exec -T -e NO_STARTUP_DB_MUTATIONS={mode} app python manage.py "
        f"seed_demo_workspace --admin-email {EMAIL} --wait 120"
    ]
    for name in OPERATOR_PAIR:
        assert name not in calls[0]


@pytest.mark.parametrize("state", ["created", "exists"])
def test_a_ready_seed_prints_one_ok_line(tmp_path, state) -> None:
    result, calls, stdin_seen, log = _run(tmp_path, seed="ok", state=state)
    _assert_went_on(result)
    _assert_seed_call(calls, "false")
    assert stdin_seen == ""
    assert "Demo workspace ready" in result.stdout
    assert "[ok]   Demo workspace ready" in log
    assert "[warn]" not in log and result.stderr == ""
    assert EMAIL not in result.stdout + result.stderr + log


def test_a_failed_seed_warns_once_without_the_address_and_the_install_goes_on(
    tmp_path,
) -> None:
    result, calls, stdin_seen, log = _run(tmp_path, seed="fail")
    _assert_went_on(result)
    _assert_seed_call(calls, "false")
    assert stdin_seen == ""
    warnings = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(warnings) == 1, result.stderr
    assert "The demo workspace is not ready (exit 1)" in warnings[0]
    assert "The install goes on." in warnings[0]
    assert warnings[0].endswith(f"Check or seed it again with: {RERUN}")
    assert log.count("[warn]") == 1
    assert "Demo workspace ready" not in result.stdout
    # Nothing the command printed, and never the account's address.
    assert "stub docker" not in result.stdout + result.stderr + log
    assert EMAIL not in result.stdout + result.stderr + log


@pytest.mark.parametrize("mode", ["1", "true", "True"])
def test_no_startup_db_mutations_set_skips_with_one_line(tmp_path, mode) -> None:
    result, calls, stdin_seen, log = _run(tmp_path, seed="ok", mode=mode)
    _assert_went_on(result)
    # The caller's value is passed through and the command itself refuses.
    _assert_seed_call(calls, mode)
    assert stdin_seen == ""
    skips = [line for line in result.stdout.splitlines() if "skipped" in line]
    assert skips == [
        "  Demo workspace seed skipped: NO_STARTUP_DB_MUTATIONS is set. "
        f"Seed it later with: {RERUN}"
    ]
    assert result.stderr == "" and "[warn]" not in log
    assert "Demo workspace ready" not in result.stdout
    assert EMAIL not in result.stdout + result.stderr + log
    assert "stub docker" not in result.stdout + result.stderr + log


@pytest.mark.parametrize("mode", ["", "false"])
def test_an_unset_or_false_mode_runs_in_explicit_local_mode(tmp_path, mode) -> None:
    result, calls, _, _ = _run(tmp_path, seed="ok", mode=mode)
    _assert_went_on(result)
    _assert_seed_call(calls, "false")
    assert "Demo workspace ready" in result.stdout


@pytest.mark.parametrize(
    ("state", "email"), [("failed", EMAIL), ("skipped", ""), ("created", "")]
)
def test_no_seed_without_an_account(tmp_path, state, email) -> None:
    result, calls, _, log = _run(tmp_path, seed="ok", state=state, email=email)
    _assert_went_on(result)
    assert calls == []
    assert "demo workspace" not in (result.stdout + result.stderr + log).lower()
