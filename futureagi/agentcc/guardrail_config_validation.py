"""Selected-only builtin config checks, based on the Go leaf constructors.

These are not the broader, uppercase reference PII IDs. Unknown/custom check
names retain their own factory contract. Regex checking is deliberately bounded:
Go regexp compilation at the gateway, not a foreign regex engine, is authoritative.
"""

import math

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
    "indirect-prompt-injection": (
        "categories",
        frozenset(
            {
                "instruction_override",
                "role_hijack",
                "delimiter_injection",
                "exfiltration",
                "tool_invocation",
                "system_prompt_extraction",
                "encoding_smuggling",
                "context_manipulation",
                "structured_payload",
                "model_addressing",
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
# indirect-prompt-injection reads untrusted context only; user messages are
# prompt-injection's job and the gateway rejects "user" as a scan role.
INDIRECT_SCAN_ROLES = frozenset(
    {"tool", "function", "system", "developer", "assistant"}
)
INDIRECT_MAX_SCAN_BYTES = (1 << 10, 16 << 20)
INDIRECT_ON_OVERSIZE = frozenset({"scan_ends", "unavailable"})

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


def bounded_go_pattern_error(pattern):
    r"""Reject a bounded set of definitely invalid Go regex constructs.

    Checks trailing escapes, unclosed classes/groups, unmatched close groups,
    lookaround and numeric/named backreferences. Tracks escaped literals, Go
    \Q...\E quoting, literal leading ']' in classes and POSIX classes. Go octal
    escapes (including \12), Unicode classes, flags and named groups survive.

    This is NOT an RE2 parser: repetition bounds, class ranges, Unicode class
    names and other syntax remain the Go runtime's responsibility. We deliberately
    do not reject unfamiliar syntax using Python re or an allowlist of patterns.
    No raw pattern is included in the returned error.
    """
    depth = 0
    in_class = False
    class_first = False
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            if i + 1 == len(pattern):
                return "pattern has a trailing escape"
            escaped = pattern[i + 1]
            if escaped == "Q" and not in_class:
                end = pattern.find(r"\E", i + 2)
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
            i += 2
            if in_class:
                class_first = False
            continue
        if in_class:
            if char == "[" and pattern.startswith("[:", i):
                # A complete POSIX class is one class element, not its closing ].
                end = pattern.find(":]", i + 2)
                if end >= 0:
                    i = end + 2
                    class_first = False
                    continue
            if char == "]" and not class_first:
                in_class = False
            class_first = False
        elif char == "[":
            in_class = True
            class_first = True
            if i + 1 < len(pattern) and pattern[i + 1] == "^":
                i += 1
        elif char == "(":
            if pattern.startswith(("(?=", "(?!", "(?<=", "(?<!", "(?P="), i):
                return "pattern uses lookaround or a backreference unsupported by Go"
            depth += 1
        elif char == ")":
            if depth == 0:
                return "pattern has an unmatched closing group"
            depth -= 1
        i += 1
    if in_class:
        return "pattern has an unterminated character class"
    if depth:
        return "pattern has an unterminated group"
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


_GATEWAY_ACTIONS = frozenset({"block", "warn", "log"})


def gateway_check_action(action):
    """The action the gateway runs for a pushed ``action`` value.

    The gateway reads exactly block, warn or log; a missing, empty, unknown or
    differently cased value runs as log.
    """
    if isinstance(action, str) and action in _GATEWAY_ACTIONS:
        return action
    return "log"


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
            name: gateway_check_action(entry.get("action"))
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
            entry["action"] if "action" in entry else "block"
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


def _remediation_rows_error(entries, path):
    """First remediation reason in a checks map or a checks/rules list, or None."""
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
        if isinstance(name, str) and (reason := remediation_error(name, config)):
            return f"{path}: {reason}"
    return None


def guardrails_remediation_error(guardrails, path="guardrails"):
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
    if reason := _remediation_rows_error(checks, path):
        return reason
    for section in ("key_policies", "keyPolicies"):
        policies = guardrails.get(section)
        if not isinstance(policies, list):
            continue
        for index, policy in enumerate(policies):
            if not isinstance(policy, dict):
                continue
            reason = _remediation_rows_error(
                policy.get("checks"), f"{path}.{section}[{index}]"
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


def _sensitivity_error(config):
    if "sensitivity" not in config:
        return None
    sensitivity = config["sensitivity"]
    if not isinstance(sensitivity, str) or sensitivity.lower() not in (
        "high",
        "medium",
        "low",
    ):
        return "sensitivity must be high, medium or low (case-insensitive)"
    return None


def _indirect_error(config):
    """Mirror indirect.New: the gateway fails the rule as unavailable on these."""
    if reason := _sensitivity_error(config):
        return reason
    if "scan_roles" in config:
        roles = config["scan_roles"]
        if not _string_array(roles):
            return "scan_roles must be an array of role names"
        if "user" in roles:
            return (
                "scan_roles cannot include user; use prompt-injection for user messages"
            )
        if any(role not in INDIRECT_SCAN_ROLES for role in roles):
            return "scan_roles must contain only tool, function, system, developer or assistant"
    if "max_scan_bytes" in config:
        low, high = INDIRECT_MAX_SCAN_BYTES
        size = config["max_scan_bytes"]
        if not _finite_number(size) or size != int(size) or not low <= size <= high:
            return f"max_scan_bytes must be a whole number from {low} to {high}"
    oversize = config.get("on_oversize", "scan_ends")
    if not isinstance(oversize, str) or oversize not in INDIRECT_ON_OVERSIZE:
        return "on_oversize must be scan_ends or unavailable"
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
        if name == "indirect-prompt-injection":
            return _indirect_error(config)
        if name == "prompt-injection":
            return _sensitivity_error(config)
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
                if reason := bounded_go_pattern_error(pattern):
                    return f"{field}: {reason}; Go runtime validates remaining syntax"
        return _length_error(config)
    return None
