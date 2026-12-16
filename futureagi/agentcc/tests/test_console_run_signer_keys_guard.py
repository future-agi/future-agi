"""Startup mutation guard & INSTALLATION.md command tests.

Verifies:
1. Read-only list mode (`manage.py agentcc_console_run_signer_keys`) is allowed
   through `guarded_management_command` without operator flags.
2. Mutating forms (`--add`, `--revoke`) are blocked without operator mode and
   authorized with `SERVICE_TYPE=bootstrap` + `STARTUP_DB_MUTATION_MODE=operator`.
3. Every `docker compose exec ... agentcc_console_run_signer_keys` command
   documented in `INSTALLATION.md` uses `python manage.py` (not
   `futureagi/manage.py`) and passes `guarded_management_command` /
   `explicit_management_mutation_authorized`.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    explicit_management_mutation_authorized,
    guarded_management_command,
)

pytestmark = pytest.mark.unit
REPO_ROOT = Path(__file__).resolve().parents[3]


def _extract_signer_key_commands_from_installation_md() -> list[
    tuple[dict[str, str], list[str]]
]:
    """Parse every bash docker-compose exec invocation of agentcc_console_run_signer_keys."""
    text = (REPO_ROOT / "INSTALLATION.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", text, re.S)
    parsed: list[tuple[dict[str, str], list[str]]] = []
    for block in blocks:
        if "agentcc_console_run_signer_keys" not in block:
            continue
        joined = re.sub(r"\\\n\s*", " ", block)
        for line in joined.splitlines():
            line = line.strip()
            if (
                not line
                or line.startswith("#")
                or "agentcc_console_run_signer_keys" not in line
            ):
                continue
            tokens = shlex.split(line)
            assert tokens[:3] == ["docker", "compose", "exec"], line
            env_vars: dict[str, str] = {}
            idx = 3
            while idx < len(tokens):
                if tokens[idx] == "-e" and idx + 1 < len(tokens):
                    k, v = tokens[idx + 1].split("=", 1)
                    env_vars[k] = v
                    idx += 2
                else:
                    break
            # Next tokens: <service> python manage.py agentcc_console_run_signer_keys ...
            assert tokens[idx + 1] == "python", tokens
            manage_path = tokens[idx + 2]
            assert manage_path == "manage.py", (
                f"Expected container WORKDIR manage.py, got {manage_path!r}"
            )
            argv = tokens[idx + 2 :]
            parsed.append((env_vars, argv))
    return parsed


def test_list_mode_is_permitted_during_mutation_free_startup():
    assert (
        guarded_management_command(["manage.py", "agentcc_console_run_signer_keys"])
        is None
    )


def test_mutating_forms_are_guarded_and_authorized_in_operator_mode():
    assert "agentcc_console_run_signer_keys" in OPERATOR_STARTUP_MUTATION_COMMANDS

    add_argv = [
        "manage.py",
        "agentcc_console_run_signer_keys",
        "--add",
        "--deployment",
        "selfhost-1",
        "--kid",
        "k1",
        "--public-key=abc",
        "--operator",
        "ops",
    ]
    revoke_argv = [
        "manage.py",
        "agentcc_console_run_signer_keys",
        "--revoke",
        "--kid",
        "k1",
        "--operator",
        "ops",
    ]

    for argv in (add_argv, revoke_argv):
        assert guarded_management_command(argv) == "agentcc_console_run_signer_keys"
        with patch.dict(
            os.environ,
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "true",
                "SERVICE_TYPE": "web",
                "STARTUP_DB_MUTATION_MODE": "disabled",
            },
            clear=False,
        ):
            assert explicit_management_mutation_authorized(argv) is False

        with patch.dict(
            os.environ,
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "false",
                "SERVICE_TYPE": "bootstrap",
                "STARTUP_DB_MUTATION_MODE": "operator",
            },
            clear=False,
        ):
            assert explicit_management_mutation_authorized(argv) is True


def test_installation_md_commands_pass_startup_mutation_guard_and_document_ee_vars():
    text = (REPO_ROOT / "INSTALLATION.md").read_text(encoding="utf-8")
    assert "futureagi/manage.py agentcc_console_run_signer_keys" not in text
    for ee_var in (
        "OMEGA_CONSOLE_RUN_SIGNER_KEY_PATH",
        "OMEGA_CONSOLE_RUN_SIGNER_KID",
        "OMEGA_EE_DEPLOYMENT_ID",
        "OMEGA_FA_API_ORIGIN",
        "OMEGA_FA_GATEWAY_ORIGIN",
    ):
        assert ee_var in text, f"Missing EE signer setting {ee_var} in INSTALLATION.md"

    commands = _extract_signer_key_commands_from_installation_md()
    assert len(commands) >= 3, (
        "Expected --add, list, and --revoke commands in INSTALLATION.md"
    )

    for env_vars, argv in commands:
        # Simulate the running Standalone app container (ENV_TYPE=production, NO_STARTUP_DB_MUTATIONS=true)
        # overlaid with whatever `-e` flags the documented command passes.
        container_env = {
            "ENV_TYPE": "production",
            "NO_STARTUP_DB_MUTATIONS": "true",
            "SERVICE_TYPE": "web",
            "STARTUP_DB_MUTATION_MODE": "disabled",
            **env_vars,
        }
        with patch.dict(os.environ, container_env, clear=False):
            guarded = guarded_management_command(argv)
            if guarded is not None:
                assert explicit_management_mutation_authorized(argv) is True, (
                    f"Documented command refused by startup guard: env={env_vars} argv={argv}"
                )
