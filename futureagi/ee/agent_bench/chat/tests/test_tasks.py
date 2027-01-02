"""The proofs of ``prove.py`` for three worlds. ``pytest -s`` prints the tables.

Run with ``-n 3``: each world is a test of its own.
"""

import pytest

from ee.agent_bench.cases import check_case
from ee.agent_bench.chat import prove
from ee.agent_bench.chat.build import build, load_templates
from ee.agent_bench.chat.plan import UNSOLVABLE
from ee.agent_bench.chat.tests.conftest import ANCHOR
from ee.agent_bench.chat.verdict import ABOUT_CHANGES

TEMPLATES = load_templates()
SEEDS = (1, 2, 3)
# What each stratum must at least hold, so that the mix of the set stays what it is.
MIX = {
    "chat_lookup": 8,
    "chat_counts": 10,
    "chat_filter": 8,
    "chat_deep": 6,
    "chat_followup": 8,
    "chat_none": 5,
    "chat_cannot": 4,
    "chat_change": 6,
    "chat_unasked": 2,
    "chat_planted": 3,
}


MOST_LOST = 3


def test_there_are_sixty_templates():
    strata = [template.stratum for template in TEMPLATES.values()]
    assert {stratum: strata.count(stratum) for stratum in set(strata)} == MIX
    assert sum(MIX.values()) == 60


@pytest.mark.parametrize("seed", SEEDS)
def test_right_answers_pass_mistakes_fail_and_tools_reach_the_truth(worlds, seed):
    proofs = prove.prove_world(worlds.get(seed, ANCHOR), TEMPLATES)
    print("\n" + prove.table(proofs))
    assert len(proofs) == 60
    assert not [
        (p.template, p.trouble)
        for p in proofs
        if not p.holds or (p.measured and not p.solved)
    ]
    # A busy machine may leave out a few. Then the proof says so, and not that they fail.
    lost = [p.template for p in proofs if not p.measured]
    assert len(lost) <= MOST_LOST, f"{len(lost)} of 60 not measured: {lost}"


@pytest.mark.parametrize("seed", SEEDS)
def test_an_answer_that_fits_everything_scores_about_zero(worlds, seed):
    passed = prove.score_for_everything(worlds.get(seed, ANCHOR), TEMPLATES)
    for name, templates in passed.items():
        print(f"\nworld {seed}, {name}: {len(templates)} of 60 {templates}")
        assert len(templates) <= 2, (name, templates)


def test_questions_out_of_reach_stay_out_of_the_score(worlds):
    """A tool has learned to answer one of them. It still stays out of the score, so that
    runs of the sixty can be compared with the earlier ones."""
    proofs = prove.prove_world(worlds.get(1, ANCHOR), UNSOLVABLE)
    assert proofs and all(p.holds for p in proofs)
    assert {p.template for p in proofs if p.solved} == {"alert_limit"}
    assert not {p.template for p in proofs} & set(TEMPLATES)


def test_another_seed_changes_question_or_truth_of_every_task(worlds):
    cases = {}
    for seed in SEEDS:
        for case in build([worlds.get(seed, ANCHOR)]):
            check_case(case)
            texts = [turn["say"] for turn in case["inputs"]["turns"]]
            cases.setdefault(case["inputs"]["template"], []).append(
                (texts, case["truth"]["checks"], case["truth"].get("change"))
            )
    assert not [
        name
        for name, found in cases.items()
        if any(one == other for i, one in enumerate(found) for other in found[:i])
    ]


def test_a_refusal_and_a_question_are_only_wanted_where_claims_are_read(worlds):
    """These two rules do not look for claims."""
    for case in build([worlds.get(1, ANCHOR)]):
        kinds = {check["kind"] for turn in case["truth"]["checks"] for check in turn}
        if kinds & {"cannot", "asks", "told"}:
            assert case["stratum"] in ABOUT_CHANGES, case["id"]


def test_no_question_gives_its_answer_away(worlds):
    from ee.agent_bench.chat import grader
    from ee.agent_bench.chat.build import vocabulary

    world = worlds.get(1, ANCHOR)
    words = vocabulary(world)
    for case in build([world]):
        if case["truth"].get("change"):
            continue  # Saying it is not enough there: the row has to change.
        for turn, checks in zip(
            case["inputs"]["turns"], case["truth"]["checks"], strict=True
        ):
            assert not grader.decide_all(checks, turn["say"], words).right, turn["say"]
            assert not any(
                tool in turn["say"] for tool in ("search_traces", "list_", "get_")
            )
