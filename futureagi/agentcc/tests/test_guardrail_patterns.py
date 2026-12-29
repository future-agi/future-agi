"""Patterns that the gateway cannot compile, by the cases that Go's own test reads too."""

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.guardrail_patterns import (
    REFUSED_CLASSES,
    UNICODE_CLASSES,
    pattern_mistake,
)
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _transform_guardrails
from agentcc.services.guardrail_mistakes import guardrail_notes, new_check_error

CASES = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "agentcc-gateway/internal/guardrails/expression/testdata/go_patterns.json"
    ).read_text(encoding="utf-8")
)


def test_the_app_knows_the_class_names_that_the_gateway_test_checks():
    assert set(CASES["classes"]) == UNICODE_CLASSES
    assert set(CASES["refused_classes"]) == REFUSED_CLASSES < UNICODE_CLASSES


@pytest.mark.parametrize("pattern", CASES["compiles"])
def test_a_pattern_that_compiles_has_no_mistake(pattern):
    assert pattern_mistake(pattern) is None


@pytest.mark.parametrize("case", CASES["refused"], ids=lambda case: case["pattern"])
def test_a_pattern_that_does_not_compile_says_why(case):
    assert pattern_mistake(case["pattern"]) == case["says"]


GOOD, REPEATS = "night", r"(?:\w{1,100}\s){50}"
FAILS_CALLS = "fails every tool call that it validates"


@pytest.mark.parametrize("bad", [r"\p{Khitan_Small_Script}", REPEATS])
@pytest.mark.parametrize(
    ("name", "config", "note", "refused", "on_a_key"),
    [
        # A blocklist alone with it never acts, and in a policy on a key does not run.
        ("keyword-blocklist", {"patterns": []}, "never matches", True, True),
        ("keyword-blocklist", {"patterns": [GOOD]}, "the rest works", False, True),
        (
            "keyword-blocklist",
            {"words": ["noon"], "patterns": []},
            "the rest works",
            False,
            True,
        ),
        # The check of tool calls runs and fails them, also with a good one beside it.
        ("mcp-security", {"custom_patterns": []}, FAILS_CALLS, False, False),
        (
            "tools",
            {"provider": "mcp_security", "custom_patterns": [GOOD]},
            FAILS_CALLS,
            False,
            False,
        ),
    ],
)
def test_the_other_checks_with_patterns_are_judged_as_well(
    name, config, note, refused, on_a_key, bad
):
    field = "patterns" if "patterns" in config else "custom_patterns"
    config = {**config, field: [*config[field], bad]}
    section = {"checks": [{"name": name, "enabled": True, "config": config}]}
    (says,) = guardrail_notes(section)
    assert note in says and f"{field}[{len(config[field]) - 1}] cannot run" in says
    assert bool(new_check_error(section, None)) is refused
    assert bool(new_check_error(section, None, on_a_key=True)) is on_a_key
    fine = {**config, field: [GOOD, ""]}
    section["checks"][0]["config"] = fine
    assert not guardrail_notes(section) and not guardrail_notes(section, on_a_key=True)


def test_the_tool_guards_patterns_may_be_one_text():
    config = {"custom_patterns": r"night, \p{Tai_Le},"}
    section = {"checks": [{"name": "mcp-security", "enabled": True, "config": config}]}
    (says,) = guardrail_notes(section)
    assert says.startswith(
        "Check 'mcp-security' fails every tool call that it validates: "
        "custom_patterns[1] cannot run: pattern names the script Tai_Le"
    )
    assert guardrail_notes(section, on_a_key=True) == [says]


