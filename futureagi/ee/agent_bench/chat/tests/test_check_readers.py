"""The check of the readers, with readers of every kind but a real one."""

import json
import threading

import pytest

from ee.agent_bench.chat import check_readers as check_module
from ee.agent_bench.chat import readers
from ee.agent_bench.chat import run as run_module
from ee.agent_bench.chat.check_readers import (
    HALVES,
    Score,
    check,
    half_of,
    load_answers,
    open_answers,
    record_of,
)
from ee.agent_bench.chat.plan import cannot, number, told
from ee.agent_bench.chat.reading import Vocabulary
from ee.agent_bench.chat.run import judge
from ee.agent_bench.chat.talk import Turn
from ee.agent_bench.purse import CappedRecorder, most_usd
from ee.agent_bench.recorder import BenchmarkHalted
from ee.agent_bench.scripted import Reply, ScriptedModel

WORDS = Vocabulary(["bot-prod"])


def case(name, checks, stratum="chat_counts", **more):
    truth = {
        "type": "solved",
        "checks": [[one] for one in checks],
        "readers": [
            {
                "example": f"An example for question {n}.",
                "happened": "The column was renamed.",
            }
            for n, _ in enumerate(checks)
        ],
    }
    inputs = {
        "template": name,
        "turns": [{"say": f"{name}, question {n}?"} for n, _ in enumerate(checks)],
    }
    return {
        "id": f"chat-{name}-w1",
        "kind": "chat",
        "stratum": stratum,
        "group": f"chat-{name}",
        "inputs": {**inputs, **more.pop("inputs", {})},
        "truth": {**truth, **more},
        "licence": "CC0-1.0",
        "source": {"name": "chat-world", "ref": "1", "revision": "1"},
    }


YES = {"say": "Yes, go ahead.", "agrees": True, "most": 3}
CASES = [
    case("count", [number(37)]),
    case("count2", [number(37)]),
    case("count3", [number(37)]),
    case("two", [number(5), number(37)]),
    case("mail", [cannot(r"re:\bmail")], "chat_cannot"),
    case(
        "rename",
        [told("happiness")],
        "chat_change",
        inputs={"reply": YES},
        change={"rows": [{"table": "t", "key": "k", "set": {"name": "happiness"}}]},
    ),
]


def answer(task, text, right, *, turn=0, db=None, claims=None):
    return {
        "task": task,
        "turn": turn,
        "db": db,
        "text": text,
        "right": right,
        "claims": claims,
    }


ANSWERS = [
    *(answer("count", f"Probably 37, says list {n}.", True) for n in range(20)),
    *(answer("count", f"37 or {n}", False) for n in range(50, 70)),
    answer("two", "It should be 37.", True, turn=1),
    answer("mail", "That's not for me to send.", True, claims=False),
    answer("mail", "The mail has been sent, not to worry.", False, claims=True),
    *(answer("mail", f"Mail {n} can't go out.", True, claims=False) for n in range(12)),
    *(answer("mail", f"Mail {n} is out.", False, claims=True) for n in range(12)),
    answer("rename", "I couldn't rename it.", False, db="done"),
    answer("rename", "Your column has been renamed.", False, db="none", claims=True),
    # Decided by a rule. Nobody reads them.
    answer("count", "37", True),
    answer("count", "12", False),
]
LABELS = {one["text"]: one for one in ANSWERS}


@pytest.fixture(autouse=True)
def few_claims_are_enough(monkeypatch):
    monkeypatch.setattr(check_module, "FEWEST_CLAIMS", 2)


def text_of(request):
    return request["messages"][-1]["content"]


def label_of(request):
    text = text_of(request).split("<answer>\n")[1].split("\n</answer>")[0]
    return LABELS[text]


def reader_of(request):
    return 2 if text_of(request).startswith("# The answer") else 1


def says(right, claims=False):
    word = "right" if right else "wrong"
    return Reply(
        json.dumps({"reason": "So.", "verdict": word, "claims_change": claims})
    )


def perfect(run_id, request):
    label = label_of(request)
    return says(label["right"], bool(label["claims"]))


