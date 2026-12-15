"""Canonical tenant pipeline settings shared by writes and gateway pushes."""

from pydantic import TypeAdapter

_BOOLEAN = TypeAdapter(bool)
_FAIL_OPEN_KEYS = ("fail_open", "failOpen")
_PIPELINE_MODE_KEYS = ("pipeline_mode", "pipelineMode")
_ALIASES = _FAIL_OPEN_KEYS + _PIPELINE_MODE_KEYS
_CANONICAL = {"failOpen": "fail_open", "pipelineMode": "pipeline_mode"}


def pipeline_settings(value):
    """Require tenant opt-in; never use Python truthiness on wire values.

    Historical camelCase names are accepted. Conflicting aliases are refused
    instead of making policy depend on which consumer reads the document.
    """
    flags = [
        _BOOLEAN.validate_python(value[key])
        for key in _FAIL_OPEN_KEYS
        if key in value and value[key] is not None
    ]
    if len(set(flags)) > 1:
        raise ValueError("conflicting fail_open aliases")
    modes = [
        str(value[key]).strip().lower()
        for key in _PIPELINE_MODE_KEYS
        if value.get(key) is not None
    ]
    if any(mode not in ("parallel", "sequential") for mode in modes):
        raise ValueError("pipeline_mode must be parallel or sequential")
    if len(set(modes)) > 1:
        raise ValueError("conflicting pipeline_mode aliases")
    return {
        "fail_open": flags[0] if flags else False,
        "pipeline_mode": modes[0] if modes else "parallel",
    }


def saved_pipeline_settings(value):
    """Read settings from a saved version without refusing it.

    Versions saved before writes were checked can hold both spellings of a
    setting, or a value writes now refuse. Reading one must not fail, or the
    organization could not load, edit or push its settings. Fail Open counts
    only when every present spelling agrees it is on. The canonical
    pipeline_mode wins over its alias, and anything other than sequential runs
    in parallel, as the gateway does. Where pipeline_settings accepts a
    document, both functions return the same result.
    """
    try:
        flags = {
            _BOOLEAN.validate_python(value[key])
            for key in _FAIL_OPEN_KEYS
            if value.get(key) is not None
        }
    except ValueError:
        flags = set()
    mode = next(
        (value[key] for key in _PIPELINE_MODE_KEYS if value.get(key) is not None),
        "parallel",
    )
    return {
        "fail_open": flags == {True},
        "pipeline_mode": (
            "sequential" if str(mode).strip().lower() == "sequential" else "parallel"
        ),
    }


def canonical_setting_keys(patch):
    """Spell a settings patch with canonical keys so it replaces the saved value.

    A patch that carries both spellings keeps both, so the strict check still
    refuses them when they disagree.
    """
    result = dict(patch)
    for alias, canonical in _CANONICAL.items():
        if alias in result and canonical not in result:
            result[canonical] = result.pop(alias)
    return result


def _without_aliases(value):
    return {key: item for key, item in value.items() if key not in _ALIASES}


def _hoist_check_provider(entry):
    """Move legacy top-level ``provider`` into ``config.provider``.

    The gateway contract ``GuardrailCheck`` forbids extra top-level keys and
    reads ``provider`` from ``config`` instead.
    """
    if not isinstance(entry, dict) or "provider" not in entry:
        return entry
    cleaned = dict(entry)
    top_provider = cleaned.pop("provider", None)
    if isinstance(top_provider, str) and top_provider.strip():
        inner = (
            dict(cleaned.get("config") or {})
            if isinstance(cleaned.get("config"), dict) or cleaned.get("config") is None
            else cleaned.get("config")
        )
        if isinstance(inner, dict):
            inner.setdefault("provider", top_provider.strip())
            cleaned["config"] = inner
    return cleaned


def _normalize_check_entries(value):
    result = dict(value)
    checks = result.get("checks")
    if isinstance(checks, dict):
        result["checks"] = {
            name: _hoist_check_provider(entry) for name, entry in checks.items()
        }
    elif isinstance(checks, list):
        result["checks"] = [_hoist_check_provider(entry) for entry in checks]
    rules = result.get("rules")
    if isinstance(rules, list):
        result["rules"] = [_hoist_check_provider(entry) for entry in rules]
    return result


def normalize_guardrail_settings(value):
    """Preserve check definitions and return one canonical setting per policy."""
    return {
        **_normalize_check_entries(_without_aliases(value)),
        **pipeline_settings(value),
    }


def normalize_saved_guardrail_settings(value):
    """Canonical settings for a saved version; never refuses the document."""
    return {**_without_aliases(value), **saved_pipeline_settings(value)}


