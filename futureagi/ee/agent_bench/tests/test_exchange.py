"""The rule for staying, and what takes the place of a case that leaves."""

import itertools
import json
from collections import Counter

import pytest

from ee.agent_bench.cases import check_case, fingerprint, load_cases
from ee.agent_bench.judge.exchange import (
    BadReadings,
    Reading,
    exchange,
    load_readings,
    main,
    stays,
    table,
)
from ee.agent_bench.tests.made_up import case

NUMBERS = itertools.count(1)

RIGHT, DOUBT = Reading(right=True, clear=True), Reading(right=True, clear=False)
WRONG, WRONG_DOUBT = Reading(right=False, clear=True), Reading(right=False, clear=False)


@pytest.mark.parametrize(
    ("readings", "stay"),
    [
        ((RIGHT, RIGHT), True),
        ((RIGHT, DOUBT), True),  # one of two calls it unclear
        ((DOUBT, DOUBT), False),  # all do
        ((RIGHT, WRONG), False),
        ((RIGHT, WRONG_DOUBT), False),
        ((WRONG, WRONG), False),
        ((RIGHT,), True),
        ((DOUBT,), False),
        ((WRONG,), False),
    ],
)
def test_the_rule_for_staying(readings, stay):
    assert stays(readings) is stay


def read_case(source, ref, truth="Pass", stratum="grounding", **fields):
    made = case(
        next(NUMBERS),
        truth=truth,
        stratum=stratum,
        source={"name": source, "ref": ref, "revision": "1"},
        group=f"{source}/{ref}",
        **fields,
    )
    check_case(made)
    return made


def every(cases, *readings):
    return {one["id"]: list(readings) for one in cases}


def test_a_case_that_leaves_gives_its_place_to_one_of_its_kind():
    old = [
        read_case("ragtruth", "1"),
        read_case("ragtruth", "2", "Fail"),
        read_case("tau2", "a", stratum="agent_trajectory"),
        read_case(
            "goemotions", "x", stratum="emotion_choice"
        ),  # taste: nobody reads it
    ]
    spares = [
        read_case("ragtruth", "3", "Fail"),
        read_case("tau2", "b", stratum="agent_trajectory"),
        read_case("ragtruth", "4"),
        read_case("ragtruth", "5"),
    ]
    readings = every([*old[:3], *spares], RIGHT, RIGHT)
    readings[old[0]["id"]] = [WRONG, RIGHT]
    readings[spares[2]["id"]] = [DOUBT, DOUBT]  # this one leaves too
    done = exchange(old, spares, readings)
    assert [(a["id"], b["id"]) for a, b in done.moved] == [
        (old[0]["id"], spares[3]["id"])
    ]
    assert not done.missing
    # The number stays, the case is another one, and the label is not turned round.
    assert done.cases == [{**spares[3], "id": old[0]["id"]}, *old[1:]]
    assert done.cases[0]["truth"] == old[0]["truth"]


def test_as_long_as_a_place_is_empty_the_set_stays_as_it_was():
    old = [read_case("ragtruth", "1"), read_case("ragtruth", "2")]
    spares = [read_case("ragtruth", "3"), read_case("ragtruth", "4", "Fail")]
    readings = every([*old, *spares], RIGHT, RIGHT) | every(old, WRONG, WRONG)
    done = exchange(old, spares, readings)
    assert done.cases == old and len(done.moved) == 1
    assert done.missing == {("ragtruth", "grounding", ("pass",)): 1}


def test_a_spare_that_too_few_have_read_takes_no_place():
    old, spare = read_case("ragtruth", "1"), read_case("ragtruth", "2")
    readings = {old["id"]: [WRONG, WRONG], spare["id"]: [RIGHT]}
    assert sum(exchange([old], [spare], readings).missing.values()) == 1
    assert exchange([old], [spare], readings | every([spare], RIGHT, RIGHT)).moved


@pytest.mark.parametrize("readings", [[], [RIGHT]])
def test_a_set_with_a_case_that_too_few_have_read_is_refused(readings):
    old = read_case("ragtruth", "1")
    with pytest.raises(BadReadings, match="1 cases of grounding lack a reader"):
        exchange([old], [], {old["id"]: readings} if readings else {})


def test_no_task_comes_twice_and_none_is_wasted():
    """Two runs of one task are one case. Task b is the only one with a Fail, so the
    Pass has to come from c, though b stands first."""
    kind = {"stratum": "agent_trajectory"}
    old = [
        read_case("tau2", "a", **kind),
        read_case("tau2", "d", "Fail", **kind),
        read_case("tau2", "e", **kind),
    ]
    spares = [
        read_case("tau2", "e", **kind),  # a task that the set still has
        read_case("tau2", "b", **kind),
        read_case("tau2", "b", "Fail", **kind),
        read_case("tau2", "c", **kind),
    ]
    readings = every([*old, *spares], RIGHT, RIGHT) | every(old[:2], DOUBT, DOUBT)
    done = exchange(old, spares, readings)
    assert not done.missing
    assert [one["source"]["ref"] for one in done.cases] == ["c", "b", "e"]
    assert [one["truth"]["value"] for one in done.cases] == ["Pass", "Fail", "Pass"]


