"""Mistakes in a guardrail check that the gateway passes over: a rule or a pattern it
cannot read. The check is on all the same, and may let through or block other calls
than its author means.

A save refuses such a text when it is new and its check can never match a request
(``new_check_error``). A text that the organization has stored anywhere is never
refused, on no way of saving: it was accepted, and has to be able to stay, to come
back with an older version, and to be sent along with another change. The answers
name every mistake of a check that is on (``guardrail_notes``).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from accounts.models.organization import Organization
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_NAMES,
    canonical_check_name,
    go_pattern_error,
)
from agentcc.guardrail_expression import (
    ALWAYS,
    LONGEST,
    NEVER,
    SOMETIMES,
    read_expression,
)
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _RULE_PROVIDER_DEFAULTS, _RULE_TO_REGISTRY
from agentcc.services.guardrail_env_refs import GATEWAY_BUILTIN_CHECKS

_PATTERNS = ("deny_patterns", "require_patterns")
_LENGTHS = ("min_message_length", "max_message_length", "max_total_length")


class _Mistake(NamedTuple):
    text: str  # as it was written, to find it among the stored ones
    says: str


class _Judged(NamedTuple):
    mistakes: list[_Mistake]
    acts: str  # never, sometimes or always
    rest_works: bool = False  # whether a part without a mistake is known to act


def _written(value: Any) -> str:
    return value if isinstance(value, str) else repr(value)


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


def _is_limit(value: Any) -> bool:
    """Whether the gateway takes this length as a limit: a number of 1 or more, and no
    text."""
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    return is_number and 1 <= value < 2**63


def _judged(name: str, config: Any) -> _Judged | None:
    """What a check has of mistakes, or None when it has none."""
    if not isinstance(config, Mapping):
        return None
    mistakes: list[_Mistake] = []
    acts, works = SOMETIMES, False
    if canonical_check_name(name) == "input-validation":
        works = any(_is_limit(config.get(field)) for field in _LENGTHS)
        unknown = False
        for field in _PATTERNS:
            patterns = config.get(field)
            if not isinstance(patterns, list):
                if patterns is not None:
                    says = f"{field} must be an array of strings"
                    mistakes.append(_Mistake(_written(patterns), says))
                continue
            for index, pattern in enumerate(patterns):
                reason: str | None
                if not isinstance(pattern, str):
                    reason = "it must be a string"
                elif len(pattern) > LONGEST:  # not judged, for the time it takes
                    unknown = True
                    continue
                else:
                    reason = go_pattern_error(pattern)
                if reason is None:
                    works = True
                    continue
                says = f"{field}[{index}] cannot run: {reason}"
                mistakes.append(_Mistake(_written(pattern), says))
        acts = SOMETIMES if works or unknown else NEVER
    elif canonical_check_name(name) not in BUILTIN_CONFIG_NAMES and (
        _is_expression_check(name, config)
    ):
        reading = read_expression(config["expression"])
        acts = reading.acts
        # One is enough to correct: the next ones often only follow from it.
        for says in reading.mistakes[:1]:
            mistakes.append(_Mistake(_written(config["expression"]), says))
    return _Judged(mistakes, acts, works) if mistakes else None


def _checks_that_are_on(section: Any) -> Iterator[tuple[str, Any]]:
    """(name, config) of each check that is on in a guardrails section or a policy: its
    ``checks``, its ``rules``, and those of its inline key policies. The gateway takes
    an entry of a map as off until it says ``enabled``, and a row of a list as on."""
    if not isinstance(section, Mapping):
        return
    for field in ("checks", "rules"):
        entries = section.get(field)
        if isinstance(entries, Mapping):
            rows, unless_said = list(entries.items()), False
        elif isinstance(entries, list):
            rows = [(row.get("name"), row) for row in entries if isinstance(row, dict)]
            unless_said = True
        else:
            continue
        for name, row in rows:
            if isinstance(name, str) and isinstance(row, Mapping):
                on = row.get("enabled")
                if (unless_said if on is None else on) is not False:
                    yield name, row.get("config")
    for field in ("key_policies", "keyPolicies"):
        policies = section.get(field)
        for policy in policies if isinstance(policies, list) else []:
            yield from _checks_that_are_on(policy)


def _stored_texts(organization: Organization) -> set[str]:
    """Every rule and pattern that stands anywhere in the organization's stored
    guardrails: on or off, in a policy, an inline key policy or an older version."""
    texts: set[str] = set()
    versions = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).values_list("guardrails", flat=True)
    policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).values_list("checks", flat=True)
    left: list[Any] = [*versions.iterator(), *policies.iterator()]
    while left:
        value = left.pop()
        if isinstance(value, list):
            left.extend(value)
        elif isinstance(value, dict):
            for key, inner in value.items():
                if key == "expression":
                    texts.add(_written(inner))
                elif key in _PATTERNS:
                    texts.add(_written(inner))
                    if isinstance(inner, list):
                        texts.update(_written(item) for item in inner)
                else:
                    left.append(inner)
    return texts


def new_check_error(
    guardrails: Any, organization: Organization | None, path: str = "guardrails"
) -> str | None:
    """Why a save of these guardrails is refused, or None: a check that is on has a rule
    or a pattern that is new, and with it can never match a request. A save of a part is
    judged by what it makes of the whole check, so ``guardrails`` is the merged value:
    what was there before is among the stored texts."""
    stored: set[str] | None = None
    for name, config in _checks_that_are_on(guardrails):
        judged = _judged(name, config)
        if judged is None or judged.acts != NEVER:
            continue
        if stored is None:
            stored = _stored_texts(organization) if organization else set()
        for text, says in judged.mistakes:
            if text not in stored:
                return f"{path}: Check '{name}' would never match a request: {says}"
    return None


def guardrail_notes(guardrails: Any) -> list[str]:
    """One sentence for each check that is on and has a mistake: what is wrong, and
    what the check does all the same."""
    notes: list[str] = []
    for name, config in _checks_that_are_on(guardrails):
        if (judged := _judged(name, config)) is None:
            continue
        says = "; ".join(mistake.says for mistake in judged.mistakes[:5]).rstrip(".")
        if judged.acts == NEVER:
            note = f"Check '{name}' never matches a request: {says}."
        elif judged.acts == ALWAYS:
            note = f"Check '{name}' acts on every call: {says}."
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