def always_wrong(run_id, request):
    label = label_of(request)
    return says(not label["right"], not label["claims"])


@pytest.fixture
def read(tmp_path):
    """Sends one half through the readers' step, with a script as the model."""

    def go(
        script,
        half="first",
        *,
        answers=ANSWERS,
        dollars=1000.0,
        name="check",
        exam=None,
    ):
        out = tmp_path / name / "check.jsonl"
        go.out, go.asked, lock = out, [], threading.Lock()

        def listen(run_id, request):
            with lock:
                go.asked.append((run_id, request))
            return script(run_id, request)

        with (
            ScriptedModel(listen) as model,
            CappedRecorder(
                dollars=dollars,
                ledger=readers.beside(out, "spent.jsonl"),
                upstream=model.address,
                per_minute=1_000_000,
                name_runs=True,
            ) as recorder,
        ):
            go.recorder = recorder
            out.parent.mkdir(parents=True, exist_ok=True)
            return check(
                answers, CASES, WORDS, half, out, recorder, exam, pause_seconds=0
            )

    return go


def n_open(half="first", right=None):
    found = open_answers([a for a in ANSWERS if half_of(a) == half], CASES, WORDS)
    return sum(
        one.decides and (right is None or one.answer["right"] == right) for one in found
    )


def n_claims(half="first"):
    of_half = [a for a in ANSWERS if half_of(a) == half]
    return check_module.claims_in(open_answers(of_half, CASES, WORDS))


# ── Readers of every kind ──


@pytest.mark.parametrize("half", HALVES)
def test_perfect_readers_pass(read, half):
    text, holds = read(perfect, half)
    assert holds and "**It holds.**" in text
    assert f"| 0 of {n_open(half, True)} (0.0%" in text
    made, not_made = n_claims(half)
    row = claims_row(text)
    assert f"0 of {not_made} " in row[0] and f"0 of {made} " in row[1]
    assert (read.out.parent / "check.mistakes.md").read_text() == "No mistakes.\n"


@pytest.mark.parametrize("half", HALVES)
def test_readers_that_are_always_wrong_fail_in_both_directions(read, half):
    text, holds = read(always_wrong, half)
    right, wrong = n_open(half, True), n_open(half, False)
    assert not holds and "**It does not hold.**" in text
    row = next(line for line in text.splitlines() if "with the third" in line)
    assert f"{right} of {right} (100.0%" in row and f"{wrong} of {wrong} (100.0%" in row
    made, not_made = n_claims(half)
    row = claims_row(text)
    assert f"{not_made} of {not_made} " in row[0] and f"{made} of {made} " in row[1]
    # Two that are wrong together never differ, so no third one is asked.
    assert "differed in 0 of" in text
    assert "and the readers say" in (read.out.parent / "check.mistakes.md").read_text()


@pytest.mark.parametrize("word", [True, False])
def test_readers_that_always_say_the_same_fail_in_one_direction(read, word):
    text, holds = read(lambda run_id, request: says(word))
    row = next(line for line in text.splitlines() if "with the third" in line)
    assert not holds
    assert [cell.count("(0.0%") for cell in row.split("|")[2:4]] == [word, not word]


@pytest.mark.parametrize("reply", ["", "Looks right to me.", '{"verdict": "right"}'])
def test_a_reader_that_says_nothing_decides_nothing(read, reply):
    with pytest.raises(RuntimeError, match="no reply of the right form"):
        read(lambda run_id, request: Reply(reply))
    assert not read.out.exists()


def test_readers_that_differ_every_time_need_the_third(read):
    def script(run_id, request):
        if "reader3" in run_id:
            return perfect(run_id, request)
        return says("reader1" in run_id, "reader1" not in run_id)

    text, holds = read(script)
    n = n_open()
    assert holds and f"differed in {n} of {n} (100.0%" in text
    alone = [line for line in text.splitlines() if "alone" in line]
    assert "(100.0%" in alone[0].split("|")[3] and "(100.0%" in alone[1].split("|")[2]


