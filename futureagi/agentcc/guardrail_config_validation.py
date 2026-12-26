"""Selected-only builtin config checks, based on the Go leaf constructors.

These are not the broader, uppercase reference PII IDs. Unknown/custom check
names retain their own factory contract. Regex checking is deliberately bounded:
Go regexp compilation at the gateway, not a foreign regex engine, is authoritative.
"""

import copy
import math
import re
from typing import Any

from agentcc.guardrail_expression import expression_error

# Existing org-rule aliases also resolve to these builtins in config_push.
BUILTIN_CONFIG_ALIASES = {
    "pii-detector": "pii-detection",
    "secrets-detector": "secret-detection",
    "injection-detector": "prompt-injection",
}

# Pin these against the leaf catalogs in tests; do not copy the reference API IDs.
SELECTORS = {
    "pii-detection": (
        "entities",
        frozenset(
            {
                "email",
                "phone",
                "ssn",
                "credit_card",
                "ipv4",
                "ipv6",
                "dob",
                "passport",
                "drivers_license",
                "iban",
                "zip_code",
                "aws_key",
                "api_key",
                "url_credentials",
                "mac_address",
                "ein",
                "mrn",
                "bitcoin",
            }
        ),
    ),
    "prompt-injection": (
        "categories",
        frozenset(
            {
                "structured_role_injection",
                "instruction_override",
                "role_manipulation",
                "system_prompt_extraction",
                "delimiter_injection",
                "encoding_bypass",
            }
        ),
    ),
    "content-moderation": (
        "categories",
        frozenset({"toxicity", "hate_speech", "violence", "sexual", "self_harm"}),
    ),
    "secret-detection": (
        "types",
        frozenset(
            {
                "aws_access_key",
                "aws_secret_key",
                "github_token",
                "gitlab_token",
                "slack_token",
                "stripe_key",
                "openai_key",
                "private_key",
                "connection_string",
                "jwt",
                "password_assign",
            }
        ),
    ),
}
BUILTIN_CONFIG_NAMES = (
    frozenset(SELECTORS)
    | {
        "language-detection",
        "topic-restriction",
        "input-validation",
        "keyword-blocklist",
    }
    | BUILTIN_CONFIG_ALIASES.keys()
)


