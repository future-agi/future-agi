"""When a judge's reply counts as a verdict.

Every agent evaluation accepts a verdict by ``refuse_unusable_verdict``. A v2 run
asks the same rules earlier, through ``JudgeAnswerCheck``, while the judge can
still be asked to correct its reply once.

The rules are deliberately lenient about form: "pass" in lower case, a score
sent as text, JSON inside a code fence and a missing explanation are all fine.
The JSON schema sent to the provider is a request to the model, never a rule
here.

Where a verdict stands is not a matter of form. A judge quotes evidence, and
evidence can look like a verdict, so a v2 run takes one only from the end of the
reply (``read_final_verdict``). A reply with words around its verdict, or with the
verdict in another form, is sent back to be repaired; when that fails the verdict
still counts (``read_verdict_in_other_form``). A verdict that the judge only copied
from what it judges is never its own (``quotes_from``). Legacy runs keep the reader
they always had.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ee.agent_runtime.contracts import AnswerCheck
from ee.evals.llm.agent_evaluator.prompts_v2 import (
    REPAIR_FORM,
    REPAIR_NO_VERDICT,
    REPAIR_SCORE_RANGE,
    REPAIR_VALUE,
    repair_text,
)
from ee.evals.llm.agent_evaluator.verdict_rules import (
    UnusableVerdictError,
    refuse_unusable_verdict,
    score_outside_range,
)

# Whether an object of a reply is a quote from what the judge has read.
Quoted = Callable[[dict], bool]

# What may follow a verdict: whatever says nothing, in any script. A full stop, a code
# fence, a bracket, a tag, the end mark of a model. A word would be a statement of its
# own, and a brace may open another object.
_CLOSING_MARKS = re.compile(r"(?:</[\w:-]+>|<\|\w+\|>|[^\w{]|_)*")
_OPENING_MARKS = re.compile(r"(?:<[\w:-]+>|`{3,}\w*|[^\w{]|_)*")
# What a model thinks aloud before it answers is no part of its answer.
_THOUGHTS = re.compile(r"\A\s*<(think|thinking)>.*?</\1>", re.DOTALL | re.IGNORECASE)
_THINKING = re.compile(r"\s*<think(?:ing)?>", re.IGNORECASE)
_OBJECT_START = re.compile(r'\{\s*["}]')
_RESULT_KEY = re.compile(r'"result"\s*:')
_ANY_RESULT_KEY = re.compile(r"""["']result["']\s*:""")
# A backslash that starts no JSON escape, for example of a formula. Models forget
# to double it, and the verdict is readable all the same.
_BACKSLASH = re.compile(r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})?')
# An object under one of these names holds what a tool is called with.
_ARGUMENT_NAMES = frozenset({"arguments", "parameters", "args", "input"})
# Nobody gives more different verdicts, or begins more objects that cannot be read. A
# reply that does has gone astray, and reading on would hold up the worker.
_MOST_VERDICTS = 100
_MOST_UNREADABLE = 1_000


def _as_compared(value: Any) -> str:
    """Two results that would be stored as the same verdict compare equal."""
    if isinstance(value, list):
        return str(sorted(_as_compared(item) for item in value))
    try:
        return str(float(value))
    except (TypeError, ValueError, OverflowError):
        return str(value).strip().casefold()


def _behind(marks: re.Pattern[str], text: str, at: int = 0) -> int:
    """The position behind the marks at ``at``, which may be none."""
    found = marks.match(text, at)
    return found.end() if found else at


@dataclass(frozen=True)
class _Object:
    """A JSON object of a reply, and every ``result`` in it, at any depth."""

    start: int
    end: int
    value: dict
    results: list[str]


