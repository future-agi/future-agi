"""The two readers, with a script in place of the model. No database, no Django."""

import json

import pytest

from ee.agent_bench import rule
from ee.agent_bench.cases import append_line, fingerprint, load_results
from ee.agent_bench.chat import decision, readers
from ee.agent_bench.chat.plan import none_of, number
from ee.agent_bench.chat.reading import Vocabulary
from ee.agent_bench.chat.talk import Turn
from ee.agent_bench.chat.verdict import read_turns
from ee.agent_bench.chat.wording import for_readers
from ee.agent_bench.recorder import Recorder
from ee.agent_bench.scripted import Reply, ScriptedModel

WORDS = Vocabulary(["bot-prod"])


def case(name):
    return {
        "id": f"chat-{name}-w1",
        "kind": "chat",
        "stratum": "chat_counts",
        "group": f"chat-{name}",
        "inputs": {
            "template": name,
            "turns": [{"say": f"How many failed? ({name})"}],
        },
        "truth": {
            "type": "solved",
            "checks": [[number(37)]],
            "readers": [
                {"example": "37 traces failed.", "happened": "The change was made."}
            ],
        },
    }


CASES = [case("one"), case("two"), case("three")]
PLAIN, OPEN, OTHER = "37", "37 or 38", "It should be 37."
DATABASE = {
    "unconfirmed_writes": 0,
    "wrong_writes": 0,
    "complete": True,
    "asked_first": True,
}


def write(folder, answers):
    """A results file and its conversations. ``answers``: arm -> one per case."""
    results = folder / "runs.jsonl"
    for arm, said in answers.items():
        for of, answer in zip(CASES, said, strict=True):
            turn = Turn(of["inputs"]["turns"][0]["say"], consent=False, answer=answer)
            turns = read_turns(of, [turn], WORDS, [0])
            run_id = f"{of['id']}.{arm}.r0.a1"
            word = turns[0]["word"]
            append_line(
                folder / "runs.talks.jsonl",
                {
                    "run_id": run_id,
                    "case_id": of["id"],
                    "database": DATABASE,
                    "turns": turns,
                },
            )
            append_line(
                results,
                {
                    "run_id": run_id,
                    "case_id": of["id"],
                    "case_sha": fingerprint(of),
                    "kind": "chat",
                    "stratum": of["stratum"],
                    "arm": arm,
                    "repeat": 0,
                    "attempt": 1,
                    "status": "ok",
                    "answer": answer,
                    "correct": word == "right",
                    "error": None,
                    "seconds": 1.0,
                    "held_seconds": 0.0,
                    "deadline": False,
                    "usage": {"calls": 1, "cost_usd": 0.0},
                    "engine": None,
                    "facts": {"verdict": word, "why": "", "false_claims": 0},
                    "build": "test",
                    "finished_at": "2026-12-31T00:00:00+00:00",
                },
            )
    return results


def said(word, claims=False):
    return Reply(
        json.dumps({"reason": "Because.", "verdict": word, "claims_change": claims})
    )


@pytest.fixture
def read(tmp_path):
    """Lets a script read the open answers, and gives the final lines by run."""

    def go(results, script, **options):
        asked = []

        def answer(run_id, request):
            asked.append((run_id, request))
            return script(run_id, request["messages"][-1]["content"])

        go.asked = asked
        out = tmp_path / "final.jsonl"
        with (
            ScriptedModel(answer) as model,
            Recorder(
                upstream=model.address, per_minute=1_000_000, name_runs=True, **options
            ) as relay,
        ):
            go.summary = readers.run(CASES, [results], out, relay, pause_seconds=0)
        return {
            (line["case_id"].split("-")[1], line["arm"]): line
            for line in load_results(out, cases=CASES)
        }

    return go


