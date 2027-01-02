"""The arithmetic, the rule and the report, each against a value found another way."""

import itertools
import json
import random
from dataclasses import replace

import numpy
import pytest
import scipy.stats

from ee.agent_bench import rule, stats
from ee.agent_bench.cases import (
    BadCase,
    answer_label,
    append_line,
    is_right,
    load_cases,
    load_results,
    mend_end,
    shared_sources,
)
from ee.agent_bench.report import BadResults, build_report, main, render
from ee.agent_bench.tests.made_up import (
    again,
    at_the_limits,
    case,
    judged_set,
    look,
    result,
    spend,
    turn,
)

# ── Arithmetic ──


@pytest.mark.parametrize(
    ("only_old", "only_new"), [(0, 0), (0, 5), (3, 9), (10, 10), (41, 79), (200, 140)]
)
def test_mcnemar_is_the_exact_binomial_test(only_old, only_new):
    n = only_old + only_new
    expected = scipy.stats.binomtest(only_new, n, 0.5).pvalue if n else 1.0
    assert stats.mcnemar_exact(only_old, only_new) == pytest.approx(expected, rel=1e-9)


def test_mcnemar_by_hand():
    # 1 against 7: (C(8,0) + C(8,1)) * 2 / 2^8 = 18 / 256
    assert stats.mcnemar_exact(1, 7) == pytest.approx(18 / 256)


@pytest.mark.parametrize(("hits", "n"), [(0, 10), (30, 300), (199, 200), (7, 9)])
def test_wilson_matches_scipy(hits, n):
    found = scipy.stats.binomtest(hits, n).proportion_ci(method="wilson")
    assert stats.wilson(hits, n) == pytest.approx((found.low, found.high), abs=1e-9)


def test_rank_correlation_and_percentiles_match_scipy_and_numpy():
    rnd = random.Random(5)
    one = [rnd.randint(0, 4) / 4 for _ in range(60)]
    other = [min(1.0, max(0.0, x + rnd.gauss(0, 0.3))) for x in one]
    expected = scipy.stats.spearmanr(one, other).statistic
    assert stats.spearman(one, other) == pytest.approx(expected)
    assert stats.spearman([1, 1, 1], [1, 2, 3]) is None
    for share in (0.5, 0.95):
        assert stats.percentile(other, share) == pytest.approx(
            numpy.percentile(other, share * 100)
        )


def test_kappa_in_the_report_by_hand():
    """20 times both Pass, 15 both Fail, 5 and 10 apart: observed 0.70, by chance
    (25 * 30 + 25 * 20) / 2500 = 0.50, so kappa is 0.40."""
    cases, lines = [], []
    grid = [
        ("Pass", True, 20),
        ("Fail", False, 5),
        ("Pass", False, 10),
        ("Fail", True, 15),
    ]
    for truth, right, times in grid:
        for _ in range(times):
            cases.append(case(len(cases), truth=truth))
            lines.append(result(cases[-1], "A0", right))
    found = build_report(cases, lines)["kinds"]["judge"]["arms"]["A0"]
    assert found["accuracy"] == pytest.approx(0.70)
    assert found["kappa"] == pytest.approx(0.40)
    assert found["false_pass"] == {"n": 20, "wrong": 5}
    assert found["false_fail"] == {"n": 30, "wrong": 10}
    assert found["constant_answer"] == pytest.approx(0.60)


