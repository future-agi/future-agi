"""Unit tests for runtime-aware package install egress and additive overrides."""

from __future__ import annotations

import ast
import ipaddress
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_GATEWAY_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "hosted_harness_gateway.py"
)


class _HostedHarnessError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **kwargs: Any) -> None:
        self.events.append((event, kwargs))


def _load_egress_helpers(
    *,
    package_override: Any = None,
    extra_package_domains: Any = None,
    authoring_override: Any = None,
):
    """Load the egress helper functions from hosted_harness_gateway.py in isolation."""
    source = _GATEWAY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_GATEWAY_PATH))

    wanted_assigns = {
        "_PYTHON_PACKAGE_EGRESS_DOMAINS",
        "_NODE_PACKAGE_EGRESS_DOMAINS",
        "_NODE_RUNTIME_LANGUAGES",
        "_DNS_LABEL",
        "_NOT_IN_A_HOSTNAME",
    }
    wanted_funcs = {
        "_code_agent_runtime_language",
        "_default_package_install_egress_domains",
        "_validate_package_egress_entries",
        "_extra_package_install_egress_domains",
        "_authoring_egress_domains",
        "_package_install_egress_domains",
        "_is_plain_dns_hostname",
        "_with_package_install_egress",
    }

    selected: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            selected.append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in wanted_assigns:
                selected.append(node)
        elif isinstance(node, ast.Assign):
            if any(
                isinstance(t, ast.Name) and t.id in wanted_assigns for t in node.targets
            ):
                selected.append(node)

    settings_obj = SimpleNamespace()
    if package_override is not None:
        settings_obj.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = package_override
    if extra_package_domains is not None:
        settings_obj.ALK_HOSTED_EXTRA_PACKAGE_EGRESS_DOMAINS = extra_package_domains
    if authoring_override is not None:
        settings_obj.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = authoring_override

    logger = _Recorder()

    def _validate_egress_host(host: str) -> None:
        if host in {"localhost", "metadata.google.internal"} or host.endswith(
            ".internal"
        ):
            raise _HostedHarnessError("invalid_egress_host", "private host")

    ns: dict[str, Any] = {
        "Any": Any,
        "Iterable": Iterable,
        "Mapping": Mapping,
        "CODE_AGENT": "code_agent",
        "HostedHarnessError": _HostedHarnessError,
        "ipaddress": ipaddress,
        "re": re,
        "settings": settings_obj,
        "structlog_logger": logger,
        "url_gym": SimpleNamespace(is_website_job=lambda _job: False),
        "_hostname_from_url": lambda url: None,
        "_platform_egress_hosts": lambda hosts: [h for h in hosts if h],
        "_normalize_egress_domains": lambda domains: {
            d.strip().lower().rstrip(".")
            for d in domains
            if isinstance(d, str) and d.strip()
        },
        "_validate_egress_host": _validate_egress_host,
    }
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, str(_GATEWAY_PATH), "exec"), ns)
    ns["_logger"] = logger
    return ns


@pytest.mark.parametrize(
    "language", ["node", "nodejs", "javascript", "js", "typescript", "ts"]
)
def test_node_runtime_derives_npm_and_yarn_package_egress_hosts(language: str):
    ns = _load_egress_helpers()
    payload = {"metadata": {"code_agent": {"runtime": {"language": language}}}}
    detected = ns["_code_agent_runtime_language"](payload)
    assert detected == language

    hosts = ns["_package_install_egress_domains"](language=detected)
    assert hosts == [
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "registry.yarnpkg.com",
    ]

    merged = ns["_with_package_install_egress"](
        {"api.example.test"}, max_domains=20, language=detected
    )
    assert {"registry.npmjs.org", "registry.yarnpkg.com"} <= merged


def test_python_runtime_keeps_minimal_package_egress_without_node_registries():
    ns = _load_egress_helpers()
    assert ns["_code_agent_runtime_language"]({}) == "python"
    assert ns["_package_install_egress_domains"](language="python") == [
        "pypi.org",
        "files.pythonhosted.org",
    ]
    authoring = ns["_authoring_egress_domains"]({}, "", provider_profile=False)
    assert "pypi.org" in authoring
    assert "registry.npmjs.org" not in authoring


def test_extra_package_egress_override_extends_defaults_without_wiping_them():
    ns = _load_egress_helpers(
        extra_package_domains=[
            "npm.mirror.example.test",
            "10.0.0.5",
            "*.com",
            "pypi.org",
        ]
    )
    hosts = ns["_package_install_egress_domains"](language="node")
    assert hosts == [
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "registry.yarnpkg.com",
        "npm.mirror.example.test",
    ]
    assert ("package_egress_extra_entries_dropped", {"dropped": 2}) in ns[
        "_logger"
    ].events

    authoring = ns["_authoring_egress_domains"](
        {}, "", provider_profile=False, language="node"
    )
    assert "github.com" in authoring
    assert "registry.npmjs.org" in authoring
    assert "npm.mirror.example.test" in authoring


def test_replacement_override_preserves_private_mirror_behavior():
    ns = _load_egress_helpers(package_override=["pkgs.example-mirror.test"])
    assert ns["_package_install_egress_domains"](language="node") == [
        "pkgs.example-mirror.test"
    ]
