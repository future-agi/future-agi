"""Pure constants, digest helpers, and YAML directory loader for v2 suites.

No Django imports: safe to load inside Temporal workflow code.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

SUITE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
LANE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
CASE_KEY_RE = re.compile(r"^[a-z][a-z0-9]*(?:_+[a-z0-9]+)*$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
CREDENTIAL_SET_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")
FIXTURE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,126}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

SUITE_DIR = Path(__file__).resolve().parents[1] / "suites"
# Docker copies ``futureagi/`` to /app/backend, so refs are relative to that root.
REPO_ROOT = SUITE_DIR.parents[2]

TIERS = frozenset({"quick", "full"})
RUNNER_KINDS = frozenset(
    {
        "hosted_job",
        "catalog",
        "hosted_agent",
        "design",
        "customize",
        "image_world",
    }
)
SOURCE_KINDS = frozenset({"github", "archive", "provider", "remote", "website"})
AGENT_CONNECTORS = frozenset(
    {
        "livekit",
        "vapi",
        "retell",
        "retell_chat",
        "http",
        "chat_endpoint",
        "phone",
        "auto",
        "hosted_agent",
        "mcp_client",
        "cua_endpoint",
    }
)
AGENT_MODES = frozenset({"connect_only", "environment_backed", "provider_import"})
CALL_DIRECTIONS = frozenset({"inbound", "outbound"})
VERIFY_MODES = frozenset({"preflight", "build", "simulate"})
EXPECT_OUTCOMES = frozenset({"completed", "refused", "failed", "parked"})
FAILURE_ATTRIBUTIONS = frozenset(
    {"user_actionable", "platform_internal", "outside_scope"}
)
HINT_KEYS = frozenset(
    {
        "surface_works_by",
        "browser_local_world",
        "desktop_environment",
        "agent_name",
    }
)
RUN_TEST_IDS = frozenset(
    {"l2_audio_room_speak_l2", "l1_chat_top_voice", "chat_default"}
)
SIMULATE_REQUIREMENTS = frozenset({"transcript", "recording", "tool_calls", "state"})
APPROVED_CALL_STATES = frozenset({"approved"})
TARGET_OWNERSHIP = frozenset({"futureagi", "provider_test", "external"})
# Fixed allowlist of backend setting names resolvable via ${NAME} in public
# suite manifests; arbitrary Django settings can never be referenced.
MANIFEST_SETTINGS = frozenset({"PRODUCTION_CERTIFICATION_ECHO_BASE_URL"})
SETTING_REF_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


class CertificationManifestError(Exception):
    """Raised when a suite manifest fails schema or admission validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def canonical_json_bytes(value: Any) -> bytes:
    """RFC-8785-ish canonical JSON used for stable digests."""

    def _norm(v: Any) -> Any:
        if isinstance(v, Mapping):
            return {str(k): _norm(v[k]) for k in sorted(v)}
        if isinstance(v, (list, tuple)):
            return [_norm(i) for i in v]
        return v

    return json.dumps(
        _norm(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def canonical_digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def suite_digest(normalized_suite: Mapping[str, Any]) -> str:
    """Digest over the normalized suite — the campaign's suite identity."""
    return canonical_digest(normalized_suite)


def campaign_idempotency_key(
    deployment_id: str, digest: str, *, attempt: int = 1
) -> str:
    base = f"certification:{deployment_id}:{digest}"
    if attempt > 1:
        return f"{base}:attempt-{attempt}"
    return base


def case_idempotency_key(
    deployment_id: str, digest: str, case_key: str, *, attempt: int = 1
) -> str:
    raw = (
        f"{campaign_idempotency_key(deployment_id, digest, attempt=attempt)}:{case_key}"
    )
    # Keep comfortably below HostedHarnessJob.idempotency_key max_length=255
    # even when child run submission appends ":run".
    if len(raw) <= 240:
        return raw
    short = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"certification:{short}:{case_key[:128]}"


class _DupCheckLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: _DupCheckLoader, node: yaml.nodes.MappingNode):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in mapping:
            raise CertificationManifestError(
                "duplicate_key", f"duplicate mapping key {key!r} in manifest"
            )
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


_DupCheckLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def load_manifest_text(text: str) -> dict[str, Any]:
    try:
        doc = yaml.load(text, Loader=_DupCheckLoader)
    except CertificationManifestError:
        raise
    except yaml.YAMLError as exc:
        raise CertificationManifestError("invalid_yaml", str(exc)) from exc
    if not isinstance(doc, Mapping):
        raise CertificationManifestError(
            "invalid_schema", "suite manifest must be a YAML mapping"
        )
    return dict(doc)


def suite_manifest_path(suite_key: str) -> Path:
    if not SUITE_KEY_RE.match(suite_key or ""):
        raise CertificationManifestError(
            "invalid_suite_key", f"invalid suite key {suite_key!r}"
        )
    suite_dir = SUITE_DIR / suite_key
    if not suite_dir.is_dir() or not (suite_dir / "suite.yaml").is_file():
        raise CertificationManifestError(
            "unknown_suite", f"no certification suite named {suite_key!r}"
        )
    return suite_dir


def load_suite_dir(suite_dir: Path) -> dict[str, Any]:
    """Load a v2 suite directory (``suite.yaml`` + ``cases/<lane>/<case_key>.yaml``)."""
    suite_yaml = suite_dir / "suite.yaml"
    if not suite_yaml.is_file():
        raise CertificationManifestError(
            "unknown_suite", f"suite.yaml not found in {suite_dir.name!r}"
        )
    doc = load_manifest_text(suite_yaml.read_text())
    declared_lanes = doc.get("lanes")
    if not isinstance(declared_lanes, list) or not declared_lanes:
        raise CertificationManifestError(
            "invalid_schema", "suite: lanes must be a non-empty list"
        )
    declared_lane_set = set(declared_lanes)
    cases_dir = suite_dir / "cases"
    if not cases_dir.is_dir():
        raise CertificationManifestError(
            "invalid_schema", "suite: cases/ directory is required"
        )
    cases: list[dict[str, Any]] = []
    for entry in sorted(cases_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if not entry.is_dir():
            raise CertificationManifestError(
                "invalid_schema",
                f"suite.cases: unexpected file {entry.name!r} outside lane directory",
            )
        lane = entry.name
        if lane not in declared_lane_set:
            raise CertificationManifestError(
                "unknown_lane",
                f"suite.cases/{lane}: lane directory is not listed in suite.yaml lanes",
            )
        for case_file in sorted(entry.glob("*.yaml")):
            if case_file.name.startswith("."):
                continue
            raw_case = load_manifest_text(case_file.read_text())
            declared_key = raw_case.get("case_key")
            if declared_key != case_file.stem:
                raise CertificationManifestError(
                    "invalid_case_key",
                    f"cases/{lane}/{case_file.name}: case_key {declared_key!r} "
                    f"must match filename stem {case_file.stem!r}",
                )
            if "lane" in raw_case and raw_case["lane"] != lane:
                raise CertificationManifestError(
                    "unknown_lane",
                    f"cases/{lane}/{case_file.name}: declared lane {raw_case['lane']!r} "
                    f"does not match directory {lane!r}",
                )
            cases.append({**raw_case, "lane": lane})
    doc["cases"] = cases
    return doc


def load_suite(suite_key: str) -> dict[str, Any]:
    return load_suite_dir(suite_manifest_path(suite_key))


def list_committed_suite_keys() -> list[str]:
    if not SUITE_DIR.is_dir():
        return []
    return sorted(
        entry.name
        for entry in SUITE_DIR.iterdir()
        if entry.is_dir() and (entry / "suite.yaml").is_file()
    )
