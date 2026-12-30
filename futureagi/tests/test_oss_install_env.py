"""Execute only the installer's env-file stage; no Docker or real credentials."""

import os
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parents[2] / "bin/install"
# The stage merges with env_with_example_keys, which bin/install sources from here.
ENV_LIB = INSTALL.parent / "lib" / "env.sh"
SECRET = "SECRET_KEY=synthetic-do-not-print\n"


def configure_env(tmp_path, *, mask="022", prelude=""):
    source = INSTALL.read_text()
    stage = source.split("# ---------------- .env ----------------", 1)[1].split(
        "\n# ----------------", 1
    )[0]
    script = (
        f"set -euo pipefail; umask {mask}; "
        '. "$1"; step() { :; }; ok() { :; }; die() { echo "$*" >&2; exit 1; }; '
    )
    return subprocess.run(
        ["bash", "-c", script + prelude + stage, "-", str(ENV_LIB)],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("mask", ["000", "022"])
@pytest.mark.parametrize("existing", [False, True])
def test_env_creation_and_reinstall_keep_secrets_private(tmp_path, mask, existing):
    example = tmp_path / ".env.example"
    example.write_text("SECRET_KEY=example\nNEW_SETTING=default\n")
    example.chmod(0o644)
    env = tmp_path / ".env"
    if existing:
        env.write_text(SECRET)
        env.chmod(0o600)
    for _ in range(2):
        result = configure_env(tmp_path, mask=mask)
        assert result.returncode == 0, result.stderr
        assert stat.S_IMODE(env.stat().st_mode) == 0o600
        assert env.read_text() == (
            SECRET + "NEW_SETTING=default\n" if existing else example.read_text()
        )
        assert "synthetic-do-not-print" not in result.stdout + result.stderr
        assert not list(tmp_path.glob(".env.tmp.*"))


def test_a_complete_env_that_others_can_read_is_made_private_by_a_rerun(tmp_path):
    (tmp_path / ".env.example").write_text("SECRET_KEY=example\nNEW_SETTING=default\n")
    env = tmp_path / ".env"
    original = SECRET + "NEW_SETTING=custom\n"
    env.write_text(original)
    env.chmod(0o644)
    result = configure_env(tmp_path)
    assert result.returncode == 0, result.stderr
    unchanged = env.read_text() == original
    assert unchanged, ".env contents changed"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".env.tmp.*"))
    assert "synthetic-do-not-print" not in result.stdout + result.stderr


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root can read any file, so .env cannot be unreadable"
)
def test_an_unreadable_env_stops_the_install_and_is_never_overwritten(tmp_path):
    (tmp_path / ".env.example").write_text("SECRET_KEY=example\nNEW_SETTING=default\n")
    env = tmp_path / ".env"
    env.write_text(SECRET)
    env.chmod(0o000)
    try:
        result = configure_env(tmp_path)
    finally:
        env.chmod(0o600)
    assert result.returncode != 0
    assert "Could not read .env" in result.stderr
    unchanged = env.read_text() == SECRET
    assert unchanged, ".env contents changed"
    assert not list(tmp_path.glob(".env.tmp*"))
    assert "synthetic-do-not-print" not in result.stdout + result.stderr