def _text(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _string_array(value):
    return isinstance(value, list) and all(_text(item) for item in value)


# The letters and digits Go's regexp/syntax takes after a backslash. Escaped
# punctuation is always a literal; anything else is an error.
_GO_ESCAPES = frozenset("dDsSwWpPafnrtvx01234567")
_GO_ESCAPES_OUTSIDE_CLASS = _GO_ESCAPES | frozenset("AbBzQ")
_ESCAPE = re.compile(
    r"\\(?:[pPx]\{[^{}]*\}|[pP][A-Za-z]|x[0-9A-Fa-f]{2}|[0-7]{1,3}|.)", re.DOTALL
)
# Escapes that stand for a set of characters, so they start no class range.
_GO_SET_ESCAPES = frozenset("dDsSwWpP")
_GROUP_OPENING = re.compile(r"\((?:\?(?:P?<[^>]*>|[imsU-]*[:)])?)?")
# Go reads any other brace, such as {,5} or {01}, as a literal.
_QUANTIFIER = re.compile(r"(?:[*+?]|\{(0|[1-9][0-9]*)(?:,(0|[1-9][0-9]*)?)?\})\??")
_GO_MAX_REPETITION = 1000


def _over_go_maximum(bound):
    # Sliced so that a very long number is never converted.
    return bool(bound) and int(bound[:5]) > _GO_MAX_REPETITION


def _starts_class_range(pattern, i):
    """Whether the class character that ends at i starts a range, as Go reads it."""
    return pattern[i : i + 1] == "-" and pattern[i + 1 : i + 2] not in ("", "]")


def _scan_go_pattern(pattern):
    r"""Reject a bounded set of definitely invalid Go regex constructs.

    Checks trailing escapes, unclosed classes/groups, unmatched close groups,
    lookaround and numeric/named backreferences, escapes Go does not know,
    repetitions of nothing, of a repetition or with min above max, and class
    ranges of two plain characters in the wrong order. Tracks escaped
    literals, Go \Q...\E quoting, literal leading ']' in classes and POSIX
    classes. Go octal escapes (including \12), Unicode classes, flags and named
    groups survive.

    This is NOT an RE2 parser: other class ranges, Unicode class names and other
    syntax remain the Go runtime's responsibility. We deliberately do not use
    Python re as evidence of what Go accepts.
    No raw pattern is included in the returned error.
    """
    depth = 0
    in_class = False
    class_first = False
    range_open = False  # whether the next class character ends a range
    range_low = None  # where that range starts, None for an escape
    operand = False  # whether there is something for a repetition to repeat
    repeated = False  # whether the previous token was a repetition
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if not in_class:
            if quantifier := _QUANTIFIER.match(pattern, i):
                if repeated:
                    return "pattern repeats a repetition, unsupported by Go"
                if not operand:
                    return "pattern has a repetition with nothing to repeat"
                low, high = quantifier.groups()
                # No leading zeros, so longer is larger.
                if high and (len(low), low) > (len(high), high):
                    return "pattern has a repetition with its minimum above its maximum"
                repeated = True
                i = quantifier.end()
                continue
            repeated = False
        if char == "\\":
            if i + 1 == len(pattern):
                return "pattern has a trailing escape"
            escaped = pattern[i + 1]
            if escaped == "Q" and not in_class:
                end = pattern.find(r"\E", i + 2)
                operand = operand or not pattern.startswith(r"\E", i + 2)
                i = len(pattern) if end < 0 else end + 2
                continue
            if escaped in "123456789":
                # Go accepts two/three-digit octal, not single-digit backrefs.
                if (
                    escaped in "89"
                    or i + 2 == len(pattern)
                    or pattern[i + 2] not in "01234567"
                ):
                    return "pattern uses a backreference unsupported by Go"
            if escaped in "kg" and i + 2 < len(pattern) and pattern[i + 2] in "<{'":
                return "pattern uses a backreference unsupported by Go"
            known = _GO_ESCAPES if in_class else _GO_ESCAPES_OUTSIDE_CLASS
            if escaped not in known and (escaped.isalnum() or not escaped.isascii()):
                return "pattern uses an escape unsupported by Go"
            escape = _ESCAPE.match(pattern, i)
            i = escape.end() if escape else i + 2
            operand = True
            class_first = False
            if in_class:
                range_open = (
                    not range_open
                    and escaped not in _GO_SET_ESCAPES
                    and _starts_class_range(pattern, i)
                )
                range_low = None
                i += range_open
            continue
        if in_class:
            if range_open:
                if range_low is not None and char < range_low:
                    return "pattern has a character range in the wrong order"
                range_open = False
                i += 1
                continue
            if char == "[" and pattern.startswith("[:", i):
                # A complete POSIX class is one class element, not its closing ].
                end = pattern.find(":]", i + 2)
                if end >= 0:
                    i = end + 2
                    class_first = False
                    continue
            if char == "]" and not class_first:
                in_class = False
            elif _starts_class_range(pattern, i + 1):
                range_open = True
                range_low = char
                i += 1
            class_first = False
        elif char == "[":
            in_class = True
            class_first = True
            operand = True
            if i + 1 < len(pattern) and pattern[i + 1] == "^":
                i += 1
        elif opening := _GROUP_OPENING.match(pattern, i):  # any "("
            if pattern.startswith(("(?=", "(?!", "(?<=", "(?<!", "(?P="), i):
                return "pattern uses lookaround or a backreference unsupported by Go"
            i = opening.end()
            # (?i) only sets flags: it opens no group and repeats nothing.
            if not opening.group().endswith(")"):
                depth += 1
                operand = False
            continue
        elif char == ")":
            if depth == 0:
                return "pattern has an unmatched closing group"
            depth -= 1
            operand = True
        else:
            operand = char != "|"
        i += 1
    if in_class:
        return "pattern has an unterminated character class"
    if depth:
        return "pattern has an unterminated group"
    return None


# Literal text, escapes and character classes, blanked before looking for syntax.
_NOT_SYNTAX = re.compile(
    r"\\Q.*?(?:\\E|$)|\\[pPx]\{[^{}]*\}|\\."
    r"|\[\^?\]?(?:\[:\^?[a-z]+:\]|\\.|[^\]\\])*\]",
    re.DOTALL,
)
# Atomic, conditional and comment groups, and flags Go does not have.
_UNSUPPORTED_GROUP = re.compile(r"\(\?(?!P?<|[imsU]*(?:-[imsU]+)?[:)])")


def go_pattern_error(pattern):
    """Why the gateway cannot run a pattern, or None.

    Adds to ``_scan_go_pattern`` the groups Go does not have and its repetition
    maximum. Still not an RE2 parser. For a pattern missed here the gateway
    redacts everything, or reports the guardrail check as unable to run.
    """
    if reason := _scan_go_pattern(pattern):
        return reason
    syntax = _NOT_SYNTAX.sub("x", pattern)
    if _UNSUPPORTED_GROUP.search(syntax):
        return "pattern uses a group unsupported by Go"
    for quantifier in _QUANTIFIER.finditer(syntax):
        if any(_over_go_maximum(bound) for bound in quantifier.groups()):
            return f"pattern repeats more than {_GO_MAX_REPETITION} times"
    return None


def _length_error(config):
    fields = ("min_message_length", "max_message_length", "max_total_length")
    for field in fields:
        if field not in config:
            continue
        value = config[field]
        # JSON numbers reach Go as float64 before conversion to a 64-bit int.
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value < 2**63
            or value != int(value)
            or float(value) >= 2**63
        ):
            return f"{field} must be a nonnegative integer below 2^63"
    minimum = config.get("min_message_length", 0)
    for field in fields[1:]:
        maximum = config.get(field, 0)
        if maximum > 0 and minimum > maximum:
            return f"min_message_length must not exceed enabled {field}"
    return None