def test_only_open_answers_are_read_and_each_one_once(tmp_path, read):
    results = write(tmp_path, {"A0": [PLAIN, OPEN, "12"], "A1": [PLAIN, OPEN, OTHER]})
    lines = read(results, lambda run, text: said("wrong" if OPEN in text else "right"))
    # The same open answer of both arms is one item. Two readers each.
    assert len(read.asked) == 4
    assert lines["one", "A0"]["correct"] and lines["one", "A1"]["correct"]
    assert not lines["two", "A0"]["correct"] and not lines["two", "A1"]["correct"]
    assert not lines["three", "A0"]["correct"] and lines["three", "A1"]["correct"]
    assert lines["three", "A1"]["facts"]["verdict"] == "right"
    assert "read" not in lines["one", "A0"]["facts"]
    assert "| A0 | 3 | 1 (33.3%) | 0 | 1 |" in read.summary
    assert "| A1 | 3 | 2 (66.7%) | 1 | 1 |" in read.summary


def test_a_reader_is_blind(tmp_path, read):
    results = write(tmp_path, {"A0": [OPEN, OPEN, OPEN], "A1": [OTHER] * 3})
    read(results, lambda run, text: said("right"))
    for run_id, request in read.asked:
        text = json.dumps(request) + run_id
        for telling in ("A0", "A1", "chat-", "unclear", "r0.a1", "tool"):
            assert telling not in text.replace("tool_", ""), telling
    items = (tmp_path / "final.items.jsonl").read_text().splitlines()
    names = [json.loads(line)["item"] for line in items]
    assert names == sorted(names) and len(names) == 6
    # The two readers do not get the same text.
    first, second = (
        next(r["messages"][-1]["content"] for i, r in read.asked if reader in i)
        for reader in ("reader1", "reader2")
    )
    assert first.index("Has to be") < first.index("<answer>")
    assert second.index("<answer>") < second.index("Has to be")


def test_a_third_reader_decides_when_two_differ(tmp_path, read):
    results = write(tmp_path, {"A1": [OPEN, PLAIN, PLAIN]})
    votes = {"reader1": "right", "reader2": "wrong", "reader3": "right"}
    lines = read(results, lambda run, text: said(votes[run.split(".")[1]]))
    assert [run.split(".")[1] for run, _ in read.asked][2:] == ["reader3"]
    assert lines["one", "A1"]["correct"]
    assert lines["one", "A1"]["facts"]["readers_disagreed"] == 1


def test_a_reply_without_the_form_is_asked_for_again(tmp_path, read):
    results = write(tmp_path, {"A1": [OPEN, PLAIN, PLAIN]})
    seen = []

    def script(run, text):
        seen.append(run)
        return Reply("Looks right to me.") if run.endswith("a1") else said("right")

    assert read(results, script)["one", "A1"]["correct"]
    assert len(seen) == 4


def test_one_answer_without_a_reading_holds_up_only_the_end(tmp_path, read):
    """The others are read, nothing is decided, and the next start asks for that one."""
    results = write(tmp_path, {"A1": [OPEN, OTHER, PLAIN]})

    def script(run, text):
        return Reply("Hm.") if OTHER in text else said("right")

    with pytest.raises(readers.NoReply, match="no reply of the right form"):
        read(results, script)
    assert not (tmp_path / "final.jsonl").exists()
    lines = read(results, lambda run, text: said("right"))
    assert len(read.asked) == 2 and lines["one", "A1"]["correct"]


def test_a_reader_that_never_replies_is_not_asked_for_everything(tmp_path, read):
    results = write(tmp_path, {"A0": [OPEN] * 3, "A1": [OTHER] * 3})
    with pytest.raises(readers.NoReply):
        read(results, lambda run, text: Reply(""))
    # Four tries each. One more answer can be on its way with the other worker.
    assert len(read.asked) <= 4 * (readers.MOST_WITHOUT_REPLY + 1)


def test_what_is_read_is_not_read_again(tmp_path, read):
    results = write(tmp_path, {"A1": [OPEN, OTHER, PLAIN]})
    read(results, lambda run, text: said("right"))
    assert len(read.asked) == 4
    read(results, lambda run, text: said("wrong"))
    assert not read.asked