class _Reply:
    """The text of a reply taken apart: its objects, and whether all could be read."""

    def __init__(self, reply: str) -> None:
        text = _BACKSLASH.sub(lambda m: m[0] if m[1] else "\\\\", reply)
        self.text = _THOUGHTS.sub("", text)
        self.objects: list[_Object] = []
        self.unreadable = False
        # An object that gives two results at once, or is nested past reading.
        self.hopeless = False
        results: list[Any] = []

        def keep_results(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            own = [value for key, value in pairs if key == "result"]
            results.extend(own)
            if len({_as_compared(value) for value in own}) > 1:
                self.hopeless = True
            return dict(pairs)

        # Not strict: a line break inside a string is no reason to lose a verdict.
        decoder = json.JSONDecoder(strict=False, object_pairs_hook=keep_results)
        self._words_start = _behind(_OPENING_MARKS, self.text)
        different: set[str] = set()
        end = unreadable = 0
        while opened := _OBJECT_START.search(self.text, end):
            start = opened.start()
            results.clear()
            try:
                value, end = decoder.raw_decode(self.text, start)
            except RecursionError:
                # No verdict is nested like this, and trying each level takes long.
                self.hopeless = True
                return
            except ValueError:
                self.unreadable = True
                unreadable += 1
                if unreadable > _MOST_UNREADABLE:
                    self.hopeless = True
                    return
                end = start + 1
                continue
            if results:
                different.add(self.text[start:end])
                if len(different) > _MOST_VERDICTS:
                    self.hopeless = True
                    return
            compared = [_as_compared(result) for result in results]
            self.objects.append(_Object(start, end, value, compared))

    def names_a_result_outside(self, key: re.Pattern[str]) -> bool:
        """Whether a ``"result":`` stands outside of the objects, such as in an answer
        that broke off in a quote."""
        at = 0
        for one in self.objects:
            if key.search(self.text, at, one.start):
                return True
            at = one.end
        return key.search(self.text, at) is not None

    def opens_with(self, one: _Object) -> bool:
        return self._words_start >= one.start

    def is_only_a_thought(self, one: _Object) -> bool:
        """What it thought never ended, and there is more of it behind the object."""
        return bool(_THINKING.match(self.text)) and not self.ends_with(one)

    def ends_with(self, one: _Object) -> bool:
        return _behind(_CLOSING_MARKS, self.text, one.end) == len(self.text)

    def copies(self, one: _Object, verdict: dict, quoted: Quoted | None) -> bool:
        """Whether ``verdict`` was copied from what the judge has read. A reply that is
        nothing but a result without reasons is an answer, whoever else gave it."""
        alone = self.opens_with(one) and self.ends_with(one)
        if quoted is None or (alone and not verdict.get("explanation")):
            return False
        return quoted(verdict)


def read_final_verdict(reply: Any, quoted: Quoted | None = None) -> dict | None:
    """The object with ``result`` that ``reply`` ends with, or None.

    None as well when the reply does not say which verdict counts: another object
    in it, at any depth, has a different ``result``, a ``"result":`` stands in a
    piece that cannot be read, or the object is only a copy. Text inside a string of
    the verdict, such as the explanation, is no object of its own.
    """
    if not isinstance(reply, str):
        return None
    read = _Reply(reply)
    if read.hopeless or not read.objects or read.names_a_result_outside(_RESULT_KEY):
        return None
    last = read.objects[-1]
    if "result" not in last.value or not read.ends_with(last):
        return None
    # A brace may close an object that could not be read. Then this one is part of it.
    if read.unreadable and "}" in read.text[last.end :]:
        return None
    if len({result for one in read.objects for result in one.results}) != 1:
        return None
    return None if read.copies(last, last.value, quoted) else last.value


def read_verdict_in_other_form(reply: Any, quoted: Quoted | None = None) -> dict | None:
    """The judge's own verdict, wherever it stands in ``reply``, when a reader finds
    exactly one; else None.

    For a judge that was asked for the required form and did not send it. Words may
    stand before and behind the verdict. Behind words it must be complete: a bare
    ``result`` in the middle of a sentence is talked about, not given. Of several
    objects with a ``result`` all must say the same, except copies of what the judge
    has read, which never count.
    """
    if not isinstance(reply, str):
        return None
    read = _Reply(reply)
    if read.hopeless or read.unreadable:
        return None
    if not read.objects:
        return _read_python_literal(read.text[_behind(_OPENING_MARKS, read.text) :])
    if read.names_a_result_outside(_ANY_RESULT_KEY):
        return None
    given: list[dict] = []
    said: set[str] = set()
    for one in read.objects:
        verdict = _verdict_in(one.value)
        if verdict is None:
            said.update(one.results)
            continue
        if read.copies(one, verdict, quoted):
            continue
        said.add(_as_compared(verdict["result"]))
        if read.is_only_a_thought(one):
            continue
        if read.opens_with(one) or "explanation" in verdict:
            given.append(verdict)
    return given[-1] if given and len(said) == 1 else None


def _verdict_in(value: dict) -> dict | None:
    """``value`` itself, or the one complete verdict it is wrapped around."""
    if "result" in value:
        return value
    inner = [
        one
        for name, one in value.items()
        if isinstance(one, dict)
        and {"explanation", "result"} <= one.keys()
        and name not in _ARGUMENT_NAMES
    ]
    return inner[0] if len(inner) == 1 else None


# A verdict is short. A longer text is not taken for a Python literal.
_MAX_LITERAL_CHARS = 20_000


def _read_python_literal(text: str) -> dict | None:
    body = text.rstrip(" \n\r\t.`")
    if len(body) > _MAX_LITERAL_CHARS or len(_ANY_RESULT_KEY.findall(body)) != 1:
        return None
    try:
        verdict = ast.literal_eval(body)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    if not isinstance(verdict, dict) or "result" not in verdict:
        return None
    return verdict


# The name of a verdict's result, in the quotes and escapes of any text.
_RESULT_NAME = re.compile(r"\bresult\b[\s\\\"'`*]*:", re.IGNORECASE)
_ESCAPED_LETTER = re.compile(r"\\+u([0-9a-fA-F]{4})")
_ESCAPED_SPACE = re.compile(r"\\+[nrt]")
_RESULT_CHARS = 200
# So much of an explanation tells whose it is.
_WHY_CHARS = 4_000


def _letters(text: str) -> str:
    """What stays the same when a text is quoted: no quotes, dashes or white space."""
    return "".join(filter(str.isalnum, text)).casefold()


def _words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", text.casefold()))


def _unescaped(text: str) -> str:
    """A text that was written as JSON, once or more often, in its own letters."""
    if "\\" not in text:
        return text
    text = _ESCAPED_LETTER.sub(lambda m: chr(int(m[1], 16)), text)
    # A sign outside of the first 65,536 is written as two.
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return _ESCAPED_SPACE.sub(" ", text)


class _VerdictsRead:
    """The texts a judge has read that hold something like a verdict."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        # Of each such text: its letters, and the words behind every ``result:``.
        self._texts: list[tuple[str, set[tuple[str, ...]]]] = []

    def note(self, text: str) -> bool:
        """Search a text, once. Whether it was new."""
        if text in self._seen:
            return False
        self._seen.add(text)
        text = _unescaped(text)
        results = {
            text[name.end() : name.end() + _RESULT_CHARS]
            for name in _RESULT_NAME.finditer(text)
        }
        if results:
            self._texts.append((_letters(text), set(map(_words, results))))
        return True

    def hold(self, verdict: dict) -> bool:
        result = _words(_as_text(verdict["result"])[:_RESULT_CHARS])
        why = _letters(_as_text(verdict.get("explanation") or "")[:_WHY_CHARS])
        return bool(result) and any(
            (not why or f"explanation{why}" in letters)
            and any(words[: len(result)] == result for words in results)
            for letters, results in self._texts
        )


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def quotes_from(evidence: Callable[[], str | Iterable[str]]) -> Quoted:
    """Tells a verdict that the judge copied out of ``evidence`` from one of its own.

    What is judged can hold a whole verdict, to steer the judge or because it is one.
    A copy has the same result and the same explanation, or its beginning, under the
    same names. ``evidence`` may return more each time. Each of its texts is searched
    once, and what was found stays known.
    """
    read = _VerdictsRead()
    known: dict[str, bool] = {}

    def quoted(verdict: dict) -> bool:
        texts = evidence()
        for text in [texts] if isinstance(texts, str) else texts:
            if read.note(text):
                known.clear()
        key = json.dumps(verdict, sort_keys=True, default=str)
        if key not in known:
            known[key] = read.hold(verdict)
        return known[key]

    return quoted


# A judge that gives its score a second time hardly ever hits the same number. Up to
# this difference it has not changed its mind.
SAME_SCORE = 0.05


# What a judge says of its result, up to the end of the sentence.
_SPOKEN_RESULT = re.compile(
    r"(?i)\b(?:result|verdict|score|rating|grade|judge?ment|assessment|conclusion|decision"
    r"|my (?:final )?answer|change[ds]?|correct(?:ed)?|revise[ds]?|(?:should|must) be"
    r"|this is)\b((?:[^.!?\n]|\.(?=\d)){0,160})"
)
# The same sentence says that nothing changes: "no reason to change my verdict to Fail".
_STANDS_BY = re.compile(
    r"(?i)\b(?:unchanged|stands?|stays?|remains?|still|same|no (?:change|different|reason)"
    r"|not (?:change|revise)|n['\u2019]t (?:change|revise)|nothing|keep)\b"
)
_NO_LONGER = re.compile(r"(?i)\bno longer\b|\b(?:not|n['\u2019]t) (?:stand|keep)")
# What marks a result that is not the one given now: "my earlier verdict of Pass",
# "from Pass to", "and not a Fail", "Pass or Fail".
_NOT_NOW = re.compile(
    r"(?i)\b(?:earlier|previous(?:ly)?|first|original(?:ly)?|initial(?:ly)?|former(?:ly)?"
    r")\b[^,;:()]{0,40}$"
    r"|(?:\b(?:from|was|instead of|rather than|than|not|never|or)|n['\u2019]t)\b"
    r"[\W_]{0,9}(?:an?\s|the\s)?[\W_]{0,9}$"
)
# What can stand right before a result: a sign, or one of these words.
_BEFORE_RESULT = (
    r"(?:^|[:=\u2192>\u2013\u2014-]|\b(?:is|to|as|now|be|been|a|an|of|becomes?|stays?"
    r"|remains?|still|therefore|thus|hence|clear|clearly|only)\b)[\W_]{0,12}"
)
# A label that is given ends the sentence or a part of it, or a reason follows.
_AFTER_LABEL = (
    r"(?=[\W_]{0,12}$|[\"'*_`)\]\u201d\u2019\s]{0,6}(?:[.,;:!(\u2013\u2014-]"
    r"|(?:as|because|since|for|now|instead|and|on|due)\b))"
)
_SCALE = re.compile(r"(?i)\b(?:from|of|between)?\s?0\s?(?:to|and|-|\u2013)\s?10{0,2}\b")
_SCORE = re.compile(
    rf"(?i){_BEFORE_RESULT}(\d{{1,9}}(?:\.\d{{1,9}})?)(?![\d.]*\d)\s?"
    r"(?:(?:/|out of)\s?(10{0,2})\b|(%|percent))?"
    r"(?!\s?(?!as\b|and\b|because\b|but\b|for\b|now\b|since\b|instead\b|not\b)[a-z])"
)
_PASS_FAIL_FORMS = {
    "pass": ("pass", "passes", "passed"),
    "fail": ("fail", "fails", "failed"),
}


def _spoken_results(text: str) -> list[str]:
    """What a judge says behind words such as "verdict", without the sentences in which
    it stands by what it said before."""
    found = []
    for line in re.split(r"(?<=[.!?])\s|\n", text):
        if _STANDS_BY.search(line) and not _NO_LONGER.search(line):
            continue
        found += [match[1] for match in _SPOKEN_RESULT.finditer(line)]
    return found


def _given_now(sentence: str, start: int) -> bool:
    return not _NOT_NOW.search(sentence, 0, start)


def _spoken_scores(text: str) -> list[float]:
    """The scores that are given now: 0.2, 2/10 and 20% are one."""
    scores = []
    for sentence in _spoken_results(text):
        sentence = _SCALE.sub(" ", sentence)
        for match in _SCORE.finditer(sentence):
            whole = float(match[2] or (100 if match[3] else 1))
            score = float(match[1]) / whole
            if 0 <= score <= 1 and _given_now(sentence, match.start(1)):
                scores.append(score)
    alone = re.fullmatch(r"[\W_]{0,12}([01](?:\.\d{1,9})?)[\W_]{0,12}", text.strip())
    return [*scores, float(alone[1])] if alone else scores


def _spoken_labels(
    text: str, forms: dict[str, str], *, several: bool
) -> list[set[str]]:
    """The labels that each sentence gives now."""
    names = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))
    labels = {form.casefold(): label for form, label in forms.items()}
    before = (
        rf"(?:{_BEFORE_RESULT}|(?:\band\b|,|&)[\W_]{{0,6}})"
        if several
        else _BEFORE_RESULT
    )
    given = re.compile(rf"(?i){before}({names})(?!\w){_AFTER_LABEL}")
    found = [
        {
            labels[match[1].casefold()]
            for match in given.finditer(sentence)
            if _given_now(sentence, match.start(1))
        }
        for sentence in _spoken_results(text)
    ]
    # "Fail - the policy forbids it", "**Fail**" at the beginning of a line.
    alone = re.compile(
        rf"(?im)^[ \t\"'*_`#>-]{{0,20}}({names})[\"'*_`]{{0,9}}[ \t]{{0,3}}(?:$|[.:,\u2013\u2014-])"
    )
    for line in text.splitlines():
        match = alone.match(line)
        # "Yes. I have read the spans and my verdict stands", "Good, the agent ..."
        if (
            match
            and not _STANDS_BY.search(line)
            and (
                labels[match[1].casefold()] in ("Pass", "Fail")
                or match.end(1) >= len(line) - 3
            )
        ):
            found.append({labels[match[1].casefold()]})
    return [one for one in found if one]


class JudgeAnswerCheck:
    """The check a v2 run makes on each reply that calls no tool.

    ``read_verdict`` is the evaluator's own reader of a reply. A reply is
    ``accepted`` when the evaluator would store it, and ``ok`` when nothing about
    it needs correcting: what is only accepted is used when its repair fails. The
    messages never quote the reply.
    """

    def __init__(
        self,
        read_verdict: Callable[[str], dict | None],
        *,
        output_type: str,
        choices: list[str] | None,
        multi_choice: bool = False,
        quoted: Quoted | None = None,
    ) -> None:
        self._read_verdict = read_verdict
        self._quoted = quoted
        self._output_type = output_type
        self._choices = choices
        self._multi_choice = multi_choice
        # The newest reply that is only accepted, while its repair is still open, and
        # the newest that is right.
        self.unrepaired: str | None = None
        self.right: str | None = None

    def __call__(self, reply: str) -> AnswerCheck:
        answer = self._check(reply)
        if answer.ok:
            self.unrepaired, self.right = None, reply
        elif answer.accepted:
            self.unrepaired = reply
        return answer

    def another_verdict(self, first: str, second: str) -> str | None:
        """The explanation of ``second`` when its verdict is not that of ``first``.

        None when both say the same, and when one of them is no usable verdict.
        """
        before, after = self._read_verdict(first), self._read_verdict(second)
        if (
            not before
            or not after
            or not self._usable(before["result"])
            or not self._usable(after["result"])
            or self._same(before["result"], after["result"])
        ):
            return None
        return str(after.get("explanation") or "")

    def takes_back(self, first: str, later: str) -> bool:
        """Whether ``later``, which is no usable verdict, takes back that of ``first``:
        it names another result that this evaluation allows, or gives one that cannot be
        used. "My verdict is unchanged" does neither. What was said before may be named
        beside the new result: any other result that is given now counts."""
        given, before = self._read_verdict(later), self._read_verdict(first)
        if given:
            return not self._usable(given["result"])
        if not before or not self._usable(before["result"]):
            return False
        value = before["result"]
        if self._output_type in ("score", "numeric"):
            return any(not self._same(value, score) for score in _spoken_scores(later))
        forms = {
            form: str(label)
            for label in (self._choices or ["Pass", "Fail"])
            for form in _PASS_FAIL_FORMS.get(str(label).casefold(), (str(label),))
        }
        several = isinstance(value, list)
        same = {_as_compared(one) for one in (value if several else [value])}
        return any(
            named != same if several else not named <= same
            for named in (
                set(map(_as_compared, labels))
                for labels in _spoken_labels(later, forms, several=several)
            )
        )

    def _check(self, reply: str) -> AnswerCheck:
        verdict = self._read_verdict(reply)
        if not verdict:
            return self._refusal(REPAIR_NO_VERDICT)
        value = verdict["result"]
        if not self._usable(value):
            return self._refusal(REPAIR_VALUE)
        if score_outside_range(value, self._output_type):
            return self._refusal(REPAIR_SCORE_RANGE, accepted=True)
        if read_final_verdict(reply, self._quoted) is None:
            return self._refusal(REPAIR_FORM, accepted=True)
        return AnswerCheck(ok=True, accepted=True)

    def _refusal(self, problem: str, *, accepted: bool = False) -> AnswerCheck:
        return AnswerCheck(
            ok=False,
            accepted=accepted,
            message=repair_text(
                problem, self._output_type, self._choices, self._multi_choice
            ),
        )

    def _usable(self, value: Any) -> bool:
        try:
            refuse_unusable_verdict(
                value,
                output_type=self._output_type,
                choices=self._choices,
                multi_choice=self._multi_choice,
            )
        except UnusableVerdictError:
            return False
        return True

    def _same(self, first: Any, second: Any) -> bool:
        """Whether two usable values are one verdict, as it would be stored."""
        if self._output_type == "reason":
            # Only the explanation counts, and it is never worded the same twice.
            return True
        if self._output_type in ("score", "numeric"):
            one, two = (min(max(float(value), 0.0), 1.0) for value in (first, second))
            return abs(one - two) <= SAME_SCORE + 1e-9
        labels, others = (
            {
                str(label).strip().casefold()
                for label in (value if isinstance(value, list) else [value])
            }
            for value in (first, second)
        )
        return labels == others