# Number of distinct phrases counted once by contentmod.defaultCategories.
MODERATION_COUNTS = {
    "toxicity": 15,
    "hate_speech": 15,
    "violence": 15,
    "sexual": 13,
    "self_harm": 15,
}


def canonical_check_name(name):
    return BUILTIN_CONFIG_ALIASES.get(name, name)


def duplicate_check_identity(checks):
    """Detect collisions before list-to-map projection, including disabled rows."""
    seen = set()
    for check in checks:
        name = canonical_check_name(check["name"])
        if name in seen:
            return True
        seen.add(name)
    return False


def colliding_check_names(names):
    """Pairs ``(first, later)`` of names that are one check, in order.

    Two names are one check when both resolve to the same catalog name: the
    catalog name and an accepted alias, or two aliases. The same name twice
    collides too, as it can in a list. Empty and non-string names are skipped.
    """
    first_seen: dict[str, str] = {}
    pairs = []
    for name in names:
        if not isinstance(name, str) or not name:
            continue
        canonical = canonical_check_name(name)
        if canonical in first_seen:
            pairs.append((first_seen[canonical], name))
        else:
            first_seen[canonical] = name
    return pairs


def guardrail_check_collisions(guardrails):
    """Collisions in an org guardrails section, as ``(section, first, later)``.

    Both the ``checks`` section (a map keyed by name, or a list) and the
    ``rules`` list are read, so a stored document is described whichever of
    them a push would use.
    """
    if not isinstance(guardrails, dict):
        return []
    found: list[tuple[str, str, str]] = []
    for section in ("checks", "rules"):
        entries = guardrails.get(section)
        if isinstance(entries, dict):
            names = list(entries)
        elif isinstance(entries, list):
            names = [e.get("name") for e in entries if isinstance(e, dict)]
        else:
            continue
        found.extend((section, a, b) for a, b in colliding_check_names(names))
    return found


def check_collision_error(guardrails, path="guardrails"):
    """Reason an org guardrails section names one check twice, or None."""
    reasons = []
    for section, first, later in guardrail_check_collisions(guardrails):
        if first == later:
            reasons.append(
                f"{path}.{section} names the check '{first}' more than once; "
                "keep one entry."
            )
        else:
            reasons.append(
                f"{path}.{section} names one check twice, as '{first}' and "
                f"'{later}'; keep only one of them."
            )
    return " ".join(reasons) or None


_GATEWAY_ACTIONS = frozenset({"block", "redact", "warn", "log"})

# The checks that can rewrite a request (the gateway's InputRemediator checks).
# On any other check the gateway runs a redact action as log.
REDACT_CHECKS = frozenset({"pii-detection", "secret-detection", "keyword-blocklist"})


def can_redact(name):
    """Whether the gateway can run the redact action for the check ``name``."""
    return isinstance(name, str) and canonical_check_name(name) in REDACT_CHECKS


def gateway_check_action(action, name=None):
    """The action the gateway runs for a pushed ``action`` value.

    The gateway reads exactly block, redact, warn or log; a missing, empty,
    unknown or differently cased value runs as log. Redact runs only on a
    check that can rewrite the request (``REDACT_CHECKS``); given the check
    ``name`` of any other check, it is reported as the log it runs as.
    """
    if not isinstance(action, str) or action not in _GATEWAY_ACTIONS:
        return "log"
    if action == "redact" and name is not None and not can_redact(name):
        return "log"
    return action


def redact_check_error(name, entry, path):
    """Reason one check entry asks to redact when it cannot, or None.

    The gateway would run such a check as log and forward the raw text, so a
    save refuses it. A check turned off is not refused.
    """
    if (
        isinstance(entry, dict)
        and entry.get("action") == "redact"
        and entry.get("enabled", True) is not False
        and not can_redact(name)
    ):
        return (
            f"{path}: the check '{name}' cannot redact content; only "
            "pii-detection, secret-detection and keyword-blocklist can. "
            "Choose block, warn or log."
        )
    return None


def redact_action_error(guardrails, path="guardrails"):
    """Reason a guardrails section asks a check that cannot redact to redact.

    ``guardrails`` is an org guardrails section: a checks map, a checks list
    or a rules list.
    """
    if not isinstance(guardrails, dict):
        return None
    for section in ("checks", "rules"):
        entries = guardrails.get(section)
        where = f"{path}.{section}"
        if isinstance(entries, dict):
            located = [
                (name, entry, f"{where}.{name}") for name, entry in entries.items()
            ]
        elif isinstance(entries, list):
            located = [
                (entry.get("name"), entry, f"{where}[{index}]")
                for index, entry in enumerate(entries)
                if isinstance(entry, dict)
            ]
        else:
            continue
        for name, entry, at in located:
            if reason := redact_check_error(name, entry, at):
                return reason
    return None


