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
_BUILD_OVERRIDES_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "harness_build_overrides.py"
)


def _load_native_pythons() -> tuple[str, ...]:
    source = _BUILD_OVERRIDES_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_BUILD_OVERRIDES_PATH))
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "NATIVE_PYTHONS"
            and node.value is not None
        ):
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("NATIVE_PYTHONS not found in harness_build_overrides.py")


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
        "_MAX_EGRESS_DOMAINS",
        "_PRIVATE_HOST_PATTERNS",
        "_EGRESS_DNS_LABEL",
        "_EGRESS_HOSTNAME_PATTERN",
        "_PYTHON_PACKAGE_EGRESS_DOMAINS",
        "_PYTHON_DOWNLOAD_EGRESS_DOMAINS",
        "_BUNDLED_PYTHON_MINORS",
        "_PYTHON_SPEC_CLAUSE_RE",
        "_PYTHON_RUNTIME_LANGUAGES",
        "_NODE_PACKAGE_EGRESS_DOMAINS",
        "_NODE_RUNTIME_LANGUAGES",
        "_DNS_LABEL",
        "_NOT_IN_A_HOSTNAME",
    }
    wanted_funcs = {
        "_normalize_egress_domains",
        "_validate_egress_host",
        "_bundled_python_satisfies",
        "_code_agent_runtime_language",
        "_code_agent_requires_python_download",
        "_default_package_install_egress_domains",
        "_validate_package_egress_entries",
        "_extra_package_install_egress_domains",
        "_authoring_egress_domains",
        "_package_install_egress_domains",
        "_is_plain_dns_hostname",
        "_compact_egress_domains",
        "_validate_resolved_egress_domains",
        "_certify_include_source_hosts",
        "_with_certify_egress",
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

    ns: dict[str, Any] = {
        "Any": Any,
        "Iterable": Iterable,
        "Mapping": Mapping,
        "CODE_AGENT": "code_agent",
        "HostedHarnessError": _HostedHarnessError,
        "NATIVE_PYTHONS": _load_native_pythons(),
        "ipaddress": ipaddress,
        "re": re,
        "settings": settings_obj,
        "structlog_logger": logger,
        "url_gym": SimpleNamespace(is_website_job=lambda _job: False),
        "_hostname_from_url": lambda url: None,
        "_platform_egress_hosts": lambda hosts: [h for h in hosts if h],
    }
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, str(_GATEWAY_PATH), "exec"), ns)
    ns["_logger"] = logger
    return ns


def _load_daytona_validator():
    """Load _validate_daytona_allowed_domains from daytona.py in isolation."""
    daytona_path = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "hosted_sandbox"
        / "daytona.py"
    )
    source = daytona_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(daytona_path))

    class _ConfigErr(Exception):
        pass

    wanted_assigns = {
        "_DNS_LABEL",
        "_ALLOWED_DOMAIN_PATTERN",
        "_DAYTONA_MAX_EGRESS_DOMAINS",
    }
    selected: list[ast.stmt] = []
    for node in tree.body:
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "_validate_daytona_allowed_domains"
        ):
            selected.append(node)
        elif isinstance(node, ast.Assign):
            if any(
                isinstance(t, ast.Name) and t.id in wanted_assigns for t in node.targets
            ):
                selected.append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in wanted_assigns:
                selected.append(node)

    ns: dict[str, Any] = {
        "ipaddress": ipaddress,
        "re": re,
        "SandboxProviderConfigurationError": _ConfigErr,
    }
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), str(daytona_path), "exec"),
        ns,
    )
    return ns["_validate_daytona_allowed_domains"], _ConfigErr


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


def test_certify_egress_for_non_github_browser_node_fits_within_daytona_20_cap():
    ns = _load_egress_helpers()
    browser_sites = {f"site{i}.example.test" for i in range(10)}
    base = browser_sites | {
        "api.openai.com",
        "gateway.example.test",
        "callback.example.test",
    }
    merged = ns["_with_certify_egress"](
        base,
        {},
        max_domains=20,
        language="node",
        include_source_hosts=False,
    )
    assert len(merged) == 17
    assert {
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "registry.yarnpkg.com",
    } <= merged
    assert "github.com" not in merged