def without_client_policy_refs(value, stored=None):
    """A guardrails section keeping only the server's own ``_policy`` links.

    ``_policy`` ties a check to the stored policy whose credentials it uses
    and only the server sets it. A submitted entry keeps its link only when it
    is the link the saved guardrails (``stored``) already hold for a check of
    that name; a new, changed or ambiguous link is removed. Links inside key
    policies are always removed: the server builds those when it pushes.
    """
    if not isinstance(value, dict):
        return value
    saved_links = _policy_links(stored)
    result = _keep_saved_links(value, saved_links)
    for section in ("key_policies", "keyPolicies"):
        entries = result.get(section)
        if isinstance(entries, list):
            result[section] = [
                _keep_saved_links(entry, {}) if isinstance(entry, dict) else entry
                for entry in entries
            ]
    return result


def _named_entries(value):
    """(name, entry) pairs of the checks and rules sections of a guardrails dict."""
    if not isinstance(value, dict):
        return
    for section in ("checks", "rules"):
        entries = value.get(section)
        if isinstance(entries, dict):
            yield from entries.items()
        elif isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    yield entry.get("name"), entry


def _policy_links(stored):
    """{check name: saved _policy}; a name saved with different links maps to None."""
    links: dict[str, object] = {}
    for name, entry in _named_entries(stored):
        if not isinstance(entry, dict) or not isinstance(name, str):
            continue
        link = entry.get("_policy")
        if name in links and links[name] != link:
            links[name] = None
        else:
            links.setdefault(name, link)
    return links


def _keep_saved_links(value, saved_links):
    result = dict(value)
    for section in ("checks", "rules"):
        entries = result.get(section)
        if isinstance(entries, dict):
            result[section] = {
                name: _keep_saved_link(entry, name, saved_links)
                for name, entry in entries.items()
            }
        elif isinstance(entries, list):
            result[section] = [
                _keep_saved_link(
                    entry,
                    entry.get("name") if isinstance(entry, dict) else None,
                    saved_links,
                )
                for entry in entries
            ]
    return result


def _keep_saved_link(entry, name, saved_links):
    if not isinstance(entry, dict) or "_policy" not in entry:
        return entry
    saved = saved_links.get(name) if isinstance(name, str) else None
    if saved and entry["_policy"] == saved:
        return entry
    return {key: item for key, item in entry.items() if key != "_policy"}


def ambiguous_check_names(checks):
    """Names that appear more than once in a list of checks."""
    seen, repeated = set(), set()
    for check in checks or []:
        name = check.get("name") if isinstance(check, dict) else None
        if not name:
            continue
        if name in seen:
            repeated.add(name)
        seen.add(name)
    return repeated


# Check config keys that say where a guardrail request is sent, matched by
# name with case and separators ignored (base_url, baseUrl and api-url alike).
_DESTINATION_SUFFIXES = ("url", "uri", "endpoint", "host")
_DESTINATION_NAMES = frozenset(
    {"region", "domain", "cloud", "provider", "projectid", "address", "apibase"}
)


def _is_destination_key(key):
    if not isinstance(key, str):
        return False
    name = key.lower().replace("_", "").replace("-", "")
    return name in _DESTINATION_NAMES or name.endswith(_DESTINATION_SUFFIXES)


DESTINATION_FINGERPRINT_KEY = "_dest_fp"


def destination_fingerprint(cfg):
    """Return a deterministic SHA-256 hex digest of all destination keys in ``cfg``."""
    import hashlib
    import json

    dest_items = (
        {key: cfg.get(key) for key in sorted(cfg) if _is_destination_key(key)}
        if isinstance(cfg, dict)
        else {}
    )
    payload = json.dumps(dest_items, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def destination_fingerprint_matches(cfg, check_secrets):
    """Whether ``cfg`` matches the destination fingerprint stored with ``check_secrets``.

    Legacy encrypted entries written before fingerprinting have no ``_dest_fp``
    key and defer to ``same_destination``; entries carrying ``_dest_fp`` must
    match ``destination_fingerprint(cfg)`` exactly.
    """
    if not isinstance(check_secrets, dict):
        return False
    stored_fp = check_secrets.get(DESTINATION_FINGERPRINT_KEY)
    if stored_fp is None:
        return True
    return isinstance(stored_fp, str) and stored_fp == destination_fingerprint(cfg)


def same_destination(cfg, stored):
    """Whether every destination key has the same value in both configs."""
    if not isinstance(stored, dict):
        return False
    keys = {key for key in (*cfg, *stored) if _is_destination_key(key)}
    return all(cfg.get(key) == stored.get(key) for key in keys)
