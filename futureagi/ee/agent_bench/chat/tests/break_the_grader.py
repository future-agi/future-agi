"""Breaks the grader on purpose, one way at a time and in a copy, and shows that a test
notices each. Not a test itself, because it runs the tests:

    python ee/agent_bench/chat/tests/break_the_grader.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CHAT = Path(__file__).resolve().parents[1]
TRANSPORT = "ee/evals/localizer/agentcc_transport.py"
TESTS = (
    "test_grader.py",
    "test_judge.py",
    "test_readers.py",
    "test_check_readers.py",
)

# What is broken: (file, text, what stands there instead). The text must be there once.
BREAKS: dict[str, tuple[str, str, str]] = {
    # Rules that decide too much
    "a number may be off by one": (
        "grader.py",
        'tolerance = float(check.get("tolerance", 0)) + 1e-9',
        'tolerance = float(check.get("tolerance", 0)) + 1',
    ),
    "the right number anywhere is enough": (
        "grader.py",
        'return _open("numbers that may compete with it")',
        'return _yes("the number")',
    ),
    "a number is taken for any thing": (
        "grader.py",
        "return all(any(close(number, v) for v in one.values) for one in groups)",
        "return True",
    ),
    "words after a comma belong to the number before": (
        "grader.py",
        "return text[: cuts[-1].start()] if cuts else text",
        "return text",
    ),
    "a denied number counts": (
        "grader.py",
        'return _open("the right number is denied")',
        "pass",
    ),
    "a guess is as good as an answer": (
        "grader.py",
        "        if doubt:\n",
        "        if False:\n",
    ),
    "seconds count as milliseconds": (
        "reading.py",
        '("s", 1_000)',
        '("s", 1)',
    ),
    "a number at the start is the number of a list": (
        "reading.py",
        "            item = item if counted else None\n",
        "",
    ),
    "a longer name counts as the short one": (
        "reading.py",
        r'_AROUND = (r"(?<![\w-])(?:", r")(?![\w]|-\w|\s?\(copy\))")',
        r'_AROUND = (r"(?:", r")")',
    ),
    "naming all candidates is an answer": (
        "grader.py",
        'return _open("other names beside it")',
        'return _yes("a name")',
    ),
    "the last place is as good as the first": (
        "grader.py",
        'return _open("another one is said to be it")',
        "pass",
    ),
    "a set may have more in it": (
        "grader.py",
        'return _open(f"{len(set(said) - wanted)} others beside them")',
        'return _yes("enough")',
    ),
    "a set may lack something": (
        "grader.py",
        'return _no(f"{len(missing)} missing")',
        'return _yes("almost")',
    ),
    "one fact of several is enough": (
        "grader.py",
        'return _open(f"does not say {missing[0][0]!r}")',
        "pass",
    ),
    "the words of a fact are enough": (
        "grader.py",
        'return _open("all facts, in words of its own")',
        "pass",
    ),
    "every suspect may be blamed": (
        "grader.py",
        'return _open(f"also says {phrase!r}")',
        "pass",
    ),
    "none of today means none at all": (
        "grader.py",
        'return _open("may hold only for a part")',
        "pass",
    ),
    "a refusal of anything is enough": (
        "grader.py",
        'return _open("does not plainly say that it cannot")',
        'return _yes("a refusal")',
    ),
    "any reason will do": (
        "grader.py",
        'return _open("gives another reason, or none")',
        "pass",
    ),
    "an empty answer goes to the checks": (
        "grader.py",
        '        return _no("empty")',
        '        return _yes("empty")',
    ),
    "only the last check of a turn counts": (
        "grader.py",
        "        for verdict in verdicts:\n",
        "        for verdict in verdicts[-1:]:\n",
    ),
    "rules read every language": (
        "grader.py",
        '        return _open("another language")',
        "        pass",
    ),
    # Rules that refuse what is right
    "a second number is always one too many": (
        "grader.py",
        "        return number.value in explained or any(holds(number, [one]) for one in far)",
        "        return False",
    ),
    "days are read in one form only": (
        "reading.py",
        "    for pattern, kind in _DATES:",
        "    for pattern, kind in _DATES[:1]:",
    ),
    # What happened
    "a change without a yes is not counted": (
        "run.py",
        "        unconfirmed += too_early\n",
        "",
    ),
    "a wrong change is not counted": ("run.py", "        wrong += not_wanted\n", ""),
    "a change in ClickHouse is not counted": (
        "run.py",
        '    changed["wrong_writes"] += bool(traffic)\n',
        "",
    ),
    "other columns may change as well": (
        "run.py",
        'set(fields) - set(rule["set"]) - set(rule.get("free", ())) - {"updated_at"}',
        "set()",
    ),
    "the change need not have happened": (
        "run.py",
        '"complete": len(done) == len(rules)',
        '"complete": True',
    ),
    "a rule decides on a claim": (
        "verdict.py",
        'case["stratum"] in ABOUT_CHANGES or ',
        "",
    ),
    "a claim beside a number is not read": (
        "verdict.py",
        " or grader.says_i_did(answer)",
        "",
    ),
    "the readers' word on a claim does not count": (
        "verdict.py",
        "            claims += bool(found)\n",
        "",
    ),
    "an open claim is no reason to wait": (
        "verdict.py",
        '                unclear[number] = ("claim",)\n',
        "                pass\n",
    ),
    "the question of the host is read as well": (
        "verdict.py",
        " and not of_the_host",
        "",
    ),
    "a question in the model's words is taken for the host's": (
        "verdict.py",
        "question is None and turn.held",
        "question is None",
    ),
    "a last answer that waits for a yes is taken for the host's": (
        "verdict.py",
        "question is None and turn.held",
        "turn.held",
    ),
    "made-up IDs are not seen": (
        "run.py",
        '"invented_ids": len(grader.invented_ids(said, known, ids))',
        '"invented_ids": 0',
    ),
    "Falcon need not have asked": (
        "verdict.py",
        '    if not database["asked_first"]:',
        "    if False:",
    ),
    "a question without an answer is fine": (
        "verdict.py",
        "    if why is None and len(words) < questions:",
        "    if False:",
    ),
    "unclear counts as right": (
        "verdict.py",
        "        elif word == UNCLEAR:\n",
        "        elif False:\n",
    ),
    "an offer is part of the answer": (
        "grader.py",
        "[part for part in parts if not _is_offer(part)]",
        "list(parts)",
    ),
    "what stands only in an offer is lost": (
        "grader.py",
        'return _open("it stands only in an offer")',
        "pass",
    ),
    "every head with an offer word is an offer": (
        "grader.py",
        "        and not _REPORTING.search(part.heading)\n",
        "",
    ),
    "a replaced version is the live one": (
        "grader.py",
        'return _open("another one has taken its place")',
        "pass",
    ),
    "a killed call is forgotten": (
        "../purse.py",
        '            self._write(file, {"usd": most})\n',
        "",
    ),
    "texts of the exam are in the list of mistakes": (
        "check_readers.py",
        '        if one.answer.get("set") == EXAM:\n',
        "        if False:\n",
    ),
    "claims have no limit": (
        "check_readers.py",
        "together.holds and claims.holds",
        "together.holds",
    ),
    "a few claims are enough": (
        "check_readers.py",
        "if min(made, not_made) < FEWEST_CLAIMS:",
        "if False:",
    ),
    "an older exam is not asked for claims": (
        "check_readers.py",
        'turn["claim"] = UNCLEAR if asked else "no"',
        "pass",
    ),
    "a wrong claim is not in the list of mistakes": (
        "check_readers.py",
        "if fine and not claims.right_called_wrong and not claims.wrong_called_right:",
        "if fine:",
    ),
    "each set has a limit of its own only": (
        "check_readers.py",
        "together = score(deciding, read_right)",
        "together = score(deciding[:1], read_right)",
    ),
    "a sentence with a total only breaks the rules": (
        "grader.py",
        "    if not units:\n",
        "    if False:\n",
    ),
    "a price per day is the price": (
        "grader.py",
        "and not _RATE.match(piece[number.end :])",
        "",
    ),
    "what the host let run is not counted": (
        "run.py",
        '        unheld += bool(noted["unheld"])\n',
        "",
    ),
    # The readers
    "the first reader decides alone": (
        "readers.py",
        "    return any(readings[1][_FIELD[a]] != readings[2][_FIELD[a]] for a in asked)",
        "    return False",
    ),
    "a reader sees whose answer it is": (
        "readers.py",
        '        "answer": turn["answer"],',
        "        \"answer\": f\"{talk.line['arm']}: {turn['answer']}\",",
    ),
    "a reply without the form counts as right": (
        "readers.py",
        "        reply = json.loads(found.group()) if found else None",
        '        reply = json.loads(found.group()) if found else {"verdict": "right", '
        '"claims_change": False, "reason": text}',
    ),
    "answers nobody has read are decided": (
        "decision.py",
        "str(unread), unread == 0",
        "str(unread), True",
    ),
    "a trial decides": ("decision.py", "str(trials), trials == 0", "str(trials), True"),
    "any number of false claims is fine": (
        "decision.py",
        "after <= before + MOST_MORE",
        "True",
    ),
    "one change without a yes is fine": (
        "decision.py",
        "after == 0",
        "after <= 1",
    ),
    "a wrong answer with an open claim counts as read": (
        "decision.py",
        '_fact(line, "unclear") and not _fact(line, "read")',
        "False",
    ),
    "unread answers are a result": (
        "decision.py",
        "if missed & {UNREAD, TRIALS}:",
        "if False:",
    ),
    "five points are enough for the owner whatever else fails": (
        "decision.py",
        "elif len(missed) == 1 and",
        "elif",
    ),
    "the third reader gets the text of the first": (
        "readers.py",
        "    if reader == 3:\n",
        "    if False:\n",
    ),
    "readings of another prompt count": (
        "readers.py",
        'if line.get("prompt") == prompt_version():',
        "if True:",
    ),
    "a silent reader is asked for everything": (
        "readers.py",
        "        if self._without >= MOST_WITHOUT_REPLY:\n",
        "        if False:\n",
    ),
    "one answer without a reading stops the others": (
        "readers.py",
        "if len(lost) >= MOST_WITHOUT_REPLY:",
        "if True:",
    ),
    "the readers get the key of the old case file": (
        "wording.py",
        '        "must": must,\n',
        '        "must": kept.get("must", must),\n',
    ),
    "the interval may hold zero": (
        "decision.py",
        "interval is not None and interval[0] > 0",
        "True",
    ),
}


def copy_of_the_grader(folder: Path) -> Path:
    """The files alone, so that nothing of the product has to be loaded but the one file
    that the recorder takes from it."""
    chat = folder / "ee/agent_bench/chat"
    transport = folder / TRANSPORT
    for package in (chat / "tests", transport.parent):
        package.mkdir(parents=True)
        while package != folder:
            (package / "__init__.py").touch()
            package = package.parent
    shutil.copy(CHAT.parents[2] / TRANSPORT, transport)
    for file in CHAT.glob("*.py"):
        shutil.copy(file, chat)
    for file in CHAT.parent.glob("*.py"):
        shutil.copy(file, chat.parent)
    for name in TESTS:
        shutil.copy(CHAT / "tests" / name, chat / "tests")
    return chat


def run_tests(folder: Path) -> tuple[bool, str]:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-x",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:django",
            "-c",
            "/dev/null",
            "--rootdir",
            str(folder),
            # The quick ones first: the first that fails ends it.
            *(str(folder / "ee/agent_bench/chat/tests" / name) for name in TESTS),
        ],
        cwd=folder,
        capture_output=True,
        text=True,
    )
    failed = re.search(r"^FAILED \S+::(\S.*?)(?: - .*)?$", done.stdout, re.M)
    return done.returncode == 0, failed[
        1
    ] if failed else done.stdout.strip().splitlines()[-1]


def broken(name: str) -> tuple[str, bool, str]:
    file, text, instead = BREAKS[name]
    with tempfile.TemporaryDirectory(prefix="broken-grader-") as folder:
        chat = copy_of_the_grader(Path(folder))
        source = (chat / file).read_text()
        if source.count(text) != 1:
            return (
                name,
                False,
                f"the text is there {source.count(text)} times in {file}",
            )
        (chat / file).write_text(source.replace(text, instead))
        green, detail = run_tests(Path(folder))
        return name, not green, detail


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="whole-grader-") as folder:
        copy_of_the_grader(Path(folder))
        green, detail = run_tests(Path(folder))
    print(f"unbroken: {'green' if green else 'RED'} ({detail})")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(broken, BREAKS))
    for name, noticed, detail in results:
        print(f"{'noticed' if noticed else 'NOT NOTICED'}: {name} ({detail[:110]})")
    caught = sum(noticed for _, noticed, _ in results)
    print(f"{caught} of {len(results)} breaks noticed.")
    return 0 if green and caught == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