@pytest.mark.parametrize("part", ["(", "[a", "a{2}", r"\p{Greek}", "[[:alpha:]]", "x|"])
def test_a_long_pattern_is_read_at_once(part):
    started = time.perf_counter()
    pattern_mistake(part * (10_000 // len(part)))
    assert time.perf_counter() - started < 1


BAD = {"enabled": True, "config": {"expression": "request.model contains"}}
FINE = {"enabled": True, "config": {"expression": 'request.user == "x"'}}


@pytest.mark.parametrize(
    ("section", "named"),
    [
        ({"rules": [{"name": "cap", **BAD}]}, True),
        # A push sends only the map, so the rules beside it do not run.
        ({"rules": [{"name": "cap", **BAD}], "checks": {"fine": FINE}}, False),
        ({"rules": [{"name": "cap", **BAD}], "checks": {}}, True),
        # Beside a list it sends the rules of another name as well.
        ({"rules": [{"name": "cap", **BAD}], "checks": [{"name": "a", **FINE}]}, True),
        (
            {"rules": [{"name": "cap", **BAD}], "checks": [{"name": "cap", **FINE}]},
            False,
        ),
        ({"rules": [{"name": "cap", **BAD, "enabled": None}]}, False),
        ({"rules": [{"name": "cap", "config": BAD["config"]}]}, True),
        ({"checks": {"cap": {**BAD, "enabled": None}}}, False),
        # The gateway's contract reads these as off, and "true" as on.
        ({"rules": [{"name": "cap", **BAD, "enabled": "false"}]}, False),
        ({"checks": {"cap": {**BAD, "enabled": 0}}}, False),
        ({"checks": {"cap": {**BAD, "enabled": "true"}}}, True),
    ],
)
def test_only_a_check_that_the_gateway_runs_is_named(section, named):
    assert bool(guardrail_notes(section)) is named


INLINE = [
    {
        "id": "p",
        "key_ids": ["k"],
        "checks": {
            "input-validation": {
                "enabled": True,
                "config": {"deny_patterns": ["night", r"\p{Script=Greek}"]},
            }
        },
    }
]


@pytest.mark.parametrize(
    ("beside", "runs"),
    [
        ({}, True),
        ({"checks": {}}, True),
        ({"checks": {"fine": FINE}}, True),
        ({"checks": {"fine": FINE}, "rules": [{"name": "a", **FINE}]}, True),
        ({"rules": [{"name": "a", **FINE}]}, False),
        ({"rules": []}, False),
        ({"checks": [{"name": "a", **FINE}]}, False),
    ],
)
def test_a_policy_on_a_key_in_the_settings_is_judged_when_it_is_pushed(beside, runs):
    section = {**beside, "key_policies": INLINE}
    assert ("key_policies" in _transform_guardrails(section)) is runs
    assert bool(guardrail_notes(section)) is runs
    assert bool(new_check_error(section, None)) is runs


def _policy(organization, scope, pattern, **more):
    config = {"deny_patterns": ["night", pattern]}
    checks = [{"name": "input-validation", "enabled": True, "config": config}]
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization, name=pattern, scope=scope, checks=checks, **more
    )


@pytest.mark.django_db
def test_the_organizations_own_policy_on_a_key_takes_the_place_of_one_in_the_settings(
    user,
):
    organization, section = user.organization, {"key_policies": INLINE}
    built = "agentcc.services.guardrail_mistakes._build_key_policies"
    with patch(built, return_value=[]):
        assert guardrail_notes(section, org_id=organization.id)
        assert "cannot run in a policy" in new_check_error(section, organization)
    with patch(built, return_value=[{"id": "own"}]):
        assert not guardrail_notes(section, org_id=organization.id)
        assert new_check_error(section, organization) is None


@pytest.mark.django_db
def test_on_a_key_only_what_a_policy_on_a_key_has_counts_as_stored(user):
    """Elsewhere the rest of the check works. There the same pattern stops every call."""
    organization = user.organization
    elsewhere, there, inline = r"\p{A=B}", r"\p{C=D}", r"\p{E=F}"
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails={
            "rules": [
                {"name": "input-validation", "config": {"deny_patterns": [elsewhere]}}
            ],
            "key_policies": [
                {
                    "checks": {
                        "input-validation": {"config": {"deny_patterns": [inline]}}
                    }
                }
            ],
        },
    )
    _policy(organization, AgentccGuardrailPolicy.SCOPE_KEY, there, is_active=False)

    def error(pattern, on_a_key):
        config = {"deny_patterns": [pattern]}
        section = {"checks": [{"name": "input-validation", "config": config}]}
        return new_check_error(section, organization, "checks", on_a_key=on_a_key)

    assert "cannot run in a policy on a key" in error(elsewhere, True)
    for pattern, on_a_key in ((there, True), (inline, True), (elsewhere, False)):
        assert error(pattern, on_a_key) is None
    assert "would never match" in error(r"\p{G=H}", False)


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["input-validation", "keyword-blocklist"])
def test_what_the_policy_itself_has_counts_as_stored(user, name):
    """Also while it is not on a key: it goes back there with its checks."""
    field = "patterns" if name == "keyword-blocklist" else "deny_patterns"
    checks = [{"name": name, "enabled": True, "config": {field: [r"\p{Tai_Le}"]}}]
    section = {"checks": checks}
    new = new_check_error(section, user.organization, on_a_key=True)
    assert "cannot run in a policy on a key" in new
    kept = new_check_error(section, user.organization, on_a_key=True, was=checks)
    assert kept is None