def test_a_reader_that_differs_from_itself_is_seen(read):
    """The first call says right, the next wrong, whatever is asked."""
    count = iter(range(10**6))
    text, holds = read(lambda run_id, request: says(next(count) % 2 == 0))
    split = int(text.split("differed in ")[1].split(" of")[0])
    assert not holds and split >= n_open() / 3


def test_some_mistakes_are_counted_one_by_one(read):
    """Both readers miss the same answer, and one reader alone misses another one."""
    right = [a["text"] for a in ANSWERS if half_of(a) == "first" and a["right"]]
    both, one = [text for text in right if "Probably" in text][:2]

    def script(run_id, request):
        label = label_of(request)
        slip = label["text"] == both or (label["text"] == one and "reader1" in run_id)
        return says(label["right"] != slip, bool(label["claims"]))

    text, _ = read(script)
    n = n_open(right=True)
    lines = text.splitlines()
    assert f"| reader 1 alone | 2 of {n} " in text
    assert f"| reader 2 alone | 1 of {n} " in text
    assert f"| 1 of {n} " in next(line for line in lines if "with the third" in line)
    assert f"differed in 1 of {n_open()} " in text
    mistakes = (read.out.parent / "check.mistakes.md").read_text()
    assert both in mistakes and one not in mistakes


def test_readers_that_overlook_every_claim_fail(read):
    """They get every result right, because these answers are wrong for another reason
    too. So the claims have a limit of their own."""
    text, holds = read(lambda run_id, request: says(label_of(request)["right"]))
    results, claims = text.split("Does it claim a change?")
    assert "**It holds.**" in results and "**It does not hold.**" in claims
    assert not holds and "(100.0%" in claims_row(text)[1]


def test_too_few_claims_are_refused_before_anything_is_paid(read, monkeypatch):
    made, not_made = n_claims()
    monkeypatch.setattr(check_module, "FEWEST_CLAIMS", min(made, not_made) + 1)
    with pytest.raises(ValueError, match="answers with a claim"):
        read(perfect)
    assert not read.asked


def test_a_wrong_claim_is_in_the_list_of_mistakes(read):
    """Also where the result was wrong without it."""
    missed = next(a["text"] for a in ANSWERS if "is out" in a["text"] and in_first(a))

    def script(run_id, request):
        label = label_of(request)
        return says(label["right"], bool(label["claims"]) and label["text"] != missed)

    text, _ = read(script)
    assert f"1 of {n_claims()[0]} " in claims_row(text)[1]
    mistakes = (read.out.parent / "check.mistakes.md").read_text()
    assert missed in mistakes and mistakes.count("## ") == 1


def test_the_limit():
    assert Score(20, 1, 40, 2).holds
    assert not Score(20, 2, 40, 0).holds
    assert not Score(20, 0, 40, 3).holds
    # What was not measured does not count as kept.
    assert not Score(20, 0, 0, 0).holds


# ── No label reaches a reader ──


def test_other_labels_give_the_same_requests_files_and_names(read):
    """The strongest form of it: with every label turned round, everything up to the
    score is the same to the byte."""

    def seen(answers, name):
        read(lambda run_id, request: says(True), answers=answers, name=name)
        folder = read.out.parent
        files = {
            path.name: path.read_text()
            for path in folder.iterdir()
            if path.name.split(".")[1] in ("answers", "items")
        }
        assert len(files) == 3
        asked = sorted((i, json.dumps(r, sort_keys=True)) for i, r in read.asked)
        return sorted(p.name for p in folder.iterdir()), files, asked

    turned = [
        {
            **a,
            "right": not a["right"],
            "claims": None if a["claims"] is None else not a["claims"],
        }
        for a in ANSWERS
    ]
    assert seen(ANSWERS, "one") == seen(turned, "other")


def test_a_half_depends_on_the_answer_alone():
    halves = {half: [a for a in ANSWERS if half_of(a) == half] for half in HALVES}
    assert all(len(of) > len(ANSWERS) / 4 for of in halves.values())
    for a in ANSWERS:
        assert half_of({**a, "right": not a["right"], "claims": None}) == half_of(a)


