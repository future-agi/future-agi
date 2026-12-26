#!/usr/bin/env python3
"""Synchronize and verify byte-for-byte parity of the Django connector catalog copy.

futureagi/agentcc/connector_catalog/catalog.json must be an exact byte-for-byte
copy of agentcc-gateway/catalog/connectors/dist/catalog.json. Hand-editing the
Django copy causes the UI to advertise connectors or defaults that the gateway
refuses.

Either side may be committed gzip-compressed (catalog.json.gz), as the gateway
embeds it and Django reads it; the check then compares the decompressed bundles.

Usage:
    python3 scripts/sync-connector-catalog.py --check
    python3 scripts/sync-connector-catalog.py --sync
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GATEWAY_BUNDLE = (
    REPO_ROOT / "agentcc-gateway" / "catalog" / "connectors" / "dist" / "catalog.json"
)
DEFAULT_DJANGO_BUNDLE = (
    REPO_ROOT / "futureagi" / "agentcc" / "connector_catalog" / "catalog.json"
)
ALLOWED_DJANGO_DIR_ENTRIES = frozenset({"catalog.json", "catalog.json.gz", "README.md"})

BUNDLE_SCHEMA = "connector-catalog-bundle/v1"
BUNDLE_KEYS = frozenset(
    {"schema", "version", "sha256", "sourceCommit", "apps", "providers", "platforms"}
)
VERSION_RE = re.compile(
    r"^[0-9]{4}\.(0[1-9]|1[0-2])\.(0[1-9]|[12][0-9]|3[01])\.(0|[1-9][0-9]{0,3})$"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

BLOCKED_FIXED_REST_HOSTS: dict[str, str] = {
    "moodledemo.net": "public demo host",
    "ci.jenkins.io": "public Jenkins project instance",
    "meta.discourse.org": "public Discourse community instance",
    "dev.coder.com": "public Coder development instance",
    "codeberg.org": "public Forgejo hosting instance",
    "try.access.worldpay.com": "vendor test/try environment",
    "demo.goharbor.io": "public Harbor demo instance",
    "registry.goharbor.io": "public Harbor registry instance",
    "ci.woodpecker-ci.org": "public Woodpecker CI project instance",
    "gerrit-review.googlesource.com": "public Gerrit project instance",
}

SELF_HOSTED_APP_IDS: frozenset[str] = frozenset(
    {
        "jenkins",
        "discourse",
        "coder",
        "coder-workspaces",
        "forgejo",
        "gitea",
        "harbor",
        "harbor-registry",
        "moodle",
        "moodle-lms",
        "nextcloud",
        "mattermost",
        "orthanc-dicom",
        "sonarqube",
        "argocd",
        "grafana",
        "prometheus",
        "prometheus-api",
        "backstage",
        "backstage-spotify",
        "gitlab-self-hosted",
    }
)

NON_PRODUCTION_HOST_LABELS: frozenset[str] = frozenset(
    {"demo", "sandbox", "example", "try", "test", "uat", "staging", "stage", "dev"}
)
NON_PRODUCTION_HOST_PREFIXES: tuple[str, ...] = (
    "demo-",
    "sandbox-",
    "try-",
    "test-",
    "uat-",
    "staging-",
    "stage-",
    "dev-",
)
# Official production API hosts whose vendor hostname has a "dev" label. These
# lists mirror the gateway's runtime L1 rule (knownFixedNonCustomerHosts,
# selfHostedAppIDs, knownProductionDevHosts in
# agentcc-gateway/internal/connectorcatalog/manifest/l1.go), so this check never
# refuses a bundle the gateway loads.
KNOWN_PRODUCTION_DEV_HOSTS: frozenset[str] = frozenset(
    {"dev.azure.com", "dev.to", "dev.dixa.io", "dev.slicktext.com", "dev.zuplo.com"}
)


def _check_rest_provider_origins(doc: dict[str, Any], label: str) -> list[str]:
    """Fail closed if any active REST provider targets a fixed community, demo,
    vendor-test, or self-hosted origin without a customer host_selector."""
    errors: list[str] = []
    for provider in doc.get("providers", []):
        if not isinstance(provider, dict):
            continue
        if provider.get("kind") != "rest":
            continue
        lifecycle = provider.get("lifecycle") or {}
        if isinstance(lifecycle, dict) and lifecycle.get("status") == "sunset":
            continue
        app_id = str(provider.get("app") or "").strip().lower()
        pid = str(provider.get("id") or "").strip()
        auth = provider.get("auth") if isinstance(provider.get("auth"), dict) else {}
        parts = auth.get("credentialParts") if isinstance(auth.get("credentialParts"), list) else []
        has_host_selector = any(
            isinstance(p, dict) and p.get("kind") == "host_selector" for p in parts
        )
        has_secret = any(
            isinstance(p, dict) and bool(p.get("secret")) for p in parts
        )
        if app_id in SELF_HOSTED_APP_IDS and has_secret and not has_host_selector:
            errors.append(
                f"{label}: self-hosted REST provider {app_id}/{pid} carries secret "
                "credentials without a host_selector credential part"
            )
        tools_obj = provider.get("tools") if isinstance(provider.get("tools"), dict) else {}
        items = tools_obj.get("items") if isinstance(tools_obj.get("items"), list) else []
        for tool in items:
            if not isinstance(tool, dict):
                continue
            schema = tool.get("inputSchema")
            origin = schema.get("x-origin") if isinstance(schema, dict) else None
            if not isinstance(origin, str) or not origin.strip():
                continue
            host = (urlparse(origin.strip()).hostname or "").strip().lower().rstrip(".")
            if (
                not host
                or host == "localhost"
                or host.endswith((".test", ".invalid", ".localhost"))
            ):
                continue
            matched_blocked = next(
                (
                    (blocked, why)
                    for blocked, why in BLOCKED_FIXED_REST_HOSTS.items()
                    if host == blocked or host.endswith(f".{blocked}")
                ),
                None,
            )
            if matched_blocked:
                blocked, why = matched_blocked
                errors.append(
                    f"{label}: {app_id}/{pid} tool {tool.get('name')} x-origin host {host} "
                    f"targets {why} ({blocked}) and cannot be shipped as a fixed origin"
                )
                continue
            labels = host.split(".")
            # The final label is the TLD, so production .dev domains such as
            # api.depot.dev pass while dev.example.com does not.
            checked = labels[:-1] if len(labels) >= 2 else labels
            bad_label = next(
                (
                    lbl
                    for lbl in checked
                    if (
                        lbl in NON_PRODUCTION_HOST_LABELS
                        or lbl.startswith(NON_PRODUCTION_HOST_PREFIXES)
                    )
                    and not (lbl == "dev" and host in KNOWN_PRODUCTION_DEV_HOSTS)
                ),
                None,
            )
            if bad_label:
                errors.append(
                    f"{label}: {app_id}/{pid} tool {tool.get('name')} x-origin host {host} "
                    f"targets non-production host label {bad_label!r}"
                )
                continue
            if any(lbl.startswith("your-") for lbl in labels) and not has_host_selector:
                errors.append(
                    f"{label}: {app_id}/{pid} tool {tool.get('name')} x-origin host {host} "
                    "is a placeholder host and requires a host_selector credential part"
                )
            elif app_id in SELF_HOSTED_APP_IDS and not has_host_selector:
                errors.append(
                    f"{label}: {app_id}/{pid} tool {tool.get('name')} x-origin host {host} "
                    "belongs to a self-hosted app and requires a host_selector credential part"
                )
    return errors


def _utf16_sort_key(text: str) -> bytes:
    """Order object keys by UTF-16BE code units as required by RFC 8785 (JCS)."""
    return text.encode("utf-16-be")


def _encode_jcs(value: Any) -> str:
    """Serialize a JSON value in RFC 8785 (JCS) canonical form."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite number in catalog bundle: {value!r}")
        if value == 0.0:
            return "0"
        if value.is_integer() and abs(value) < (1 << 53):
            return str(int(value))
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(_encode_jcs(item) for item in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: _utf16_sort_key(str(kv[0])))
        return (
            "{"
            + ",".join(
                f"{json.dumps(str(k), ensure_ascii=False)}:{_encode_jcs(v)}"
                for k, v in items
            )
            + "}"
        )
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")


