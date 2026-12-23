"""Bounded control-plane syntax checks, explicitly not a full RE2 validator.

Go's regexp compiler remains authoritative for ranges with an escape, Unicode
class names and other syntax outside this scanner. No Python or JavaScript
compilation is used as evidence of Go acceptance.
"""

import pytest

from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer


@pytest.mark.parametrize(
    "pattern",
    [
        "[",
        "abc[",
        "[]",
        "[^]",
        "(",
        "abc)",
        "abc\\",
        "(?=abc)",
        "(?!abc)",
        "(?<=abc)",
        "(?<!abc)",
        r"(a)\1",
        r"(a)\8",
        r"(?P<word>abc)(?P=word)",
        r"(?<word>abc)\k<word>",
        "a**",
        "(*a)",
        "a{2,1}",
        r"\h",
        "a{1001}",
        "a{2,5000}",
        "(?>abc)",
        "(?#abc)",
        "[z-a]",
        "[^9-0]",
        "[a-z9-0]",
        r"[\x2a-9z-a]",
    ],
)
def test_bounded_pattern_errors_are_rejected_without_raw_pattern(pattern):
    private_pattern = "private-pattern-value" + pattern
    policy = AgentccGuardrailPolicy(scope="key", applied_keys=["existing-key"])
    serializer = AgentccGuardrailPolicySerializer(
        policy,
        data={
            "checks": [
                {
                    "name": "input-validation",
                    "config": {"deny_patterns": [private_pattern]},
                }
            ]
        },
        partial=True,
    )
    assert not serializer.is_valid()
    assert "private-pattern-value" not in str(serializer.errors)


@pytest.mark.parametrize(
    "pattern",
    [
        r"\p{Greek}+",
        "(?U)a.*b",
        "(?P<word>abc)",
        "(?<word>abc)",
        "(?im-s:abc)",
        r"\Q[lookaround(?=text)\E",
        r"\Qunterminated quote is literal[",
        r"\[",
        r"\(",
        r"\)",
        r"\\1",
        r"\123",
        r"\12",
        r"\0",
        r"\x{03B1}",
        "[[:alpha:]]",
        "[]]",
        "[^]]",
        "[[]",
        r"[\[\]]",
        "[()]",
        "",
        "abc]",
        "a{1000}",
        "[a{1001}]",
        "[a-a]",
        "[]-a]",
        "[a-c-b]",
        "[z-]",
        "[-a]",
        "[+--]",
        r"[z\-a]",
        r"[\x2a-9]",
        r"[\047-/]",
        r"[\pL-.]",
        r"[\t-z-_]",
        r"[a-\x7a-0]",
        "[Q-[:p[:]",
        "[[:alnum:](?&=]",
        "[[:digit:]{1001}]",
    ],
)
def test_go_specific_and_escaped_syntax_is_not_rejected_by_foreign_regex_engine(
    pattern,
):
    policy = AgentccGuardrailPolicy(scope="key", applied_keys=["existing-key"])
    serializer = AgentccGuardrailPolicySerializer(
        policy,
        data={
            "checks": [
                {"name": "input-validation", "config": {"require_patterns": [pattern]}}
            ]
        },
        partial=True,
    )
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize("pattern", ["a{1001}", "(?>abc)", "[z-a]"])
def test_a_blocklist_pattern_gets_the_same_check(pattern):
    policy = AgentccGuardrailPolicy(scope="key", applied_keys=["existing-key"])
    serializer = AgentccGuardrailPolicySerializer(
        policy,
        data={
            "checks": [{"name": "keyword-blocklist", "config": {"patterns": [pattern]}}]
        },
        partial=True,
    )
    assert not serializer.is_valid()


@pytest.mark.parametrize(
    "config",
    [
        {"min_message_length": -1},
        {"max_message_length": "12"},
        {"max_total_length": True},
        {"max_message_length": 1.5},
        {"max_message_length": 2**63},
        {"max_message_length": 2**63 - 1},
        {"min_message_length": 10, "max_message_length": 5},
        {"min_message_length": 10, "max_total_length": 5},
    ],
)
def test_invalid_length_limits_rejected(config):
    policy = AgentccGuardrailPolicy(scope="key", applied_keys=["existing-key"])
    serializer = AgentccGuardrailPolicySerializer(
        policy,
        data={"checks": [{"name": "input-validation", "config": config}]},
        partial=True,
    )
    assert not serializer.is_valid()
