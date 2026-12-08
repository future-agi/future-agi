from __future__ import annotations

import shlex
from collections.abc import Sequence

from .base import SandboxCommandStep

# The shell around a background session command, for providers whose sandboxes run it as a
# detached process: its output goes to a log file and its exit code to an exit file, which the
# poller reads back.
COMMAND_DIR = "/run/futureagi/provider-commands"
# An ALK image whose harness can run each customer process as its own OS user has this.
ISOLATION_MARKER = "/opt/alk/process-isolation"
# What that harness holds: start a declared user, then stop and remove what it owns.
ISOLATION_CAPABILITIES = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"


def command_paths(token: str) -> tuple[str, str]:
    """The log and exit files of one background command."""
    return f"{COMMAND_DIR}/{token}.log", f"{COMMAND_DIR}/{token}.exit"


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
    steps: Sequence[SandboxCommandStep], os_user: str, log_path: str, exit_path: str
) -> str:
    """The root shell of an isolated session. It only wraps each step: every step runs as the
    sandbox user, and only a harness step holds the capabilities and asks for isolation. Root
    locks /work down first, since it can hold files a declared user owns, and writes the exit
    file, so a step that could not even start still ends with its code."""
    name = os_user
    user = shlex.quote(name)
    caps = ISOLATION_CAPABILITIES

    def drop(step: SandboxCommandStep) -> str:
        grant = (
            f"--inh-caps={caps} --ambient-caps={caps} "
            if step.harness
            else "--inh-caps=-all --ambient-caps=-all "
        )
        required = " ALK_PROCESS_ISOLATION=required" if step.harness else ""
        return (
            f"setpriv --reuid={user} --regid={user} --init-groups {grant}-- "
            f"env HOME=/home/{name} USER={name} LOGNAME={name}{required} "
            f"sh -c {shlex.quote(f'umask 077; {step.command}')}"
        )

    chain = " && ".join(drop(step) for step in steps)
    log, exit_file = shlex.quote(log_path), shlex.quote(exit_path)
    return (
        f"install -d -m 0700 -o {user} -g {user} {shlex.quote(COMMAND_DIR)} && "
        f"install -m 0600 -o {user} -g {user} /dev/null {log}; set +e; "
        f"( chmod -R go-rwx /work && chmod 0711 /work && {chain} ) >> {log} 2>&1; "
        "_futureagi_code=$?; "
        f"printf '%s' \"$_futureagi_code\" > {exit_file}; "
        f"chown {user}:{user} {exit_file}; "
        'exit "$_futureagi_code"'
    )