def test_an_unparsable_suffix_after_the_quoted_opt_out_is_refused(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env = tmp_path / ".env"
    original = 'FUTURE_AGI_TELEMETRY_DISABLED: "false" BAD KEY="\n' + SECRET
    env.write_text(original)
    env.chmod(0o600)
    result = configure_env(tmp_path, prelude="NO_TELEMETRY=1; ")
    assert result.returncode != 0
    assert "FUTURE_AGI_TELEMETRY_DISABLED is on line 1" in result.stderr
    unchanged = env.read_text() == original
    assert unchanged, ".env contents changed"
    assert not list(tmp_path.glob(".env.tmp*"))
    assert "synthetic-do-not-print" not in result.stdout + result.stderr


def test_a_valid_assignment_after_the_quoted_opt_out_is_still_accepted(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env = tmp_path / ".env"
    env.write_text('FUTURE_AGI_TELEMETRY_DISABLED: "false" SITE_LABEL=west # note\n')
    env.chmod(0o600)
    result = configure_env(tmp_path, prelude="NO_TELEMETRY=1; ")
    assert result.returncode == 0, result.stderr


def test_env_merge_does_not_follow_a_preexisting_temporary_symlink(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env = tmp_path / ".env"
    env.write_text(SECRET)
    env.chmod(0o600)
    sentinel = tmp_path / "unrelated"
    sentinel.write_text("untouched\n")
    (tmp_path / ".env.tmp").symlink_to(sentinel)
    result = configure_env(tmp_path)
    assert result.returncode == 0, result.stderr
    assert sentinel.read_text() == "untouched\n"
    assert (tmp_path / ".env.tmp").is_symlink()
    assert env.is_file() and not env.is_symlink()
    assert env.read_text() == SECRET + "NEW_SETTING=default\n"


def test_failed_merge_preserves_original_env_and_removes_only_own_temp(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env = tmp_path / ".env"
    env.write_text(SECRET)
    env.chmod(0o600)
    # The merge writes part of its output, then fails.
    failing_merge = (
        'env_with_example_keys() { printf "partial output\\n"; return 42; }; '
    )
    result = configure_env(tmp_path, prelude=failing_merge)
    assert result.returncode != 0
    unchanged = env.read_text() == SECRET
    assert unchanged, ".env contents changed"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".env.tmp*"))
    assert "synthetic-do-not-print" not in result.stdout + result.stderr


def test_full_bin_install_rerun_upgrade_merges_example_keys_and_preserves_secrets(
    tmp_path,
):
    """Running bin/install twice (--no-up) executes env_with_example_keys from
    bin/lib/env.sh, preserves generated secrets, and merges newly added keys."""
    import shutil

    repo_root = INSTALL.parents[1]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copytree(repo_root / "bin", checkout / "bin")
    shutil.copy2(repo_root / ".env.example", checkout / ".env.example")
    shutil.copy2(repo_root / "docker-compose.yml", checkout / "docker-compose.yml")
    shutil.copy2(
        repo_root / "docker-compose.distributed.yml",
        checkout / "docker-compose.distributed.yml",
    )

    shims = tmp_path / "shims"
    shims.mkdir()
    docker_shim = shims / "docker"
    docker_shim.write_text(
        "#!/usr/bin/env bash\n"
        'case "$1" in\n'
        '  info) if [[ "$*" == *"MemTotal"* ]]; then echo "17179869184 8 x86_64"; else echo "Docker OK"; fi; exit 0 ;;\n'
        '  compose) if [[ "$2" == "version" ]]; then echo "5.8.1"; fi; exit 0 ;;\n'
        "  volume) exit 1 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    docker_shim.chmod(0o755)
    env = {"PATH": f"{shims}:{os.environ['PATH']}"}

    first = subprocess.run(
        [
            "bash",
            str(checkout / "bin/install"),
            "--no-up",
            "--no-telemetry",
            "--skip-user-creation",
            "-y",
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    env_file = checkout / ".env"
    first_lines = env_file.read_text().splitlines()
    secret_line = next(line for line in first_lines if line.startswith("SECRET_KEY="))
    assert "CHANGEME" not in secret_line

    # Simulate an upgrade adding a new key to .env.example and re-running bin/install.
    with open(checkout / ".env.example", "a", encoding="utf-8") as fh:
        fh.write("\nUPGRADE_ADDED_SETTING=enabled\n")

    second = subprocess.run(
        [
            "bash",
            str(checkout / "bin/install"),
            "--no-up",
            "--no-telemetry",
            "--skip-user-creation",
            "-y",
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "command not found" not in (second.stdout + second.stderr)
    second_text = env_file.read_text()
    assert secret_line in second_text.splitlines()
    assert "UPGRADE_ADDED_SETTING=enabled" in second_text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_env_merge_removes_temp_file_on_sigterm(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env = tmp_path / ".env"
    env.write_text(SECRET)
    env.chmod(0o600)
    ready = tmp_path / "ready"
    source = INSTALL.read_text()
    stage = source.split("# ---------------- .env ----------------", 1)[1].split(
        "\n# ----------------", 1
    )[0]
    prelude = (
        f'env_with_example_keys() {{ printf "partial\n"; '
        f'touch "{ready}"; sleep 5 >/dev/null 2>&1 & wait $!; }}; '
    )
    script = (
        'set -euo pipefail; umask 022; . "$1"; '
        'step() { :; }; ok() { :; }; die() { echo "$*" >&2; exit 1; }; '
    )
    proc = subprocess.Popen(
        ["bash", "-c", script + prelude + stage, "-", str(ENV_LIB)],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "merge helper never started"
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
    assert proc.returncode != 0
    assert env.read_text() == SECRET
    assert not list(tmp_path.glob(".env.tmp*"))


def test_env_as_directory_is_refused_in_bash(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    env_dir = tmp_path / ".env"
    env_dir.mkdir()
    result = configure_env(tmp_path)
    assert result.returncode != 0
    assert ".env is a directory" in result.stderr
    assert env_dir.is_dir()
    assert not (env_dir / ".env.example").exists()


def test_dangling_env_symlink_is_refused_in_bash(tmp_path):
    (tmp_path / ".env.example").write_text("NEW_SETTING=default\n")
    target = tmp_path / "missing-target"
    (tmp_path / ".env").symlink_to(target)
    result = configure_env(tmp_path)
    assert result.returncode != 0
    assert ".env is a broken symlink" in result.stderr
    assert not target.exists()


def test_symlinked_env_equal_rerun_replaces_link_with_private_file(tmp_path):
    (tmp_path / ".env.example").write_text("SECRET_KEY=example\nNEW_SETTING=default\n")
    target = tmp_path / "shared.env"
    original = SECRET + "NEW_SETTING=custom\n"
    target.write_text(original)
    target.chmod(0o644)
    env = tmp_path / ".env"
    env.symlink_to(target)
    result = configure_env(tmp_path)
    assert result.returncode == 0, result.stderr
    assert env.is_file() and not env.is_symlink()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert env.read_text() == original
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert not list(tmp_path.glob(".env.tmp*"))


def test_power_shell_refuses_directory_and_dangling_symlink_env(tmp_path):
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is not installed")
    install_ps1 = INSTALL.parent / "install.ps1"
    source = install_ps1.read_text()
    stage = source.split("$envPath = Join-Path (Get-Location) '.env'", 1)[1].split(
        "# ---- telemetry and unsafe settings ----", 1
    )[0]
    stage = "$envPath = Join-Path (Get-Location) '.env'" + stage
    env_ps1 = INSTALL.parent / "lib" / "env.ps1"
    prelude = (
        f"Set-StrictMode -Version 3.0; $ErrorActionPreference = 'Stop'; "
        f". '{env_ps1}'; $NoTelemetry = $false; "
        "function Ok { param($m) }; "
        "function Die { param($m) [Console]::Error.WriteLine($m); exit 1 }; "
    )

    dir_case = tmp_path / "dir_case"
    dir_case.mkdir()
    (dir_case / ".env.example").write_text("NEW_SETTING=default\n")
    (dir_case / ".env").mkdir()
    res_dir = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", prelude + stage],
        cwd=dir_case,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_dir.returncode != 0
    assert ".env is a directory" in res_dir.stderr

    link_case = tmp_path / "link_case"
    link_case.mkdir()
    (link_case / ".env.example").write_text("NEW_SETTING=default\n")
    target = link_case / "missing-target"
    (link_case / ".env").symlink_to(target)
    res_link = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", prelude + stage],
        cwd=link_case,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_link.returncode != 0
    assert ".env is a broken symlink" in res_link.stderr
    assert not target.exists()


def test_power_shell_set_env_path_private_uses_as_type_and_strict_mode(tmp_path):
    env_ps1 = INSTALL.parent / "lib" / "env.ps1"
    text = env_ps1.read_text()
    assert "[System.IO.UnixFileMode]" not in text
    assert "'System.IO.UnixFileMode' -as [type]" in text
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is not installed")
    probe = tmp_path / "probe.env"
    probe.write_text("SECRET_KEY=demo\n")
    probe.chmod(0o644)
    res = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-Command",
            f"Set-StrictMode -Version 3.0; $ErrorActionPreference = 'Stop'; "
            f". '{env_ps1}'; Set-EnvPathPrivate '{probe}'",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert stat.S_IMODE(probe.stat().st_mode) == 0o600


def test_power_shell_installer_never_reads_a_containers_whole_environment():
    """``docker inspect`` of it prints every secret of the container."""
    for script in (INSTALL.parent / "install.ps1", *INSTALL.parent.glob("lib/*.ps1")):
        assert "{{json .Config.Env}}" not in script.read_text(), script.name
