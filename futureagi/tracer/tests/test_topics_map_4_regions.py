"""Regions of "What the AI did" groups: ``map_lobes.regions_for`` (map-4, C4).

Each cluster carries 100 units, so outcome counts read as shares."""

from __future__ import annotations

import pytest

from tracer.services.topics.map_lobes import REGIONS, regions_for

pytestmark = pytest.mark.unit


def behaviour(
    cid,
    *,
    resolved=0,
    partial=0,
    escalated=0,
    unresolved=0,
    unclear=0,
    kind="behaviour",
    **private,
):
    return {
        "id": cid,
        "kind": kind,
        "size": 100,
        "outcome_mix": {
            "resolved": resolved,
            "partial": partial,
            "escalated": escalated,
            "unresolved": unresolved,
            "unclear": unclear,
        },
        **private,
    }


@pytest.mark.parametrize(
    ("cluster", "region"),
    [
        (behaviour("a", resolved=70, unclear=30, _silent_share=0.3), "failed_quietly"),
        (
            behaviour(
                "b", resolved=60, unresolved=30, escalated=10, _failure_share=0.3
            ),
            "failed_quietly",
        ),
        (behaviour("c", resolved=60, escalated=40), "hand_over"),
        (
            behaviour("d", resolved=90, unclear=10, _signals={"asked_human": 0.4}),
            "hand_over",
        ),
        (behaviour("e", resolved=90, unclear=10, _signals={"reasked": 0.3}), "loops"),
        (
            behaviour("f", resolved=90, unclear=10, _signals={"corrected": 0.35}),
            "loops",
        ),
        (
            behaviour("g", resolved=90, unclear=10, _signals={"left_mid": 0.3}),
            "dead_ends",
        ),
        (behaviour("h", resolved=90, unclear=10, _no_tool_share=0.3), "dead_ends"),
        (behaviour("i", resolved=50, unresolved=50), "dead_ends"),
        (behaviour("j", resolved=50, partial=30, unclear=20), "worked"),
    ],
)
def test_each_rule_fires(cluster, region):
    assert regions_for([cluster]) == {cluster["id"]: region}


def test_the_first_matching_rule_wins():
    # Silent failures (rule 1) beat escalation (rule 2).
    quiet = behaviour("q", resolved=50, escalated=50, _silent_share=0.4)
    # Escalation (rule 2) beats re-asking (rule 3).
    handed = behaviour("h", resolved=60, escalated=40, _signals={"reasked": 0.9})
    # Re-asking (rule 3) beats leaving midway (rule 4).
    looped = behaviour("l", resolved=100, _signals={"reasked": 0.3, "left_mid": 0.9})

    assert regions_for([quiet, handed, looped]) == {
        "q": "failed_quietly",
        "h": "hand_over",
        "l": "loops",
    }


def test_failure_needs_unresolved_and_little_escalation_to_be_quiet():
    # Half its units fail, but only 10% end unresolved: not quiet, and not
    # enough for any other rule; 60% resolved with 30% bad is not "worked".
    loud = behaviour(
        "x", resolved=60, unresolved=10, escalated=20, unclear=10, _failure_share=0.5
    )

    assert regions_for([loud]) == {}


def test_missing_private_keys_count_as_zero():
    plain = behaviour("p", resolved=80, unclear=20)

    assert regions_for([plain]) == {"p": "worked"}


def test_other_and_groups_matching_nothing_are_left_out():
    other = behaviour("other", unresolved=100, kind="other")
    middling = behaviour("m", resolved=40, partial=20, unresolved=20, unclear=20)

    assert regions_for([other, middling]) == {}
    assert regions_for([]) == {}


def test_only_the_region_enum_comes_back():
    clusters = [
        behaviour("a", resolved=70, unclear=30, _silent_share=0.5),
        behaviour("b", resolved=60, escalated=40),
        behaviour("c", resolved=90, unclear=10, _signals={"reasked": 0.5}),
        behaviour("d", resolved=50, unresolved=50),
        behaviour("e", resolved=100),
    ]

    values = set(regions_for(clusters).values())

    assert values == set(REGIONS)
    assert values <= {"worked", "failed_quietly", "loops", "dead_ends", "hand_over"}