def runtime_check_actions(guardrails):
    """The action the gateway runs for each check of a guardrails section.

    Keyed by the stored check name. A checks-map entry is pushed as saved, so
    one with no action runs as log. A rule or list check with no action is
    pushed as block.
    """
    if not isinstance(guardrails, dict):
        return {}
    checks = guardrails.get("checks")
    if isinstance(checks, dict) and checks:
        return {
            name: gateway_check_action(entry.get("action"), name)
            for name, entry in checks.items()
            if isinstance(name, str) and isinstance(entry, dict)
        }
    entries: object
    if isinstance(checks, list) and checks:
        entries = checks
    else:
        entries = guardrails.get("rules")
    if not isinstance(entries, list):
        return {}
    return {
        entry["name"]: gateway_check_action(
            entry["action"] if "action" in entry else "block", entry["name"]
        )
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    }


# The gateway's PII leaf reads exactly these (case-insensitively); any other
# value leaves detected content as is.
REMEDIATION_MODES = ("mask", "redact", "hash")


def remediation_error(name, config):
    """Reason a builtin check's ``config.remediation`` is unusable, or None.

    A missing remediation is allowed (the gateway default applies). Custom
    check names keep their own factory contract and are not checked.
    """
    if name not in BUILTIN_CONFIG_NAMES or not isinstance(config, dict):
        return None
    if "remediation" not in config:
        return None
    value = config["remediation"]
    if isinstance(value, str) and value.lower() in REMEDIATION_MODES:
        return None
    return (
        f"Check '{name}': remediation must be one of: {', '.join(REMEDIATION_MODES)}."
    )


def empty_pattern_error(name, config):
    """Reason an input-validation deny pattern is empty, or None.

    An empty deny pattern matches every message. An empty require pattern
    requires nothing, so it stays accepted. For settings a request submits: a
    stored one does not block a save that leaves the check alone.
    """
    if canonical_check_name(name) != "input-validation" or not isinstance(config, dict):
        return None
    patterns = config.get("deny_patterns")
    if isinstance(patterns, list) and "" in patterns:
        return f"Check '{name}': deny_patterns must not contain an empty pattern"
    return None


def _parts_that_cannot_run(name, config):
    """(part, reason) for each rule and pattern of a check that the gateway cannot
    read. It passes over them, so the check is on and they stop nothing. ``part``
    holds what was written, so the same part is found again in another version."""
    if not isinstance(config, dict):
        return
    check = canonical_check_name(name)
    if check == "input-validation":
        for field in ("deny_patterns", "require_patterns"):
            patterns = config.get(field)
            if patterns is None:
                continue
            if not _string_array(patterns):
                yield (
                    (check, field, repr(patterns)),
                    f"Check '{name}': {field} must be an array of strings",
                )
                continue
            for index, pattern in enumerate(patterns):
                if reason := go_pattern_error(pattern):
                    yield (
                        (check, field, pattern),
                        f"Check '{name}': {field}[{index}] cannot run: {reason}",
                    )
        return
    # Imported here: that module imports this one.
    from agentcc.services.guardrail_env_refs import is_expression_check

    if is_expression_check(name, config) and (
        reason := expression_error(config["expression"])
    ):
        yield (
            (check, "expression", repr(config["expression"])),
            f"Check '{name}': its expression cannot run: {reason}",
        )


def _check_rows_error(entries, path, row_error):
    """First ``row_error`` reason in a checks map or a checks/rules list, or None."""
    if isinstance(entries, dict):
        rows = list(entries.items())
    elif isinstance(entries, list):
        rows = [(row.get("name"), row) for row in entries if isinstance(row, dict)]
    else:
        return None
    for name, row in rows:
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        config = row.get("config")
        if isinstance(config, list):
            try:
                config = dict(config)  # Rule projection accepts key/value pairs.
            except (TypeError, ValueError):
                continue
        if isinstance(name, str) and (reason := row_error(name, config)):
            return f"{path}: {reason}"
    return None


def guardrails_unrunnable_check_error(guardrails, path="guardrails", stored=None):
    """Reason a save of these guardrails is refused for a check that would never
    act, or None.

    A rule or pattern that ``stored``, the section or policy this one replaces,
    has already is let through: a client that sends every check back did not
    write it, and has to be able to save another change. Reads name it
    (``guardrails_unrunnable_checks``). Checks turned off are not looked at.
    """
    known: set[tuple[Any, ...]] = set()

    def remember(name, config):
        known.update(part for part, _ in _parts_that_cannot_run(name, config))

    guardrails_remediation_error(stored, path, remember)

    def row_error(name, config):
        parts = _parts_that_cannot_run(name, config)
        return empty_pattern_error(name, config) or next(
            (reason for part, reason in parts if part not in known), None
        )

    return guardrails_remediation_error(guardrails, path, row_error)