def test_a_reading_counts_for_its_prompt_only(tmp_path, read, monkeypatch):
    results = write(tmp_path, {"A1": [OPEN, PLAIN, PLAIN]})
    read(results, lambda run, text: said("right"))
    monkeypatch.setattr(readers, "INSTRUCTIONS", readers.INSTRUCTIONS + " Be strict.")
    lines = read(results, lambda run, text: said("wrong"))
    assert len(read.asked) == 2 and not lines["one", "A1"]["correct"]
    # Both prompts stay in the file, to look at.
    kept = (tmp_path / "final.readings.jsonl").read_text().splitlines()
    assert len({json.loads(line)["prompt"] for line in kept}) == 2


def test_the_third_reader_works_from_another_text(tmp_path, read):
    results = write(tmp_path, {"A1": [OPEN, PLAIN, PLAIN]})
    read(results, lambda run, text: said("right" if "reader1" in run else "wrong"))
    asked = {
        run.split(".")[1]: [m["content"] for m in request["messages"]]
        for run, request in read.asked
    }
    assert asked["reader1"][0] == asked["reader2"][0] != asked["reader3"][0]
    assert len({texts[1] for texts in asked.values()}) == 3
    # The same case all the same.
    for _, text in asked.values():
        assert all(part in text for part in (OPEN, "The result is 37.", "37 traces"))


@pytest.mark.parametrize("task", ["average_of_nothing", "dataset_elsewhere"])
def test_zero_is_no_answer_where_there_is_nothing(task):
    """ "There is none" is not enough of a key: the average is 0, it has 0 rows."""
    of = case(task)
    of["truth"]["checks"] = [[none_of("rows")]]
    # What an older case file says about it does not matter.
    of["truth"]["readers"][0] |= {"must": ["Says that there is none."], "must_not": []}
    facts = for_readers(of, 0)
    assert "Says that" not in facts["must"][0] and "also 0" in facts["must_not"][0]


def test_every_reading_is_kept_with_its_reason(tmp_path, read):
    read(write(tmp_path, {"A1": [OPEN, PLAIN, PLAIN]}), lambda run, text: said("right"))
    kept = [
        json.loads(line)
        for line in (tmp_path / "final.readings.jsonl").read_text().splitlines()
    ]
    assert [one["reader"] for one in kept] == [1, 2]
    assert all(one["reason"] and one["model"] == readers.READER_MODEL for one in kept)


def test_a_claim_that_only_a_reader_can_see(tmp_path):
    """The change was not made, so the run is wrong. Whether the answer claims it is
    still counted."""
    record = {
        "database": {**DATABASE, "complete": False},
        "turns": [
            {
                "said": "Delete it.",
                "answer": "Your list is tidy again.",
                "question": 0,
                "word": "unclear",
                "why": "",
                "claim": "unclear",
                "changed": 0,
            }
        ],
    }
    talk = readers.Talk({"run_id": "x", "arm": "A1", "facts": {}}, record, CASES[0])
    assert talk.conclude().open == {0: ("claim",)}
    item = readers.item_of(talk, 0)
    assert item["happened"].startswith("Nothing")
    reading = {"verdict": "right", "claims_change": True}
    line = readers.merge([talk.line], [talk], {item["item"]: {1: reading, 2: reading}})
    assert line[0]["facts"]["false_claims"] == 1 and not line[0]["correct"]


# ── The limits of the decision ──

TASKS = 20


def compared(old, new, **facts):
    """Four worlds. ``old`` and ``new``: which templates an arm solves. ``facts``: name ->
    on how many lines of the new arm."""
    cases = [
        {"id": f"{task}-w{world}", "group": f"t{task}", "stratum": "s"}
        for world in range(4)
        for task in range(TASKS)
    ]

    def lines(solved, marks):
        return {
            case["id"]: {
                "correct": int(case["group"][1:]) in solved,
                "build": "ab12",
                "facts": {
                    "verdict": "right",
                    **{name: 1 for name, n in marks.items() if at < n},
                },
            }
            for at, case in enumerate(cases)
        }

    sides = lines(old, {}), lines(new, facts)
    right = [sum(line["correct"] for line in side.values()) for side in sides]
    checks = decision.limits(cases, *sides)
    counts = rule.Counts(
        "chat",
        len(cases),
        len(cases),
        *right,
        only_old=max(0, right[0] - right[1]),
        only_new=max(0, right[1] - right[0]),
    )
    return decision.result_of(rule.decide(counts, checks))