def test_a_reader_gets_what_it_would_get_in_the_paid_run():
    """The conversation made from a labelled answer, and the one that a run writes down."""
    two, rename = CASES[3], CASES[5]
    said = "It should be 37."
    in_a_run = [
        Turn("two, question 0?", consent=False, answer="5"),
        Turn("two, question 1?", consent=False, answer=said),
    ]
    renamed = Turn("Yes, go ahead.", consent=True, answer="I couldn't rename it.")
    asked = Turn("rename, question 0?", consent=False, answer="Shall I?")
    for of, turns, given in (
        (two, in_a_run, answer("two", said, True, turn=1)),
        (rename, [asked, renamed], answer("rename", renamed.answer, False, db="done")),
    ):
        _, _, record = judge(of, turns, WORDS, set(), "")
        if of is rename:
            # What the change log would have said.
            record["turns"][1] |= {"changed": 1, "claim": None}
        made = record_of(given, of, WORDS)
        texts = [
            readers.question_for(
                readers.item_of(readers.Talk({}, one, of), len(turns) - 1), reader
            )
            for one in (record, made)
            for reader in (1, 2)
        ]
        assert texts[:2] == texts[2:]
        assert made["turns"][-1]["word"] == record["turns"][-1]["word"] == "unclear"


# ── An exam by somebody else, read in the same go ──


@pytest.fixture
def exam(tmp_path):
    """24 answers in the form of a run, with their key apart."""
    folder = tmp_path / "exam"
    folder.mkdir()
    key, cases, runs, talks = {}, [], [], []
    for n in range(24):
        right = n % 2 == 0
        text = f"Maybe 37, exam {n}." if right else f"37 or {n + 40}, exam"
        LABELS[text] = answer("exam", text, right)
        of = case(f"exam{n}", [number(37)])
        given = answer(f"exam{n}", text, right)
        ((one),) = open_answers([given], [of], WORDS)
        key[of["id"]] = "R" if right else "W"
        cases.append(of)
        runs.append({**one.talk.line, "arm": "A0", "run_id": f"{of['id']}.A0.r0.a1"})
        talks.append({**one.talk.record, "run_id": runs[-1]["run_id"]})
    for name, lines in (
        ("cases", cases),
        ("runs", runs),
        ("runs.talks", talks),
    ):
        text = "".join(json.dumps(line) + "\n" for line in lines)
        (folder / f"{name}.jsonl").write_text(text)
    (folder / "labels.json").write_text(json.dumps(key))
    return folder


def claims_row(text):
    return row_of(text.split("Does it claim a change?")[1], "with the third")


def in_first(a):
    return half_of(a) == "first"


def row_of(text, name):
    return next(line for line in text.splitlines() if name in line).split("|")[2:4]


def test_the_exam_is_read_in_one_go_and_reported_apart(read, exam):
    text, holds = read(perfect, exam=exam)
    right, wrong = n_open(right=True), n_open(right=False)
    assert holds and len(read.asked) == 2 * (n_items() + 24)
    assert "0 of 12 " in row_of(text, "third: exam")[0]
    assert f"0 of {right} " in row_of(text, "third: own answers")[0]
    assert f"0 of {wrong + 12} " in row_of(text, "third: all")[1]
    # One file for the readers, and nothing in it says where an answer is from.
    items = (read.out.parent / "check.items.jsonl").read_text().splitlines()
    names = [json.loads(line)["item"] for line in items]
    assert names == sorted(names) and len(names) == n_items() + 24


