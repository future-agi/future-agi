"""URL well-formedness for the callbacks an org guardrail config names.

A guardrail webhook
or external-provider check (``url``, ``endpoint``, ``base_url``) is dialled
by the gateway. Two layers protect it:

- the gateway's guarded egress dialer refuses a loopback, private, link-local
  or cloud-metadata **address** at dial time (that is the real SSRF guard);
- Django refuses a **malformed** URL on save, the same well-formedness rule an
  MCP server URL uses: an absolute ``http``/``https`` URL, with a host, no user
  or password, and no control characters.

Django judges only well-formedness, never the address class: a self-hosted LAN
host name (``http://ollama.internal:11434``) is well-formed and saved; the
operator opens its address with ``mcp.egress.private_allow``. So a legitimate
config is never refused here, and only a genuinely malformed URL is.

An empty string or a missing key is "no URL": an org check with no endpoint
takes the provider default, so it is not a URL to validate.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from agentcc.services.config_push import OrgConfigRejected

_URL_SCHEMES = ("http", "https")

# The guardrail-check config keys the gateway builds a request URL from. A
# region, domain or cloud is a host fragment, not a URL, so it is not checked
# here; the egress guard still classifies the address it resolves to.
_GUARDRAIL_URL_FIELDS = ("url", "endpoint", "base_url")


def is_http_url(url):
    """True if ``url`` is an absolute http(s) URL with a host, no user or
    password and no control characters — the rule MCP server URLs use
    (``agentcc/serializers/org_config.py`` ``_is_http_url`` delegates here)."""
    # DEL (0x7f) and other control bytes break Go's net/url, so the gateway
    # could not parse such a URL.
    if not isinstance(url, str) or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url
    ):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:  # an unbalanced IPv6 bracket or a bad port
        return False
    if parts.username is not None or parts.password is not None:
        # A credential in the URL is stored and returned in clear.
        return False
    return parts.scheme.lower() in _URL_SCHEMES and bool(parts.hostname)


class BadGuardrailURL(OrgConfigRejected):
    """A guardrail check names a malformed callback URL."""

    code = "guardrail_bad_url"

    def __init__(self, path):
        self.param = path
        super().__init__(
            f"{path} must be an absolute http or https URL with a host and no "
            "user, password or control characters."
        )


def _guardrail_url_items(section, path="guardrails"):
    """Yield (field_path, name, field, value) for every URL-bearing field of
    every check in a guardrails section, in all three stored shapes: a rules
    list, a checks list, and a checks map keyed by name."""
    if not isinstance(section, Mapping):
        return
    rules = section.get("rules")
    if isinstance(rules, list):
        for i, check in enumerate(rules):
            if isinstance(check, Mapping):
                yield from _check_url_items(
                    f"{path}.rules[{i}]", check.get("name"), check.get("config")
                )
    checks = section.get("checks")
    if isinstance(checks, list):
        for i, check in enumerate(checks):
            if isinstance(check, Mapping):
                yield from _check_url_items(
                    f"{path}.checks[{i}]", check.get("name"), check.get("config")
                )
    elif isinstance(checks, Mapping):
        for name, check in checks.items():
            if isinstance(check, Mapping):
                yield from _check_url_items(
                    f"{path}.checks.{name}", name, check.get("config")
                )


def _check_url_items(check_path, name, cfg):
    if not isinstance(cfg, Mapping):
        return
    for field in _GUARDRAIL_URL_FIELDS:
        value = cfg.get(field)
        if value not in (None, ""):
            yield f"{check_path}.config.{field}", name, field, value


def _held_by_name(items):
    """Every stored URL under each key, for the changed-only checks: ``items``
    yields ``(key, url)``, the key built from a check's name and field.
    Two entries may share a name (the console does not stop it), so a key
    holds every URL stored under it, not one: with one URL per name, the last
    same-named entry's URL hid the others' and an unchanged malformed one read
    as new."""
    held: dict[Any, list[Any]] = {}
    for key, url in items:
        held.setdefault(key, []).append(url)
    return held


def guardrail_bad_url_path(section, path="guardrails"):
    """The field path of the first malformed guardrail callback URL, or None."""
    for field_path, _name, _field, value in _guardrail_url_items(section, path):
        if not is_http_url(value):
            return field_path
    return None


def reject_bad_guardrail_urls(section, path="guardrails"):
    """Refuse a guardrails section that names a malformed callback URL. Raises
    BadGuardrailURL naming the field."""
    found = guardrail_bad_url_path(section, path)
    if found:
        raise BadGuardrailURL(found)


def reject_changed_bad_guardrail_urls(section, stored):
    """Refuse a save whose guardrails section introduces or changes a check's
    callback URL to a malformed one. A malformed URL already stored under the
    same check name and field, left unchanged, is not the save's doing, so a
    save that only toggles or edits something else (including turning that very
    check off) is not blocked — the egress guard still refuses the address at
    runtime. Raises BadGuardrailURL naming the field."""
    held = _held_by_name(
        ((name, field), value)
        for _path, name, field, value in _guardrail_url_items(stored)
    )
    for field_path, name, field, value in _guardrail_url_items(section):
        if value in held.get((name, field), ()):
            continue
        if not is_http_url(value):
            raise BadGuardrailURL(field_path)


def reject_bad_policy_check_urls(checks):
    """Refuse a guardrail policy's checks list (a policy sync pushes it into
    the org config, bypassing the config writer) that names a malformed
    callback URL. Raises BadGuardrailURL naming checks[i].config.<field>."""
    if not isinstance(checks, list):
        return
    for i, check in enumerate(checks):
        if not isinstance(check, Mapping):
            continue
        for field_path, _name, _field, value in _check_url_items(
            f"checks[{i}]", check.get("name"), check.get("config")
        ):
            if not is_http_url(value):
                raise BadGuardrailURL(field_path)
