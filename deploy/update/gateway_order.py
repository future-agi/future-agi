"""Enforce gateway-first release ordering between FUTURE_AGI_VERSION and AGENTCC_GATEWAY_VERSION.

The backend relies on gateway endpoints and strict-decoded org config fields
(such as ``privacy.gateway_log_storage_mode``) introduced in matching gateway
releases. Upgrading the backend ahead of the gateway causes org config pushes
and gateway-backed evaluators to fail, whereas a newer gateway with an older
backend is supported.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

_VERSION_NUMBER_DIGITS = 18
_VERSION_NUMBER = rf"(0|[1-9][0-9]{{0,{_VERSION_NUMBER_DIGITS - 1}}})"
_SEMVER_RE = re.compile(
    rf"^v?{_VERSION_NUMBER}\.{_VERSION_NUMBER}\.{_VERSION_NUMBER}"
    rf"(?:-(alpha|beta|rc)\.{_VERSION_NUMBER})?$"
)
_PRERELEASE_ORDER = {"alpha": 0, "beta": 1, "rc": 2}


def parse_release_semver(
    tag: str | None,
) -> tuple[int, int, int, int, int] | None:
    """Parse a pinned release tag into a sortable tuple, or None for non-semver tags.

    Empty, floating (``latest``), local/dev, and custom non-semver tags return
    ``None`` so callers handle them without false positives. Optional image
    digest suffixes (``@sha256:...``) are stripped before parsing.
    """
    if not isinstance(tag, str):
        return None
    cleaned = tag.strip()
    if not cleaned:
        return None
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[0].strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if not match:
        return None
    major, minor, patch, pre, pre_num = match.groups()
    if pre is None:
        return int(major), int(minor), int(patch), 3, 0
    return int(major), int(minor), int(patch), _PRERELEASE_ORDER[pre], int(pre_num)


def check_gateway_version_order(
    backend_version: str | None,
    gateway_version: str | None,
) -> str | None:
    """Return an error message if ``gateway_version`` is older than ``backend_version``.

    Returns ``None`` when either version is empty or non-semver (for example
    ``local``, ``latest``, ``dev``, or a custom tag), or when the gateway
    version is equal to or newer than the backend version.
    """
    backend_parsed = parse_release_semver(backend_version)
    gateway_parsed = parse_release_semver(gateway_version)
    if backend_parsed is None or gateway_parsed is None:
        return None
    if gateway_parsed < backend_parsed:
        backend_label = (backend_version or "").strip()
        gateway_label = (gateway_version or "").strip()
        backend_target = backend_label.split("@", 1)[0].strip()
        return (
            f"Refusing to upgrade FUTURE_AGI_VERSION ({backend_label}) while "
            f"AGENTCC_GATEWAY_VERSION ({gateway_label}) is older: upgrade "
            f"AGENTCC_GATEWAY_VERSION to at least {backend_target} first and "
            "wait until agentcc-gateway is healthy before upgrading "
            "FUTURE_AGI_VERSION."
        )
    return None


def check_env_gateway_order(env: Mapping[str, str]) -> str | None:
    """Validate ``FUTURE_AGI_VERSION`` vs ``AGENTCC_GATEWAY_VERSION`` from an env mapping."""
    return check_gateway_version_order(
        env.get("FUTURE_AGI_VERSION"),
        env.get("AGENTCC_GATEWAY_VERSION"),
    )


def _load_envfile() -> tuple[Callable[[Path], dict[str, str]], type[Exception]]:
    """Load sibling ``envfile`` without an absolute ``deploy.*`` import."""
    if __package__:
        from .envfile import EnvFileError, read_env

        return read_env, EnvFileError
    package = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "_futureagi_gateway_order_envfile",
        package / "envfile.py",
        submodule_search_locations=[str(package)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load envfile from {package}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.read_env, module.EnvFileError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that AGENTCC_GATEWAY_VERSION is not older than FUTURE_AGI_VERSION."
    )
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--backend", default=None)
    parser.add_argument("--gateway", default=None)
    args = parser.parse_args(argv)

    if args.env_file is not None:
        read_env, env_file_error = _load_envfile()
        try:
            env = read_env(args.env_file)
        except (OSError, env_file_error) as exc:
            sys.stderr.write(f"Could not read env file {args.env_file}: {exc}\n")
            return 1
        backend_version = (
            args.backend if args.backend is not None else env.get("FUTURE_AGI_VERSION")
        )
        gateway_version = (
            args.gateway
            if args.gateway is not None
            else env.get("AGENTCC_GATEWAY_VERSION")
        )
    else:
        backend_version = args.backend
        gateway_version = args.gateway

    error = check_gateway_version_order(backend_version, gateway_version)
    if error:
        sys.stderr.write(f"{error}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