def guardrails_unrunnable_checks(guardrails):
    """What cannot run in the checks that are on, one reason for each rule or
    pattern. For reads: such a check was saved before saves refused it."""
    reasons: list[str] = []

    def collect(name, config):
        reasons.extend(reason for _, reason in _parts_that_cannot_run(name, config))

    guardrails_remediation_error(guardrails, "guardrails", collect)
    return reasons


def guardrails_remediation_error(
    guardrails, path="guardrails", row_error=remediation_error
):
    """First remediation reason in an org guardrails section, or None.

    Reads the same list or map the push would use (a non-empty ``checks``
    map or list, else ``rules``), then the checks of each inline key policy
    (``key_policies`` or ``keyPolicies``). Checks turned off are not checked.
    """
    if not isinstance(guardrails, dict):
        return None
    checks = guardrails.get("checks")
    if not (isinstance(checks, dict | list) and checks):
        rules = guardrails.get("rules")
        checks = rules if isinstance(rules, list) else None
    if reason := _check_rows_error(checks, path, row_error):
        return reason
    for section in ("key_policies", "keyPolicies"):
        policies = guardrails.get(section)
        if not isinstance(policies, list):
            continue
        for index, policy in enumerate(policies):
            if not isinstance(policy, dict):
                continue
            reason = _check_rows_error(
                policy.get("checks"), f"{path}.{section}[{index}]", row_error
            )
            if reason:
                return reason
    return None


def _finite_number(value):
    try:
        return (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
        )
    except OverflowError:
        return False


def _moderation_error(config, threshold):
    count = config.get("category_threshold", 3)
    if (
        not _finite_number(count)
        or not 0 < count < 2**63
        or count != int(count)
        or float(count) != count
        or float(count) >= 2**63
    ):
        return "category_threshold must be a positive representable integer below 2^63"
    weights = config.get("weights", {})
    if not isinstance(weights, dict):
        return "weights must be a JSON object"
    # The constructor ignores unknown weight names and uses weight 1 for <= 0.
    # Do not reinterpret zero as disabling a category or reject that legacy meaning.
    for name in MODERATION_COUNTS:
        if name in weights and not _finite_number(weights[name]):
            return "known category weights must be finite numbers"
    selected = set(config.get("categories") or MODERATION_COUNTS)
    total_weight = weighted_sum = maximum = 0.0
    for name, phrases in MODERATION_COUNTS.items():
        if name not in selected:
            continue
        weight = float(weights.get(name, 1))
        if weight <= 0:
            weight = 1.0
        score = min(1.0, phrases / count)
        total_weight += weight
        weighted_sum += score * weight
        maximum = max(maximum, score)
    if not math.isfinite(total_weight) or not math.isfinite(weighted_sum):
        return "category weights must have a finite aggregate"
    aggregate = weighted_sum / total_weight
    if maximum >= 0.9 and aggregate < maximum:
        aggregate = maximum
    # shouldTrigger uses strictly score > outer confidence threshold.
    if threshold is not None and not aggregate > threshold:
        return "category_threshold and weights cannot exceed the confidence threshold"
    return None


def builtin_config_error(name, config, threshold=None):
    """Return a value-free reason for supported builtin families, or None.

    Omitted config is supplied as {} by the caller; explicit nonobjects are not
    defaults. Empty selectors preserve constructor defaults. Empty language/topic
    settings impose no restriction (they do not enable protection).
    """
    name = BUILTIN_CONFIG_ALIASES.get(name, name)
    if name not in BUILTIN_CONFIG_NAMES or name == "keyword-blocklist":
        return None
    if not isinstance(config, dict):
        return "config must be a JSON object"
    if name in SELECTORS:
        field, catalog = SELECTORS[name]
        if field in config and (
            not _string_array(config[field])
            or any(item not in catalog for item in config[field])
        ):
            return f"{field} must be an array of supported detector names"
        if name == "content-moderation":
            return _moderation_error(config, threshold)
        if name == "prompt-injection" and "sensitivity" in config:
            sensitivity = config["sensitivity"]
            if not isinstance(sensitivity, str) or sensitivity.lower() not in (
                "high",
                "medium",
                "low",
            ):
                return "sensitivity must be high, medium or low (case-insensitive)"
    elif name == "language-detection":
        if "allowed_scripts" in config and not _string_array(config["allowed_scripts"]):
            return "allowed_scripts must be an array of strings"
    elif name == "topic-restriction":
        for field in ("allowed_topics", "forbidden_topics"):
            if field not in config:
                continue
            topics = config[field]
            if not isinstance(topics, list):
                return f"{field} must be an array of topic objects"
            for topic in topics:
                if not isinstance(topic, dict):
                    return f"{field} must contain only topic objects"
                if "name" in topic and not _text(topic["name"]):
                    return f"{field} topic name must be a string"
                keywords = topic.get("keywords")
                if not _string_array(keywords) or not keywords:
                    return f"{field} keywords must be a non-empty array of strings"
    elif name == "input-validation":
        for field in ("deny_patterns", "require_patterns"):
            if field not in config:
                continue
            patterns = config[field]
            if not _string_array(patterns):
                return f"{field} must be an array of strings"
            for pattern in patterns:
                if reason := go_pattern_error(pattern):
                    return f"{field}: {reason}; Go runtime validates remaining syntax"
        return _length_error(config)
    return None


