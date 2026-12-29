"""Mistakes in a guardrail check: a rule or a pattern that the gateway cannot read. The
check is on all the same, and may let through or block other calls than its author
means. The check of tool calls fails every call that it validates.

A save refuses such a text when it is new and its check can never match a request
(``new_check_error``), and a new value that is neither true nor false for a setting that
is on or off. A text that the organization has stored anywhere is never
refused, on no way of saving: it was accepted, and has to be able to stay, to come
back with an older version, and to be sent along with another change. In a policy on a
key a pattern that cannot run stops every call with the key, so there only what stands
in such a policy already counts as stored. The answers name every mistake of a check
that is on (``guardrail_notes``).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from pydantic import ValidationError

from accounts.models.organization import Organization
from agentcc.contracts.gateway_admin import GuardrailCheck
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_NAMES,
    canonical_check_name,
)
from agentcc.guardrail_expression import (
    ALWAYS,
    LONGEST,
    NEVER,
    SOMETIMES,
    read_expression,
)
from agentcc.guardrail_patterns import pattern_mistake
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import (
    _RULE_PROVIDER_DEFAULTS,
    _RULE_TO_REGISTRY,
    _build_key_policies,
    _load_guardrail_policies,
)
from agentcc.services.guardrail_env_refs import GATEWAY_BUILTIN_CHECKS

_PATTERNS = ("deny_patterns", "require_patterns")
# The other checks with patterns. The gateway passes over a broken one in a blocklist,
# and in a policy on a key it stops the blocklist. The check of tool calls runs with a
# broken one everywhere, and fails every tool call that it validates.
_BLOCKLIST, _TOOL_GUARD = "keyword-blocklist", "mcp_security"
_PATTERN_LISTS = (*_PATTERNS, "patterns", "custom_patterns")
_LISTS = ("checks", "rules")
_LENGTHS = ("min_message_length", "max_message_length", "max_total_length")
_ON_OR_OFF = "international_formats"
_INLINE = ("key_policies", "keyPolicies")
# Where a check stands: in the organization's settings, in a policy on a key, or in one
# that the settings hold themselves.
_EVERYWHERE, _ON_A_KEY, _INLINE_ON_A_KEY = range(3)


class _Mistake(NamedTuple):
    text: str  # as it was written, to find it among the stored ones
    says: str


class _Judged(NamedTuple):
    mistakes: list[_Mistake]
    acts: str  # never, sometimes or always
    rest_works: bool = False  # whether a part without a mistake is known to act
    cannot_run: bool = False  # the gateway does not run the check at all
    wrong_setting: bool = False  # it runs as if the setting were not there
    fails_tool_calls: bool = False  # it fails every tool call that it validates


def _written(value: Any) -> str:
    return value if isinstance(value, str) else repr(value)


def _setting(value: Any) -> str:
    """The value as another text than any rule or pattern."""
    return f"{_ON_OR_OFF}: {value!r}"


def _is_expression_check(name: str, config: Mapping[str, Any]) -> bool:
    """Whether the gateway makes an expression check of this entry: it has an
    ``expression``, and none of the kinds that come before takes it. One that is no
    text makes no check at all, unless a provider is named."""
    if config.get("expression") is None:
        return False
    if _RULE_TO_REGISTRY.get(name, name) in GATEWAY_BUILTIN_CHECKS:
        return False
    provider = config.get("provider", _RULE_PROVIDER_DEFAULTS.get(name))
    if provider == "futureagi" or isinstance(config.get("url"), str):
        return False
    return isinstance(config["expression"], str) or not provider


def _is_tool_guard(name: str, config: Mapping[str, Any]) -> bool:
    """Whether the gateway makes the check of tool calls of this entry."""
    if _RULE_TO_REGISTRY.get(name, name) in GATEWAY_BUILTIN_CHECKS:
        return False
    provider = config.get("provider", _RULE_PROVIDER_DEFAULTS.get(name))
    return provider == _TOOL_GUARD and not isinstance(config.get("url"), str)


def _pattern_texts(patterns: Any) -> list[Any]:
    """The patterns of a field: a list, or for the check of tool calls also one text
    with commas between them."""
    if isinstance(patterns, str):
        return [part.strip() for part in patterns.split(",") if part.strip()]
    return patterns if isinstance(patterns, list) else []


def _judged_patterns(
    field: str, patterns: list[Any], blank_acts: bool = False
) -> tuple[list[_Mistake], bool, bool]:
    """What the gateway cannot read of these patterns, whether one of them works, and
    whether one is too long to be judged in time. ``blank_acts``: an empty pattern is
    one, too. Elsewhere the gateway leaves it out."""
    mistakes: list[_Mistake] = []
    works = unknown = False
    for index, pattern in enumerate(patterns):
        reason: str | None
        if pattern == "" and not blank_acts:
            continue
        if not isinstance(pattern, str):
            reason = "it must be a string"
        elif len(pattern) > LONGEST:
            unknown = True
            continue
        else:
            reason = pattern_mistake(pattern)
        if reason is None:
            works = True
            continue
        says = f"{field}[{index}] cannot run: {reason}"
        mistakes.append(_Mistake(_written(pattern), says))
    return mistakes, works, unknown


def _is_limit(value: Any) -> bool:
    """Whether the gateway takes this length as a limit: a number of 1 or more, and no
    text."""
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    return is_number and 1 <= value < 2**63


def _judged(name: str, config: Any, place: int = _EVERYWHERE) -> _Judged | None:
    """What a check has of mistakes, or None when it has none. In a policy on a key one
    pattern that cannot compile stops the whole check (key_policy_admission.go)."""
    if not isinstance(config, Mapping):
        return None
    mistakes: list[_Mistake] = []
    acts, works = SOMETIMES, False
    if canonical_check_name(name) == "pii-detection":
        value = config.get(_ON_OR_OFF, False)
        if isinstance(value, bool):
            return None
        says = f"{_ON_OR_OFF} must be true or false"
        mistakes.append(_Mistake(_setting(value), says))
        if place != _EVERYWHERE:
            return _Judged(mistakes, NEVER, cannot_run=True)
        return _Judged(mistakes, SOMETIMES, rest_works=True, wrong_setting=True)
    lists = canonical_check_name(name) == "input-validation"
    if lists or name == _BLOCKLIST:
        words = config.get("words")
        works = isinstance(words, list) and any(words)
        if lists:
            works = any(_is_limit(config.get(field)) for field in _LENGTHS)
        unknown = False
        for field in _PATTERNS if lists else ("patterns",):
            patterns = config.get(field)
            if not isinstance(patterns, list):
                if patterns is not None:
                    says = f"{field} must be an array of strings"
                    mistakes.append(_Mistake(_written(patterns), says))
                continue
            broken, one_works, too_long = _judged_patterns(field, patterns, lists)
            mistakes += broken
            works, unknown = works or one_works, unknown or too_long
        if place != _EVERYWHERE and mistakes:
            return _Judged(mistakes, NEVER, cannot_run=True)
        acts = SOMETIMES if works or unknown else NEVER
    elif canonical_check_name(name) not in BUILTIN_CONFIG_NAMES and (
        _is_expression_check(name, config)
    ):
        reading = read_expression(config["expression"])
        acts = reading.acts
        # One is enough to correct: the next ones often only follow from it.
        for says in reading.mistakes[:1]:
            mistakes.append(_Mistake(_written(config["expression"]), says))
    elif config.get("expression") is None and _is_tool_guard(name, config):
        patterns = _pattern_texts(config.get("custom_patterns"))
        mistakes = _judged_patterns("custom_patterns", patterns)[0]
        # A push adds the provider of this name everywhere but in a policy that the
        # settings hold. There the gateway cannot make the check without one.
        if place == _INLINE_ON_A_KEY and "provider" not in config:
            says = f'its config needs "provider": "{_TOOL_GUARD}"'
            return _Judged([_Mistake(says, says), *mistakes], acts, cannot_run=True)
        return _Judged(mistakes, acts, fails_tool_calls=True) if mistakes else None
    return _Judged(mistakes, acts, works) if mistakes else None


def _is_on(value: Any, place: int) -> bool:
    """Whether the gateway gets this ``enabled`` as on. Its contract reads "false" and 0
    as off, too. A policy on a key takes what is neither true nor false as on
    (config_push._project_key_check)."""
    if place == _ON_A_KEY and not isinstance(value, bool):
        return True
    try:
        return bool(GuardrailCheck.model_validate({"enabled": value}).enabled)
    except ValidationError:
        return True


def _checks_that_are_on(
    section: Any, place: int = _EVERYWHERE
) -> Iterator[tuple[str, Any, int]]:
    """(name, config, place) of each check that is on in a guardrails section or a
    policy: its ``checks``, its ``rules``, and those of its inline key policies. The
    gateway takes an entry of a map as off until it says ``enabled``, and a row of a
    list as on until it says something else. What a push leaves out is not on
    (config_push)."""
    if not isinstance(section, Mapping):
        return
    checks = section.get("checks")
    # Beside a map of checks the rules are not pushed, beside a list only those of
    # another name.
    fields = ("checks",) if checks and isinstance(checks, Mapping) else _LISTS
    listed = {
        _RULE_TO_REGISTRY.get(row["name"], row["name"])
        for row in (checks if isinstance(checks, list) else [])
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    for field in fields:
        entries = section.get(field)
        if isinstance(entries, Mapping):
            rows, unless_said = list(entries.items()), False
        elif isinstance(entries, list):
            rows = [(row.get("name"), row) for row in entries if isinstance(row, dict)]
            unless_said = True
        else:
            continue
        for name, row in rows:
            if not isinstance(name, str) or not isinstance(row, Mapping):
                continue
            if field == "rules" and _RULE_TO_REGISTRY.get(name, name) in listed:
                continue
            if _is_on(row.get("enabled", unless_said), place):
                yield name, row.get("config"), place
    # They go along beside a map of checks, or where neither checks nor rules are a list.
    if fields == _LISTS and (checks or isinstance(section.get("rules"), list)):
        return
    for field in _INLINE:
        policies = section.get(field)
        for policy in policies if isinstance(policies, list) else []:
            yield from _checks_that_are_on(policy, _INLINE_ON_A_KEY)


def _with_mistakes(
    section: Any, org_id: Any, place: int
) -> Iterator[tuple[str, _Judged]]:
    """(name, what it has of mistakes) of each check that is on and has one. The
    policies on a key that the settings hold do not run while the organization has an
    active one of its own: a push sends that in their place."""
    replaced: bool | None = None
    for name, config, stands in _checks_that_are_on(section, place):
        judged = _judged(name, config, stands)
        if judged is None:
            continue
        if stands == _INLINE_ON_A_KEY and org_id:
            if replaced is None:
                policies = _load_guardrail_policies(org_id)
                replaced = bool(_build_key_policies(org_id, policies))
            if replaced:
                continue
        yield name, judged


def _stored_texts(organization: Organization, on_a_key: bool) -> set[str]:
    """Every rule and pattern that stands anywhere in the organization's stored
    guardrails: on or off, in a policy, an inline key policy or an older version.
    ``on_a_key``: only those in a policy on a key."""
    versions = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).values_list("guardrails", flat=True)
    policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization, deleted=False
    )
    left: list[Any] = [*versions.iterator()]
    if on_a_key:
        policies = policies.filter(scope=AgentccGuardrailPolicy.SCOPE_KEY)
        sections = [section for section in left if isinstance(section, dict)]
        left = [section.get(field) for section in sections for field in _INLINE]
    left.extend(policies.values_list("checks", flat=True).iterator())
    return _texts(left)


def _texts(left: list[Any]) -> set[str]:
    """The rules and patterns in these stored values, however deep they stand."""
    texts: set[str] = set()
    while left:
        value = left.pop()
        if isinstance(value, list):
            left.extend(value)
        elif isinstance(value, dict):
            for key, inner in value.items():
                if key == "expression":
                    texts.add(_written(inner))
                elif key in _PATTERN_LISTS:
                    texts.add(_written(inner))
                    texts.update(_written(item) for item in _pattern_texts(inner))
                elif key == _ON_OR_OFF:
                    texts.add(_setting(inner))
                else:
                    left.append(inner)
    return texts


def new_check_error(
    guardrails: Any,
    organization: Organization | None,
    path: str = "guardrails",
    on_a_key: bool = False,
    was: Any = None,
) -> str | None:
    """Why a save of these guardrails is refused, or None: a check that is on has a rule
    or a pattern that is new, and with it can never match a request, or a new value for a
    setting that is on or off, and it is neither. A save of a part is judged by what it
    makes of the whole check, so ``guardrails`` is the merged value: what was there
    before is among the stored texts. ``was``: the checks that the saved
    policy itself has now, on a key or not."""
    stored: dict[bool, set[str]] = {}
    org_id = getattr(organization, "id", None)
    place = _ON_A_KEY if on_a_key else _EVERYWHERE
    for name, judged in _with_mistakes(guardrails, org_id, place):
        if judged.acts != NEVER and not judged.wrong_setting:
            continue
        keyed = judged.cannot_run
        if organization and keyed not in stored:
            stored[keyed] = _stored_texts(organization, keyed) | _texts([was])
        for text, says in judged.mistakes:
            if text not in stored.get(keyed, ()):
                what = "would never match a request"
                if judged.cannot_run:
                    what = "cannot run in a policy on a key"
                elif judged.wrong_setting:
                    what = "has a wrong setting"
                return f"{path}: Check '{name}' {what}: {says}"
    return None


def guardrail_notes(
    guardrails: Any, on_a_key: bool = False, org_id: Any = None
) -> list[str]:
    """One sentence for each check that is on and has a mistake: what is wrong, and
    what the check does all the same."""
    notes: list[str] = []
    place = _ON_A_KEY if on_a_key else _EVERYWHERE
    for name, judged in _with_mistakes(guardrails, org_id, place):
        says = "; ".join(mistake.says for mistake in judged.mistakes[:5]).rstrip(".")
        if judged.cannot_run:
            note = (
                f"Check '{name}' cannot run in a policy on a key: {says}. While the "
                "policy is enforced and the check blocks, calls with the key are "
                "refused, unless guardrails fail open."
            )
        elif judged.acts == NEVER:
            note = f"Check '{name}' never matches a request: {says}."
        elif judged.acts == ALWAYS:
            note = f"Check '{name}' acts on every call: {says}."
        elif judged.fails_tool_calls:
            note = f"Check '{name}' fails every tool call that it validates: {says}."
        elif judged.rest_works:
            note = f"One part of check '{name}' is passed over, the rest works: {says}."
        else:
            note = (
                f"A part of check '{name}' cannot be read, so it may let through or block "
                f"other calls than you mean: {says}."
            )
        if note not in notes:
            notes.append(note)
    return notes
