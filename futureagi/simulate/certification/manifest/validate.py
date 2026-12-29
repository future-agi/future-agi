"""Pure v2 manifest validation and normalization (no Django imports)."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlparse

from simulate.certification.manifest.loader import (
    AGENT_CONNECTORS,
    AGENT_MODES,
    APPROVED_CALL_STATES,
    CALL_DIRECTIONS,
    CASE_KEY_RE,
    COMMIT_SHA_RE,
    CREDENTIAL_SET_RE,
    ENV_NAME_RE,
    EXPECT_OUTCOMES,
    FAILURE_ATTRIBUTIONS,
    FIXTURE_SLUG_RE,
    HINT_KEYS,
    LANE_RE,
    MANIFEST_SETTINGS,
    REPO_SLUG_RE,
    RUN_TEST_IDS,
    RUNNER_KINDS,
    SETTING_REF_RE,
    SHA256_HEX_RE,
    SIMULATE_REQUIREMENTS,
    SOURCE_KINDS,
    SUITE_KEY_RE,
    TARGET_OWNERSHIP,
    TIERS,
    VERIFY_MODES,
    CertificationManifestError,
)
from simulate.credential_validation import (
    check_credential_values,
    is_sensitive_environment_name,
)

_SECRET_MATERIAL_RE = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|bearer\s+[a-zA-Z0-9._\-]{8,}"
    r"|api[_-]?key\s*[:=]"
    r"|secret[_-]?key\s*[:=]"
    r"|password\s*[:=]"
    r"|://[^/\s:]+:[^/\s@]+@"
    r"|\bsk-[a-zA-Z0-9_\-]{10,}"
    r"|eyJ[a-zA-Z0-9_\-]{10,}\.[a-zA-Z0-9_\-]{10,}\.[a-zA-Z0-9_\-]{5,})",
    re.IGNORECASE,
)


def _fail(code: str, where: str, message: str) -> NoReturn:
    raise CertificationManifestError(code, f"{where}: {message}")


def _iter_strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from _iter_strings(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _iter_strings(v, f"{path}[{i}]")


def _assert_no_secret_material(value: Any, where: str) -> None:
    for path, s in _iter_strings(value, where):
        if _SECRET_MATERIAL_RE.search(s):
            _fail(
                "raw_secret_material",
                path,
                "string contains credential-like material; "
                "name a certification credential set in agent.credentials",
            )


def _validate_case_key(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        _fail("invalid_case_key", where, "case_key must be a non-empty string")
    key = raw.strip()
    if not CASE_KEY_RE.match(key):
        _fail(
            "invalid_case_key",
            where,
            f"case_key {raw!r} does not match {CASE_KEY_RE.pattern}",
        )
    return key


def _validate_https_url(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail("invalid_source", where, "must be a non-empty https:// URL")
    url = value.strip()
    _assert_no_secret_material(url, where)
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        _fail("invalid_source", where, "URL must use https:// with a hostname")
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        pass
    else:
        _fail("invalid_source", where, "URL host must not be an IP literal")
    return url


def _validate_repo_relative_path(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail("invalid_source", where, "path must be a non-empty repo-relative path")
    cleaned = value.strip()
    parts = Path(cleaned).parts
    if cleaned.startswith("/") or ".." in parts:
        _fail("invalid_source", where, "path must be repo-relative without '..'")
    return cleaned


def _normalize_repository(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        _fail("source_unrecorded", where, "repository is required")
    _assert_no_secret_material(raw, where)
    repo = raw.strip()
    for prefix in ("https://github.com/", "git@github.com:"):
        if repo.startswith(prefix):
            repo = repo[len(prefix) :]
    repo = repo.removesuffix(".git").strip("/")
    if not REPO_SLUG_RE.match(repo):
        _fail("invalid_source", where, f"repository {raw!r} must be owner/name")
    return repo


RUNNER_OWNED_ENV = frozenset({"GOOGLE_CLOUD_PROJECT"})


def _validate_env_mapping(raw: Any, where: str) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        _fail("invalid_schema", where, "env mapping must be a YAML object")
    out: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not ENV_NAME_RE.match(key):
            _fail("invalid_schema", where, f"invalid environment variable name {key!r}")
        if key in RUNNER_OWNED_ENV:
            _fail(
                "internal_identifier",
                f"{where}.{key}",
                f"runner-owned env {key!r} is forbidden in manifests; "
                "provide it via a CertificationCredentialSet or runner environment",
            )
        if is_sensitive_environment_name(key):
            _fail(
                "raw_secret_material",
                f"{where}.{key}",
                f"sensitive env name {key!r} is forbidden in manifests; "
                "store it in a CertificationCredentialSet",
            )
        if val is None or isinstance(val, (dict, list)):
            _fail(
                "invalid_schema",
                f"{where}.{key}",
                "env values must be scalar (string, int, float, or bool)",
            )
        str_val = ("true" if val else "false") if isinstance(val, bool) else str(val)
        _assert_no_secret_material(str_val, f"{where}.{key}")
        out[key] = str_val
    problems = check_credential_values(out)
    if problems:
        _fail("raw_secret_material", where, "; ".join(problems))
    return out


def _validate_scalar_config(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _fail("invalid_config", where, "config must be a mapping")
    config = dict(raw)
    _assert_no_secret_material(config, where)
    secret_keys = [
        str(key) for key in config if is_sensitive_environment_name(str(key))
    ]
    if secret_keys:
        _fail(
            "raw_secret_material",
            where,
            "config contains secret-bearing keys: " + ", ".join(sorted(secret_keys)),
        )
    invalid = [
        str(key)
        for key, item in config.items()
        if not isinstance(item, (str, int, float, bool))
        and not (
            key == "dynamic_variables"
            and isinstance(item, Mapping)
            and all(
                isinstance(name, str) and isinstance(entry, (str, int, float, bool))
                for name, entry in item.items()
            )
        )
    ]
    if invalid:
        _fail(
            "invalid_config",
            where,
            "config values must be scalar; invalid keys: " + ", ".join(sorted(invalid)),
        )
    return config


def _validate_authorization(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _fail(
            "authorization_missing",
            where,
            "authorization must be a mapping or named suite profile",
        )
    owner = value.get("owner")
    calls = value.get("automated_production_calls")
    approved_by = value.get("approved_by")
    approved_at = value.get("approved_at")
    ownership = value.get("target_ownership")
    expires_at = value.get("expires_at")
    if not isinstance(owner, str) or not owner.strip():
        _fail(
            "authorization_missing",
            where,
            "authorization.owner must name the owning team/alias",
        )
    if calls not in APPROVED_CALL_STATES:
        _fail(
            "authorization_unverified",
            where,
            f"authorization.automated_production_calls is {calls!r}; "
            "production admission requires 'approved'",
        )
    if not isinstance(approved_by, str) or not approved_by.strip():
        _fail(
            "authorization_unverified",
            where,
            "authorization.approved_by must name the approver",
        )
    if approved_at is None:
        _fail(
            "authorization_unverified",
            where,
            "authorization.approved_at must record the approval timestamp",
        )
    if ownership not in TARGET_OWNERSHIP:
        _fail(
            "authorization_unverified",
            where,
            f"authorization.target_ownership must be one of {sorted(TARGET_OWNERSHIP)}",
        )
    if ownership == "external" and expires_at is None:
        _fail(
            "authorization_unverified",
            where,
            "external targets require authorization.expires_at",
        )
    if (
        ownership == "provider_test"
        and value.get("target_endpoint_reviewed") is not True
    ):
        _fail(
            "authorization_unverified",
            where,
            "provider_test targets require authorization.target_endpoint_reviewed: true",
        )
    return {
        "owner": owner.strip(),
        "automated_production_calls": calls,
        "approved_by": approved_by.strip(),
        "approved_at": str(approved_at),
        "target_ownership": ownership,
        **({"expires_at": str(expires_at)} if expires_at is not None else {}),
        **(
            {"target_endpoint_reviewed": bool(value["target_endpoint_reviewed"])}
            if "target_endpoint_reviewed" in value
            else {}
        ),
    }


def _validate_source(raw: Any, where: str, *, enabled: bool) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _fail("invalid_source", where, "source must be a mapping")
    kind = raw.get("kind")
    if kind not in SOURCE_KINDS:
        _fail("invalid_source", where, f"source.kind must be in {sorted(SOURCE_KINDS)}")
    if kind == "github":
        repo = _normalize_repository(raw.get("repository"), f"{where}.repository")
        sha = raw.get("commit_sha")
        if enabled:
            if not isinstance(sha, str) or not COMMIT_SHA_RE.match(sha):
                _fail(
                    "source_commit_unverified",
                    where,
                    "source.commit_sha must be a pinned 40-hex commit",
                )
        elif sha is not None and (
            not isinstance(sha, str) or not COMMIT_SHA_RE.match(sha)
        ):
            _fail(
                "source_commit_unverified",
                where,
                "source.commit_sha, when present, must be a pinned 40-hex commit",
            )
        out: dict[str, Any] = {"kind": "github", "repository": repo}
        if isinstance(sha, str) and sha:
            out["commit_sha"] = sha
        if raw.get("subfolder") is not None:
            out["subfolder"] = _validate_repo_relative_path(
                raw["subfolder"], f"{where}.subfolder"
            )
        visibility = raw.get("visibility", "public")
        if visibility not in {"public", "private"}:
            _fail(
                "invalid_source", where, "source.visibility must be public or private"
            )
        out["visibility"] = visibility
        return out

    if kind == "archive":
        fixture = raw.get("fixture")
        fingerprint = raw.get("source_fingerprint")
        origin = raw.get("origin")
        if not isinstance(fixture, str) or not FIXTURE_SLUG_RE.match(fixture):
            _fail(
                "archive_fixture_unpinned",
                f"{where}.fixture",
                "archive source requires a valid fixture slug",
            )
        if not isinstance(fingerprint, str) or not SHA256_HEX_RE.match(fingerprint):
            _fail(
                "archive_fixture_unpinned",
                f"{where}.source_fingerprint",
                "archive source requires a lowercase 64-hex source_fingerprint",
            )
        if not isinstance(origin, Mapping):
            _fail(
                "archive_fixture_unpinned",
                f"{where}.origin",
                "archive source requires an origin block (repository, commit_sha, path)",
            )
        origin_repo = _normalize_repository(
            origin.get("repository"), f"{where}.origin.repository"
        )
        origin_sha = origin.get("commit_sha")
        if not isinstance(origin_sha, str) or not COMMIT_SHA_RE.match(origin_sha):
            _fail(
                "archive_fixture_unpinned",
                f"{where}.origin.commit_sha",
                "archive origin.commit_sha must be a pinned 40-hex commit",
            )
        origin_path = _validate_repo_relative_path(
            origin.get("path"), f"{where}.origin.path"
        )
        return {
            "kind": "archive",
            "fixture": fixture,
            "source_fingerprint": fingerprint,
            "origin": {
                "repository": origin_repo,
                "commit_sha": origin_sha,
                "path": origin_path,
            },
        }

    if kind == "provider":
        return {"kind": "provider"}

    if kind == "remote":
        endpoint = _validate_https_url(raw.get("endpoint"), f"{where}.endpoint")
        return {"kind": "remote", "endpoint": endpoint}

    website = raw.get("website")
    if not isinstance(website, Mapping):
        _fail(
            "invalid_source", f"{where}.website", "website source requires website map"
        )
    url = _validate_https_url(website.get("url"), f"{where}.website.url")
    cleaned_website = {**dict(website), "url": url}
    _assert_no_secret_material(cleaned_website, f"{where}.website")
    return {"kind": "website", "website": cleaned_website}


def _validate_agent(
    raw: Any,
    where: str,
    *,
    env_presets: Mapping[str, dict[str, str]],
) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        _fail("invalid_schema", where, "agent block must be a mapping")
    connector = raw.get("connector", "auto")
    if connector not in AGENT_CONNECTORS:
        _fail(
            "invalid_schema",
            where,
            f"agent.connector must be one of {sorted(AGENT_CONNECTORS)}",
        )
    mode = raw.get("mode")
    if mode is not None and mode not in AGENT_MODES:
        _fail("invalid_schema", where, f"agent.mode must be in {sorted(AGENT_MODES)}")
    call_direction = raw.get("call_direction")
    if call_direction is not None and call_direction not in CALL_DIRECTIONS:
        _fail(
            "invalid_schema",
            where,
            f"agent.call_direction must be in {sorted(CALL_DIRECTIONS)}",
        )

    raw_creds = raw.get("credentials", [])
    if not isinstance(raw_creds, list) or len(raw_creds) > 4:
        _fail(
            "invalid_secret_refs",
            f"{where}.credentials",
            "agent.credentials must be a list of 0 to 4 credential set names",
        )
    credentials: list[str] = []
    for item in raw_creds:
        if not isinstance(item, str) or not CREDENTIAL_SET_RE.match(item):
            _fail(
                "invalid_secret_refs",
                f"{where}.credentials",
                f"invalid credential set name {item!r}",
            )
        if item in credentials:
            _fail(
                "invalid_secret_refs",
                f"{where}.credentials",
                f"duplicate credential set {item!r}",
            )
        credentials.append(item)

    merged_env: dict[str, str] = {}
    preset_names: list[str] = []
    if "env_preset" in raw and raw["env_preset"] is not None:
        preset = raw["env_preset"]
        if isinstance(preset, str):
            preset_names.append(preset)
        elif isinstance(preset, list) and all(isinstance(p, str) for p in preset):
            preset_names.extend(preset)
        else:
            _fail(
                "invalid_schema",
                f"{where}.env_preset",
                "agent.env_preset must be a preset name or list of preset names",
            )
    for preset_name in preset_names:
        if preset_name not in env_presets:
            _fail(
                "invalid_schema",
                f"{where}.env_preset",
                f"unknown env_preset {preset_name!r}",
            )
        merged_env.update(env_presets[preset_name])
    if "env" in raw and raw["env"] is not None:
        merged_env.update(_validate_env_mapping(raw["env"], f"{where}.env"))

    config: dict[str, Any] = {}
    if "config" in raw and raw["config"] is not None:
        config.update(_validate_scalar_config(raw["config"], f"{where}.config"))

    hints: dict[str, Any] = {}
    if "hints" in raw and raw["hints"] is not None:
        if not isinstance(raw["hints"], Mapping):
            _fail("invalid_schema", f"{where}.hints", "agent.hints must be a mapping")
        for h_key, h_val in raw["hints"].items():
            if h_key not in HINT_KEYS:
                _fail(
                    "invalid_schema",
                    f"{where}.hints",
                    f"unknown hint key {h_key!r}; allowed: {sorted(HINT_KEYS)}",
                )
            if not isinstance(h_val, (str, int, float, bool)):
                _fail(
                    "invalid_schema",
                    f"{where}.hints.{h_key}",
                    "hint values must be scalar",
                )
            _assert_no_secret_material(h_val, f"{where}.hints.{h_key}")
            hints[h_key] = h_val

    out: dict[str, Any] = {"connector": connector, "credentials": credentials}
    if mode is not None:
        out["mode"] = mode
    if call_direction is not None:
        out["call_direction"] = call_direction
    if preset_names:
        out["env_preset"] = preset_names
    if merged_env:
        out["env"] = merged_env
    if config:
        out["config"] = config
    if hints:
        out["hints"] = hints
    return out


def _validate_expect(raw: Any, where: str) -> dict[str, Any]:
    if raw is None:
        return {"outcome": "completed"}
    if not isinstance(raw, Mapping):
        _fail("invalid_schema", where, "expect must be a mapping")
    outcome = raw.get("outcome")
    if outcome not in EXPECT_OUTCOMES:
        _fail(
            "invalid_schema",
            where,
            f"expect.outcome must be one of {sorted(EXPECT_OUTCOMES)}",
        )
    out: dict[str, Any] = {"outcome": outcome}
    code = raw.get("code")
    attribution = raw.get("attribution")
    fields = raw.get("fields")
    if outcome == "completed":
        if code is not None or attribution is not None or fields is not None:
            _fail(
                "invalid_schema",
                where,
                "expect.outcome='completed' forbids code, attribution, and fields",
            )
        return out
    if outcome in {"refused", "failed"}:
        if not isinstance(code, str) or not code.strip():
            _fail(
                "invalid_schema",
                where,
                f"expect.outcome={outcome!r} requires a non-empty code",
            )
        out["code"] = code.strip()
        if outcome == "failed" and attribution is not None:
            if attribution not in FAILURE_ATTRIBUTIONS:
                _fail(
                    "invalid_schema",
                    where,
                    f"expect.attribution must be one of {sorted(FAILURE_ATTRIBUTIONS)}",
                )
            out["attribution"] = attribution
        elif outcome == "refused" and attribution is not None:
            _fail(
                "invalid_schema",
                where,
                "expect.attribution is only valid for outcome='failed'",
            )
        if fields is not None:
            _fail(
                "invalid_schema",
                where,
                f"expect.fields is only valid for outcome='parked', not {outcome!r}",
            )
        return out
    if (
        not isinstance(fields, list)
        or not fields
        or not all(isinstance(f, str) and ENV_NAME_RE.match(f) for f in fields)
    ):
        _fail(
            "invalid_schema",
            where,
            "expect.outcome='parked' requires non-empty env-name fields list",
        )
    out["fields"] = list(dict.fromkeys(fields))
    return out


def _validate_simulate_block(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _fail("invalid_schema", where, "simulate block must be a mapping")
    out: dict[str, Any] = {}
    if "scenario_count" in raw:
        sc = raw["scenario_count"]
        if type(sc) is not int or sc < 1 or sc > 200:
            _fail("invalid_schema", where, "simulate.scenario_count must be 1..200")
        out["scenario_count"] = sc
    if "seed" in raw:
        if type(raw["seed"]) is not int:
            _fail("invalid_schema", where, "simulate.seed must be an integer")
        out["seed"] = raw["seed"]
    if "run_test_id" in raw:
        if raw["run_test_id"] not in RUN_TEST_IDS:
            _fail(
                "invalid_run_test",
                where,
                f"simulate.run_test_id must be one of {sorted(RUN_TEST_IDS)}",
            )
        out["run_test_id"] = raw["run_test_id"]
    if "stable_assertions" in raw:
        sa = raw["stable_assertions"]
        if not isinstance(sa, list) or not all(
            isinstance(x, str) and x.strip() for x in sa
        ):
            _fail(
                "invalid_schema",
                where,
                "simulate.stable_assertions must be a list of non-empty strings",
            )
        out["stable_assertions"] = list(dict.fromkeys(x.strip() for x in sa))
    if "require" in raw:
        req = raw["require"]
        if not isinstance(req, list) or not all(
            isinstance(x, str) and x in SIMULATE_REQUIREMENTS for x in req
        ):
            _fail(
                "invalid_schema",
                where,
                f"simulate.require entries must be in {sorted(SIMULATE_REQUIREMENTS)}",
            )
        out["require"] = list(dict.fromkeys(req))
    return out


def _validate_hosted_job_spec(
    raw: Mapping[str, Any],
    where: str,
    *,
    enabled: bool,
    env_presets: Mapping[str, dict[str, str]],
) -> dict[str, Any]:
    source = _validate_source(raw.get("source"), f"{where}.source", enabled=enabled)
    agent = _validate_agent(raw.get("agent"), f"{where}.agent", env_presets=env_presets)
    return {"source": source, "agent": agent}


def _validate_product_flow_spec(
    raw: Mapping[str, Any],
    where: str,
    *,
    enabled: bool,
    env_presets: Mapping[str, dict[str, str]],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if raw.get("flow") is not None:
        if not isinstance(raw["flow"], Mapping):
            _fail("invalid_schema", f"{where}.flow", "flow block must be a mapping")
        _assert_no_secret_material(raw["flow"], f"{where}.flow")
        out["flow"] = dict(raw["flow"])
    if raw.get("agent") is not None:
        out["agent"] = _validate_agent(
            raw.get("agent"), f"{where}.agent", env_presets=env_presets
        )
    return out


def _validate_image_world_spec(
    raw: Mapping[str, Any],
    where: str,
    *,
    enabled: bool,
    env_presets: Mapping[str, dict[str, str]],
) -> dict[str, Any]:
    out = _validate_product_flow_spec(
        raw, where, enabled=enabled, env_presets=env_presets
    )
    if enabled:
        image_ref = str((out.get("flow") or {}).get("image_ref") or "").strip()
        digest = image_ref.rsplit("@sha256:", 1)[-1] if "@sha256:" in image_ref else ""
        if not SHA256_HEX_RE.match(digest) or digest in {"0" * 64, "0" * 63 + "1"}:
            _fail(
                "invalid_image_ref",
                f"{where}.flow.image_ref",
                "enabled image_world case requires a real digest-pinned image_ref (@sha256:...)",
            )
    return out


SPEC_VALIDATORS = {
    "hosted_job": _validate_hosted_job_spec,
    "catalog": _validate_product_flow_spec,
    "hosted_agent": _validate_product_flow_spec,
    "design": _validate_product_flow_spec,
    "customize": _validate_product_flow_spec,
    "image_world": _validate_image_world_spec,
}


def _validate_case(
    raw: Any,
    index: int,
    where: str,
    *,
    lanes: set[str],
    defaults: Mapping[str, Any],
    env_presets: Mapping[str, dict[str, str]],
    auth_profiles: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    w = f"{where}[{index}]"
    if not isinstance(raw, Mapping):
        _fail("invalid_schema", w, "case must be a mapping")
    case_key = _validate_case_key(raw.get("case_key"), w)
    w = f"{w}({case_key})"

    lane = raw.get("lane")
    if not isinstance(lane, str) or lane not in lanes:
        _fail("unknown_lane", w, f"lane {lane!r} is not listed in suite.lanes")

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        _fail("missing_field", w, "name is required")

    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        _fail("invalid_schema", w, "enabled must be a boolean")

    tiers = raw.get("tiers", ["full"])
    if (
        not isinstance(tiers, list)
        or not tiers
        or not all(isinstance(t, str) and t in TIERS for t in tiers)
    ):
        _fail("invalid_schema", w, "tiers must be a non-empty subset of {quick, full}")
    tiers = list(dict.fromkeys(tiers))

    runner = raw.get("runner", "hosted_job")
    if runner not in RUNNER_KINDS:
        _fail("invalid_schema", w, f"runner must be one of {sorted(RUNNER_KINDS)}")

    expect = _validate_expect(raw.get("expect"), f"{w}.expect")
    verify = raw.get("verify", defaults.get("verify", "build"))
    if verify not in VERIFY_MODES:
        _fail("invalid_schema", w, f"verify must be one of {sorted(VERIFY_MODES)}")
    if verify == "simulate" and expect["outcome"] != "completed":
        _fail(
            "invalid_schema",
            w,
            "verify='simulate' requires expect.outcome='completed'",
        )

    known_issue = raw.get("known_issue")
    if known_issue is not None:
        if not isinstance(known_issue, Mapping):
            _fail("invalid_schema", f"{w}.known_issue", "known_issue must be a mapping")
        url = _validate_https_url(known_issue.get("url"), f"{w}.known_issue.url")
        known_issue = {
            "url": url,
            **(
                {"reason": str(known_issue["reason"]).strip()}
                if known_issue.get("reason")
                else {}
            ),
        }

    if "quick" in tiers:
        if not enabled:
            _fail("quick_tier_unstable", w, "quick tier forbids enabled=false cases")
        if known_issue is not None:
            _fail(
                "quick_tier_unstable",
                w,
                "quick tier forbids known_issue quarantined cases",
            )
        if expect["outcome"] == "parked":
            _fail(
                "quick_tier_unstable",
                w,
                "quick tier forbids expect.outcome='parked'",
            )

    runner_fields = SPEC_VALIDATORS[runner](
        raw, w, enabled=enabled, env_presets=env_presets
    )

    simulate_cfg: dict[str, Any] | None = None
    if "simulate" in raw and raw["simulate"] is not None:
        simulate_cfg = _validate_simulate_block(raw["simulate"], f"{w}.simulate")

    scenario_count = raw.get(
        "scenario_count",
        (simulate_cfg or {}).get("scenario_count", defaults.get("scenario_count", 3)),
    )
    if type(scenario_count) is not int or scenario_count < 1 or scenario_count > 200:
        _fail("invalid_schema", w, "scenario_count must be an integer from 1 to 200")

    seed = raw.get("seed", (simulate_cfg or {}).get("seed", defaults.get("seed")))
    if seed is not None and type(seed) is not int:
        _fail("invalid_schema", w, "seed must be an integer")

    max_duration = raw.get("max_duration_seconds")
    if max_duration is not None and (type(max_duration) is not int or max_duration < 1):
        _fail("invalid_schema", w, "max_duration_seconds must be a positive integer")

    raw_auth = raw.get("authorization")
    if enabled:
        if raw.get("pending"):
            _fail(
                "invalid_schema",
                w,
                "enabled cases must not carry pending markers",
            )
        if isinstance(raw_auth, str):
            if raw_auth not in auth_profiles:
                _fail(
                    "authorization_missing",
                    w,
                    f"unknown authorization profile {raw_auth!r}",
                )
            authorization: dict[str, Any] | None = dict(auth_profiles[raw_auth])
        else:
            authorization = _validate_authorization(raw_auth, f"{w}.authorization")
    else:
        pending = raw.get("pending")
        if (
            not isinstance(pending, list)
            or not pending
            or not all(isinstance(p, str) and p.strip() for p in pending)
        ):
            _fail(
                "unmarked_placeholder",
                w,
                "disabled cases must declare a non-empty 'pending' reason list",
            )
        if isinstance(raw_auth, str) and raw_auth in auth_profiles:
            authorization = dict(auth_profiles[raw_auth])
        elif isinstance(raw_auth, Mapping):
            authorization = dict(raw_auth)
        else:
            authorization = None

    _assert_no_secret_material(raw, w)

    out: dict[str, Any] = {
        "case_key": case_key,
        "lane": lane,
        "name": name.strip(),
        "enabled": enabled,
        "tiers": tiers,
        "runner": runner,
        "verify": verify,
        "expect": expect,
        "scenario_count": scenario_count,
        **runner_fields,
    }
    for key, val in (
        ("seed", seed),
        ("max_duration_seconds", max_duration),
        ("simulate", simulate_cfg),
        ("known_issue", known_issue),
        ("authorization", authorization),
    ):
        if val is not None:
            out[key] = val
    if not enabled:
        out["pending"] = [p.strip() for p in raw["pending"]]
    if raw.get("notes"):
        _assert_no_secret_material(raw["notes"], f"{w}.notes")
        out["notes"] = str(raw["notes"])
    return out


def _resolve_manifest_settings(
    value: Any,
    where: str,
    manifest_settings: Mapping[str, str],
) -> Any:
    """Resolve allowlisted ``${SETTING_NAME}`` placeholders in manifest strings."""
    if isinstance(value, str):
        if "${" not in value:
            return value

        def _replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in MANIFEST_SETTINGS:
                _fail(
                    "unknown_manifest_setting",
                    where,
                    f"setting placeholder ${{{name}}} is not on the manifest allowlist",
                )
            resolved = str(manifest_settings.get(name, "") or "").strip()
            if not resolved:
                _fail(
                    "certification_setting_missing",
                    where,
                    f"set {name} in the backend environment before admitting this suite",
                )
            return resolved

        return SETTING_REF_RE.sub(_replace, value)
    if isinstance(value, Mapping):
        return {
            k: _resolve_manifest_settings(v, f"{where}.{k}", manifest_settings)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _resolve_manifest_settings(v, f"{where}[{i}]", manifest_settings)
            for i, v in enumerate(value)
        ]
    return value


def validate_manifest(
    doc: Mapping[str, Any],
    *,
    manifest_settings: Mapping[str, str],
) -> dict[str, Any]:
    """Validate and normalize a loaded v2 suite manifest."""
    where = "suite"
    if doc.get("version") != 2:
        _fail("invalid_schema", where, "version must be 2")
    suite_key = doc.get("suite_key")
    if not isinstance(suite_key, str) or not SUITE_KEY_RE.match(suite_key):
        _fail("invalid_schema", where, "suite_key must match " + SUITE_KEY_RE.pattern)

    raw_lanes = doc.get("lanes")
    if (
        not isinstance(raw_lanes, list)
        or not raw_lanes
        or not all(isinstance(lane, str) and LANE_RE.match(lane) for lane in raw_lanes)
    ):
        _fail("invalid_schema", where, "lanes must be a non-empty list of slugs")
    lanes = list(dict.fromkeys(raw_lanes))
    lane_set = set(lanes)

    defaults = doc.get("defaults", {})
    if not isinstance(defaults, Mapping):
        _fail("invalid_schema", where, "defaults must be a mapping")
    defaults = dict(defaults)
    if "verify" in defaults and defaults["verify"] not in VERIFY_MODES:
        _fail(
            "invalid_schema",
            f"{where}.defaults",
            f"verify must be one of {sorted(VERIFY_MODES)}",
        )
    for field in ("max_duration_seconds", "scenario_count"):
        if field in defaults and (
            type(defaults[field]) is not int or defaults[field] < 1
        ):
            _fail(
                "invalid_schema",
                f"{where}.defaults",
                f"{field} must be a positive integer",
            )
    if "seed" in defaults and type(defaults["seed"]) is not int:
        _fail("invalid_schema", f"{where}.defaults", "seed must be an integer")
    compatibility_count = defaults.get("compatibility_case_count")
    if compatibility_count is not None and (
        type(compatibility_count) is not int
        or compatibility_count < 0
        or compatibility_count > 20
    ):
        _fail(
            "invalid_schema",
            f"{where}.defaults",
            "compatibility_case_count must be an integer from 0 to 20",
        )
    for map_field in ("expected_duration_seconds", "max_concurrent"):
        mapping = defaults.get(map_field)
        if mapping is not None and (
            not isinstance(mapping, Mapping)
            or not mapping
            or any(
                tier not in TIERS or type(val) is not int or val < 1
                for tier, val in mapping.items()
            )
        ):
            _fail(
                "invalid_schema",
                f"{where}.defaults",
                f"{map_field} must map tiers to positive integers",
            )
    alerts = defaults.get("alerts")
    if alerts is not None:
        if not isinstance(alerts, Mapping):
            _fail("invalid_schema", f"{where}.defaults.alerts", "must be a mapping")
        for key in ("digest_interval_seconds", "storm_min_failures"):
            if key in alerts and (type(alerts[key]) is not int or alerts[key] < 1):
                _fail(
                    "invalid_schema",
                    f"{where}.defaults.alerts.{key}",
                    "must be a positive integer",
                )
        if "storm_failure_ratio" in alerts:
            ratio = alerts["storm_failure_ratio"]
            if (
                not isinstance(ratio, (int, float))
                or isinstance(ratio, bool)
                or not (0.0 < float(ratio) <= 1.0)
            ):
                _fail(
                    "invalid_schema",
                    f"{where}.defaults.alerts.storm_failure_ratio",
                    "must be in (0.0, 1.0]",
                )
    _assert_no_secret_material(defaults, f"{where}.defaults")

    raw_presets = doc.get("env_presets", {})
    if not isinstance(raw_presets, Mapping):
        _fail("invalid_schema", where, "env_presets must be a mapping")
    env_presets: dict[str, dict[str, str]] = {}
    for preset_name, preset_vals in raw_presets.items():
        if not isinstance(preset_name, str) or not CREDENTIAL_SET_RE.match(preset_name):
            _fail(
                "invalid_schema",
                f"{where}.env_presets",
                f"invalid env_preset name {preset_name!r}",
            )
        env_presets[preset_name] = _validate_env_mapping(
            preset_vals, f"{where}.env_presets.{preset_name}"
        )

    raw_auth = doc.get("authorization", {})
    if not isinstance(raw_auth, Mapping):
        _fail("invalid_schema", where, "authorization must be a mapping of profiles")
    auth_profiles: dict[str, dict[str, Any]] = {}
    for prof_name, prof_val in raw_auth.items():
        if not isinstance(prof_name, str) or not prof_name.strip():
            _fail("invalid_schema", f"{where}.authorization", "profile name required")
        auth_profiles[prof_name] = _validate_authorization(
            prof_val, f"{where}.authorization.{prof_name}"
        )

    cases = doc.get("cases")
    if not isinstance(cases, list) or not cases:
        _fail("invalid_schema", where, "cases must be a non-empty list")
    cases = _resolve_manifest_settings(cases, f"{where}.cases", manifest_settings)
    seen: set[str] = set()
    normalized_cases = []
    for i, raw in enumerate(cases):
        case = _validate_case(
            raw,
            i,
            f"{where}.cases",
            lanes=lane_set,
            defaults=defaults,
            env_presets=env_presets,
            auth_profiles=auth_profiles,
        )
        key = case["case_key"]
        if key in seen:
            _fail("duplicate_key", f"{where}.cases[{i}]", f"duplicate case_key {key!r}")
        seen.add(key)
        normalized_cases.append(case)

    return {
        "version": 2,
        "suite_key": suite_key,
        "lanes": lanes,
        "defaults": defaults,
        "env_presets": env_presets,
        "authorization": auth_profiles,
        "cases": normalized_cases,
    }