def compute_bundle_digest(doc: dict[str, Any]) -> str:
    """Compute the canonical SHA-256 hex digest of {apps, platforms, providers}."""
    payload = {
        "apps": doc.get("apps", []),
        "platforms": doc.get("platforms", []),
        "providers": doc.get("providers", []),
    }
    canonical = _encode_jcs(payload).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def parse_and_validate_bundle(
    raw: bytes, label: str
) -> tuple[dict[str, Any], list[str]]:
    """Parse a connector-catalog-bundle/v1 JSON document and validate its envelope."""
    errors: list[str] = []
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, [f"{label}: invalid JSON ({exc})"]

    if not isinstance(doc, dict):
        return {}, [f"{label}: root must be a JSON object"]

    extra = sorted(set(doc.keys()) - BUNDLE_KEYS)
    missing = sorted(BUNDLE_KEYS - set(doc.keys()))
    if extra:
        errors.append(f"{label}: unexpected keys {extra}")
    if missing:
        errors.append(f"{label}: missing required keys {missing}")
    if errors:
        return doc, errors

    if doc["schema"] != BUNDLE_SCHEMA:
        errors.append(
            f"{label}: schema is {doc['schema']!r}, expected {BUNDLE_SCHEMA!r}"
        )
    if not isinstance(doc["version"], str) or not VERSION_RE.match(doc["version"]):
        errors.append(f"{label}: version {doc['version']!r} is not YYYY.MM.DD.N")
    if not isinstance(doc["sourceCommit"], str) or not COMMIT_RE.match(
        doc["sourceCommit"]
    ):
        errors.append(
            f"{label}: sourceCommit {doc['sourceCommit']!r} is not a 40-char git SHA"
        )
    if not isinstance(doc["sha256"], str) or not SHA256_RE.match(doc["sha256"]):
        errors.append(
            f"{label}: sha256 {doc['sha256']!r} is not 64 lowercase hex chars"
        )

    for field in ("apps", "providers", "platforms"):
        if not isinstance(doc[field], list):
            errors.append(f"{label}: {field} must be a list")

    if not errors:
        expected_sha = compute_bundle_digest(doc)
        if doc["sha256"] != expected_sha:
            errors.append(
                f"{label}: sha256 {doc['sha256']} does not match canonical record digest {expected_sha}"
            )
        errors.extend(_check_rest_provider_origins(doc, label))
    return doc, errors