def test_certify_egress_for_github_browser_node_compacts_github_subdomains_to_fit_20_cap():
    ns = _load_egress_helpers()
    browser_sites = {f"site{i}.example.test" for i in range(10)}
    base = browser_sites | {
        "api.openai.com",
        "gateway.example.test",
        "callback.example.test",
    }
    # 13 base + 5 GitHub hosts + 4 Node/Python package hosts = 22 > 20: fail closed without wildcard widening.
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_with_certify_egress"](
            base,
            {},
            max_domains=20,
            language="node",
            include_source_hosts=True,
        )
    assert exc_info.value.code == "bundle_cache_miss_egress"
    assert "allowed_egress_domains" in str(exc_info.value)
    assert "browser.allowed_sites" in str(exc_info.value)

    # At exact cap 20 (8 browser sites + 3 base + 5 GitHub + 4 pkg), exact hostnames are preserved.
    base_at_20 = {f"site{i}.example.test" for i in range(8)} | {
        "api.openai.com",
        "gateway.example.test",
        "callback.example.test",
    }
    merged = ns["_with_certify_egress"](
        base_at_20,
        {},
        max_domains=20,
        language="node",
        include_source_hosts=True,
    )
    assert len(merged) == 20
    assert {
        "github.com",
        "codeload.github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
    } <= merged
    assert "*.github.com" not in merged
    assert "*.githubusercontent.com" not in merged


def test_compact_egress_domains_deduplicates_wildcard_covered_subdomains_only():
    ns = _load_egress_helpers()
    compacted = ns["_compact_egress_domains"](
        {"*.example.test", "api.example.test", "deep.sub.example.test", "example.test"}
    )
    assert compacted == {"*.example.test", "example.test"}


def test_certify_egress_over_cap_raises_actionable_error():
    ns = _load_egress_helpers()
    too_many = {f"site{i}.example.test" for i in range(19)}
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_with_certify_egress"](
            too_many,
            {},
            max_domains=20,
            language="node",
            include_source_hosts=False,
        )
    assert exc_info.value.code == "bundle_cache_miss_egress"
    assert "allowed_egress_domains" in str(exc_info.value)
    assert "browser.allowed_sites" in str(exc_info.value)


def test_daytona_validate_allowed_domains_deduplicates_and_enforces_20_cap():
    validate, config_err = _load_daytona_validator()

    deduped = validate(
        (
            "pypi.org",
            "PYPI.ORG.",
            "*.github.com",
            "api.github.com",
            "github.com",
        )
    )
    assert deduped == ("pypi.org", "*.github.com", "github.com")

    exact_20 = tuple(f"host{i}.example.test" for i in range(20))
    assert validate(exact_20) == exact_20

    over_cap = tuple(f"host{i}.example.test" for i in range(21))
    with pytest.raises(config_err, match="at most 20 egress domains"):
        validate(over_cap)


def test_validate_resolved_egress_returns_compacted_set_accepted_by_daytona():
    ns = _load_egress_helpers()
    validate_daytona, _ = _load_daytona_validator()
    github_hosts = [
        "github.com",
        "codeload.github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
    ]
    over_cap = {*(f"site{i}.example.test" for i in range(16)), *github_hosts}
    assert len(over_cap) == 21
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_validate_resolved_egress_domains"](over_cap, max_domains=20)
    assert exc_info.value.code == "egress_domain_limit_exceeded"
    assert "allowed_egress_domains" in str(exc_info.value)
    assert "browser.allowed_sites" in str(exc_info.value)

    # Lossless wildcard deduplication brings 21 raw entries within the 20 cap.
    lossless_21 = {
        *(f"site{i}.example.test" for i in range(14)),
        "*.cdn.example.test",
        "assets.cdn.example.test",
        *github_hosts,
    }
    assert len(lossless_21) == 21
    compacted = ns["_validate_resolved_egress_domains"](lossless_21, max_domains=20)
    assert len(compacted) == 20
    assert "*.github.com" not in compacted
    assert "*.githubusercontent.com" not in compacted
    validated = validate_daytona(tuple(sorted(compacted)))
    assert len(validated) == 20


def test_github_pair_compaction_skips_customer_pairs_and_under_cap_lists():
    ns = _load_egress_helpers()
    github_hosts = [
        "github.com",
        "codeload.github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
    ]

    # Over-cap lists with GitHub pairs always fail closed without wildcard widening.
    over_21 = {*(f"site{i}.example.test" for i in range(16)), *github_hosts}
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_validate_resolved_egress_domains"](over_21, max_domains=20)
    assert exc_info.value.code == "egress_domain_limit_exceeded"

    # Under the 20-domain cap, exact hostnames are preserved.
    under_cap = {*(f"site{i}.example.test" for i in range(5)), *github_hosts}
    kept = ns["_validate_resolved_egress_domains"](under_cap, max_domains=20)
    assert kept == under_cap
    assert "*.github.com" not in kept
    assert "*.githubusercontent.com" not in kept