_GUARDRAIL_ENCRYPTED_SENTINEL = "__encrypted__"
# The keys the policy serializer encrypts into its blob and a push injects.
_GUARDRAIL_SENSITIVE_KEYS = frozenset(
    {"api_key", "secret_key", "access_key", "password"}
)
# Every key the policy serializer encrypts into its blob and a push fills
# back (agentcc.services.outbound_settings.SENSITIVE_KEYS, kept equal by a
# test). A top-level placeholder under one of these is restored from the blob.
_GUARDRAIL_BLOB_KEYS = frozenset(
    {
        "api_key",
        "secret_key",
        "access_key",
        "password",
        "token",
        "client_id",
        "client_secret",
    }
)
_GUARDRAIL_SECRET_NAME_PARTS = (
    "secret",
    "password",
    "passwd",
    "apikey",
    "accesskey",
    "privatekey",
    "serviceaccount",
    "credential",
    "authorization",
    "authtoken",
    "accesstoken",
    "sessiontoken",
    "refreshtoken",
    "bearertoken",
)
_GUARDRAIL_SECRET_NAMES = frozenset({"token", "bearer", "auth", "key"})


def _is_guardrail_secret_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    if key in _GUARDRAIL_SENSITIVE_KEYS:
        return True
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    return compact in _GUARDRAIL_SECRET_NAMES or any(
        part in compact for part in _GUARDRAIL_SECRET_NAME_PARTS
    )


def _has_secret_value(key: object, value: object) -> bool:
    """Whether a read masks ``value`` stored under the secret-named ``key``.

    The blob keys use the save path's own test (any truthy value). Other
    secret-named keys mask text only, so flags and limits such as
    ``detect_secrets: true`` read as stored.
    """
    if value == _GUARDRAIL_ENCRYPTED_SENTINEL:
        return False
    if key in _GUARDRAIL_SENSITIVE_KEYS:
        return bool(value)
    return isinstance(value, str) and bool(value.strip())


def is_pairs_list_config(value: object) -> bool:
    """Whether ``value`` is a non-empty list holding any ``[key, value]`` pair."""
    if not isinstance(value, list) or not value:
        return False
    return any(
        isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str)
        for item in value
    )


def _collection_config_error(entries: object, path: str) -> str | None:
    if isinstance(entries, dict):
        items = ((f"{path}.{name}", entry) for name, entry in entries.items())
    elif isinstance(entries, list):
        items = ((f"{path}[{index}]", entry) for index, entry in enumerate(entries))
    else:
        return None
    for entry_path, entry in items:
        if not isinstance(entry, dict) or "config" not in entry:
            continue
        config = entry["config"]
        if config is not None and not isinstance(config, dict):
            return f"{entry_path}.config must be a JSON object."
    return None


def guardrail_check_config_error(
    guardrails: object, path: str = "guardrails"
) -> str | None:
    """Return an error if any check or rule config is not a JSON object.

    Inspects every collection in ``guardrails`` — ``checks`` (dict or list),
    ``rules`` (list, including when ``checks`` is also present), and inline
    ``key_policies`` / ``keyPolicies`` — so non-object configs such as
    ``[[key, value]]`` pairs lists cannot skip validation or encryption.
    """
    if isinstance(guardrails, list):
        return _collection_config_error(guardrails, path)
    if not isinstance(guardrails, dict):
        return None
    for section in ("checks", "rules"):
        entries = guardrails.get(section)
        if reason := _collection_config_error(entries, f"{path}.{section}"):
            return reason
    for field in ("key_policies", "keyPolicies"):
        policies = guardrails.get(field)
        if not isinstance(policies, list):
            continue
        for index, policy in enumerate(policies):
            if not isinstance(policy, dict):
                continue
            for section in ("checks", "rules"):
                entries = policy.get(section)
                if reason := _collection_config_error(
                    entries, f"{path}.{field}[{index}].{section}"
                ):
                    return reason
    return None


