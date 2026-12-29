from __future__ import annotations

import re
import shlex
from collections.abc import Sequence

from .base import SandboxCommandStep

# The shell around a background session command, for providers whose sandboxes run it as a
# detached process: its output goes to a log file and its exit code to an exit file, which the
# poller reads back.
COMMAND_DIR = "/run/futureagi/provider-commands"
# The guest sizes a command's log. Stay above hosted_harness_diagnostics' 2 MiB and
# 512 KiB cuts.
COMMAND_LOG_CEILING_BYTES = 16 * 1024 * 1024
# Time to move a whole ceiling's base64 out of the guest; a caller may allow more.
COMMAND_LOG_READ_TIMEOUT_SECONDS = 60
COMMAND_LOG_OVER_CEILING = (
    f"[command log exceeded the {COMMAND_LOG_CEILING_BYTES >> 20} MiB read ceiling]"
)
# An exit status is a few digits.
EXIT_FILE_CAP_BYTES = 32
# An ALK image whose harness can run each customer process as its own OS user has this.
ISOLATION_MARKER = "/opt/alk/process-isolation"
# What that harness holds: start a declared user, then stop and remove what it owns.
ISOLATION_CAPABILITIES = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"
# Verify the runtime's hosted_chat_entrypoint calls establish_isolation() without
# executing module imports. Images built between 2026-11-12 and 2026-12-15 carry
# ISOLATION_MARKER but predate chat-entrypoint isolation; probing prevents capability
# leakage on older templates or snapshots.
_CHAT_ISOLATION_PROBE_SCRIPT = (
    "import importlib.util, pathlib, sys; "
    "spec = importlib.util.find_spec('fi.alk.harness.hosted_chat_entrypoint'); "
    "origin = getattr(spec, 'origin', None); "
    "sys.exit(0 if origin and origin.endswith('.py') and "
    "'establish_isolation' in pathlib.Path(origin).read_text(encoding='utf-8', errors='ignore') "
    "else 1)"
)


def chat_isolation_probe(runtime_path: str, *, pythonpath: str | None = None) -> str:
    """Shell probe verifying hosted_chat_entrypoint supports process isolation."""
    env_prefix = f"PATH={shlex.quote(runtime_path)}"
    if pythonpath:
        env_prefix += f" PYTHONPATH={shlex.quote(pythonpath)}"
    return f"{env_prefix} python -c {shlex.quote(_CHAT_ISOLATION_PROBE_SCRIPT)}"


# Atomic no-follow exit-file writer: walks parent directories with O_NOFOLLOW,
# creates a fresh 0600 file, transfers ownership on the open fd, then replaces
# the exit path via renameat so a guest-planted link is never followed.
WRITE_EXIT_FILE_SCRIPT = "\n".join(
    (
        "import os, pwd, secrets, sys",
        "path, code, user = sys.argv[1], sys.argv[2], sys.argv[3]",
        'parts = [p for p in path.split("/") if p]',
        'if not path.startswith("/") or not parts:',
        '    raise ValueError("invalid exit path")',
        'if any(p in (".", "..") for p in parts):',
        '    raise ValueError("invalid exit path")',
        "name = parts.pop()",
        "dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW",
        'dfd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)',
        "try:",
        "    for p in parts:",
        "        nxt = os.open(p, dflags, dir_fd=dfd)",
        "        os.close(dfd)",
        "        dfd = nxt",
        '    tmp = f".{name}.{secrets.token_hex(8)}.tmp"',
        "    fflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW",
        "    fd = os.open(tmp, fflags, 0o600, dir_fd=dfd)",
        "    replaced = False",
        "    try:",
        "        try:",
        "            os.fchmod(fd, 0o600)",
        "            data = code.encode()",
        "            while data:",
        "                written = os.write(fd, data)",
        "                if written <= 0:",
        '                    raise OSError("short write")',
        "                data = data[written:]",
        "            if os.geteuid() == 0:",
        "                pw = pwd.getpwnam(user)",
        "                os.fchown(fd, pw.pw_uid, pw.pw_gid)",
        "        finally:",
        "            os.close(fd)",
        "        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)",
        "        replaced = True",
        "    finally:",
        "        if not replaced:",
        "            try:",
        "                os.unlink(tmp, dir_fd=dfd)",
        "            except OSError:",
        "                pass",
        "finally:",
        "    os.close(dfd)",
    )
)


def command_paths(token: str) -> tuple[str, str]:
    """The log and exit files of one background command."""
    return f"{COMMAND_DIR}/{token}.log", f"{COMMAND_DIR}/{token}.exit"


def write_exit_file_command(exit_path: str, os_user: str) -> str:
    """Root's write of the exit file, through WRITE_EXIT_FILE_SCRIPT."""
    return (
        f"python3 -I -c {shlex.quote(WRITE_EXIT_FILE_SCRIPT)} "
        f'{shlex.quote(exit_path)} "$_futureagi_code" {shlex.quote(os_user)}'
    )


def plain_session_command(command: str, log_path: str, exit_path: str) -> str:
    """The command as the sandbox user, its output to the log and its exit code to the exit file."""
    return (
        f"mkdir -p {shlex.quote(COMMAND_DIR)}; set +e; "
        f"( {command} ) > {shlex.quote(log_path)} 2>&1; "
        "_futureagi_code=$?; "
        f"printf '%s' \"$_futureagi_code\" > {shlex.quote(exit_path)}; "
        'exit "$_futureagi_code"'
    )


def isolated_session_command(
    steps: Sequence[SandboxCommandStep],
    os_user: str,
    log_path: str,
    exit_path: str,
    *,
    lock_work: bool = True,
) -> str:
    """The root shell of an isolated session. It only wraps each step: every step runs as the
    sandbox user, and only a harness step holds the capabilities and asks for isolation. Root
    locks /work down first when ``lock_work`` is True (skipped when joining an already
    locked-down sandbox so group read bits on /work/source stay intact), and writes the exit
    file without following links, so a step that could not even start still ends with its code."""
    name = os_user
    user = shlex.quote(name)
    caps = ISOLATION_CAPABILITIES

    def drop(step: SandboxCommandStep) -> str:
        grant = (
            f"--inh-caps={caps} --ambient-caps={caps} "
            if step.harness
            else "--inh-caps=-all --ambient-caps=-all "
        )
        step_env = dict(step.env)
        if step.harness:
            step_env.setdefault("ALK_PROCESS_ISOLATION", "required")
        extra = "".join(
            f" {env_key}={shlex.quote(str(env_val))}"
            for env_key, env_val in step_env.items()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(env_key))
        )
        return (
            f"setpriv --reuid={user} --regid={user} --init-groups {grant}-- "
            f"env HOME=/home/{name} USER={name} LOGNAME={name}{extra} "
            f"sh -c {shlex.quote(f'umask 077; {step.command}')}"
        )

    chain = " && ".join(drop(step) for step in steps)
    lock_prefix = "chmod -R go-rwx /work && chmod 0711 /work && " if lock_work else ""
    log = shlex.quote(log_path)
    write_exit = write_exit_file_command(exit_path, name)
    return (
        f"install -d -m 0700 -o {user} -g {user} {shlex.quote(COMMAND_DIR)} && "
        f"install -m 0600 -o {user} -g {user} /dev/null {log}; set +e; "
        f"( {lock_prefix}{chain} ) >> {log} 2>&1; "
        "_futureagi_code=$?; "
        f"{write_exit}; "
        'exit "$_futureagi_code"'
    )