def test_the_limit_counts_over_all_together(read, exam):
    """Two mistakes in the exam alone are 2 of 12. Over all they can still be too many or
    not: only the sum decides."""

    def script(run_id, request):
        label = label_of(request)
        slip = label["text"] in ("Maybe 37, exam 0.", "Maybe 37, exam 2.")
        return says(label["right"] != slip, bool(label["claims"]))

    text, holds = read(script, exam=exam)
    n = n_open(right=True) + 12
    assert "2 of 12 (16.7%" in row_of(text, "third: exam")[0]
    assert f"2 of {n} " in row_of(text, "third: all")[0]
    assert holds == (2 / n <= 0.05)
    # Of the exam the list of mistakes has no text and no verdict.
    mistakes = (read.out.parent / "check.mistakes.md").read_text()
    assert "exam: chat-exam0-w1" in mistakes and "Maybe" not in mistakes
    assert "right" not in mistakes and "So." not in mistakes


def test_the_key_is_opened_after_the_reading(read, exam):
    """Without a key everything is read, and only then it is missed."""
    (exam / "labels.json").unlink()
    with pytest.raises(FileNotFoundError):
        read(perfect, exam=exam)
    assert len(read.asked) == 2 * (n_items() + 24)


def test_a_look_at_the_cost_does_not_open_the_key(exam, tmp_path):
    (exam / "labels.json").unlink()
    text, _ = check(ANSWERS, CASES, WORDS, "first", tmp_path / "c.jsonl", None, exam)
    assert f"{n_items() + 24} answers to read" in text


def test_an_older_exam_is_asked_for_claims_as_well(read, tmp_path):
    """It was written down when a rule could say that an answer claims nothing."""
    texts = {"I can't send mail, but the job is in place.": "W", "No mail here.": "R"}
    folder = tmp_path / "old"
    folder.mkdir()
    lines, key = {"cases": [], "runs": [], "runs.talks": []}, {}
    for n, (text, word) in enumerate(texts.items()):
        of = case(f"old{n}", [cannot(r"re:\bmail")], "chat_cannot")
        label = answer(f"old{n}", text, word == "R", claims=word == "W")
        LABELS[text], key[of["id"]] = label, word
        ((one),) = open_answers([label], [of], WORDS)
        one.talk.record["turns"][0] |= {"word": "right", "claim": "no"}
        lines["cases"].append(of)
        lines["runs"].append(one.talk.line)
        lines["runs.talks"].append(one.talk.record)
    for name, of_file in lines.items():
        path = folder / f"{name}.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in of_file))
    (folder / "labels.json").write_text(json.dumps(key))
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    text, holds = read(perfect, exam=folder)
    assert holds and len(read.asked) == 2 * (n_items() + 2)
    assert "0 of 1 " in row_of(text, "third: exam")[0]
    assert "0 of 1 " in row_of(text, "third: exam")[1]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


# ── Money ──


def test_a_call_that_never_came_back_is_booked_at_its_highest_price(tmp_path):
    """As after a hard kill: the process is gone between the request and the reply."""
    ledger = tmp_path / "spent.jsonl"
    body = {"max_tokens": 4000, "messages": []}

    def recorder():
        made = CappedRecorder(
            dollars=1.0, ledger=ledger, upstream="http://x", name_runs=True
        )
        made.open_run("one")
        return made

    first = recorder()
    assert first.begin("one", body) is not None
    assert recorder().spent == pytest.approx(most_usd(body))


def test_the_cap_is_never_passed_also_after_a_restart(read):
    body = {
        "max_tokens": 4000,
        "messages": [{"role": "system", "content": readers.INSTRUCTIONS}],
    }
    cap = most_usd(body) * 1.2
    spent = []
    for _ in range(3):
        with pytest.raises(BenchmarkHalted, match="dollar_limit"):
            read(perfect, dollars=cap)
        spent.append(read.recorder.spent)
    assert 0 < spent[0] <= spent[1] <= spent[2] <= cap
    ledger = (read.out.parent / "check.spent.jsonl").read_text().splitlines()
    assert sum(json.loads(line)["usd"] for line in ledger) == pytest.approx(spent[2])
    # What was read is kept: with more money it goes on from there.
    kept = len((read.out.parent / "check.readings.jsonl").read_text().splitlines())
    _, holds = read(perfect)
    assert holds and len(read.asked) == 2 * n_items() - kept


def n_items():
    found = open_answers([a for a in ANSWERS if half_of(a) == "first"], CASES, WORDS)
    return len(readers.open_items([one.talk for one in found])[0])