def test_related_cases_make_the_interval_wider():
    gains = [1, 1, 1, 1, 0, 0, 0, 0, -1, -1, -1, -1] * 5
    alone = stats.group_interval(gains, range(len(gains)))
    grouped = stats.group_interval(gains, [i // 4 for i in range(len(gains))])
    assert grouped[1] - grouped[0] > 1.5 * (alone[1] - alone[0])


@pytest.mark.parametrize("size", [1, 4])
def test_the_interval_holds_the_true_gain_95_times_in_100(size):
    """``size`` cases of a group always share their outcome, as at the worst."""
    rng = numpy.random.default_rng(7)
    hits = 0
    for seed in range(300):
        drawn = rng.choice([1, -1, 0], size=240 // size, p=[0.2, 0.1, 0.7])
        gains = numpy.repeat(drawn, size).tolist()
        groups = [position // size for position in range(len(gains))]
        low, high = stats.group_interval(gains, groups, draws=500, seed=seed)
        hits += low <= 0.1 <= high
    assert 0.90 <= hits / 300 <= 0.985


# ── The rule ──

GOOD = rule.Counts(
    kind="judge",
    cases=800,
    pairs=800,
    old_right=600,
    new_right=648,
    only_old=50,
    only_new=98,
    interval=(0.03, 0.09),
    true_fails=250,
    old_false_pass=40,
    new_false_pass=50,
    old_no_answer=3,
    new_no_answer=3,
    strata={"large": (130, 100, 95), "small": (99, 90, 10)},
    old_cost=(0.02, 0.10),
    new_cost=(0.03, 0.25),
    old_time_p95=20.0,
    new_time_p95=30.0,
    new_deadline=8,
    new_runs=800,
    new_takeovers=8,
)


def test_everything_exactly_at_its_limit_holds():
    # 0.16 to 0.20 false passes, 1.5 and 2.5 times the cost, 1% takeovers.
    decision = rule.decide(GOOD)
    assert [c.name for c in decision.checks if not c.holds] == []
    assert decision.result == "replace" and decision.gain == pytest.approx(0.06)
    least = rule.decide(replace(GOOD, new_right=640, only_new=90))
    assert least.gain == pytest.approx(0.05) and least.result == "replace"


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        ({"new_right": 639, "only_new": 89}, "judge accuracy"),
        ({"only_old": 300, "only_new": 348}, "exact McNemar"),
        ({"interval": (0.0, 0.09)}, "95% interval of the gain, over groups"),
        ({"interval": None}, "95% interval of the gain, over groups"),
        ({"new_false_pass": 51}, "false passes"),
        ({"strata": {"large": (130, 100, 93)}}, "every stratum of 100 or more"),
        ({"new_no_answer": 4}, "runs without a verdict"),
        ({"new_cost": (0.0301, 0.25)}, "cost, median"),
        ({"new_cost": (0.03, 0.251)}, "cost, 95th percentile"),
        ({"new_cost": None}, "cost, median"),
        ({"new_time_p95": 30.1}, "time, 95th percentile"),
        ({"new_deadline": 9}, "ended by the deadline"),
    ],
)
def test_one_step_over_any_limit_keeps_the_old_arm(change, failed):
    decision = rule.decide(replace(GOOD, **change))
    assert failed in [check.name for check in decision.checks if not check.holds]
    assert decision.result == "keep"


def test_within_three_points_is_a_tie():
    assert rule.decide(replace(GOOD, new_right=624, only_new=74)).result == "tie"
    assert rule.decide(replace(GOOD, new_right=576, only_new=26)).result == "tie"
    assert rule.decide(replace(GOOD, new_right=575, only_new=25)).result == "keep"


def test_more_than_one_percent_takeovers_make_the_result_void():
    assert rule.decide(replace(GOOD, new_takeovers=9)).result == "void"


def test_more_than_one_percent_missing_cases_decide_nothing():
    assert rule.decide(replace(GOOD, cases=808)).result == "replace"
    assert rule.decide(replace(GOOD, cases=809)).result == "not_decided"


def test_chat_needs_ten_points_and_no_cost_limit():
    chat = replace(GOOD, kind="chat", cases=240, pairs=240, strata={})
    enough = replace(chat, old_right=120, new_right=144, only_old=10, only_new=34)
    assert rule.decide(enough).result == "replace"
    less = replace(enough, new_right=143, only_new=33)
    assert rule.decide(less).result == "not_shown"


@pytest.mark.parametrize(
    ("cases", "gained", "gate"),
    [
        (200, 6, "go"),  # exactly 3 points
        (200, 5, "more"),
        (200, 2, "more"),  # exactly 1 point
        (200, 1, "stop"),
        (200, -20, "stop"),
        # The second time there is no third time.
        (400, 12, "go"),
        (400, 11, "stop"),
        (400, 4, "stop"),
        # Not the set that the gate was made for.
        (199, 60, None),
    ],
)
def test_the_gate_to_the_sealed_set_has_three_results(cases, gained, gate):
    counts = replace(
        GOOD,
        cases=cases,
        pairs=cases,
        old_right=100,
        new_right=100 + gained,
        only_old=max(-gained, 0),
        only_new=max(gained, 0),
        strata={},
        new_runs=cases,
        new_takeovers=0,
    )
    assert rule.gate_to_sealed(rule.decide(counts), cases) == gate


def test_a_void_or_undecided_comparison_opens_no_gate():
    void = rule.decide(replace(GOOD, new_takeovers=9))
    undecided = rule.decide(replace(GOOD, cases=900))
    assert (void.result, undecided.result) == ("void", "not_decided")
    assert rule.gate_to_sealed(void, 800) is rule.gate_to_sealed(undecided, 900) is None


# ── The report on made-up results ──


def decision_of(cases, lines, **options):
    report = build_report(cases, lines, **options)
    return report["kinds"]["judge"]["comparisons"][0]


def test_a_known_effect_is_found():
    found = [decision_of(*judged_set(gain=0.10, seed=seed)) for seed in range(12)]
    assert [one["decision"] for one in found].count("replace") >= 11
    middle = sum(one["gain"] for one in found) / len(found)
    assert middle == pytest.approx(0.10, abs=0.01)


def test_without_an_effect_none_is_found():
    # By chance alone one set in a thousand has a gain of five points: 800 cases, of
    # which the arms disagree on 20%. Two in thirty would be a fault of the report.
    found = [decision_of(*judged_set(gain=0.0, seed=seed)) for seed in range(30)]
    assert [one["decision"] for one in found].count("replace") <= 1
    assert sum(one["p"] < 0.05 for one in found) <= 4
    assert abs(sum(one["gain"] for one in found) / len(found)) < 0.008


def test_a_small_effect_is_not_called_a_win():
    found = [decision_of(*judged_set(gain=0.02, seed=seed)) for seed in range(12)]
    assert [one["decision"] for one in found].count("replace") <= 1


def test_a_worse_arm_does_not_win():
    assert decision_of(*judged_set(gain=-0.10))["decision"] == "keep"


# ── Every limit, through the whole report ──


def compared(cases, lines):
    lines = lines.values() if isinstance(lines, dict) else lines
    found = decision_of(cases, list(lines))
    return found, [check["name"] for check in found["checks"] if not check["holds"]]


def test_a_report_exactly_at_every_limit_replaces_the_old_arm():
    found, broken = compared(*at_the_limits())
    assert (found["decision"], broken) == ("replace", [])
    assert found["gain"] == pytest.approx(0.05)
    shown = {check["name"]: check["found"] for check in found["checks"]}
    assert shown["every stratum of 100 or more"] == "hurt: -5.0 points"
    assert shown["false passes"] == "+4.0 points"
    assert shown["cost, median"] == shown["time, 95th percentile"] == "1.50 times"
    assert shown["cost, 95th percentile"] == "2.50 times"
    assert shown["ended by the deadline"] == "8 of 800 (1.0%)"


OF_OTHER = {"truth": "Pass", "stratum": "other"}


@pytest.mark.parametrize("stratum", ["a first one", "z last one"])
def test_one_more_loss_in_a_large_stratum_is_found_wherever_it_stands(stratum):
    cases, lines = at_the_limits(stratum)
    turn(cases, lines, "A1", False, truth="Pass", stratum=stratum)
    turn(cases, lines, "A1", True, **OF_OTHER)
    found, broken = compared(cases, lines)
    assert found["gain"] == pytest.approx(0.05)
    assert broken == ["every stratum of 100 or more"]
    assert found["decision"] == "keep"
    assert set(found["strata"]) == {stratum, "other"}
    assert found["strata"][stratum]["gain"] == pytest.approx(-0.06)
    total = sum(part["share_of_gain"] for part in found["strata"].values())
    assert total == pytest.approx(found["gain"])


def test_a_stratum_of_99_is_too_small_to_decide():
    cases, lines = at_the_limits()
    turn(cases, lines, "A1", False, truth="Pass", stratum="hurt", times=10)
    turn(cases, lines, "A1", True, **OF_OTHER, times=10)
    assert compared(cases, lines)[1] == ["every stratum of 100 or more"]
    gone = next(one for one in cases if one["stratum"] == "hurt")
    cases.remove(gone)
    left = [line for (name, _), line in lines.items() if name != gone["id"]]
    assert compared(cases, left)[1] == []


def test_every_stratum_has_its_line_in_the_table_of_an_arm():
    cases, lines = at_the_limits()
    report = build_report(cases, list(lines.values()))
    arm = report["kinds"]["judge"]["arms"]["A1"]
    assert {name: part["right"] for name, part in arm["strata"].items()} == {
        "hurt": 75,
        "other": 575,
    }
    assert arm["right"] == 650
    assert "| hurt | 100 | 100% | 80.0% | 75.0% |" in render(report)


def test_one_false_pass_too_many_is_found_and_a_false_fail_is_none():
    cases, lines = at_the_limits()
    turn(cases, lines, "A1", False, truth="Fail", stratum="other")
    turn(cases, lines, "A1", True, **OF_OTHER)
    found, broken = compared(cases, lines)
    assert (found["decision"], broken) == ("keep", ["false passes"])

    cases, lines = at_the_limits()
    # Many more true passes called Fail, and as many others won back.
    turn(cases, lines, "A1", False, **OF_OTHER, times=40)
    turn(cases, lines, "A1", True, **OF_OTHER, times=40)
    assert compared(cases, lines)[1] == []


@pytest.mark.parametrize(
    ("cost", "seconds", "of_long_runs", "failed"),
    [
        (0.0301, 5.0, False, "cost, median"),
        (0.2501, 30.0, True, "cost, 95th percentile"),
        (0.25, 30.1, True, "time, 95th percentile"),
    ],
)
def test_a_dearer_or_slower_new_arm_is_found_and_an_old_one_is_not(
    cost, seconds, of_long_runs, failed
):
    def with_spending(arm):
        cases, lines = at_the_limits()
        for number, one in enumerate(cases):
            if (number % 10 == 0) == of_long_runs:
                spend(lines[one["id"], arm], cost, seconds)
        return compared(cases, lines)

    found, broken = with_spending("A1")
    assert (found["decision"], broken) == ("keep", [failed])
    # Only makes the new arm look better.
    assert with_spending("A0")[1] == []


def test_the_limits_of_cost_take_the_full_price_and_the_other_stands_beside():
    cases, lines = at_the_limits()
    for one in cases:
        # Half of the input of the new arm comes from the cache.
        line = lines[one["id"], "A1"]
        spend(line, line["usage"]["cost_usd"], line["seconds"], cached=0.5)
    found, broken = compared(cases, lines)
    assert broken == []
    shown = {check["name"]: check["found"] for check in found["checks"]}
    assert shown["cost, median"] == "1.50 times"
    # 1.5 times half at $4 and half at $0.20: 1.5 * 0.525
    beside = found["cost_with_cache"]
    assert beside["median"] == pytest.approx(0.7875)
    assert beside["p95"] == pytest.approx(2.5 * 0.525)
    assert (beside["old_share"], beside["new_share"]) == (0, pytest.approx(0.5))
    # Dearer at the full price does not become cheap by the cache.
    for one in cases:
        spend(lines[one["id"], "A1"], 0.031, 5.0, cached=0.9)
    found, broken = compared(cases, lines)
    assert "cost, median" in broken and found["cost_with_cache"]["median"] < 1
    text = render(build_report(cases, list(lines.values())))
    assert "tokens at their price: 0.22 times at the median" in text


def test_the_deadline_counts_for_the_new_arm_alone():
    cases, lines = at_the_limits()
    for one in cases[:300]:
        lines[one["id"], "A0"]["deadline"] = True
    assert compared(cases, lines)[1] == []
    lines[cases[8]["id"], "A1"]["deadline"] = True
    assert compared(cases, lines)[1] == ["ended by the deadline"]


def test_a_missing_verdict_counts_against_the_arm_that_gave_none():
    def without_one(arm):
        cases, lines = at_the_limits()
        # Wrong before and after, so that nothing but the count changes.
        one = next(c for c in cases if not lines[c["id"], arm]["correct"])
        lines[one["id"], arm] |= {"answer": None, "status": "no_answer"}
        return compared(cases, lines)[1]

    assert without_one("A1") == ["runs without a verdict"]
    assert without_one("A0") == []


def test_exactly_one_percent_missing_is_decided_and_one_more_is_not():
    cases, lines = judged_set(800, gain=0.12)
    for number in range(8):
        lines[2 * number + 1] = result(cases[number], "A1", status="transport")
    found, broken = compared(cases, lines)
    assert found["missing_pairs"] == 8
    assert (found["decision"], broken) == ("replace", [])
    lines[16] = result(cases[8], "A0", status="transport")
    found, broken = compared(cases, lines)
    assert found["decision"] == "not_decided"
    assert broken == ["cases without a finished run"]


def test_repeats_never_reach_the_comparison():
    cases, lines = at_the_limits()
    plain, _ = compared(cases, lines)
    # In every repeat the new arm is wrong and the old one right, dear and slow.
    more = []
    for one, arm in itertools.product(cases, ("A0", "A1")):
        line = result(one, arm, arm == "A0", repeat=1, deadline=True)
        spend(line, 9.0, 900.0)
        more.append(line)
    found, broken = compared(cases, [*lines.values(), *more])
    assert broken == [] and found == plain


def test_a_gain_that_comes_from_a_few_groups_is_no_proof():
    """40 gained and 10 lost of 200, in groups of 10 that always go the same way."""
    cases = [case(n, group=f"g{n // 10}", truth="Pass") for n in range(160)]
    cases += [case(n, truth="Fail") for n in range(160, 200)]
    lines = []
    for n, one in enumerate(cases):
        old, new = (False, True) if n < 40 else (True, n >= 50)
        lines += [result(one, "A0", old), result(one, "A1", new)]
    found, broken = compared(cases, lines)
    assert found["p"] < 0.0001
    gains = [1] * 40 + [-1] * 10 + [0] * 150
    names = [one.get("group") or one["id"] for one in cases]
    assert found["interval"] == stats.group_interval(gains, names)
    assert found["interval"][0] < 0 < stats.group_interval(gains, range(200))[0]
    assert broken == ["95% interval of the gain, over groups"]
    assert found["decision"] == "keep"


def test_the_constant_answer_is_the_best_of_each_stratum_over_finished_cases():
    cases = [
        case(n, truth="Pass" if (n % 4 == 0) == (n < 40) else "Fail", stratum=stratum)
        for n, stratum in enumerate(["one"] * 40 + ["two"] * 40)
    ]
    lines = [result(one, "A0") for one in cases]

    def constant(rows):
        return build_report(cases, rows)["kinds"]["judge"]["arms"]["A0"]

    # 30 of 40 are Fail in the one, Pass in the other: 40 of 80 for one word over all.
    assert constant(lines)["constant_answer"] == 0.75
    # Without the 20 lost cases that the constant answer would have had wrong.
    rare = [n for n in range(80) if n % 4 == 0]
    for n in rare:
        lines[n] = result(cases[n], "A0", status="transport")
    assert constant(lines)["constant_answer"] == 1.0


# ── The parts of the set ──


def test_the_evidence_cases_have_results_of_their_own_that_decide_nothing():
    strata = {
        "grounding": (10, 6, 9),
        "agent_trajectory": (10, 5, 7),
        "deep_evidence": (10, 2, 10),
        "emotion_choice": (170, 100, 90),
    }
    cases, lines = [], []
    for stratum, (size, old, new) in strata.items():
        for n in range(size):
            one = case(len(cases), stratum=stratum, truth=("Pass", "Fail")[n % 2])
            cases.append(one)
            lines += [result(one, "A1", n < old), result(one, "A2", n < new)]
    report = build_report(cases, lines)
    part = report["kinds"]["judge"]
    found = part["comparisons"][0]

    def in_arm(arm):
        return {
            name: (q["cases"], q["right"])
            for name, q in part["arms"][arm]["parts"].items()
        }

    assert in_arm("A1") == {
        "evidence": (30, 13),
        "evidence_without_constructed": (20, 11),
        "without_constructed": (190, 111),
    }
    assert in_arm("A2")["evidence"] == (30, 26)
    gains = {name: gain["gain"] for name, gain in found["parts"].items()}
    assert gains == {
        "evidence": pytest.approx(13 / 30),
        "evidence_without_constructed": pytest.approx(5 / 20),
        "without_constructed": pytest.approx(-5 / 190),
    }
    # Much better where there is evidence, and still only the total counts.
    assert found["gain"] == pytest.approx(3 / 200)
    assert (found["decision"], found["gate"]) == ("tie", "more")
    shown = render(report)
    assert "| with evidence to find (30) | A1 | 43.3% (13 of 30) |" in shown
    assert "| with evidence to find, without the ones we made | 20 | +25.0 |" in shown
    assert "**Gate: A2 needs 200 more development cases" in shown


def test_a_rehearsal_decides_nothing_and_says_so():
    cases, lines = judged_set(300, gain=0.2, arms=("A1", "A2"))
    lines = [{**line, "build": "rehearsal of abc"} for line in lines]
    report = build_report(cases, lines)
    found = report["kinds"]["judge"]["comparisons"][0]
    assert found["decision"] == "keep" and found["gate"] is None
    assert "a script answered in the place of the model" in render(report)


# ── What counts and what does not ──


def test_transport_errors_are_apart_and_never_wrong_verdicts():
    cases, lines = judged_set(200, gain=0.1)
    clean = decision_of(cases, lines)
    # The same runs, each with two lost attempts before it.
    lost = [
        result(one, arm, status="transport", attempt=attempt)
        for one, arm, attempt in itertools.product(cases, ("A0", "A1"), (1, 2))
    ]
    later = [again(line, 3) for line in lines]
    report = build_report(cases, [*lost, *later])
    arm = report["kinds"]["judge"]["arms"]["A1"]
    assert arm["transport_failures"] == 400
    found = report["kinds"]["judge"]["comparisons"][0]
    assert (found["gain"], found["p"]) == (clean["gain"], clean["p"])


def test_what_our_machine_cut_short_is_apart_and_never_a_wrong_answer():
    cases, lines = judged_set(200, gain=0.1)
    clean = decision_of(cases, lines)
    # One is made again and counts then. The other is never read to the end.
    again_later = again(lines[0], 2)
    lines[0] = result(cases[0], lines[0]["arm"], status="not_measured")
    never = [
        result(cases[1], "A1", status="not_measured", attempt=attempt)
        for attempt in (1, 2, 3)
    ]
    others = [x for x in lines if (x["case_id"], x["arm"]) != (cases[1]["id"], "A1")]
    report = build_report(cases, [*others, again_later, *never])
    arm = report["kinds"]["judge"]["arms"]["A1"]
    assert arm["not_measured"]["cases"] == 1 and arm["finished"] == 199
    assert arm["transport_failures"] == 0
    assert arm["right"] == sum(x["correct"] for x in others if x["arm"] == "A1")
    found = report["kinds"]["judge"]["comparisons"][0]
    assert (found["pairs"], clean["pairs"]) == (199, 200)
    assert "1, after 3 runs" in render(report)


def test_the_first_attempt_that_counts_is_the_result():
    """The runner never makes another one after it. A file made by hand could."""
    cases, lines = judged_set(200, gain=0.1)
    plain = decision_of(cases, lines)
    better = [again(result(one, "A1"), 2) for one in cases]
    assert decision_of(cases, [*better, *lines]) == plain


def test_a_case_that_never_came_through_is_missing_not_wrong():
    cases, lines = judged_set(200, gain=0.1)
    gone = lines[1]
    lines[1] = result(cases[0], "A1", status="transport")
    found = decision_of(cases, lines)
    assert found["pairs"] == 199 and found["missing_pairs"] == 1
    assert found["worst_gain"] < found["gain"]
    arm = build_report(cases, lines)["kinds"]["judge"]["arms"]["A1"]
    assert arm["finished"] == 199
    assert arm["right"] == sum(
        x["correct"] for x in lines if x["arm"] == "A1" and x["status"] == "ok"
    )
    assert gone["arm"] == "A1"


def test_a_run_without_a_verdict_is_wrong_but_no_false_pass():
    one = case(1, truth="Fail")
    report = build_report([one], [result(one, "A0", status="no_answer")])
    arm = report["kinds"]["judge"]["arms"]["A0"]
    assert (arm["right"], arm["finished"], arm["no_answer"]) == (0, 1, 1)
    assert arm["false_pass"]["wrong"] == 0


def with_takeover(line, attempt=1):
    engine = {**line["engine"], "takeover": {"code": "crash", "at_call": 1}}
    return {**again(line, attempt), "engine": engine}


def test_a_takeover_is_shown_and_the_repeated_run_counts():
    cases, lines = judged_set(300, gain=0.2, arms=("A1", "A2"))
    first = lines[1]
    taken = {**with_takeover(first), "answer": None, "status": "no_answer"}
    lines[1:2] = [{**taken, "correct": False}, again(first, 2)]
    report = build_report(cases, lines)
    arm = report["kinds"]["judge"]["arms"]["A2"]
    assert arm["engine"]["takeovers"] == 1 and arm["engine"]["attempts"] == 301
    assert arm["engine"]["takeover_codes"] == {"crash": 1}
    assert arm["finished"] == 300 and arm["no_answer"] == 0
    assert "| finished by the Python loop | 0 of 300 | 1 of 301 |" in render(report)


def test_too_many_takeovers_make_a2_void():
    cases, lines = judged_set(300, gain=0.2, arms=("A1", "A2"))
    of_a2 = [line for line in lines if line["arm"] == "A2"]
    lines += [with_takeover(line, attempt=2) for line in of_a2[:4]]
    found = decision_of(cases, lines)
    assert found["decision"] == "void"
    assert found["gate"] is None


def test_the_table_of_the_second_look_by_hand():
    """First verdict, what the second look said, last verdict, of 20 true fails."""
    grid = [
        (10, "Fail", "Fail", "Fail"),  # the same again
        (4, "Pass", "Fail", "Fail"),  # a wrong one made right
        (1, "Fail", "Pass", "Pass"),  # a right one made wrong
        (2, "Pass", None, "Fail"),  # read more, and then right
        (1, "Pass", "Fail", "Pass"),  # a doubt, and back to the first one
        (1, "Pass", "Pass", "Pass"),  # wrong twice
    ]
    cases, lines = [], []
    for times, before, said, last in grid:
        for _ in range(times):
            one = case(len(cases), stratum="grounding")
            line = result(one, "A2", last == "Fail")
            spend(line, 0.01, 2.0)
            line["engine"] = {
                **line["engine"],
                "second_look": look(before, said, "Fail"),
            }
            cases.append(one)
            lines.append(line)
    one = case(len(cases), stratum="emotion_choice")
    line = result(one, "A2")
    spend(line, 0.01, 2.0)
    silent = look("Fail", None, "Fail", asked_for_more=False, refuted=False)
    line["engine"] = {**line["engine"], "second_look": silent}
    report = build_report([*cases, one], [*lines, line])
    looks = report["kinds"]["judge"]["arms"]["A2"]["second_look"]
    assert looks["grounding"] == {
        "made": 19,
        "first_right": 11,
        "last_right": 16,
        "said_the_same": 11,
        "said_another": 6,
        "said_another_right": 5,
        "asked_for_more": 2,
        "said_nothing": 0,
        "changed": 7,
        "kept_after_all": 1,
        "to_right": 6,
        "to_wrong": 1,
        "p": stats.mcnemar_exact(1, 6),
        "share_of_cost": pytest.approx(0.4),
        "cost_per_1000": pytest.approx(4.0),
        "cached_cost_per_1000": pytest.approx(1.0),
        "cost_per_verdict_won": pytest.approx(19 * 0.004 / 5),
    }
    assert (looks["all"]["made"], looks["all"]["said_nothing"]) == (20, 1)
    assert set(looks) == {
        "all",
        "evidence",
        "evidence_without_constructed",
        "grounding",
        "emotion_choice",
    }
    shown = render(report)
    assert "It turned 6 wrong verdicts right and 1 right ones wrong, of 20: +5" in shown
    assert "It is 40.0% of the cost, $0.02 for each verdict won." in shown
    assert (
        "| with evidence to find | 19 | 11 | 16 | 6 | 1 | 7 | $4.00 | $1.00 |" in shown
    )


def test_a_second_look_that_wins_nothing_has_no_price_per_verdict():
    cases = [case(n) for n in range(2)]
    lines = [result(cases[0], "A2", False), result(cases[1], "A2")]
    lines[0]["engine"]["second_look"] = look("Fail", "Pass", "Fail")
    lines[1]["engine"]["second_look"] = look("Pass", "Fail", "Fail")
    report = build_report(cases, lines)
    whole = report["kinds"]["judge"]["arms"]["A2"]["second_look"]["all"]
    assert (whole["to_right"], whole["to_wrong"]) == (1, 1)
    assert whole["cost_per_verdict_won"] is None
    assert "for each verdict won" not in render(report)


def test_an_arm_without_a_second_look_has_no_table_of_it():
    cases, lines = judged_set(4)
    assert "second look" not in render(build_report(cases, lines))


def test_flip_rate_over_repeats_and_only_the_first_run_is_the_result():
    cases = [case(i) for i in range(4)]
    lines = [result(one, "A0") for one in cases]
    for repeat in (1, 2):
        lines += [
            result(one, "A0", i != 0, repeat=repeat) for i, one in enumerate(cases)
        ]
    arm = build_report(cases, lines)["kinds"]["judge"]["arms"]["A0"]
    assert arm["accuracy"] == 1.0
    assert arm["stability"] == {
        "cases": 4,
        "runs": 12,
        "flip_rate": 0.25,
        "right_every_time": 0.75,
    }


def test_one_choice_written_in_two_ways_is_one_answer():
    names = ["Response 1", "Response 2"]
    inputs = {**case(0)["inputs"], "output_type": "choices", "choices": names}
    cases = [
        {
            **case(n, inputs=inputs),
            "truth": {"type": "choice", "value": [names[n % 2]]},
        }
        for n in range(4)
    ]
    # Always the wrong one, in other letters the second time.
    lines = []
    for n, one in enumerate(cases):
        for repeat, answer in enumerate([names[1 - n % 2], names[1 - n % 2].upper()]):
            line = result(one, "A0", repeat=repeat)
            lines.append({**line, "answer": answer, "correct": False})
    arm = build_report(cases, lines)["kinds"]["judge"]["arms"]["A0"]
    assert arm["accuracy"] == 0 and arm["stability"]["flip_rate"] == 0
    # Two names for two choices: always the other one is as far apart as can be.
    lines[0]["answer"] = lines[0]["answer"].lower()
    arm = build_report(cases, lines)["kinds"]["judge"]["arms"]["A0"]
    assert arm["kappa"] == pytest.approx(-1.0)


def test_the_report_names_the_model_and_takes_its_prices():
    cases, lines = judged_set(200, gain=0.0)
    old = build_report(cases, lines)
    assert old["model"] == "claude-opus-5-6"  # results from before it was written down
    flash = [{**line, "model": "gemini-3.1-flash-lite"} for line in lines]
    report = build_report(cases, flash)
    assert "Model gemini-3.1-flash-lite, " in render(report)
    (before, now) = (r["kinds"]["judge"]["arms"]["A0"] for r in (old, report))
    assert 0 < now["cost_median"] < before["cost_median"] / 10
    with pytest.raises(BadResults, match="several models"):
        build_report(cases, [lines[0], *flash[1:]])


def test_judge_and_chat_are_decided_apart():
    judged, lines = judged_set(200, gain=0.0)
    chats = [case(i, kind="chat", stratum="chat_counts") for i in range(60)]
    for i, one in enumerate(chats):
        lines += [result(one, "A0", i % 2 == 0), result(one, "A1", i % 5 != 0)]
        lines[-1]["facts"] = {"invented_ids": 1}
    kinds = build_report([*judged, *chats], lines)["kinds"]
    assert "not whether a model judges like the people" in render(
        build_report(judged, [line for line in lines if line["kind"] == "judge"])
    )
    assert kinds["judge"]["comparisons"][0]["decision"] != "replace"
    assert kinds["chat"]["comparisons"][0]["decision"] == "replace"
    assert kinds["chat"]["arms"]["A1"]["facts"]["invented_ids"] == {
        "sum": 60,
        "runs": 60,
    }
    assert "kappa" not in kinds["chat"]["arms"]["A1"]


@pytest.mark.parametrize(
    ("gained", "in_chat", "of_a_judge"),
    [
        (24, "replace", "replace"),  # exactly 10 points of 240
        (23, "below_limit", "replace"),
        (12, "below_limit", "replace"),  # exactly 5 points
        (11, "not_shown", "keep"),
        (7, "not_shown", "tie"),
        (0, "not_shown", "tie"),
        (-60, "not_shown", "keep"),
    ],
)
def test_less_than_ten_points_in_the_chat_never_replace(gained, in_chat, of_a_judge):
    def decided(kind):
        cases = [case(n, kind=kind, truth=("Pass", "Fail")[n % 2]) for n in range(240)]
        lines = []
        for n, one in enumerate(cases):
            # 120 were right before. The others are gained, or some of these are lost.
            right = n < 120 + gained
            lines += [result(one, "A0", n < 120), result(one, "A1", right)]
        report = build_report(cases, lines)
        return report["kinds"][kind]["comparisons"][0]["decision"], render(report)

    decision, shown = decided("chat")
    assert decision == in_chat
    words = "A1 is not shown to be better than A0: fewer than 10 points."
    assert (words in shown) == (in_chat == "not_shown")
    decision, shown = decided("judge")
    assert decision == of_a_judge and words not in shown


def test_a_chat_arm_with_enough_points_must_also_keep_the_limits_of_the_chat():
    cases = [case(n, kind="chat") for n in range(240)]
    lines = []
    for n, one in enumerate(cases):
        lines += [result(one, "A0", n < 120), result(one, "A1", n < 150)]

    def decided():
        report = build_report(cases, lines)
        return report["kinds"]["chat"]["comparisons"][0]

    assert decided()["decision"] == "replace"
    # Three changes that the user had not agreed to yet, and the old arm made none.
    lines[1]["facts"] = {"unconfirmed_writes": 3}
    found = decided()
    assert found["decision"] == "keep"
    broken = [check["name"] for check in found["checks"] if not check["holds"]]
    assert broken == ["changes before the user agreed"]
    # As long as nobody has read an answer there is no result at all.
    lines[1]["facts"] = {"verdict": "unclear"}
    assert decided()["decision"] == "not_decided"


def test_results_that_do_not_belong_together_are_refused():
    cases, lines = judged_set(4)
    with pytest.raises(BadResults, match="several builds"):
        build_report(cases, [*lines[1:], {**lines[0], "build": "b2"}])
    with pytest.raises(BadResults, match="has changed"):
        build_report([{**cases[0], "licence": "MIT"}, *cases[1:]], lines)
    with pytest.raises(BadResults, match="does not fit"):
        build_report(cases, [{**lines[0], "correct": not lines[0]["correct"]}])


def test_an_arm_without_a_single_finished_run_still_has_a_report():
    cases, lines = judged_set(3)
    lines = [
        result(cases[int(line["case_id"][-4:])], "A1", status="transport")
        if line["arm"] == "A1"
        else line
        for line in lines
    ]
    report = build_report(cases, lines)
    assert report["kinds"]["judge"]["comparisons"][0]["decision"] == "not_decided"
    assert "0 of 3" in render(report)


# ── Files that the runner did not write ──


@pytest.fixture
def written(tmp_path):
    """Three good results on disk: ``write`` makes the second one something else."""
    cases, lines = judged_set(3, arms=("A0", "A1"))
    path = tmp_path / "results.jsonl"

    def write(change=None, *more):
        rows = [dict(line) for line in lines[:3]]
        rows[1].update(change or {})
        path.write_text("".join(json.dumps(row) + "\n" for row in [*rows, *more]))
        return path

    write.cases, write.lines, write.path = cases, lines[:3], path
    return write


def refused(cases, *paths):
    with pytest.raises(BadResults) as fault:
        load_results(*paths, cases=cases)
    # The file can be a sealed one, and then its cases have no names.
    assert "judge-t-" not in str(fault.value)
    return str(fault.value)


def test_a_good_file_is_read_as_it_is(written):
    assert load_results(written(), cases=written.cases) == written.lines


ID = "judge-t-0000"


@pytest.mark.parametrize(
    ("change", "told"),
    [
        ({"arm": "AX", "run_id": f"{ID}.AX.r0.a1"}, "no arm 'AX', only A0, A1, A2"),
        ({"arm": None}, "arm is of the wrong type"),
        ({"repeat": -1, "run_id": f"{ID}.A1.r-1.a1"}, "repeat -1 is no whole number"),
        ({"repeat": 0.5}, "repeat 0.5 is no whole number"),
        ({"repeat": False, "run_id": f"{ID}.A1.rFalse.a1"}, "repeat False is no whole"),
        ({"repeat": 100, "run_id": f"{ID}.A1.r100.a1"}, "repeat 100 is no whole"),
        ({"attempt": 0, "run_id": f"{ID}.A1.r0.a0"}, "attempt 0 is no whole number"),
        ({"attempt": "1"}, "attempt '1' is no whole number"),
        ({"attempt": 2}, "run_id does not fit"),
        ({"case_id": "judge-t-9999", "run_id": "judge-t-9999.A1.r0.a1"}, "no case for"),
        ({"case_id": ["x"]}, "case_id is of the wrong type"),
        ({"case_sha": "0" * 12}, "the case has changed"),
        ({"stratum": "beta"}, "kind or stratum"),
        ({"status": "fine"}, "no status 'fine'"),
        ({"status": "transport"}, "does not fit transport"),
        ({"status": "not_measured"}, "does not fit not_measured"),
        ({"correct": 1}, "correct is 1"),
        ({"answer": None}, "the answer does not fit ok"),
        ({"answer": "Maybe", "correct": True}, "correct does not fit the answer"),
        ({"seconds": float("nan")}, "no number from 0 up"),
        ({"usage": {}}, "no number from 0 up"),
        ({"usage": {"cost_usd": -1}}, "no number from 0 up"),
        (
            {"engine": {"second_look": {"refuted": True, "before": "Fail"}}},
            "the second look has no ['asked_for_more', 'before_correct'",
        ),
        ({"engine": {"second_look": {}}}, "the second look has no fields"),
    ],
)
def test_a_line_the_runner_would_not_write_is_refused_with_its_place(
    written, change, told
):
    path = written(change)
    message = refused(written.cases, path)
    assert message.startswith(f"{path}:2: ") and told in message


def test_a_missing_field_is_named(written):
    short = {k: v for k, v in written.lines[0].items() if k != "engine"}
    path = written(None, short)
    assert (
        refused(written.cases, path) == f"{path}:4: the fields ['engine'] are missing"
    )


def test_the_same_run_twice_is_refused_in_one_file_and_in_two(written, tmp_path):
    path = written(None, written.lines[0])
    told = f"{path}:4: the same run is in {path}:1"
    assert refused(written.cases, path) == told
    # Also when the second one says something else.
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({**written.lines[2], "seconds": 9.0}) + "\n")
    path = written()
    told = f"{other}:1: the same run is in {path}:3"
    assert refused(written.cases, path, other) == told
    with pytest.raises(BadResults, match="result 2: the same run is in result 1"):
        build_report(written.cases, [written.lines[0]] * 2)


def test_only_a_cut_last_line_is_left_out_and_that_is_said(written, capsys):
    path = written()
    body = path.read_bytes()
    path.write_bytes(body[:-40])
    assert load_results(path, cases=written.cases) == written.lines[:2]
    assert f"{path}:3: cut off in the middle, left out" in capsys.readouterr().err
    # With its line end it was not cut but broken, wherever it stands.
    path.write_bytes(body[:-40] + b"\n")
    assert refused(written.cases, path) == f"{path}:3: this is no JSON"
    first, rest = body.split(b"\n", 1)
    path.write_bytes(first[:-40] + b"\n" + rest)
    assert refused(written.cases, path) == f"{path}:1: this is no JSON"
    path.write_bytes(b"[1]\n" + body)
    assert refused(written.cases, path) == f"{path}:1: this is no object"


@pytest.mark.parametrize(("lost", "kept"), [(40, 2), (1, 3), (0, 3)])
def test_the_next_line_is_never_written_onto_a_cut_one(written, lost, kept):
    path = written()
    body = path.read_bytes()
    path.write_bytes(body[: len(body) - lost])
    mend_end(path)
    append_line(path, again(written.lines[0], 2))
    lines = load_results(path, cases=written.cases)
    assert lines == [*written.lines[:kept], again(written.lines[0], 2)]


def test_the_report_tells_a_bad_file_in_one_line(written, tmp_path, capsys):
    folder = tmp_path / "cases.jsonl"
    folder.write_text("".join(json.dumps(one) + "\n" for one in written.cases))

    def told(*results):
        with pytest.raises(SystemExit) as end:
            main([f"--cases={folder}", "--results", *map(str, results)])
        assert end.value.code == 2
        shown = capsys.readouterr()
        assert "Agent benchmark report" not in shown.out
        return shown.err.strip().splitlines()[-1]

    path = written({"arm": "AX", "run_id": f"{ID}.AX.r0.a1"})
    assert told(path).endswith(
        f"error: {path}:2: there is no arm 'AX', only A0, A1, A2"
    )
    # Neither a wrong path nor an empty file is a report without a finding.
    assert told(path, tmp_path / "typo.jsonl").endswith("typo.jsonl")
    path.write_text("")
    assert told(path).endswith("error: no run in the results")


# ── Answers and cases ──


def test_when_an_answer_is_right():
    score = {"type": "score", "value": 0.75, "levels": 5, "tolerance": 0.25}
    assert is_right(score, 0.5) and is_right(score, "1.0")
    assert not is_right(score, 0.49) and not is_right(score, None)
    assert answer_label(score, 0.8) == "3" and answer_label(score, 0.875) == "4"
    verdict = {"type": "pass_fail", "value": "Fail"}
    assert is_right(verdict, "failed") and not is_right(verdict, "maybe")
    choice = {"type": "choice", "value": ["B"]}
    assert is_right(choice, "B") and is_right(choice, [" b", "B"])
    assert not is_right(choice, ["A", "B"]) and not is_right(choice, None)
    # One name for one choice, right or wrong, or a repeat would look like a flip.
    names = ["Response 1", "Response 2"]
    second = {"type": "choice", "value": ["Response 2"]}
    assert answer_label(second, "RESPONSE 1 ", names) == "Response 1"
    assert answer_label(second, ["response 2", "response 1"], names) == (
        "Response 1 + Response 2"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "other"},
        {"id": "chat-1"},
        {"licence": ""},
        {"truth": {"type": "pass_fail", "value": "Maybe"}},
        {"truth": {"type": "score", "value": 0.5}},
        {"surprise": 1},
    ],
)
def test_a_bad_case_is_refused_before_it_costs(tmp_path, change):
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps({**case(1), **change}))
    with pytest.raises(BadCase):
        load_cases(path)


def test_shared_sources_are_found():
    def of(*refs):
        return [{"source": {"name": "a", "ref": ref}} for ref in refs]

    assert shared_sources(of("1", "2"), of("2", "3")) == {("a", "2")}


# ── The sealed set ──


def test_a_sealed_report_holds_totals_only(tmp_path, monkeypatch, capsys):
    cases, lines = judged_set(60, gain=0.2)
    folder = tmp_path / "sealed"
    folder.mkdir()
    for name, rows in (("cases", cases), ("results", lines)):
        text = "".join(json.dumps(row) + "\n" for row in rows)
        (folder / f"{name}.jsonl").write_text(text)
    arguments = [
        f"--cases={folder}/cases.jsonl",
        f"--results={folder}/results.jsonl",
        f"--out={tmp_path}/out",
    ]
    main(arguments)
    assert cases[0]["id"][:7] in (tmp_path / "out/report.json").read_text()

    monkeypatch.setenv("AGENT_BENCH_SEALED_DIR", str(folder))
    capsys.readouterr()
    main(arguments)
    shown = capsys.readouterr().out
    shown += (tmp_path / "out/report.json").read_text()
    assert "Sealed set: totals only" in shown
    assert not any(one["id"] in shown for one in cases)