def test_the_same_task_type_comes_first_and_any_other_rather_than_none():
    def of(ref, kind):
        return read_case("ragtruth", ref, note={"task_type": kind})

    old = [of("1", "QA"), of("2", "Summary")]
    spares = [of("3", "Summary"), of("4", "Data2txt"), of("5", "QA")]
    readings = every(old, WRONG, WRONG) | every(spares, RIGHT, RIGHT)
    done = exchange(old, spares, readings)
    assert [one["source"]["ref"] for one in done.cases] == ["5", "3"]
    done = exchange(old, spares[:2], readings)
    assert [one["source"]["ref"] for one in done.cases] == ["4", "3"]


def test_a_pair_leaves_and_comes_as_one():
    def pair(ref):
        return [
            read_case("deep_evidence", ref, truth, "deep_evidence")
            for truth in ("Pass", "Fail")
        ]

    old, spares = [*pair("1"), *pair("2")], [*pair("3"), *pair("4")]
    readings = every([*old, *spares], RIGHT, RIGHT)
    readings[old[1]["id"]] = [WRONG, RIGHT]
    readings[spares[0]["id"]] = [DOUBT, DOUBT]
    done = exchange(old, spares, readings)
    assert [one["source"]["ref"] for one in done.cases] == ["4", "4", "2", "2"]
    assert [one["truth"]["value"] for one in done.cases] == ["Pass", "Fail"] * 2


# ── Files ──


@pytest.fixture
def files(tmp_path):
    """A set, its spares, a key and two readers, as they are after a reading."""
    old = [read_case("ragtruth", "1"), read_case("ragtruth", "2", "Fail")]
    spares = [read_case("ragtruth", "3")]
    names = {"x1": old[0], "x2": old[1], "x3": spares[0]}

    def write(name, rows):
        text = "".join(json.dumps(row) + "\n" for row in rows)
        (tmp_path / name).write_text(text)
        return tmp_path / name

    def answers(**given):
        return [
            {"id": name, "answer": answer, "clear": True, "reason": "x"}
            for name, answer in given.items()
        ]

    write.cases, write.spares, write.folder = old, spares, tmp_path
    write.key = tmp_path / "key.json"
    write.key.write_text(
        json.dumps(
            {
                name: {"case_id": one["id"], "case_sha": fingerprint(one)}
                for name, one in names.items()
            }
        )
    )
    write.set, write.spare = write("set", old), write("spares", spares)
    write.answers = answers
    write.a = write("a", answers(x1="Fail", x2="Fail", x3="Pass"))
    write.b = write("b", answers(x1="pass", x2=" fail", x3="PASS"))
    return write


def command(files, *answers):
    return main(
        [
            f"--cases={files.set}",
            f"--spares={files.spare}",
            f"--key={files.key}",
            "--answers",
            *map(str, answers),
            f"--out={files.folder / 'new'}",
        ]
    )


def test_the_command_writes_the_new_set(files, capsys):
    assert command(files, files.a, files.b) == 0
    new = load_cases(files.folder / "new")
    assert new == [{**files.spares[0], "id": files.cases[0]["id"]}, files.cases[1]]
    shown = capsys.readouterr().out
    assert "| ragtruth | pass | set | 1 | 1 | 1 | 0 |" in shown
    assert "| ragtruth | pass | spare | 1 | 0 | 0 | 0 |" in shown


def test_the_command_writes_nothing_while_something_is_missing(files, capsys):
    b = files("b", files.answers(x1="Pass", x2="Fail", x3="Fail"))
    assert command(files, files.a, b) == 1
    assert not (files.folder / "new").exists()
    shown = capsys.readouterr()
    assert "1 of ragtruth, grounding, pass" in shown.out
    assert "No set was written" in shown.err


@pytest.mark.parametrize(
    ("line", "told"),
    [
        ({"id": "x9"}, "b:4: there is no case x9"),
        ({"id": "x1"}, "b:4: x1 was read before in this file"),
        ({"id": "x4", "answer": "Maybe"}, "x4 cannot be answered with 'Maybe'"),
        ({"id": "x4", "answer": None}, "x4 cannot be answered with None"),
        ({"id": "x4", "clear": "yes"}, "`clear` of x4 is not true or false"),
    ],
)
def test_an_answer_that_does_not_fit_is_a_fault_with_its_place(files, line, told):
    more = read_case("ragtruth", "4")
    key = json.loads(files.key.read_text())
    key["x4"] = {"case_id": more["id"], "case_sha": fingerprint(more)}
    files.key.write_text(json.dumps(key))
    rows = [json.loads(row) for row in files.b.read_text().splitlines()]
    b = files("b", [*rows, {"answer": "Pass", "clear": True, **line}])
    with pytest.raises(BadReadings) as fault:
        load_readings([files.key], [b], [*files.cases, *files.spares, more])
    assert told in str(fault.value)


def test_a_case_that_has_changed_since_it_was_read_is_refused(files):
    changed = [{**files.cases[0], "licence": "MIT"}, files.cases[1], *files.spares]
    with pytest.raises(BadReadings, match="x1 is not the case that was read"):
        load_readings([files.key], [files.a], changed)


def test_the_table_counts_by_source_and_label():
    cases = [read_case("ragtruth", str(n)) for n in range(4)]
    given = ([RIGHT, RIGHT], [WRONG, WRONG], [RIGHT, WRONG], [DOUBT, DOUBT])
    readings = {one["id"]: r for one, r in zip(cases, given, strict=True)}
    assert table(cases, [], readings)[2:] == [
        "| ragtruth | pass | set | 4 | 3 | 2 | 1 |"
    ]
    assert Counter(map(stays, given)) == {False: 3, True: 1}