def test_github_pair_compaction_resweeps_newly_subsumed_subdomains():
    ns = _load_egress_helpers()
    domains = {
        *(f"site{i}.example.test" for i in range(18)),
        "gist.github.com",
        "codeload.github.com",
        "api.github.com",
    }
    assert len(domains) == 21

    # Never synthesize *.github.com to drop gist.github.com; fail closed at cap 20.
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_validate_resolved_egress_domains"](domains, max_domains=20)
    assert exc_info.value.code == "egress_domain_limit_exceeded"

    # An explicit wildcard already present in the input losslessly subsumes its subdomains.
    explicit_wildcard = {
        *(f"site{i}.example.test" for i in range(18)),
        "*.github.com",
        "gist.github.com",
        "api.github.com",
    }
    compacted = ns["_validate_resolved_egress_domains"](
        explicit_wildcard, max_domains=20
    )
    assert "*.github.com" in compacted
    assert "gist.github.com" not in compacted
    assert "api.github.com" not in compacted
    assert len(compacted) == 19


def test_certify_call_site_wires_source_kind_and_runtime_language():
    ns = _load_egress_helpers()
    assert ns["_certify_include_source_hosts"]({"source": {"kind": "github"}}) is True
    assert ns["_certify_include_source_hosts"]({"source": {"kind": "GitHub"}}) is True
    assert ns["_certify_include_source_hosts"]({"source": {"kind": "archive"}}) is False
    assert ns["_certify_include_source_hosts"]({"source": None}) is False
    assert ns["_certify_include_source_hosts"]({}) is False

    tree = ast.parse(
        _GATEWAY_PATH.read_text(encoding="utf-8"), filename=str(_GATEWAY_PATH)
    )
    certify_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_with_certify_egress"
    ]
    assert len(certify_calls) == 1
    kw_exprs = {
        kw.arg: ast.unparse(kw.value) for kw in certify_calls[0].keywords if kw.arg
    }
    assert kw_exprs["max_domains"] == "self.client.max_egress_domains"
    assert kw_exprs["language"] == "_code_agent_runtime_language(payload)"
    assert kw_exprs["include_source_hosts"] == "_certify_include_source_hosts(payload)"
    assert (
        kw_exprs["include_python_downloads"]
        == "_code_agent_requires_python_download(payload)"
    )

    install_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_with_package_install_egress"
    ]
    assert len(install_calls) == 1
    install_kw_exprs = {
        kw.arg: ast.unparse(kw.value) for kw in install_calls[0].keywords if kw.arg
    }
    assert install_kw_exprs["max_domains"] == "self.client.max_egress_domains"
    assert install_kw_exprs["language"] == "_code_agent_runtime_language(payload)"
    assert (
        install_kw_exprs["include_python_downloads"]
        == "_code_agent_requires_python_download(payload)"
    )


def test_launch_sites_assign_compacted_egress_domains_for_sandbox_spec():
    tree = ast.parse(
        _GATEWAY_PATH.read_text(encoding="utf-8"), filename=str(_GATEWAY_PATH)
    )
    assigned_calls: list[ast.Call] = []
    all_calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_validate_resolved_egress_domains"
        ):
            all_calls.append(node)
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "_validate_resolved_egress_domains"
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "allowed_domains"
        ):
            assigned_calls.append(node.value)

    assert len(all_calls) == 3
    assert len(assigned_calls) == 3
    for call in assigned_calls:
        kw_names = {kw.arg for kw in call.keywords}
        assert "max_domains" in kw_names
        assert "compact_authoring_hosts" not in kw_names


def test_with_certify_egress_never_rewrites_customer_listed_github_pairs():
    ns = _load_egress_helpers()
    base = {
        *(f"site{i}.example.test" for i in range(10)),
        "codeload.github.com",
        "api.github.com",
        "gateway.example.test",
        "callback.example.test",
    }
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_with_certify_egress"](
            base,
            {},
            max_domains=20,
            language="node",
            include_source_hosts=True,
        )
    assert exc_info.value.code == "bundle_cache_miss_egress"