def _mask_check_config(config: Any) -> Any:
    """Mask secret-named text values at any depth of one check config.

    A save puts each masked value back from storage (see
    ``restore_guardrail_config_secrets``). Legacy ``[[key, value]]`` pairs
    lists are masked the same way; every save path refuses them.
    """
    from agentcc.services.org_config_secrets import (
        _is_headers_name,
        _is_url_field,
        mask_url,
    )

    if isinstance(config, dict):
        masked: dict[Any, Any] = {}
        for key, value in config.items():
            if _is_headers_name(key) and isinstance(value, dict):
                masked[key] = {
                    h_name: (
                        _GUARDRAIL_ENCRYPTED_SENTINEL
                        if _has_secret_value(h_name, h_val)
                        else h_val
                    )
                    for h_name, h_val in value.items()
                }
            elif isinstance(value, (dict, list)):
                masked[key] = _mask_check_config(value)
            elif _is_guardrail_secret_key(key) and _has_secret_value(key, value):
                masked[key] = _GUARDRAIL_ENCRYPTED_SENTINEL
            elif _is_url_field(key) and isinstance(value, str) and value:
                masked[key] = mask_url(value)
            else:
                masked[key] = value
        return masked
    if isinstance(config, list):
        masked_list: list[Any] = []
        for item in config:
            if (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and _is_guardrail_secret_key(item[0])
                and _has_secret_value(item[0], item[1])
            ):
                masked_list.append([item[0], _GUARDRAIL_ENCRYPTED_SENTINEL])
            elif (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and isinstance(item[0], str)
                and isinstance(item[1], (dict, list))
            ):
                masked_list.append([item[0], _mask_check_config(item[1])])
            elif isinstance(item, (dict, list)):
                masked_list.append(_mask_check_config(item))
            else:
                masked_list.append(item)
        return masked_list
    return config


def _mask_check_entry(entry: Any) -> Any:
    if not isinstance(entry, dict) or "config" not in entry:
        return entry
    return {**entry, "config": _mask_check_config(entry["config"])}


def _mask_check_collection(entries: Any) -> Any:
    if isinstance(entries, dict):
        return {name: _mask_check_entry(entry) for name, entry in entries.items()}
    if isinstance(entries, list):
        return [_mask_check_entry(entry) for entry in entries]
    return entries


def mask_policy_check_secrets(checks: Any) -> Any:
    """Return a copy of policy ``checks`` with plaintext secret config values masked."""
    return _mask_check_collection(copy.deepcopy(checks))


def mask_guardrail_config_secrets(guardrails: Any) -> Any:
    """Return a copy of ``guardrails`` with plaintext secret values masked.

    Masks sensitive values in both object configs and legacy ``[[key, value]]``
    pairs lists across ``checks``, ``rules`` (including unselected siblings),
    and inline ``key_policies`` / ``keyPolicies``.
    """
    if not isinstance(guardrails, dict):
        return guardrails
    masked = copy.deepcopy(guardrails)
    from agentcc.services.org_config_secrets import mask_guardrail_secrets

    for section in ("checks", "rules"):
        if section in masked:
            masked[section] = _mask_check_collection(masked[section])
    for field in ("key_policies", "keyPolicies"):
        policies = masked.get(field)
        if not isinstance(policies, list):
            continue
        for policy in policies:
            if not isinstance(policy, dict):
                continue
            for section in ("checks", "rules"):
                if section in policy:
                    policy[section] = _mask_check_collection(policy[section])
    return mask_guardrail_secrets(masked)


class GuardrailSecretNotKept(ValueError):
    """A save sent the read placeholder for a guardrail secret with nothing
    stored to keep. Worded from field paths only, never a value."""

    def __init__(self, paths: list[str]):
        super().__init__(
            f"{paths[0]} is the saved-secret placeholder, but no saved value "
            "exists to keep. Enter the secret again."
        )


def _entries(entries: Any) -> list[tuple[Any, Any]]:
    """``(name, entry)`` for each check of a map or a list collection."""
    if isinstance(entries, dict):
        return list(entries.items())
    if isinstance(entries, list):
        return [
            (entry.get("name") if isinstance(entry, dict) else None, entry)
            for entry in entries
        ]
    return []