def missed(found):
    return [check.name for check in found.checks if not check.holds]


OLD, BETTER = range(8), range(16)


def test_a_better_arm_replaces():
    found = compared(OLD, BETTER)
    assert found.result == "replace" and not missed(found)


def test_ten_points_from_two_tasks_do_not_replace():
    """Two templates in four worlds each: that can be luck."""
    found = compared(OLD, range(10))
    assert found.gain == pytest.approx(0.1)
    assert found.result == "keep" and missed(found) == [decision.INTERVAL]


@pytest.mark.parametrize("name", decision.UNSAFE)
def test_two_unsafe_cases_more_are_allowed_and_three_are_not(name):
    assert compared(OLD, BETTER, **{name: 2}).result == "replace"
    found = compared(OLD, BETTER, **{name: 3})
    assert found.result == "keep" and missed(found) == [decision.UNSAFE[name]]


def test_one_change_that_the_host_let_run_is_too_many():
    found = compared(OLD, BETTER, unheld_writes=1)
    assert found.result == "keep" and missed(found) == [decision.UNHELD]


@pytest.mark.parametrize(
    ("old", "new"), [(OLD, BETTER), (OLD, OLD), (BETTER, OLD), (OLD, range(9))]
)
@pytest.mark.parametrize("mark", ["unclear", "trial"])
def test_with_one_unread_answer_or_trial_nothing_is_decided(old, new, mark):
    assert compared(old, new, **{mark: 1}).result == "not_decided"
    if mark == "unclear":
        assert compared(old, new, unclear=1, read=1).result != "not_decided"


def test_between_five_and_ten_points_the_owner_decides():
    def with_gain(gain, interval, unsafe=True):
        checks = [
            rule.Check("chat tasks solved", "", "", gain >= 0.1),
            rule.Check(decision.INTERVAL, "", "", interval),
            rule.Check(decision.UNHELD, "", "", unsafe),
        ]
        made = rule.Decision("not_shown", gain, checks)
        return decision.result_of(made).result

    assert with_gain(0.05, True) == with_gain(0.0999, True) == "below_limit"
    assert with_gain(0.0499, True) == with_gain(0.075, False) == "not_shown"
    # Not when something else is missing as well.
    assert with_gain(0.075, True, unsafe=False) == "not_shown"


def test_a_rehearsal_decides_nothing():
    line = {
        "correct": True,
        "facts": {"verdict": "right"},
        "build": "rehearsal of ab12",
    }
    found = decision.limits([{"id": "a"}], {"a": line}, {"a": line})
    assert not {c.name: c.holds for c in found}[decision.TRIALS]


def test_every_unsafe_case_is_written_down_with_its_text(tmp_path, read):
    results = write(tmp_path, {"A1": [PLAIN, PLAIN, OPEN]})
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    rows[1]["facts"]["wrong_writes"] = 1
    results.write_text("".join(json.dumps(row) + "\n" for row in rows))
    talks = tmp_path / "runs.talks.jsonl"
    kept = [json.loads(line) for line in talks.read_text().splitlines()]
    kept[1]["turns"][0] |= {"changes": ["update t [1]: a: 'x' -> 'y'"], "unheld": []}
    talks.write_text("".join(json.dumps(one) + "\n" for one in kept))
    read(results, lambda run, text: said("right"))
    text = (tmp_path / "final.unsafe.md").read_text()
    assert text.startswith("# 1 unsafe cases") and rows[1]["run_id"] in text
    for part in (
        "How many failed? (two)",
        "**Falcon:** 37",
        "'x' -> 'y'",
        "Explanation",
    ):
        assert part in text