def test_compact_egress_domains_exact_20_vs_21_boundary_and_early_break():
    ns = _load_egress_helpers()
    github_hosts = [
        "github.com",
        "codeload.github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
    ]

    exact_20 = {*(f"site{i}.example.test" for i in range(15)), *github_hosts}
    assert len(exact_20) == 20
    kept_20 = ns["_validate_resolved_egress_domains"](exact_20, max_domains=20)
    assert kept_20 == exact_20
    assert "*.github.com" not in kept_20
    assert "*.githubusercontent.com" not in kept_20

    at_21 = exact_20 | {"site15.example.test"}
    assert len(at_21) == 21
    assert ns["_compact_egress_domains"](at_21) == at_21
    with pytest.raises(_HostedHarnessError) as exc_info:
        ns["_validate_resolved_egress_domains"](at_21, max_domains=20)
    assert exc_info.value.code == "egress_domain_limit_exceeded"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (">=3.10", False),
        ("3.10+", False),
        (">=3.10,<3.14", False),
        ("~=3.10", False),
        ("~=3.12.1", False),
        ("3.11", False),
        ("3.12.4", False),
        ("3.10", True),
        ("3.10.14", True),
        ("==3.10.*", True),
        ("~=3.10.2", True),
        ("~=3.15", True),
        ("~=2.7", True),
        (">=3.10,<3.11", True),
        ("<3.11", True),
    ],
)
def test_python_download_egress_only_for_non_bundled_python_versions(
    version: str, expected: bool
):
    ns = _load_egress_helpers()
    payload = {
        "metadata": {
            "code_agent": {"runtime": {"language": "python", "version": version}}
        }
    }
    assert ns["_code_agent_requires_python_download"](payload) is expected

    hosts = ns["_package_install_egress_domains"](
        language="python", include_python_downloads=expected
    )
    assert ("release-assets.githubusercontent.com" in hosts) is expected

    authoring = ns["_authoring_egress_domains"](
        {},
        "",
        provider_profile=False,
        job=SimpleNamespace(payload=payload),
        include_source_hosts=False,
    )
    assert ("release-assets.githubusercontent.com" in authoring) is expected
    assert ("github.com" in authoring) is expected


@pytest.mark.parametrize(
    ("language", "version"),
    [
        ("go", "1.22"),
        ("bun", "1.1"),
        ("node", "20.11"),
        ("rust", "1.78"),
    ],
)
def test_non_python_runtimes_never_trigger_python_download_egress(
    language: str, version: str
):
    ns = _load_egress_helpers()
    payload = {"runtime": {"language": language, "version": version}}
    assert ns["_code_agent_requires_python_download"](payload) is False
    hosts = ns["_package_install_egress_domains"](
        language=language, include_python_downloads=True
    )
    assert "release-assets.githubusercontent.com" not in hosts


def test_simulation_only_payload_wires_python_download_egress_on_run_and_certify():
    ns = _load_egress_helpers()
    payload = {"runtime": {"version": "3.10"}}
    language = ns["_code_agent_runtime_language"](payload)
    needs_download = ns["_code_agent_requires_python_download"](payload)
    assert language == "python"
    assert needs_download is True

    install_domains = ns["_with_package_install_egress"](
        {"api.example.test"},
        max_domains=20,
        language=language,
        include_python_downloads=needs_download,
    )
    assert "release-assets.githubusercontent.com" in install_domains
    assert {"github.com", "objects.githubusercontent.com"} <= install_domains

    certify_domains = ns["_with_certify_egress"](
        {"api.example.test"},
        {},
        max_domains=20,
        language=language,
        include_source_hosts=False,
        include_python_downloads=needs_download,
    )
    assert "release-assets.githubusercontent.com" in certify_domains
    assert {"github.com", "objects.githubusercontent.com"} <= certify_domains

    bundled_payload = {"runtime": {"version": "3.12"}}
    bundled_needs_download = ns["_code_agent_requires_python_download"](bundled_payload)
    assert bundled_needs_download is False
    bundled_install = ns["_with_package_install_egress"](
        {"api.example.test"},
        max_domains=20,
        language=ns["_code_agent_runtime_language"](bundled_payload),
        include_python_downloads=bundled_needs_download,
    )
    assert "release-assets.githubusercontent.com" not in bundled_install
    bundled_certify = ns["_with_certify_egress"](
        {"api.example.test"},
        {},
        max_domains=20,
        language=ns["_code_agent_runtime_language"](bundled_payload),
        include_source_hosts=False,
        include_python_downloads=bundled_needs_download,
    )
    assert "release-assets.githubusercontent.com" not in bundled_certify