def _provider_index(doc: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for item in doc.get("providers", []):
        if isinstance(item, dict):
            app = str(item.get("app", ""))
            pid = str(item.get("id", ""))
            if app and pid:
                index[(app, pid)] = item
    return index


def _app_index(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for item in doc.get("apps", []):
        if isinstance(item, dict) and item.get("id"):
            index[str(item["id"])] = item
    return index


def summarize_bundle_drift(
    gateway_doc: dict[str, Any], django_doc: dict[str, Any]
) -> list[str]:
    """Return human-readable structural drift lines between gateway and Django bundles."""
    lines: list[str] = []
    if gateway_doc.get("version") != django_doc.get("version"):
        lines.append(
            f"version mismatch: gateway={gateway_doc.get('version')} django={django_doc.get('version')}"
        )
    if gateway_doc.get("sha256") != django_doc.get("sha256"):
        lines.append(
            f"sha256 mismatch: gateway={str(gateway_doc.get('sha256'))[:12]} django={str(django_doc.get('sha256'))[:12]}"
        )
    if gateway_doc.get("sourceCommit") != django_doc.get("sourceCommit"):
        lines.append(
            f"sourceCommit mismatch: gateway={str(gateway_doc.get('sourceCommit'))[:12]} django={str(django_doc.get('sourceCommit'))[:12]}"
        )

    gw_apps = _app_index(gateway_doc)
    dj_apps = _app_index(django_doc)
    extra_apps = sorted(set(dj_apps) - set(gw_apps))
    missing_apps = sorted(set(gw_apps) - set(dj_apps))
    if extra_apps:
        lines.append(
            f"django has {len(extra_apps)} extra app(s): {', '.join(extra_apps[:8])}"
        )
    if missing_apps:
        lines.append(
            f"django is missing {len(missing_apps)} app(s): {', '.join(missing_apps[:8])}"
        )

    changed_defaults = sorted(
        app_id
        for app_id in set(gw_apps) & set(dj_apps)
        if gw_apps[app_id].get("defaultProvider")
        != dj_apps[app_id].get("defaultProvider")
    )
    if changed_defaults:
        lines.append(
            f"defaultProvider differs on {len(changed_defaults)} app(s): {', '.join(changed_defaults[:8])}"
        )

    gw_providers = _provider_index(gateway_doc)
    dj_providers = _provider_index(django_doc)
    extra_providers = sorted(set(dj_providers) - set(gw_providers))
    missing_providers = sorted(set(gw_providers) - set(dj_providers))
    if extra_providers:
        sample = [f"{a}/{p}" for a, p in extra_providers[:8]]
        lines.append(
            f"django has {len(extra_providers)} extra provider(s): {', '.join(sample)}"
        )
    if missing_providers:
        sample = [f"{a}/{p}" for a, p in missing_providers[:8]]
        lines.append(
            f"django is missing {len(missing_providers)} provider(s): {', '.join(sample)}"
        )

    changed_client_sources = sorted(
        f"{a}/{p}"
        for (a, p) in set(gw_providers) & set(dj_providers)
        if ((gw_providers[(a, p)].get("auth") or {}).get("oauth2") or {}).get(
            "clientSources"
        )
        != ((dj_providers[(a, p)].get("auth") or {}).get("oauth2") or {}).get(
            "clientSources"
        )
    )
    if changed_client_sources:
        lines.append(
            f"auth.oauth2.clientSources differs on {len(changed_client_sources)} provider(s): "
            f"{', '.join(changed_client_sources[:8])}"
        )
    return lines


def resolve_bundle(path: Path) -> Path | None:
    """Return the committed bundle at path, else its gzip form (path + ".gz"), else None.

    The plain file wins when both exist, the order Django's catalog view reads them in.
    """
    if path.is_file():
        return path
    if path.suffix != ".gz":
        gz_path = path.with_name(path.name + ".gz")
        if gz_path.is_file():
            return gz_path
    return None


def read_bundle_bytes(path: Path) -> bytes:
    """Read a bundle file, decompressing it when it is a .gz file."""
    raw = path.read_bytes()
    if path.suffix == ".gz":
        return gzip.decompress(raw)
    return raw


def check_parity(
    gateway_path: Path,
    django_path: Path,
    *,
    require_present: bool = False,
) -> tuple[bool, list[str]]:
    """Verify byte-for-byte parity and envelope validity between gateway and Django bundles."""
    gw_file = resolve_bundle(gateway_path)
    dj_file = resolve_bundle(django_path)

    if gw_file is None and dj_file is None:
        if require_present:
            return False, [
                f"gateway bundle missing: {gateway_path} (or {gateway_path.name}.gz)",
                f"django bundle missing: {django_path} (or {django_path.name}.gz)",
            ]
        return True, [
            "no committed connector catalog bundles found; parity check skipped"
        ]

    problems: list[str] = []
    if gw_file is None:
        problems.append(
            f"gateway bundle missing while Django copy exists: {gateway_path}"
        )
    if dj_file is None:
        problems.append(
            f"Django catalog copy missing while gateway bundle exists: {django_path}"
        )
    if problems or gw_file is None or dj_file is None:
        return False, problems
    gateway_path, django_path = gw_file, dj_file

    django_dir = django_path.parent
    if django_dir.is_dir():
        stray = sorted(
            entry.name
            for entry in django_dir.iterdir()
            if entry.name not in ALLOWED_DJANGO_DIR_ENTRIES
        )
        for name in stray:
            problems.append(
                f"unexpected entry in {django_dir}: {name} (directory holds only catalog.json and README.md)"
            )

    try:
        gw_bytes = read_bundle_bytes(gateway_path)
        dj_bytes = read_bundle_bytes(django_path)
    except (OSError, EOFError) as exc:
        return False, problems + [f"cannot read connector catalog bundle: {exc}"]

    gw_doc, gw_errs = parse_and_validate_bundle(gw_bytes, str(gateway_path))
    dj_doc, dj_errs = parse_and_validate_bundle(dj_bytes, str(django_path))
    problems.extend(gw_errs)
    problems.extend(dj_errs)

    if gw_bytes != dj_bytes:
        problems.append(
            f"{django_path} differs from {gateway_path} "
            "(run: python3 scripts/sync-connector-catalog.py --sync)"
        )
        if gw_doc and dj_doc:
            problems.extend(summarize_bundle_drift(gw_doc, dj_doc))

    if problems:
        return False, problems
    return True, [
        f"ok: {django_path} matches {gateway_path} byte-for-byte "
        f"(version {gw_doc['version']}, sha256 {gw_doc['sha256'][:12]}, {len(gw_bytes)} bytes)"
    ]


def sync_bundle(gateway_path: Path, django_path: Path) -> tuple[bool, list[str]]:
    """Copy the validated gateway bundle byte-for-byte into the Django copy path.

    A gzip gateway bundle is copied as is to the Django path's .gz form.
    """
    gw_file = resolve_bundle(gateway_path)
    if gw_file is None:
        return False, [
            f"gateway bundle not found at {gateway_path}; run `go run ./cmd/agentcc-catalog build` first"
        ]
    raw = gw_file.read_bytes()
    try:
        bundle_bytes = read_bundle_bytes(gw_file)
    except (OSError, EOFError) as exc:
        return False, [f"cannot read connector catalog bundle {gw_file}: {exc}"]
    doc, errs = parse_and_validate_bundle(bundle_bytes, str(gw_file))
    if errs:
        return False, errs
    if gw_file.suffix == ".gz" and django_path.suffix != ".gz":
        django_path = django_path.with_name(django_path.name + ".gz")
    django_path.parent.mkdir(parents=True, exist_ok=True)
    django_path.write_bytes(raw)
    return True, [
        f"synced {gw_file} -> {django_path} "
        f"(version {doc['version']}, sha256 {doc['sha256'][:12]}, {len(raw)} bytes)"
    ]


DEFAULT_DEAD_HOSTS = (
    REPO_ROOT / "agentcc-gateway" / "catalog" / "connectors" / "dead-hosts.json"
)
DEFAULT_UNREACHABLE_PY = (
    REPO_ROOT / "futureagi" / "agentcc" / "services" / "unreachable_hosts.py"
)
DEFAULT_UNREACHABLE_JS = (
    REPO_ROOT
    / "frontend"
    / "src"
    / "sections"
    / "gateway"
    / "connectors"
    / "unreachable-hosts.js"
)
_UNREACHABLE_PY_START = "# BEGIN GENERATED UNREACHABLE_CONNECTOR_HOSTS"
_UNREACHABLE_PY_END = "# END GENERATED UNREACHABLE_CONNECTOR_HOSTS"
_UNREACHABLE_JS_START = "// BEGIN GENERATED UNREACHABLE_CONNECTOR_HOSTS"
_UNREACHABLE_JS_END = "// END GENERATED UNREACHABLE_CONNECTOR_HOSTS"


def extract_sunset_unreachable_hosts(doc: dict[str, Any]) -> list[str]:
    """Derive sorted static hosts belonging exclusively to sunset providers.

    Any host that is still referenced by at least one active provider is excluded.
    This eliminates hand-maintained dead-host allow/deny lists in Django and the UI.
    """
    active_hosts: set[str] = set()
    sunset_hosts: set[str] = set()
    for p in doc.get("providers") or []:
        if not isinstance(p, dict):
            continue
        lifecycle = p.get("lifecycle") or {}
        status = str(lifecycle.get("status") or "active").strip().lower()
        target = sunset_hosts if status == "sunset" else active_hosts

        transport = p.get("transport") or {}
        t_url = transport.get("url")
        if isinstance(t_url, str) and "{" not in t_url:
            host = (urlparse(t_url).hostname or "").strip().lower().rstrip(".")
            if host and host != "localhost":
                target.add(host)

        tools = p.get("tools") or {}
        items = tools.get("items") if isinstance(tools, dict) else None
        if isinstance(items, list):
            for tool in items:
                if not isinstance(tool, dict):
                    continue
                schema = tool.get("inputSchema")
                origin = schema.get("x-origin") if isinstance(schema, dict) else None
                if isinstance(origin, str) and "{" not in origin:
                    host = (urlparse(origin).hostname or "").strip().lower().rstrip(".")
                    if host and host != "localhost":
                        target.add(host)
    return sorted(sunset_hosts - active_hosts)


def _replace_generated_block(
    content: str, start_marker: str, end_marker: str, body: str
) -> str:
    pattern = re.compile(
        re.escape(start_marker) + r".*?" + re.escape(end_marker),
        re.DOTALL,
    )
    replacement = f"{start_marker}\n{body}\n{end_marker}"
    if pattern.search(content):
        return pattern.sub(replacement, content, count=1)
    raise ValueError(f"missing markers {start_marker!r} / {end_marker!r}")


def render_unreachable_hosts_py_block(hosts: list[str]) -> str:
    lines = ["UNREACHABLE_CONNECTOR_HOSTS: frozenset[str] = frozenset(", "    {"]
    for h in hosts:
        lines.append(f'        "{h}",')
    lines.append("    }")
    lines.append(")")
    return "\n".join(lines)


def render_unreachable_hosts_js_block(hosts: list[str]) -> str:
    lines = ["export const UNREACHABLE_CONNECTOR_HOSTS = new Set(["]
    for h in hosts:
        suffix = " // gitleaks:allow" if "api" in h else ""
        lines.append(f'  "{h}",{suffix}')
    lines.append("]);")
    return "\n".join(lines)


def _normalize_host(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower().rstrip(".")
    return norm if norm and norm != "localhost" else None


def _extract_static_host(raw: Any) -> str | None:
    if not isinstance(raw, str) or "{" in raw:
        return None
    return _normalize_host(urlparse(raw).hostname)


def _provider_rest_origin_hosts(provider: dict[str, Any]) -> list[str]:
    tools = provider.get("tools") or {}
    items = tools.get("items") if isinstance(tools, dict) else None
    if not isinstance(items, list):
        return []
    hosts: list[str] = []
    for tool in items:
        if not isinstance(tool, dict):
            continue
        schema = tool.get("inputSchema")
        origin = schema.get("x-origin") if isinstance(schema, dict) else None
        host = _extract_static_host(origin)
        if host:
            hosts.append(host)
    return hosts


def _active_bundle_hosts(doc: dict[str, Any]) -> set[str]:
    active_hosts: set[str] = set()
    for p in doc.get("providers") or []:
        if not isinstance(p, dict):
            continue
        lifecycle = p.get("lifecycle") or {}
        if str(lifecycle.get("status") or "active").strip().lower() == "sunset":
            continue
        transport = p.get("transport") or {}
        if t_host := _extract_static_host(transport.get("url")):
            active_hosts.add(t_host)
        active_hosts.update(_provider_rest_origin_hosts(p))
    return active_hosts


def extract_dead_hosts_unreachable_hosts(
    doc: dict[str, Any],
    dead_hosts_path: Path | None = DEFAULT_DEAD_HOSTS,
) -> list[str]:
    """Derive sorted dead hosts from dead-hosts.json, excluding active hosts."""
    if dead_hosts_path is None or not dead_hosts_path.is_file():
        return extract_sunset_unreachable_hosts(doc)
    raw = json.loads(dead_hosts_path.read_text(encoding="utf-8"))
    dead_hosts: set[str] = set()
    for h in raw.get("hosts") or []:
        if norm := _normalize_host(h):
            dead_hosts.add(norm)
    for ep in raw.get("endpoints") or []:
        if host := _extract_static_host(ep):
            dead_hosts.add(host)
    return sorted(dead_hosts - _active_bundle_hosts(doc))


def check_bundle_against_dead_hosts(
    doc: dict[str, Any],
    dead_hosts_path: Path | None = DEFAULT_DEAD_HOSTS,
) -> list[str]:
    """Fail if the compiled bundle serves any host or endpoint recorded in dead-hosts.json."""
    if dead_hosts_path is None or not dead_hosts_path.is_file():
        return []
    raw = json.loads(dead_hosts_path.read_text(encoding="utf-8"))
    dead_hosts = {norm for h in (raw.get("hosts") or []) if (norm := _normalize_host(h))}
    dead_endpoints = {
        ep.strip()
        for ep in (raw.get("endpoints") or [])
        if isinstance(ep, str) and ep.strip()
    }
    errs: list[str] = []
    for p in doc.get("providers") or []:
        if not isinstance(p, dict):
            continue
        app_id = str(p.get("app") or "")
        pid = str(p.get("id") or "")
        transport = p.get("transport") or {}
        t_url = transport.get("url")
        if isinstance(t_url, str):
            if t_url in dead_endpoints:
                errs.append(f"bundle serves dead endpoint {t_url} on {app_id}/{pid}")
            if (host := _extract_static_host(t_url)) and host in dead_hosts:
                errs.append(f"bundle serves dead host {host} on {app_id}/{pid}")
        auth = p.get("auth") or {}
        parts = auth.get("credentialParts") if isinstance(auth, dict) else None
        has_selector = isinstance(parts, list) and any(
            isinstance(pt, dict) and pt.get("kind") == "host_selector" for pt in parts
        )
        if p.get("kind") == "rest" and not has_selector:
            for host in _provider_rest_origin_hosts(p):
                if host in dead_hosts:
                    errs.append(
                        f"bundle serves dead REST origin {host} on {app_id}/{pid}"
                    )
                    break
    return errs


def sync_unreachable_host_lists(
    doc: dict[str, Any],
    py_path: Path = DEFAULT_UNREACHABLE_PY,
    js_path: Path = DEFAULT_UNREACHABLE_JS,
    dead_hosts_path: Path | None = DEFAULT_DEAD_HOSTS,
) -> list[str]:
    hosts = extract_dead_hosts_unreachable_hosts(doc, dead_hosts_path=dead_hosts_path)
    msgs: list[str] = []
    if py_path.is_file():
        updated = _replace_generated_block(
            py_path.read_text(encoding="utf-8"),
            _UNREACHABLE_PY_START,
            _UNREACHABLE_PY_END,
            render_unreachable_hosts_py_block(hosts),
        )
        py_path.write_text(updated, encoding="utf-8")
        msgs.append(f"generated {len(hosts)} dead hosts into {py_path}")
    if js_path.is_file():
        updated = _replace_generated_block(
            js_path.read_text(encoding="utf-8"),
            _UNREACHABLE_JS_START,
            _UNREACHABLE_JS_END,
            render_unreachable_hosts_js_block(hosts),
        )
        js_path.write_text(updated, encoding="utf-8")
        msgs.append(f"generated {len(hosts)} dead hosts into {js_path}")
    return msgs


def check_unreachable_host_lists(
    doc: dict[str, Any],
    py_path: Path = DEFAULT_UNREACHABLE_PY,
    js_path: Path = DEFAULT_UNREACHABLE_JS,
    dead_hosts_path: Path | None = DEFAULT_DEAD_HOSTS,
) -> list[str]:
    hosts = extract_dead_hosts_unreachable_hosts(doc, dead_hosts_path=dead_hosts_path)
    errs: list[str] = []
    if py_path.is_file():
        cur = py_path.read_text(encoding="utf-8")
        expected = _replace_generated_block(
            cur,
            _UNREACHABLE_PY_START,
            _UNREACHABLE_PY_END,
            render_unreachable_hosts_py_block(hosts),
        )
        if cur != expected:
            errs.append(
                f"{py_path} is out of date with dead-hosts.json "
                "(run: python3 scripts/sync-connector-catalog.py --sync)"
            )
    if js_path.is_file():
        cur = js_path.read_text(encoding="utf-8")
        expected = _replace_generated_block(
            cur,
            _UNREACHABLE_JS_START,
            _UNREACHABLE_JS_END,
            render_unreachable_hosts_js_block(hosts),
        )
        if cur != expected:
            errs.append(
                f"{js_path} is out of date with dead-hosts.json "
                "(run: python3 scripts/sync-connector-catalog.py --sync)"
            )
    return errs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify byte-for-byte parity without modifying files",
    )
    mode.add_argument(
        "--sync",
        action="store_true",
        help="Copy the validated gateway bundle byte-for-byte to Django (default)",
    )
    parser.add_argument(
        "--gateway",
        type=Path,
        default=DEFAULT_GATEWAY_BUNDLE,
        help="Path to agentcc-gateway/catalog/connectors/dist/catalog.json",
    )
    parser.add_argument(
        "--django",
        type=Path,
        default=DEFAULT_DJANGO_BUNDLE,
        help="Path to futureagi/agentcc/connector_catalog/catalog.json",
    )
    parser.add_argument(
        "--require-present",
        action="store_true",
        help="Fail --check if neither bundle file (plain or .gz) exists on disk",
    )
    args = parser.parse_args(argv)

    default_gw = resolve_bundle(DEFAULT_GATEWAY_BUNDLE) or DEFAULT_GATEWAY_BUNDLE
    default_dj = resolve_bundle(DEFAULT_DJANGO_BUNDLE) or DEFAULT_DJANGO_BUNDLE
    gw_file = resolve_bundle(args.gateway)
    dj_file = resolve_bundle(args.django)
    is_default_repo = (
        gw_file is not None
        and dj_file is not None
        and gw_file.resolve() == default_gw.resolve()
        and dj_file.resolve() == default_dj.resolve()
    )
    if args.check:
        ok, messages = check_parity(
            args.gateway, args.django, require_present=args.require_present
        )
        if ok and is_default_repo and gw_file is not None:
            doc, _ = parse_and_validate_bundle(read_bundle_bytes(gw_file), str(gw_file))
            if doc is not None:
                list_errs = check_unreachable_host_lists(doc)
                list_errs.extend(check_bundle_against_dead_hosts(doc))
                if list_errs:
                    ok = False
                    messages.extend(list_errs)
    else:
        ok, messages = sync_bundle(args.gateway, args.django)
        gw_file = resolve_bundle(args.gateway)
        dj_file = resolve_bundle(args.django)
        is_default_repo = (
            gw_file is not None
            and dj_file is not None
            and gw_file.resolve() == default_gw.resolve()
            and dj_file.resolve() == default_dj.resolve()
        )
        if ok and is_default_repo and gw_file is not None:
            doc, _ = parse_and_validate_bundle(read_bundle_bytes(gw_file), str(gw_file))
            if doc is not None:
                messages.extend(sync_unreachable_host_lists(doc))

    stream = sys.stdout if ok else sys.stderr
    for line in messages:
        print(line, file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
