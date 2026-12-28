"""Tier-aware trainer quickstart generator for the Read-Only Env Hub MCP server."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping
from typing import Any, Final

from simulate.services.env_hub_mcp.contracts import ToolError, ToolErrorCode

__all__ = [
    "SUPPORTED_TRAINERS",
    "build_quickstart",
]

SUPPORTED_TRAINERS: Final[tuple[str, ...]] = ("alk", "verl", "skyrl", "trl")

_HF_DATASET_TREE_RE = re.compile(
    r"^https://huggingface\.co/datasets/([^/]+/[^/]+)/tree/([0-9a-f]{40})(?:/(.*))?\Z"
)
_HF_SPACE_TREE_RE = re.compile(
    r"^https://huggingface\.co/spaces/([^/]+/[^/]+)/tree/([0-9a-f]{40})(?:/(.*))?\Z"
)
_GITHUB_TREE_RE = re.compile(
    r"^https://github\.com/([^/]+/[^/]+)/tree/([0-9a-f]{40})(?:/(.*))?\Z"
)


def _extract_entry(detail: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = detail.get("entry")
    if isinstance(nested, Mapping):
        return nested
    return detail


def _derive_spdx(
    entry: Mapping[str, Any],
    upstream_pin: Mapping[str, Any] | None,
) -> str:
    if upstream_pin:
        pin_spdx = upstream_pin.get("upstream_license_spdx")
        if isinstance(pin_spdx, str) and pin_spdx.strip():
            return pin_spdx.strip()
    licenses = entry.get("licenses")
    if isinstance(licenses, list):
        for scope in ("data", "package"):
            for item in licenses:
                if (
                    isinstance(item, Mapping)
                    and item.get("scope") == scope
                    and isinstance(item.get("spdx"), str)
                    and item["spdx"].strip()
                ):
                    return item["spdx"].strip()
    return "LICENSE-SPDX"


def _derive_upstream_uri(
    entry: Mapping[str, Any],
    upstream_pin: Mapping[str, Any] | None,
) -> str:
    if upstream_pin:
        repo = str(upstream_pin.get("repo") or "").strip()
        revision = str(upstream_pin.get("revision") or "").strip()
        subpath = str(upstream_pin.get("subpath") or "").strip()
        source_kind = str(upstream_pin.get("source_kind") or "hf_dataset")
        if repo and revision:
            suffix = f"#{subpath}" if subpath else ""
            if source_kind == "hf_dataset":
                return f"hf://datasets/{repo}@{revision}{suffix}"
            if source_kind == "hf_space":
                return f"hf://spaces/{repo}@{revision}{suffix}"
            return f"gh://{repo}@{revision}{suffix}"

    links = entry.get("links")
    upstream_url = links.get("upstream") if isinstance(links, Mapping) else None
    if isinstance(upstream_url, str) and upstream_url:
        match = _HF_DATASET_TREE_RE.fullmatch(upstream_url)
        if match:
            repo, sha, subpath = match.groups()
            suffix = f"#{subpath}" if subpath else ""
            return f"hf://datasets/{repo}@{sha}{suffix}"
        match = _HF_SPACE_TREE_RE.fullmatch(upstream_url)
        if match:
            repo, sha, subpath = match.groups()
            suffix = f"#{subpath}" if subpath else ""
            return f"hf://spaces/{repo}@{sha}{suffix}"
        match = _GITHUB_TREE_RE.fullmatch(upstream_url)
        if match:
            repo, sha, subpath = match.groups()
            suffix = f"#{subpath}" if subpath else ""
            return f"gh://{repo}@{sha}{suffix}"

    return "hf://<org>/<repo>@<40-char-sha>"


def _detect_tier(
    entry: Mapping[str, Any],
    upstream_pin: Mapping[str, Any] | None,
) -> str:
    if entry.get("hosting") == "byo_only":
        return "byo"
    if upstream_pin is not None:
        pin_tier = upstream_pin.get("tier")
        pin_state = upstream_pin.get("state")
        if pin_tier == 3:
            return "byo"
        if pin_tier == 2 and pin_state != "sealed":
            return "pointer"
    digests = entry.get("digests")
    cert = entry.get("certification")
    env_digest = digests.get("environment_digest") if isinstance(digests, Mapping) else ""
    pkg_digest = digests.get("package_digest") if isinstance(digests, Mapping) else ""
    cert_status = cert.get("status") if isinstance(cert, Mapping) else ""
    if not env_digest and not pkg_digest and cert_status != "certified":
        return "pointer"
    return "hosted"


def _trainer_snippet(
    *,
    trainer: str,
    ref: str,
    version: str,
    ors_name: str | None,
    tier: str,
    fetch_command: str,
) -> tuple[str, str]:
    ref_ver = f"{ref}@{version}" if version else ref
    target = ors_name or ref_ver
    serve_ref = ref_ver if tier == "hosted" else ref
    quoted_serve_ref = shlex.quote(serve_ref)
    quoted_target = shlex.quote(target)
    quoted_verl_env_arg = shlex.quote(f"env.name={target}")
    if trainer == "alk":
        install_cmd = 'pip install "ai-learning-kit[env]"'
        snippet = (
            f"{install_cmd}\n"
            f"{fetch_command}\n"
            f"alk env serve {quoted_serve_ref}\n"
        )
        return install_cmd, snippet

    if trainer == "verl":
        install_cmd = 'pip install "ai-learning-kit[env]" verl'
        snippet = (
            f"{install_cmd}\n"
            f"{fetch_command}\n"
            f"# Serve the environment over Open Reward Standard (ORS) for verl:\n"
            f"alk env serve {quoted_serve_ref} --port 8080 &\n"
            f"python -m verl.trainer.main_ppo \\\n"
            f"  {quoted_verl_env_arg} \\\n"
            f"  env.ors_base_url=http://127.0.0.1:8080\n"
        )
        return install_cmd, snippet

    if trainer == "skyrl":
        install_cmd = 'pip install "ai-learning-kit[env]" skyrl'
        snippet = (
            f"{install_cmd}\n"
            f"{fetch_command}\n"
            f"# Serve the environment over Open Reward Standard (ORS) for SkyRL:\n"
            f"alk env serve {quoted_serve_ref} --port 8080 &\n"
            f"skyrl train \\\n"
            f"  --env-name {quoted_target} \\\n"
            f"  --env-url http://127.0.0.1:8080\n"
        )
        return install_cmd, snippet

    # trl
    install_cmd = 'pip install "ai-learning-kit[env]" trl'
    snippet = (
        f"{install_cmd}\n"
        f"{fetch_command}\n"
        f"# Connect TRL GRPOTrainer to the local ORS server:\n"
        f"# alk env serve {quoted_serve_ref} --port 8080\n"
        f"from alk.env.ors import ORSEnvironmentClient\n"
        f"client = ORSEnvironmentClient(\n"
        f'    base_url="http://127.0.0.1:8080",\n'
        f"    env_name={json.dumps(target)},\n"
        f")\n"
    )
    return install_cmd, snippet


def build_quickstart(
    detail: Mapping[str, Any],
    *,
    trainer: str = "alk",
    upstream_pin: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a tier- and trainer-aware quickstart payload from a public detail dict."""
    if not isinstance(trainer, str) or trainer not in SUPPORTED_TRAINERS:
        allowed = ", ".join(SUPPORTED_TRAINERS)
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            f"trainer must be one of: {allowed}.",
        )

    entry = _extract_entry(detail)
    ref = str(entry.get("ref") or "")
    version = str(entry.get("version") or "")
    ors_name = entry.get("ors_name") if isinstance(entry.get("ors_name"), str) else None
    hosting = str(entry.get("hosting") or "hosted")
    spdx = _derive_spdx(entry, upstream_pin)
    tier = _detect_tier(entry, upstream_pin)
    ref_ver = f"{ref}@{version}" if version else ref

    notes: list[str] = []
    if tier == "byo":
        upstream_uri = _derive_upstream_uri(entry, upstream_pin)
        quoted_uri = shlex.quote(upstream_uri)
        quoted_spdx = shlex.quote(spdx)
        if upstream_uri.startswith("gh://"):
            fetch_command = (
                f"alk env import {quoted_uri} --accept-license {quoted_spdx}"
            )
        else:
            fetch_command = (
                f"export HF_TOKEN=<your-hf-token> && "
                f"alk env import {quoted_uri} --accept-license {quoted_spdx}"
            )
        notes.append(
            "Bring-your-own environment: upstream bytes are not hosted by Future AGI and must be imported directly with explicit license acknowledgment."
        )
    elif tier == "pointer":
        fetch_command = f"alk env fetch {shlex.quote(ref)}"
        notes.append(
            "Tier 2 pointer: environment artifacts will be fetched and materialized on first use."
        )
    else:
        fetch_command = f"alk env pull {shlex.quote(ref_ver)}"

    install_cmd, snippet = _trainer_snippet(
        trainer=trainer,
        ref=ref,
        version=version,
        ors_name=ors_name,
        tier=tier,
        fetch_command=fetch_command,
    )

    return {
        "ref": ref,
        "version": version,
        "ors_name": ors_name,
        "tier": tier,
        "hosting": hosting,
        "trainer": trainer,
        "license_spdx": spdx,
        "install": install_cmd,
        "commands": [install_cmd, fetch_command],
        "snippet": snippet,
        "notes": notes,
    }