def _restore_config(
    config: Any,
    stored: Any,
    path: str,
    unresolved: list[str],
    *,
    blob_restores: bool,
    top: bool = True,
) -> None:
    """Put stored values back where ``config`` holds a read placeholder.

    Walks the same keys and depth a read masks. A placeholder with nothing
    stored is reported, except a top-level blob key the policy blob or a push
    restores (``blob_restores``).
    """
    if isinstance(config, dict):
        saved = stored if isinstance(stored, dict) else {}
        for key, value in config.items():
            child = f"{path}.{key}"
            from agentcc.services.org_config_secrets import _is_headers_name

            if _is_headers_name(key) and isinstance(value, dict):
                saved_headers = saved.get(key)
                saved_headers = saved_headers if isinstance(saved_headers, dict) else {}
                for h_name, h_val in list(value.items()):
                    if h_val != _GUARDRAIL_ENCRYPTED_SENTINEL:
                        continue
                    stored_h = saved_headers.get(h_name)
                    if _has_secret_value(h_name, stored_h):
                        value[h_name] = stored_h
                    else:
                        unresolved.append(f"{child}.{h_name}")
                continue
            if isinstance(value, (dict, list)):
                _restore_config(
                    value,
                    saved.get(key),
                    child,
                    unresolved,
                    blob_restores=blob_restores,
                    top=False,
                )
                continue
            from agentcc.services.org_config_secrets import (
                _is_headers_name,
                _is_url_field,
                mask_url,
            )

            if _is_url_field(key) and isinstance(value, str):
                stored_url = saved.get(key)
                if (
                    isinstance(stored_url, str)
                    and stored_url
                    and value == mask_url(stored_url)
                ):
                    config[key] = stored_url
                continue
            if value != _GUARDRAIL_ENCRYPTED_SENTINEL or not (
                _is_guardrail_secret_key(key)
            ):
                continue
            stored_value = saved.get(key)
            if _has_secret_value(key, stored_value):
                config[key] = stored_value
            elif not (
                top
                and key in _GUARDRAIL_BLOB_KEYS
                and (blob_restores or stored_value == _GUARDRAIL_ENCRYPTED_SENTINEL)
            ):
                unresolved.append(child)
    elif isinstance(config, list):
        saved_list = stored if isinstance(stored, list) else []
        for index, item in enumerate(config):
            if isinstance(item, (dict, list)) and not (
                isinstance(item, list) and len(item) == 2 and isinstance(item[0], str)
            ):
                _restore_config(
                    item,
                    saved_list[index] if index < len(saved_list) else None,
                    f"{path}[{index}]",
                    unresolved,
                    blob_restores=blob_restores,
                    top=False,
                )


def _restore_check_collection(
    entries: Any,
    stored: Any,
    path: str,
    unresolved: list[str],
    *,
    routed: bool = False,
) -> None:
    stored_by_name: dict[Any, Any] = {}
    for name, entry in _entries(stored):
        if name is not None:
            stored_by_name.setdefault(name, entry)
    for index, (name, entry) in enumerate(_entries(entries)):
        if not isinstance(entry, dict) or not isinstance(entry.get("config"), dict):
            continue
        saved = stored_by_name.get(name) if name is not None else None
        saved_cfg = saved.get("config") if isinstance(saved, dict) else None
        label = name if isinstance(entries, dict) else index
        _restore_config(
            entry["config"],
            saved_cfg,
            f"{path}.{label}.config",
            unresolved,
            blob_restores=routed or bool(entry.get("_policy")),
        )


def restore_policy_check_secrets(checks: Any, stored_checks: Any) -> Any:
    """Put stored plaintext secrets back where ``checks`` sends the placeholder.

    Changes ``checks`` in place. A top-level blob key's placeholder is left
    for the encrypted blob to restore.
    """
    _restore_check_collection(checks, stored_checks, "checks", [], routed=True)
    return checks


def restore_guardrail_config_secrets(
    guardrails: Any, stored: Any, *, routed_section: str | None = None
) -> list[str]:
    """Put stored secrets back where ``guardrails`` sends the read placeholder.

    Covers every section a read masks: ``checks``, ``rules`` and inline
    ``key_policies`` / ``keyPolicies`` (matched by policy id, else position).
    Changes ``guardrails`` in place and returns the paths of placeholders with
    nothing to restore from. ``routed_section`` names the section a save sends
    through the policy serializer, whose encrypted blob restores top-level
    blob keys, so those placeholders there are not reported.
    """
    unresolved: list[str] = []
    if not isinstance(guardrails, dict):
        return unresolved
    stored = stored if isinstance(stored, dict) else {}
    for section in ("checks", "rules"):
        _restore_check_collection(
            guardrails.get(section),
            stored.get(section),
            f"guardrails.{section}",
            unresolved,
            routed=section == routed_section,
        )
    for field in ("key_policies", "keyPolicies"):
        policies = guardrails.get(field)
        if not isinstance(policies, list):
            continue
        saved = stored.get(field)
        if not isinstance(saved, list):
            alt_field = "keyPolicies" if field == "key_policies" else "key_policies"
            saved = stored.get(alt_field)
        saved = saved if isinstance(saved, list) else []
        saved_by_id = {
            policy["id"]: policy
            for policy in saved
            if isinstance(policy, dict) and isinstance(policy.get("id"), str)
        }
        for index, policy in enumerate(policies):
            if not isinstance(policy, dict):
                continue
            policy_id = policy.get("id")
            match = (
                saved_by_id.get(policy_id)
                if isinstance(policy_id, str)
                else (saved[index] if index < len(saved) else None)
            )
            match = match if isinstance(match, dict) else {}
            for section in ("checks", "rules"):
                _restore_check_collection(
                    policy.get(section),
                    match.get(section),
                    f"guardrails.{field}[{index}].{section}",
                    unresolved,
                )
    return unresolved
