"""Static and merged-compose invariant tests for the scale stack."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

SCALE_DIR = Path(__file__).resolve().parent
STACK_DIR = SCALE_DIR.parent
REPO_ROOT = STACK_DIR.parent.parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import preflight

COMPOSE_DISTRIBUTED_PATH = REPO_ROOT / "docker-compose.distributed.yml"
COMPOSE_E2E_PATH = STACK_DIR / "docker-compose.e2e.yml"
COMPOSE_SCALE_PATH = STACK_DIR / "docker-compose.scale.yml"
COMPOSE_SH_PATH = SCALE_DIR / "compose.sh"
SCALE_ENV_PATH = STACK_DIR / "scale.env"
GATEWAY_SCALE_PATH = STACK_DIR / "gateway.scale.yaml"
URLS_E2E_PATH = STACK_DIR / "backend" / "urls_e2e.py"

ADMIN_TOKEN_GO_PATH = (
    REPO_ROOT / "agentcc-gateway" / "internal" / "config" / "admin_token.go"
)
COLLECTOR_SECRETHASH_GO_PATH = (
    REPO_ROOT / "fi-collector" / "pkg" / "auth" / "secrethash.go"
)
COLLECTOR_ADMIN_AUTH_GO_PATH = (
    REPO_ROOT / "fi-collector" / "cmd" / "fi-collector" / "admin_auth.go"
)
BACKEND_API_SECRETS_PY_PATH = REPO_ROOT / "futureagi" / "accounts" / "api_secrets.py"
BACKEND_ENTRYPOINT_PATH = REPO_ROOT / "futureagi" / "entrypoint.sh"
FRONTEND_ENTRYPOINT_PATH = REPO_ROOT / "frontend" / "docker-entrypoint.sh"

EXPECTED_PER_QUEUE_WORKERS = {
    "worker-default": "default",
    "worker-exact-aggregation": "exact_aggregation",
    "worker-tasks-s": "tasks_s",
    "worker-tasks-l": "tasks_l",
    "worker-tasks-xl": "tasks_xl",
    "worker-trace-ingestion": "trace_ingestion",
    "worker-agent-compass": "agent_compass",
    "worker-simulation-runner": "simulation_runner",
}
SCALE_EXTRA_WORKERS = {
    "worker-webhooks": "webhooks",
}

EPHEMERAL_RUNTIME_TOKEN_VARS = frozenset(
    {
        "AGENTCC_ADMIN_TOKEN",
        "AGENTCC_CONTROL_PLANE_TOKEN",
        "FI_API_SECRET_PEPPER",
        "FI_COLLECTOR_ADMIN_TOKEN",
    }
)

HOST_RUNTIME_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TERM",
        "XDG_RUNTIME_DIR",
        "DOCKER_CONFIG",
        "DOCKER_HOST",
    }
)


class _TaggedValue:
    def __init__(self, tag: str, value: Any) -> None:
        self.tag = tag
        self.value = value


class _ComposeSafeLoader(yaml.SafeLoader):
    pass


def _construct_tagged(
    loader: _ComposeSafeLoader, tag_suffix: str, node: yaml.Node
) -> _TaggedValue:
    if isinstance(node, yaml.SequenceNode):
        val = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        val = loader.construct_mapping(node, deep=True)
    else:
        val = loader.construct_scalar(node)
    return _TaggedValue(tag_suffix, val)


_ComposeSafeLoader.add_multi_constructor("!", _construct_tagged)


def _load_compose(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeSafeLoader)


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _parse_scale_env() -> dict[str, str]:
    return _parse_env_file(SCALE_ENV_PATH)


def _is_reset_empty_list(value: Any) -> bool:
    return (
        isinstance(value, _TaggedValue) and value.tag == "reset" and value.value == []
    )


def _parse_go_int_const(path: Path, name: str) -> int:
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"\b{re.escape(name)}\s*=\s*(\d+)\b", text)
    assert match is not None, f"could not find Go int constant {name} in {path}"
    return int(match.group(1))


def _parse_go_string_const(path: Path, name: str) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(rf'\b{re.escape(name)}\s*=\s*"([^"]+)"', text)
    assert match is not None, f"could not find Go string constant {name} in {path}"
    return match.group(1)


def _parse_go_string_slice(path: Path, name: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    match = re.search(
        rf"var\s+{re.escape(name)}\s*=\s*\[\]string\s*\{{(.*?)\n\}}",
        text,
        re.DOTALL,
    )
    assert match is not None, f"could not find Go []string {name} in {path}"
    return re.findall(r'"([^"]+)"', match.group(1))


def _parse_py_int_const(path: Path, name: str) -> int:
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)}\s*=\s*(\d+)\b", text, re.MULTILINE)
    assert match is not None, f"could not find Python int constant {name} in {path}"
    return int(match.group(1))


def _assert_passes_gateway_admin_token_rules(token: str, label: str) -> None:
    min_len = _parse_go_int_const(ADMIN_TOKEN_GO_PATH, "MinAdminTokenLength")
    min_distinct = _parse_go_int_const(
        ADMIN_TOKEN_GO_PATH, "minAdminTokenDistinctChars"
    )
    published = _parse_go_string_slice(ADMIN_TOKEN_GO_PATH, "publishedAdminTokens")
    common = _parse_go_string_slice(ADMIN_TOKEN_GO_PATH, "commonAdminTokens")
    placeholders = _parse_go_string_slice(
        ADMIN_TOKEN_GO_PATH, "placeholderAdminTokenMarkers"
    )

    trimmed = token.strip()
    lower = trimmed.lower()
    assert len(trimmed) >= min_len, (
        f"{label} length {len(trimmed)} < gateway MinAdminTokenLength {min_len}"
    )
    assert len(set(trimmed)) >= min_distinct, (
        f"{label} distinct chars {len(set(trimmed))} < {min_distinct}"
    )
    for bad in published:
        assert bad not in lower, f"{label} contains published token {bad!r}"
    assert lower not in common, f"{label} is a disallowed common token"
    for marker in placeholders:
        assert marker not in lower, f"{label} contains disallowed marker {marker!r}"


def _extract_all_compose_env_vars() -> set[str]:
    """Return every ${VAR...} interpolation and bare pass-through env var across all 3 compose files."""
    found: set[str] = set()
    for path in (COMPOSE_DISTRIBUTED_PATH, COMPOSE_E2E_PATH, COMPOSE_SCALE_PATH):
        text = path.read_text(encoding="utf-8")
        # Ignore $$ shell escapes inside inline commands.
        for match in re.finditer(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)", text):
            found.add(match.group(1))
        doc = _load_compose(path)
        for svc in (doc.get("services") or {}).values():
            if not isinstance(svc, dict):
                continue
            env = svc.get("environment")
            if isinstance(env, dict):
                for key, val in env.items():
                    if val is None:
                        found.add(str(key))
            elif isinstance(env, list):
                for entry in env:
                    item = str(entry)
                    if "=" not in item and re.fullmatch(
                        r"[A-Za-z_][A-Za-z0-9_]*", item
                    ):
                        found.add(item)
    return found


def _merge_compose_files_static() -> dict[str, Any]:
    """Deterministically merge distributed + e2e + scale YAML layers for static verification."""
    merged: dict[str, Any] = {"services": {}, "networks": {}, "volumes": {}}
    for path in (COMPOSE_DISTRIBUTED_PATH, COMPOSE_E2E_PATH, COMPOSE_SCALE_PATH):
        doc = _load_compose(path)
        if "name" in doc:
            merged["name"] = doc["name"]
        for section in ("services", "networks", "volumes"):
            for name, cfg in (doc.get(section) or {}).items():
                if cfg is None:
                    merged[section].setdefault(name, {})
                    continue
                target = merged[section].setdefault(name, {})
                for key, val in cfg.items():
                    if isinstance(val, _TaggedValue) and val.tag in {
                        "reset",
                        "override",
                    }:
                        target[key] = val.value
                    elif isinstance(val, dict) and isinstance(target.get(key), dict):
                        next_map = dict(target[key])
                        for sub_k, sub_v in val.items():
                            if isinstance(sub_v, _TaggedValue) and sub_v.tag == "reset":
                                if sub_v.value is None:
                                    next_map.pop(sub_k, None)
                                else:
                                    next_map[sub_k] = sub_v.value
                            else:
                                next_map[sub_k] = sub_v
                        target[key] = next_map
                    else:
                        target[key] = val
    return merged


def test_project_name_and_launcher_isolate_from_base_install(tmp_path: Path) -> None:
    base_doc = _load_compose(COMPOSE_DISTRIBUTED_PATH)
    scale_doc = _load_compose(COMPOSE_SCALE_PATH)

    assert scale_doc.get("name") == "futureagi-scale"
    assert scale_doc["name"] != base_doc.get("name")

    assert COMPOSE_SH_PATH.is_file()
    assert COMPOSE_SH_PATH.stat().st_mode & stat.S_IXUSR, (
        "e2e/stack/scale/compose.sh must be executable"
    )

    for path in (COMPOSE_SCALE_PATH, SCALE_ENV_PATH):
        header_text = "\n".join(path.read_text(encoding="utf-8").splitlines()[:15])
        assert "e2e/stack/scale/compose.sh" in header_text
        assert "-p futureagi-scale" in header_text

    # Launcher must refuse non-scale projects, invalid names, pass-through
    # override flags, and remote DOCKER_HOST.
    for bad_args in (
        ["-p", "futureagi", "config"],
        ["--project-name=futureagi", "config"],
        ["-pfutureagi", "config"],
        ["-p", "futureagi-e2e", "down", "-v"],
        ["--project-name=futureagi-e2e", "config"],
        ["-p", "futureagi-scaled", "config"],
        ["-p", "other-project", "config"],
        ["-p", "futureagi-scale-", "config"],
        ["-p", "../bad", "config"],
        ["--", "-p", "futureagi", "config"],
        ["-f", "/tmp/other.yml", "config"],
        ["config", "--file", "/tmp/other.yml"],
        ["config", "--project-directory", "/tmp"],
        ["--env-file", "/etc/hosts", "config"],
        ["--profile", "disabled-in-scale", "config"],
        ["run", "-p", "8080:80", "backend"],
        ["run", "--publish=8080:80", "backend"],
        ["config", "-f", "/tmp/other.yml"],
    ):
        bad_run = subprocess.run(
            [str(COMPOSE_SH_PATH), *bad_args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_run.returncode != 0, f"compose.sh unexpectedly accepted {bad_args}"

    # Legitimate subcommand flags (`logs -f`) and container args after `exec <svc>` stay allowed.
    allow_tokens = tmp_path / "allow-check-tokens.env"
    for good_args in (
        [
            "--tokens-file",
            str(allow_tokens),
            "--init-tokens-only",
            "logs",
            "-f",
            "backend",
        ],
        [
            "--tokens-file",
            str(allow_tokens),
            "--init-tokens-only",
            "exec",
            "-T",
            "backend",
            "psql",
            "-p",
            "5432",
        ],
    ):
        good_run = subprocess.run(
            [str(COMPOSE_SH_PATH), *good_args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert good_run.returncode == 0, (
            f"compose.sh wrongly rejected {good_args}: {good_run.stderr}"
        )

    bad_host = subprocess.run(
        [str(COMPOSE_SH_PATH), "config"],
        cwd=REPO_ROOT,
        env={**os.environ, "DOCKER_HOST": "tcp://10.0.0.1:2375"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_host.returncode != 0

    # Default token directory under TMPDIR must be 0700 with 0600 tokens.env and no stray temp files.
    default_tmp = tmp_path / "default-tmp"
    default_tmp.mkdir()
    subprocess.run(
        [str(COMPOSE_SH_PATH), "--init-tokens-only"],
        cwd=REPO_ROOT,
        env={**os.environ, "TMPDIR": str(default_tmp)},
        check=True,
    )
    default_dir = default_tmp / "futureagi-scale-futureagi-scale"
    default_tokens = default_dir / "tokens.env"
    assert (default_dir.stat().st_mode & 0o777) == 0o700
    assert (default_tokens.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in default_dir.iterdir()] == ["tokens.env"]

    # --license-env must reject any variable other than EE_LICENSE_KEY / EE_LICENSE_PUBLIC_KEY.
    bad_lic = tmp_path / "bad-license.env"
    bad_lic.write_text("OPENAI_API_KEY=not-allowed\n", encoding="utf-8")
    bad_lic_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "--license-env", str(bad_lic), "config"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_lic_run.returncode != 0


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def test_compose_sh_token_lifecycle_tokens_file_guard_context_and_host_checks(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_log = tmp_path / "docker.log"
    context_endpoint_file = tmp_path / "context-endpoint.txt"
    context_endpoint_file.write_text("unix:///var/run/docker.sock\n", encoding="utf-8")

    _write_executable(
        fake_bin / "docker",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
        'if [[ "${1:-}" == "context" && "${2:-}" == "inspect" ]]; then\n'
        f'  endpoint="$(cat "{context_endpoint_file}")"\n'
        '  if [[ "${endpoint}" == "__FAIL__" ]]; then\n'
        '    echo "context not found" >&2\n'
        "    exit 1\n"
        "  fi\n"
        '  printf "%s\\n" "${endpoint}"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "${1:-}" == "info" ]]; then\n'
        f'  cat "{tmp_path / "daemon-cpus.txt"}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )

    daemon_cpu_file = tmp_path / "daemon-cpus.txt"
    daemon_cpu_file.write_text("8\n", encoding="utf-8")
    cpu_file = tmp_path / "cpus.txt"
    cpu_file.write_text("8\n", encoding="utf-8")
    _write_executable(
        fake_bin / "nproc",
        f'#!/usr/bin/env bash\ncat "{cpu_file}"\n',
    )
    uname_file = tmp_path / "uname.txt"
    uname_file.write_text("Linux\n", encoding="utf-8")
    _write_executable(
        fake_bin / "uname",
        f'#!/usr/bin/env bash\ncat "{uname_file}"\n',
    )
    sudo_file = tmp_path / "sudo-rc.txt"
    sudo_file.write_text("1\n", encoding="utf-8")
    _write_executable(
        fake_bin / "sudo",
        f'#!/usr/bin/env bash\nexit "$(cat "{sudo_file}")"\n',
    )

    apparmor_dir = tmp_path / "apparmor-profiles"
    (apparmor_dir / "fa-code-executor.1").mkdir(parents=True)
    (apparmor_dir / "fa-code-executor.1" / "name").write_text(
        "fa-code-executor\n", encoding="utf-8"
    )

    default_tmp = tmp_path / "scale-tmp"
    default_tmp.mkdir()
    base_env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "TMPDIR": str(default_tmp),
        "SANDBOX_APPARMOR_POLICY": str(apparmor_dir),
    }

    # Plain `down` keeps auto-generated tokens so preserved Postgres volumes match on next `up`.
    subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        check=True,
    )
    default_tokens = (
        default_tmp / "futureagi-scale-futureagi-scale-smoke" / "tokens.env"
    )
    assert default_tokens.is_file()
    original_tokens = default_tokens.read_text(encoding="utf-8")

    plain_down = subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "down"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert plain_down.returncode == 0, plain_down.stderr
    assert default_tokens.is_file()
    assert default_tokens.read_text(encoding="utf-8") == original_tokens

    # `down -v` and `down --volumes` remove the auto-generated tokens file and dir.
    down_v = subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "down", "-v"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert down_v.returncode == 0, down_v.stderr
    assert not default_tokens.exists()
    assert not default_tokens.parent.exists()

    subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        check=True,
    )
    assert default_tokens.is_file()
    down_volumes = subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "down", "--volumes"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert down_volumes.returncode == 0, down_volumes.stderr
    assert not default_tokens.exists()

    # --tokens-file rejects arbitrary env files and never deletes a user-supplied file.
    bad_tokens = tmp_path / "real.env"
    bad_tokens.write_text("OPENAI_API_KEY=sk-proj-not-allowed\n", encoding="utf-8")
    bad_tokens_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "--tokens-file", str(bad_tokens), "down", "-v"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_tokens_run.returncode != 0
    assert bad_tokens.is_file()

    user_tokens = tmp_path / "user-tokens.env"
    user_tokens.write_text(
        "# valid token file\n"
        "AGENTCC_ADMIN_TOKEN=scale-gw-0123456789abcdef0123456789abcdef\n"
        "AGENTCC_CONTROL_PLANE_TOKEN=scale-gw-0123456789abcdef0123456789abcdef\n"
        "FI_API_SECRET_PEPPER=scale-pep-0123456789abcdef0123456789abcdef\n"
        "FI_COLLECTOR_ADMIN_TOKEN=scale-col-0123456789abcdef0123456789abcdef\n",
        encoding="utf-8",
    )
    user_down_v = subprocess.run(
        [str(COMPOSE_SH_PATH), "--tokens-file", str(user_tokens), "down", "-v"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert user_down_v.returncode == 0, user_down_v.stderr
    assert user_tokens.is_file()

    # Non-local Docker context endpoint or failed context inspect must be refused before compose runs.
    docker_log.write_text("", encoding="utf-8")
    context_endpoint_file.write_text("ssh://remote-docker-host\n", encoding="utf-8")
    remote_ctx = subprocess.run(
        [str(COMPOSE_SH_PATH), "config"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert remote_ctx.returncode != 0
    assert "compose " not in docker_log.read_text(encoding="utf-8")

    docker_log.write_text("", encoding="utf-8")
    context_endpoint_file.write_text("__FAIL__\n", encoding="utf-8")
    missing_ctx = subprocess.run(
        [str(COMPOSE_SH_PATH), "config"],
        cwd=REPO_ROOT,
        env={**base_env, "DOCKER_CONTEXT": "remote-prod"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_ctx.returncode != 0
    assert "compose " not in docker_log.read_text(encoding="utf-8")

    context_endpoint_file.write_text("unix:///var/run/docker.sock\n", encoding="utf-8")

    # `up` requires >= 6 CPUs (cpuset 0-5); non-`up` commands stay allowed on smaller hosts.
    docker_log.write_text("", encoding="utf-8")
    cpu_file.write_text("4\n", encoding="utf-8")
    low_cpu_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert low_cpu_up.returncode != 0
    assert "6 CPU" in low_cpu_up.stderr
    assert "compose " not in docker_log.read_text(encoding="utf-8")

    low_cpu_cfg = subprocess.run(
        [str(COMPOSE_SH_PATH), "config"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert low_cpu_cfg.returncode == 0, low_cpu_cfg.stderr

    # On Linux with AppArmor, `up` fails loudly when fa-code-executor is missing and sudo -n fails.
    cpu_file.write_text("8\n", encoding="utf-8")
    empty_apparmor = tmp_path / "apparmor-empty"
    empty_apparmor.mkdir()
    docker_log.write_text("", encoding="utf-8")
    no_aa_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d"],
        cwd=REPO_ROOT,
        env={**base_env, "SANDBOX_APPARMOR_POLICY": str(empty_apparmor)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_aa_up.returncode != 0
    assert "fa-code-executor" in no_aa_up.stderr
    assert "compose " not in docker_log.read_text(encoding="utf-8")

    # With >= 6 CPUs and loaded AppArmor profile, `up` reaches docker compose.
    docker_log.write_text("", encoding="utf-8")
    ok_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d", "--wait"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_up.returncode == 0, ok_up.stderr
    assert "compose -p futureagi-scale" in docker_log.read_text(encoding="utf-8")

    # --dry-run down -v preserves auto-generated tokens; -vt10, --volumes=true,
    # and global --progress plain down -v remove them.
    subprocess.run(
        [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        check=True,
    )
    assert default_tokens.is_file()
    for dry_args in (
        ["-p", "futureagi-scale-smoke", "--dry-run", "down", "-v"],
        ["-p", "futureagi-scale-smoke", "down", "--dry-run", "-v"],
    ):
        dry_run = subprocess.run(
            [str(COMPOSE_SH_PATH), *dry_args],
            cwd=REPO_ROOT,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dry_run.returncode == 0, dry_run.stderr
        assert default_tokens.is_file(), f"{dry_args} must not delete tokens"

    for vol_down_args in (
        ["-p", "futureagi-scale-smoke", "down", "-vt", "10"],
        ["-p", "futureagi-scale-smoke", "down", "--volumes=true"],
        ["-p", "futureagi-scale-smoke", "--progress", "plain", "down", "-v"],
    ):
        subprocess.run(
            [str(COMPOSE_SH_PATH), "-p", "futureagi-scale-smoke", "--init-tokens-only"],
            cwd=REPO_ROOT,
            env=base_env,
            check=True,
        )
        assert default_tokens.is_file()
        rm_run = subprocess.run(
            [str(COMPOSE_SH_PATH), *vol_down_args],
            cwd=REPO_ROOT,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rm_run.returncode == 0, rm_run.stderr
        assert not default_tokens.exists(), f"{vol_down_args} must delete tokens"

    # Global option `--progress plain` must not hijack SUBCMD and bypass `up` checks.
    cpu_file.write_text("4\n", encoding="utf-8")
    docker_log.write_text("", encoding="utf-8")
    prog_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "--progress", "plain", "up", "-d"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert prog_up.returncode != 0
    assert "compose " not in docker_log.read_text(encoding="utf-8")
    cpu_file.write_text("8\n", encoding="utf-8")

    # Docker daemon NCPU < 6 must also fail `up` even when host nproc >= 6.
    daemon_cpu_file.write_text("4\n", encoding="utf-8")
    docker_log.write_text("", encoding="utf-8")
    low_daemon_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert low_daemon_up.returncode != 0
    assert "6 CPU" in low_daemon_up.stderr
    assert "compose " not in docker_log.read_text(encoding="utf-8")
    daemon_cpu_file.write_text("8\n", encoding="utf-8")

    # --tokens-file rejects symlinks (including dangling), empty values, and multi-assignment smuggling.
    dangling = tmp_path / "dangling-tokens.env"
    dangling.symlink_to(tmp_path / "does-not-exist.env")
    dangling_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "--tokens-file", str(dangling), "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dangling_run.returncode != 0

    smuggle = tmp_path / "smuggle-tokens.env"
    smuggle.write_text(
        'AGENTCC_ADMIN_TOKEN="scale-gw-abc" OPENAI_API_KEY=sk-proj-bad\n',
        encoding="utf-8",
    )
    smuggle_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "--tokens-file", str(smuggle), "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert smuggle_run.returncode != 0

    empty_val = tmp_path / "empty-val-tokens.env"
    empty_val.write_text("AGENTCC_ADMIN_TOKEN=\n", encoding="utf-8")
    empty_val_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "--tokens-file", str(empty_val), "--init-tokens-only"],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert empty_val_run.returncode != 0

    # AppArmor auto-load via sudo must pass --no-recreate and force fa-code-executor, never touching base install.
    sudo_log = tmp_path / "sudo.log"
    _write_executable(
        fake_bin / "sudo",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{sudo_log}"\n'
        'if [[ "${1:-}" == "-n" && "${2:-}" == "true" ]]; then exit 0; fi\n'
        "exit 1\n",
    )
    no_aa_sudo = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d"],
        cwd=REPO_ROOT,
        env={**base_env, "SANDBOX_APPARMOR_POLICY": str(empty_apparmor)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_aa_sudo.returncode != 0
    assert "--no-recreate" in no_aa_sudo.stderr
    sudo_calls = sudo_log.read_text(encoding="utf-8")
    assert "CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor" in sudo_calls
    assert "--no-recreate" in sudo_calls

    # Missing DOCKER_CONTEXT specifically inspects that named context and fails closed.
    docker_log.write_text("", encoding="utf-8")
    context_endpoint_file.write_text("__FAIL__\n", encoding="utf-8")
    named_ctx = subprocess.run(
        [str(COMPOSE_SH_PATH), "config"],
        cwd=REPO_ROOT,
        env={**base_env, "DOCKER_CONTEXT": "remote-prod"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert named_ctx.returncode != 0
    assert "-- remote-prod" in docker_log.read_text(encoding="utf-8")
    assert "compose " not in docker_log.read_text(encoding="utf-8")

    # Valid local DOCKER_CONTEXT is forwarded into docker compose and overrides a remote default context.
    docker_env_log = tmp_path / "docker-env.log"
    _write_executable(
        fake_bin / "docker",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s | ctx=%s\\n" "$*" "${{DOCKER_CONTEXT:-}}" >> "{docker_env_log}"\n'
        'if [[ "${1:-}" == "context" && "${2:-}" == "inspect" ]]; then\n'
        '  if [[ "${6:-}" == "local-alt" ]]; then\n'
        '    printf "unix:///tmp/local-alt.sock\\n"\n'
        "    exit 0\n"
        "  fi\n"
        '  printf "ssh://remote-default-host\\n"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "${1:-}" == "info" ]]; then\n'
        '  printf "8\\n"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    local_ctx_run = subprocess.run(
        [str(COMPOSE_SH_PATH), "up", "-d"],
        cwd=REPO_ROOT,
        env={**base_env, "DOCKER_CONTEXT": "local-alt"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert local_ctx_run.returncode == 0, local_ctx_run.stderr
    env_log_text = docker_env_log.read_text(encoding="utf-8")
    assert "compose -p futureagi-scale" in env_log_text
    assert "| ctx=local-alt" in env_log_text

    # Pre-existing live symlink at default auto-generated token path must be refused.
    sym_tmp = tmp_path / "sym-tmp"
    sym_dir = sym_tmp / "futureagi-scale-futureagi-scale-sym"
    sym_dir.mkdir(parents=True)
    real_target = tmp_path / "victim.env"
    real_target.write_text("OPENAI_API_KEY=sk-proj-secret\n", encoding="utf-8")
    (sym_dir / "tokens.env").symlink_to(real_target)
    sym_run = subprocess.run(
        [
            str(COMPOSE_SH_PATH),
            "-p",
            "futureagi-scale-sym",
            "--init-tokens-only",
        ],
        cwd=REPO_ROOT,
        env={**base_env, "TMPDIR": str(sym_tmp)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert sym_run.returncode != 0

    # --dry-run up must not invoke sudo to mutate host AppArmor policy.
    sudo_log.write_text("", encoding="utf-8")
    dry_up = subprocess.run(
        [str(COMPOSE_SH_PATH), "--dry-run", "up", "-d"],
        cwd=REPO_ROOT,
        env={
            **base_env,
            "DOCKER_CONTEXT": "local-alt",
            "SANDBOX_APPARMOR_POLICY": str(empty_apparmor),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_up.returncode != 0
    assert sudo_log.read_text(encoding="utf-8") == ""


def test_no_committed_high_entropy_tokens_and_generated_tokens_pass_service_rules(
    tmp_path: Path,
) -> None:
    env = _parse_scale_env()
    for var in EPHEMERAL_RUNTIME_TOKEN_VARS:
        assert var not in env, (
            f"scale.env must not commit {var}; compose.sh generates it ephemerally"
        )

    committed_hex_token_re = re.compile(
        r"scale-(?:gw|pep|col|api|collector)-[0-9a-f]{16,}"
    )
    for path in (
        SCALE_ENV_PATH,
        COMPOSE_SCALE_PATH,
        SCALE_DIR / "preflight.py",
    ):
        assert not committed_hex_token_re.search(path.read_text(encoding="utf-8")), (
            f"{path.name} must not contain committed high-entropy hex token literals"
        )

    scale_services = _load_compose(COMPOSE_SCALE_PATH)["services"]
    for svc_name, var_name in (
        ("backend", "AGENTCC_ADMIN_TOKEN"),
        ("backend", "FI_API_SECRET_PEPPER"),
        ("agentcc-gateway", "AGENTCC_ADMIN_TOKEN"),
        ("agentcc-gateway", "AGENTCC_CONTROL_PLANE_TOKEN"),
        ("fi-collector", "FI_API_SECRET_PEPPER"),
        ("fi-collector", "FI_COLLECTOR_ADMIN_TOKEN"),
    ):
        raw_val = str(scale_services[svc_name]["environment"][var_name])
        assert ":?run via e2e/stack/scale/compose.sh}" in raw_val, (
            f"{svc_name}.{var_name} must require compose.sh runtime token injection"
        )

    # Exercise compose.sh token generation directly (independent of docker daemon).
    tokens_file = tmp_path / "tokens.env"
    subprocess.run(
        [
            str(COMPOSE_SH_PATH),
            "--tokens-file",
            str(tokens_file),
            "--init-tokens-only",
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    assert tokens_file.is_file()
    assert (tokens_file.stat().st_mode & 0o777) == 0o600
    tokens = _parse_env_file(tokens_file)

    _assert_passes_gateway_admin_token_rules(
        tokens["AGENTCC_ADMIN_TOKEN"], "generated AGENTCC_ADMIN_TOKEN"
    )
    assert tokens["AGENTCC_CONTROL_PLANE_TOKEN"] == tokens["AGENTCC_ADMIN_TOKEN"]

    collector_min = _parse_go_int_const(
        COLLECTOR_SECRETHASH_GO_PATH, "minAPISecretPepperLength"
    )
    backend_min = _parse_py_int_const(BACKEND_API_SECRETS_PY_PATH, "MIN_PEPPER_LENGTH")
    assert len(tokens["FI_API_SECRET_PEPPER"]) >= max(collector_min, backend_min)

    collector_admin_env = _parse_go_string_const(
        COLLECTOR_ADMIN_AUTH_GO_PATH, "adminTokenEnv"
    )
    assert tokens.get(collector_admin_env), (
        f"compose.sh must generate {collector_admin_env} for fi-collector /metrics"
    )
    assert preflight.audit_environ({**env, **tokens}) == []


def test_frontend_vite_host_api_targets_real_backend_internal_port() -> None:
    backend_sh = BACKEND_ENTRYPOINT_PATH.read_text(encoding="utf-8")
    port_match = re.search(r"--port\s+(\d+)\b", backend_sh)
    assert port_match is not None, "could not find backend granian --port"
    backend_internal_port = int(port_match.group(1))
    assert backend_internal_port == 80

    frontend_sh = FRONTEND_ENTRYPOINT_PATH.read_text(encoding="utf-8")
    fe_port_match = re.search(r"http_port=\$\{FRONTEND_HTTP_PORT:-(\d+)\}", frontend_sh)
    assert fe_port_match is not None, "could not find frontend internal http_port"
    assert int(fe_port_match.group(1)) == 8080

    expected_backend_url = (
        "http://backend"
        if backend_internal_port == 80
        else f"http://backend:{backend_internal_port}"
    )
    env = _parse_scale_env()
    scale_services = _load_compose(COMPOSE_SCALE_PATH)["services"]
    assert env["VITE_HOST_API"] == expected_backend_url
    assert (
        scale_services["frontend"]["environment"]["VITE_HOST_API"]
        == expected_backend_url
    )


def test_merged_compose_has_no_ports_no_env_files_all_internal_networks_and_preflight_gate() -> (
    None
):
    merged = _merge_compose_files_static()

    for net_name, net_cfg in merged["networks"].items():
        assert isinstance(net_cfg, dict) and net_cfg.get("internal") is True, (
            f"merged network {net_name} must have internal: true"
        )

    assert merged["services"]["serving"]["profiles"] == ["disabled-in-scale"]
    assert merged["services"]["worker"]["profiles"] == ["disabled-in-scale"]
    assert merged["services"]["worker-reading"]["profiles"] == ["disabled-in-scale"]

    for svc_name, svc in merged["services"].items():
        profiles = svc.get("profiles") or []
        if profiles:
            continue
        assert not svc.get("ports"), (
            f"active merged service {svc_name} still publishes host ports: {svc.get('ports')}"
        )
        assert not svc.get("env_file"), (
            f"active merged service {svc_name} still loads env_file: {svc.get('env_file')}"
        )
        assert svc.get("cpuset") == "0-5", (
            f"active merged service {svc_name} missing cpuset: 0-5"
        )

    # scale-omega-investigator must declare ClickHouse and Redis explicitly.
    omega_env = merged["services"]["scale-omega-investigator"]["environment"]
    for key, expected in (
        ("CH_HOST", "clickhouse"),
        ("CH_PORT", "9000"),
        ("CH_HTTP_PORT", "8123"),
        ("CH_USERNAME", "default"),
        ("CH_DATABASE", "default"),
        ("CH25_DATABASE", "default"),
        ("CH_ENABLED", "true"),
        ("REDIS_HOST", "redis"),
        ("REDIS_PORT", "6379"),
        ("REDIS_URL", "redis://redis:6379/0"),
        ("REDIS_CACHE_URL", "redis://redis:6379/1"),
        ("REDIS_LOCK_URL", "redis://redis:6379/2"),
        ("REDIS_STATE_URL", "redis://redis:6379/2"),
    ):
        assert str(omega_env.get(key)) == expected, (
            f"scale-omega-investigator.{key} = {omega_env.get(key)!r}, want {expected!r}"
        )

    pf = merged["services"]["scale-preflight"]
    assert pf["entrypoint"] == ["python", "/srv/scale/preflight.py"]
    assert "--gateway-config" in pf["command"]
    for py_svc in (
        "scale-preflight",
        "backend",
        "worker-sql-workbench",
        *EXPECTED_PER_QUEUE_WORKERS,
        *SCALE_EXTRA_WORKERS,
    ):
        py_env = merged["services"][py_svc].get("environment") or {}
        assert py_env.get("GPG_KEY") == "", (
            f"{py_svc} must blank Python base image GPG_KEY"
        )
        assert py_env.get("PYTHON_GET_PIP_URL") == "", (
            f"{py_svc} must blank Python base image PYTHON_GET_PIP_URL"
        )
    for gated in (
        "backend",
        "agentcc-gateway",
        "fi-collector",
        "mock-llm",
        "mock-daytona",
        "scale-fixture-init",
        "scale-omega-investigator",
        "worker-sql-workbench",
        *EXPECTED_PER_QUEUE_WORKERS,
        *SCALE_EXTRA_WORKERS,
    ):
        deps = merged["services"][gated].get("depends_on") or {}
        assert (
            isinstance(deps, dict)
            and deps.get("scale-preflight", {}).get("condition")
            == "service_completed_successfully"
        ), f"service {gated} must wait for scale-preflight completion"

    gw_merged = merged["services"]["agentcc-gateway"]
    gw_env = gw_merged.get("environment") or {}
    assert gw_env.get("AGENTCC_CONTROL_PLANE_URL") == "http://backend"
    assert gw_env.get("AGENTCC_ADMIN_LISTEN_ADDR") == ""
    assert any(
        "gateway.scale.yaml:/app/config.yaml" in str(v)
        for v in (gw_merged.get("volumes") or [])
    )


def test_all_distributed_per_queue_workers_are_enabled_and_exact_agg_matches_base() -> (
    None
):
    base_services = _load_compose(COMPOSE_DISTRIBUTED_PATH)["services"]
    scale_services = _load_compose(COMPOSE_SCALE_PATH)["services"]

    base_per_queue = {
        name: svc["environment"]["TEMPORAL_TASK_QUEUE"]
        for name, svc in base_services.items()
        if name.startswith("worker-")
        and name != "worker-sql-workbench"
        and isinstance(svc.get("environment"), dict)
        and "TEMPORAL_TASK_QUEUE" in svc["environment"]
    }
    assert set(EXPECTED_PER_QUEUE_WORKERS) == set(base_per_queue), (
        f"scale overlay worker set drifted from base compose: "
        f"missing={set(base_per_queue) - set(EXPECTED_PER_QUEUE_WORKERS)}"
    )

    sample_hex = "0123456789abcdef" * 2
    sample_tokens = {
        "AGENTCC_ADMIN_TOKEN": f"scale-gw-{sample_hex}",
        "AGENTCC_CONTROL_PLANE_TOKEN": f"scale-gw-{sample_hex}",
        "FI_API_SECRET_PEPPER": f"scale-pep-{sample_hex}",
        "FI_COLLECTOR_ADMIN_TOKEN": f"scale-col-{sample_hex}",
    }

    for name, queue in EXPECTED_PER_QUEUE_WORKERS.items():
        svc = scale_services[name]
        assert _is_reset_empty_list(svc["profiles"]), (
            f"{name} must clear profiles directly"
        )
        assert _is_reset_empty_list(svc["env_file"]), (
            f"{name} must clear env_file directly"
        )
        env = svc["environment"]
        assert env["TEMPORAL_WORKER_RELOAD"] == "false"
        assert env["TEMPORAL_ALL_QUEUES"] == "false"
        assert env["TEMPORAL_TASK_QUEUE"] == queue
        assert env["PGBOUNCER_HOST"] == "pgbouncer"
        assert env["AGENTCC_INTERNAL_URL"] == "http://agentcc-gateway:8080"
        assert env["EE_LICENSE_KEY"] == "${EE_LICENSE_KEY:-}"
        assert env["EE_LICENSE_PUBLIC_KEY"] == "${EE_LICENSE_PUBLIC_KEY:-}"
        resolved_env = {
            k: (
                ""
                if k in {"EE_LICENSE_KEY", "EE_LICENSE_PUBLIC_KEY"}
                else sample_tokens.get(k, str(v))
            )
            for k, v in env.items()
        }
        assert preflight.audit_environ(resolved_env) == []

    base_ea_env = base_services["worker-exact-aggregation"]["environment"]
    scale_ea_env = scale_services["worker-exact-aggregation"]["environment"]
    assert str(scale_ea_env["TEMPORAL_MAX_CONCURRENT_ACTIVITIES"]) == str(
        base_ea_env["TEMPORAL_MAX_CONCURRENT_ACTIVITIES"]
    )
    assert str(scale_ea_env["TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS"]) == str(
        base_ea_env["TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS"]
    )

    for name, queue in SCALE_EXTRA_WORKERS.items():
        assert name in scale_services, f"scale overlay missing extra worker {name}"
        svc = scale_services[name]
        assert (
            svc.get("image") == "futureagi/future-agi:${FUTURE_AGI_VERSION:-e2e-local}"
        )
        assert svc.get("cpuset") == "0-5"
        env = svc["environment"]
        assert env["SERVICE_TYPE"] == "temporal-worker"
        assert env["TEMPORAL_WORKER_RELOAD"] == "false"
        assert env["TEMPORAL_ALL_QUEUES"] == "false"
        assert env["TEMPORAL_TASK_QUEUE"] == queue
        assert env["TEMPORAL_HOST"] == "temporal:7233"
        assert env["NO_STARTUP_DB_MUTATIONS"] == "true"
        assert env["FI_WEBHOOKS_ENABLED"] == "false"
        assert env["OTEL_ENABLED"] == "false"
        assert env["USAGE_EVENTS_ENABLED"] == "false"
        assert env["PGBOUNCER_HOST"] == "pgbouncer"
        resolved_env = {
            k: (
                ""
                if k in {"EE_LICENSE_KEY", "EE_LICENSE_PUBLIC_KEY"}
                else sample_tokens.get(k, str(v))
            )
            for k, v in env.items()
        }
        assert preflight.audit_environ(resolved_env) == []


def test_scale_overlay_uses_consistent_image_tags_and_no_literal_latest() -> None:
    env = _parse_scale_env()
    for var in (
        "FUTURE_AGI_VERSION",
        "E2E_GOOGLE_IMAGE_TAG",
        "FRONTEND_VERSION",
        "E2E_FI_COLLECTOR_VERSION",
        "AGENTCC_GATEWAY_VERSION",
        "CODE_EXECUTOR_VERSION",
        "SIMULATION_RUNNER_VERSION",
    ):
        assert env.get(var) == "e2e-local", f"scale.env must set {var}=e2e-local"

    assert env.get("MOCK_LLM_SCALE_MODE") == "1"

    scale_text = COMPOSE_SCALE_PATH.read_text(encoding="utf-8")
    assert ":-latest}" not in scale_text, (
        "docker-compose.scale.yml must not default images to :latest"
    )


def test_compose_sh_blocks_every_poisoned_compose_env_var(tmp_path: Path) -> None:
    env = _parse_scale_env()
    assert preflight.audit_environ(env) == []
    assert preflight.audit_gateway_config(GATEWAY_SCALE_PATH) == []

    # Static check: sensitive vars in docker-compose.scale.yml are literals except
    # runtime-injected ephemeral tokens and optional ephemeral EE license.
    scale_services = _load_compose(COMPOSE_SCALE_PATH)["services"]
    for svc_name in (
        "scale-preflight",
        "backend",
        "agentcc-gateway",
        "fi-collector",
        "peerdb-minio",
        "peerdb-flow-api",
        "peerdb-flow-worker",
        "peerdb-flow-snapshot-worker",
        "postgres-schema-bootstrap",
        "metrics-schema-bootstrap",
        "post-rollout-reconcile",
        "worker-sql-workbench",
        *EXPECTED_PER_QUEUE_WORKERS,
        *SCALE_EXTRA_WORKERS,
    ):
        svc_env = scale_services[svc_name].get("environment") or {}
        for k, v in svc_env.items():
            if k in {"EE_LICENSE_KEY", "EE_LICENSE_PUBLIC_KEY"}:
                continue
            if k in EPHEMERAL_RUNTIME_TOKEN_VARS:
                assert ":?run via e2e/stack/scale/compose.sh}" in str(v)
                continue
            if preflight.SENSITIVE_NAME_RE.search(k):
                assert "${" not in str(v), (
                    f"{svc_name}.{k} must be a literal, not shell-interpolated {v!r}"
                )

    if shutil.which("docker") is None:
        return
    probe = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return

    # Poison EVERY variable referenced in ANY of the 3 compose files (both ${VAR}
    # interpolations and bare pass-through entries) plus proxy/profile/extra vars.
    all_compose_vars = _extract_all_compose_env_vars()
    assert len(all_compose_vars) >= 200, (
        f"expected >=200 compose env vars to poison, found {len(all_compose_vars)}"
    )
    poison = dict(os.environ)
    poison_sentinels: list[str] = []
    extra_poison_vars = {
        "COMPOSE_PROFILES",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "DAYTONA_KEY",
        "EXTERNAL_AUTH",
        "FOO_URL",
    }
    for var in sorted((all_compose_vars | extra_poison_vars) - HOST_RUNTIME_ENV_VARS):
        if var == "COMPOSE_PROFILES":
            sentinel = "workers,disabled-in-scale"
        elif var in {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}:
            sentinel = "sk-proj-" + ("P" * 28)
        else:
            sentinel = f"poison-sentinel-{var}"
        poison[var] = sentinel
        poison_sentinels.append(sentinel)

    tokens_file = tmp_path / "poison-run-tokens.env"
    rendered = subprocess.run(
        [
            str(COMPOSE_SH_PATH),
            "--tokens-file",
            str(tokens_file),
            "config",
        ],
        cwd=REPO_ROOT,
        env=poison,
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = yaml.safe_load(rendered.stdout)
    assert parsed["name"] == "futureagi-scale"
    rendered_services = parsed.get("services") or {}

    for disabled in ("worker", "worker-reading", "serving"):
        assert disabled not in rendered_services, (
            f"disabled service {disabled} must not be rendered even with poisoned COMPOSE_PROFILES"
        )

    services_yaml = yaml.safe_dump(rendered_services)
    leaked = [s for s in poison_sentinels if s in services_yaml]
    assert leaked == [], (
        f"poisoned shell values leaked into rendered compose: {leaked[:10]}"
    )

    for net_name, net_cfg in (parsed.get("networks") or {}).items():
        assert net_cfg.get("internal") is True, (
            f"rendered network {net_name} is not internal"
        )

    for svc_name, svc in rendered_services.items():
        assert not svc.get("ports"), (
            f"rendered service {svc_name} publishes host ports: {svc.get('ports')}"
        )
        svc_env = {
            str(k): "" if v is None else str(v)
            for k, v in (svc.get("environment") or {}).items()
        }
        assert preflight.audit_environ(svc_env) == [], (
            f"rendered service {svc_name} failed preflight audit: {preflight.audit_environ(svc_env)}"
        )

    omega_env = rendered_services["scale-omega-investigator"]["environment"]
    assert omega_env["CH_HOST"] == "clickhouse"
    assert omega_env["REDIS_HOST"] == "redis"
    assert omega_env["REDIS_URL"] == "redis://redis:6379/0"

    for py_svc in (
        "scale-preflight",
        "backend",
        "worker-sql-workbench",
        *EXPECTED_PER_QUEUE_WORKERS,
        *SCALE_EXTRA_WORKERS,
    ):
        py_env = rendered_services[py_svc].get("environment") or {}
        assert py_env.get("GPG_KEY") == "", (
            f"rendered {py_svc} must blank Python base image GPG_KEY"
        )
        assert py_env.get("PYTHON_GET_PIP_URL") == "", (
            f"rendered {py_svc} must blank Python base image PYTHON_GET_PIP_URL"
        )


def test_gateway_scale_yaml_routes_only_to_mock_llm_with_250_pool() -> None:
    doc = yaml.safe_load(GATEWAY_SCALE_PATH.read_text(encoding="utf-8"))
    providers = doc["providers"]
    assert {"openai", "vertex", "anthropic", "gemini"} <= set(providers.keys())

    seen_models: set[str] = set()
    for pname, pcfg in providers.items():
        assert pcfg["base_url"] == "http://mock-llm:8080", (
            f"provider {pname} must target local mock-llm"
        )
        assert pcfg["api_key"] == "scale-mock", (
            f"provider {pname} must use scale-mock placeholder"
        )
        assert pcfg["max_concurrent"] == 250
        assert pcfg["conn_pool_size"] == 250
        for model in pcfg["models"]:
            assert model not in seen_models, f"duplicate model route: {model}"
            seen_models.add(model)

    for required_model in (
        "gpt-4o",
        "gpt-4o-mini",
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.7-flash",
        "claude-sonnet-4-20250514",
        "gemini-2.0-flash",
        "text-embedding-3-small",
        "scale-stack-marker",
    ):
        assert required_model in seen_models

    prom = doc.get("prometheus")
    assert isinstance(prom, dict), "gateway.scale.yaml must enable prometheus metrics"
    assert prom.get("enabled") is True
    assert prom.get("path", "/-/metrics") == "/-/metrics"
    assert preflight.audit_gateway_config(GATEWAY_SCALE_PATH) == []


def test_scale_stack_marker_view_returns_404_unless_scale_flag_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeJsonResponse:
        def __init__(self, data: dict[str, Any], status: int = 200) -> None:
            self.status_code = status
            self.content = json.dumps(data).encode("utf-8")

    class _FakeView:
        @classmethod
        def as_view(cls, **_kwargs: Any) -> Any:
            return lambda _req: None

    fake_django = types.ModuleType("django")
    fake_django_http = types.ModuleType("django.http")
    fake_django_http.JsonResponse = _FakeJsonResponse  # type: ignore[attr-defined]
    fake_django_urls = types.ModuleType("django.urls")
    fake_django_urls.path = lambda route, view, **_kw: (route, view)  # type: ignore[attr-defined]

    fake_accounts_views = types.ModuleType("accounts.views.e2e_clean_signup")
    fake_accounts_views.clean_signup = lambda _req: None  # type: ignore[attr-defined]
    fake_accounts_views.existing_user_invite_token = lambda _req: None  # type: ignore[attr-defined]

    fake_sdk_views = types.ModuleType("sdk.views.e2e_legacy_eval")
    fake_sdk_views.E2ELegacyEvalView = _FakeView  # type: ignore[attr-defined]

    fake_tfc_urls = types.ModuleType("tfc.urls")
    fake_tfc_urls.urlpatterns = []  # type: ignore[attr-defined]

    class _FakeE2EGoogleModule(types.ModuleType):
        def __getattr__(self, name: str) -> Any:
            if name.endswith("View"):
                return _FakeView
            return lambda _req: None

    fake_tfc_google = _FakeE2EGoogleModule("tfc.views.e2e_google")

    for mod_name, mod_obj in (
        ("django", fake_django),
        ("django.http", fake_django_http),
        ("django.urls", fake_django_urls),
        ("accounts", types.ModuleType("accounts")),
        ("accounts.views", types.ModuleType("accounts.views")),
        ("accounts.views.e2e_clean_signup", fake_accounts_views),
        ("sdk", types.ModuleType("sdk")),
        ("sdk.views", types.ModuleType("sdk.views")),
        ("sdk.views.e2e_legacy_eval", fake_sdk_views),
        ("tfc", types.ModuleType("tfc")),
        ("tfc.urls", fake_tfc_urls),
        ("tfc.views", types.ModuleType("tfc.views")),
        ("tfc.views.e2e_google", fake_tfc_google),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)
    monkeypatch.setenv("OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE", "/dev/null")
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)

    spec = importlib.util.spec_from_file_location("urls_e2e_under_test", URLS_E2E_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    routes = {route: view for route, view in mod.urlpatterns}
    assert "e2e/scale-marker/" in routes
    marker_view = routes["e2e/scale-marker/"]

    monkeypatch.delenv("FUTURE_AGI_SCALE_STACK", raising=False)
    resp_unset = marker_view(object())
    assert resp_unset.status_code == 404
    assert json.loads(resp_unset.content) == {"detail": "not found"}

    monkeypatch.setenv("FUTURE_AGI_SCALE_STACK", "0")
    resp_zero = marker_view(object())
    assert resp_zero.status_code == 404
    assert json.loads(resp_zero.content) == {"detail": "not found"}

    monkeypatch.setenv("FUTURE_AGI_SCALE_STACK", "1")
    resp_one = marker_view(object())
    assert resp_one.status_code == 200
    assert json.loads(resp_one.content) == {"scale_stack": True}