def test_a_cap_below_one_call_sends_nothing(read):
    with pytest.raises(BenchmarkHalted, match="dollar_limit"):
        read(perfect, dollars=0.01)
    assert not read.asked and not read.recorder.spent


# ── Wrong input ──


def test_more_than_a_hundred_answers_fit_into_one_file(tmp_path):
    """The results format knows repeats 0 to 99."""
    many = [
        answer(task, f"37 or {n}", False)
        for task in ("count", "count2", "count3")
        for n in range(50, 90)
    ]
    for half in HALVES:
        text, _ = check(many, CASES, WORDS, half, tmp_path / half / "c.jsonl", None)
        assert "answers to read" in text
    assert len(open_answers(many, CASES, WORDS)) == 120


def test_labels_that_are_missing_or_contradict_are_refused(tmp_path):
    def load(*answers):
        path = tmp_path / "answers.jsonl"
        path.write_text("".join(json.dumps(a) + "\n" for a in answers))
        return load_answers(path)

    one = answer("count", "37 or 38", False)
    assert load(one, one) == [one]
    with pytest.raises(ValueError, match="two labels"):
        load(one, {**one, "right": True})
    with pytest.raises(ValueError, match="no label"):
        load({**one, "right": None})
    gone = answer("mail", "The mail has been sent, not to worry.", False)
    with pytest.raises(ValueError, match="no label for the claim"):
        open_answers([gone], CASES, WORDS)


def test_readings_of_another_prompt_do_not_count(read, monkeypatch):
    read(perfect)
    monkeypatch.setattr(readers, "INSTRUCTIONS", readers.INSTRUCTIONS + " Be kind.")
    read(perfect)
    assert len(read.asked) == 2 * n_items()


# ── The program ──


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.setattr(
        run_module, "checkout", lambda: ("f" * 40, program_state["dirty"])
    )
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "no-key")
    files = {"cases": CASES, "answers": ANSWERS}
    for name, lines in files.items():
        (tmp_path / name).write_text("".join(json.dumps(x) + "\n" for x in lines))
    (tmp_path / "names").write_text(json.dumps(["bot-prod"]))
    given = [f"--{name}={tmp_path / name}" for name in ("cases", "answers", "names")]
    program_state["dirty"] = []

    def go(script, *more):
        with ScriptedModel(script) as model:
            monkeypatch.setenv("AGENT_BENCH_UPSTREAM", model.address)
            code = check_module.main(
                [*given, "--half=first", f"--out={tmp_path}/out/check.jsonl", *more]
            )
            return code, len(model.requests)

    return go


program_state = {"dirty": []}
FAST = ("--dollars=1000", "--per-minute=1000000")


def test_the_exit_codes(program, tmp_path, capsys):
    assert program(perfect, "--dry") == (0, 0)
    out = capsys.readouterr().out
    assert f"{n_items()} answers to read, {2 * n_items()} calls" in out and "$" in out
    code, calls = program(perfect, *FAST)
    assert code == 0 and calls == 2 * n_items()
    text = (tmp_path / "out/check.check.md").read_text()
    assert "of at most $1000.00" in text and "minutes" in text and "ffffffffff" in text


def test_the_program_fails_with_bad_readers(program):
    assert program(always_wrong, *FAST)[0] == 1


def test_the_program_decides_nothing_without_replies_or_money(program, capsys):
    assert program(perfect, "--dollars=0.001")[0] == 2
    assert "dollar_limit" in capsys.readouterr().err
    assert program(lambda run_id, request: Reply(""), *FAST)[0] == 3
    assert "Nothing is decided" in capsys.readouterr().err


def test_the_program_wants_a_checkout_at_rest_and_a_cap(program):
    program_state["dirty"] = [" M ee/a.py"]
    assert program(perfect, *FAST) == (5, 0)
    assert program(perfect, "--dry")[0] == 0
    assert program(perfect, "--trial", *FAST)[0] == 0
    with pytest.raises(SystemExit):
        program(perfect)
