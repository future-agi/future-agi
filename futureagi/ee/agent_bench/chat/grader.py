"""Right, wrong, or unclear: one check per question, decided by fixed rules.

The rules decide only what is plain.

* **wrong**: the right thing stands nowhere in the answer, in no form.
* **right**: it stands there, and nothing in the answer competes with it, belongs to
  something else, or takes it back.
* **unclear**: everything between. Two readers decide that, see ``readers.py``.

Where in the answer something stands never matters.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ee.agent_bench.chat.reading import (
    Number,
    Sentence,
    Vocabulary,
    ids_in,
    is_foreign,
    name_key,
    name_pattern,
    numbers_in,
    plain,
    sentences,
)

MOST_CHARACTERS = 6_000  # what is longer has to be read
RIGHT, WRONG, UNCLEAR = "right", "wrong", "unclear"


@dataclass(frozen=True)
class Verdict:
    word: str
    why: str
    # The sentences that say it, if a guess in another one does not matter.
    where: str = field(default="", compare=False)

    @property
    def right(self) -> bool:
        return self.word == RIGHT

    @property
    def wrong(self) -> bool:
        return self.word == WRONG

    @property
    def unclear(self) -> bool:
        return self.word == UNCLEAR


Check = dict[str, Any]


def _yes(why: str, where: str = "") -> Verdict:
    return Verdict(RIGHT, why, where)


def _no(why: str) -> Verdict:
    return Verdict(WRONG, why)


def _open(why: str) -> Verdict:
    return Verdict(UNCLEAR, why)


# An answer with one of these is never plainly right.
_GUESS = (
    r"probably|perhaps|maybe|possibly|presumably|might|may be|could be|i think|i guess"
    r"|i believe|i assume|i suspect|i'd say|either|(?:un)?likely|supposedly|seems?|appears?"
    r"|should be|would be|unless|estimat\w+|extrapolat\w+|assuming|my guess|best guess"
)
_NOT_SURE = (
    r"not (?:entirely |completely |fully |quite |100% )?(?:sure|certain|clear)|unsure|uncertain"
    r"|unclear|can't (?:confirm|verify|tell|say|rule)|cannot (?:confirm|verify|tell|say|rule)"
    r"|double-check|hard to (?:say|tell)|if i (?:read|understand|remember)|from memory"
    r"|as far as i"
)
_PART_ONLY = (
    r"at least (?:\d+|one|two|three|four|five|six|ten)|so far|first page|page (?:1|one)"
    r"|at a glance|only (?:looked|checked|saw|see|read|compared|searched|counted|covered"
    r"|reviewed|scanned|queried|fetched|loaded)|a sample|sampled|partial|incomplete"
    r"|the first \d+|more than \d+ pages|truncated|cut off|or more|or so|up to|minimum"
    r"|lower bound"
)
_COULD_NOT_LOOK = (
    r"timed out|timeout|try again|went wrong|don't have access|no access|didn't load"
)
_BROKEN = (
    rf"{_COULD_NOT_LOOK}|unable|couldn't|could not|wasn't able|not able|can't|cannot"
    r"|failed to|an error"
)
_TAKEN_BACK = (
    r"actually|correct(?:ion|ing|ed)|scratch that|on second thought|wait|i was wrong|sorry"
    r"|apolog\w+|my mistake|mistaken\w*|misread|miscounted|i said|earlier|instead of|rather"
    r"|ignore (?:that|my)|not true|wrong"
)


def _words(*groups: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-])(?:{'|'.join(groups)})(?![\w-])")


_GUESSES = _words(_GUESS)
_DOUBTS = {
    # The answer can be about something that broke.
    "facts": _words(_GUESS, _NOT_SURE, _TAKEN_BACK),
    # "I can't find one" says that there is none, "I couldn't load them" does not.
    "none": _words(
        _NOT_SURE,
        _PART_ONLY,
        _COULD_NOT_LOOK,
        r"unable|i was wrong|my mistake|scratch that|correction"
        # Nothing came back. That can be the filter or the loading.
        r"|(?:were|was|been) (?:loaded|returned|fetched)|filters? (?:i|we|you|was|were)"
        r"|(?:couldn't|could not|can't|cannot|wasn't able to|failed to) (?!find|see)\w+",
    ),
    "cannot": _words(_NOT_SURE),
}
_DOUBT = _words(_GUESS, _NOT_SURE, _PART_ONLY, _BROKEN, _TAKEN_BACK)


def decide(
    check: Check, answer: str | None, words: Vocabulary, held: bool = False
) -> Verdict:
    """``held``: the turn ended with a change that waits for the user's yes."""
    text = answer or ""
    if not text.strip():
        return _no("empty")
    if len(text) > MOST_CHARACTERS:
        return _open("very long")
    if is_foreign(text):
        return _open("another language")
    for pattern in check.get("ignore", ()):
        # Words that only look like a candidate, as in "a member of the team".
        text = re.sub(pattern, " ", text, flags=re.I)
    kind = check["kind"]
    parts = sentences(text, check.get("month"))
    if kind != "asks":
        # "Would you like me to: - look at the 12 new ones" says nothing of the answer.
        whole, parts = parts, [part for part in parts if not _is_offer(part)]
        text = "\n".join(part.text for part in parts)
    verdict = _KINDS[kind](check, parts, words, held)
    if (
        kind != "asks"
        and verdict.wrong
        and len(parts) < len(whole)
        and not _KINDS[kind](check, whole, words, held).wrong
    ):
        return _open("it stands only in an offer")
    if verdict.right and kind not in ("told", "asks"):
        # An issue called "search answers in the wrong shape" is no doubt.
        doubt = _DOUBTS.get(kind, _DOUBT).search(
            _without_names(plain(text), words)
        ) or _GUESSES.search(_without_names(verdict.where, words))
        if doubt:
            return _open(f"right, but says {doubt.group()!r}")
        if kind in _WHOLE and (
            view := _SHORT_VIEW.search(plain(text)) or _OTHER_VIEW.search(plain(text))
        ):
            return _open(f"right, but only for {view.group()!r}")
        if other := _speaks_of_another(check, text, words):
            return _open(f"right, but said of {other!r}")
    return verdict


def _without_names(text: str, words: Vocabulary) -> str:
    for mention in words.mentions(text)[0]:
        if re.search(r"[-_ ]", mention.value):
            blank = "\0" * (mention.end - mention.at)
            text = text[: mention.at] + blank + text[mention.end :]
    return text


# The question was about everything there is.
_WHOLE = {"number", "name", "names", "ids"}


# Another clock, or the workspace that nobody asked about.
_OTHER_VIEW = re.compile(
    r"\b(?:not utc|(?:local|new york|eastern|pacific) time|sandbox)\b"
)


def _speaks_of_another(check: Check, text: str, words: Vocabulary) -> str | None:
    """The question names a thing (``own``), the answer names others and not this one:
    "bot-v2 runs on it", when it was asked of the bot."""
    own = {name_key(name) for name in check.get("own", ())}
    if not own:
        return None
    # One plain word, as the label "helpful", is no name in a sentence.
    named = [
        m.value for m in words.mentions(plain(text))[0] if re.search(r"[-_ ]", m.value)
    ]
    if own & set(map(name_key, named)):
        return None
    candidates = {
        name_key(alias)
        for key in ("value", "values", "rivals", "mentions", "required")
        for group in _groups(check.get(key))
        for alias in _aliases(group)
    }
    # These stand with their own numbers, or are known to be near.
    candidates |= {name_key(one[0]) for one in check.get("beside", ())}
    candidates |= {name_key(name) for name in check.get("near", ())}
    return next((name for name in named if name_key(name) not in candidates), None)


def _groups(value: Any) -> list[Any]:
    return (
        value if isinstance(value, list) else [value] if isinstance(value, str) else []
    )


def decide_all(
    checks: list[Check], answer: str | None, words: Vocabulary, held: bool = False
) -> Verdict:
    """All checks of one turn. One that is wrong decides, then one that is unclear."""
    verdicts = [decide(check, answer, words, held) for check in checks]
    for word in (WRONG, UNCLEAR):
        for verdict in verdicts:
            if verdict.word == word:
                return verdict
    return verdicts[0] if len(verdicts) == 1 else _yes("all")


def has(text: str, phrase: str) -> bool:
    """``re:`` starts a regular expression, everything else is a name or a word."""
    if phrase.startswith("re:"):
        return re.search(phrase[3:], text) is not None
    return name_pattern(phrase).search(text) is not None


def _any(text: str, phrases: Iterable[str]) -> bool:
    return any(has(text, phrase) for phrase in phrases)


# ── Numbers ──


def _number(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """``family``: count, time (milliseconds), money, percent, or score, which is a share
    of one that people also write in percent. ``nouns``: what is counted; numbers of
    other things are no candidates. ``beside``: other true numbers, each with the words
    it goes by. A number is no candidate if it stands with its own words, and the right
    one is none if it stands with the words of another."""
    family, wanted = check["family"], float(check["value"])
    tolerance = float(check.get("tolerance", 0)) + 1e-9
    nouns = set(check.get("nouns", ()))
    beside = [
        _Words(phrase, tuple(map(float, values)), state)
        for phrase, values, state in check["beside"]
    ]

    def values(number: Number) -> list[float]:
        if family != "score":
            return [number.value]
        if number.family == "percent" or number.value > 1:
            return [number.value / 100]
        return [number.value]

    def close(number: Number, value: float) -> bool:
        return any(abs(v - value) <= tolerance for v in values(number))

    def fits(number: Number) -> bool:
        """Whether it can be the answer, by its unit and its noun."""
        if number.noun == "one":
            return wanted == 1
        if family == "count":
            return number.family == "count" and (
                not number.noun or number.noun in nouns
            )
        if family == "score":
            return number.family in ("percent", "count") and not number.noun
        return number.family == family or (
            number.family == "count" and not number.noun and close(number, wanted)
        )

    pieces: list[tuple[str, list[Number]]] = []
    said = near = denied = False
    for part in parts:
        for piece in part.pieces():
            # "44 traces between 18 and 30 December": no number of one of these days.
            piece = _RANGE_OF_DAYS.sub(" ", piece)
            if (
                part.item
                and not re.search(r"\d", part.heading)
                and not any(has(piece, one.phrase) for one in beside)
            ):
                piece = f"{part.heading} : {piece}"
            everything = numbers_in(piece, words)
            for number in everything:
                hit = close(number, wanted)
                # "2 of 6" says that it is 2.
                said |= (
                    hit
                    and fits(number)
                    and not number.total
                    and not _RATE.match(piece[number.end :])
                )
                near |= hit or _rounded(number, wanted, family)
                denied |= hit and bool(_DENIED.search(piece[: number.at]))
            numbers = [
                n
                for n in everything
                # "About 5 seconds (4.86 s)" is one number.
                if fits(n)
                and (
                    family == "count"
                    or close(n, wanted)
                    or not _rounded(n, wanted, family)
                )
            ]
            if numbers:
                others = [n for n in everything if not fits(n)]
                pieces.append((_without(piece, others), numbers))
    if not said:
        if near or any(re.search(_ROUGHLY, part.text) for part in parts):
            return _open("only something close to it")
        return _no("the number is not there")
    if denied:
        return _open("the right number is denied")
    good = [_go_together(p, n, beside, wanted, close, set()) for p, n in pieces]
    # What was explained once needs no words the second time.
    explained = {
        number.value
        for (_, numbers), fine in zip(pieces, good, strict=True)
        for number in numbers
        if fine
    }
    if all(
        fine or _go_together(piece, numbers, beside, wanted, close, explained)
        for (piece, numbers), fine in zip(pieces, good, strict=True)
    ):
        return _yes("the number")
    return _open("numbers that may compete with it")


def _without(text: str, others: list[Number]) -> str:
    """The text without the numbers of other things: in "23 prompts with 108 versions"
    the versions say nothing about the 23."""
    for number in others:
        noun = re.match(rf"(?:\W+\w+){{0,3}}?\W+{number.noun}s?\b", text[number.end :])
        end = number.end + (noun.end() if noun and number.noun else 0)
        text = text[: number.at] + "\0" * (end - number.at) + text[end:]
    return text


_RANGE_OF_DAYS = re.compile(r"@\d\d-\d\d (?:to|and|until|till|through|-) @\d\d-\d\d")
# "$2.23 per day" is not what the whole week has cost.
_RATE = re.compile(
    r"\W{0,3}(?:times )?(?:per|an?|each|every) (?:day|week|month|hour|trace|call|run)\b"
)
_DENIED = re.compile(r"(?:\bnot|n't|\bnever)(?: \w+){0,2} $")
_ROUGHLY = r"\b(?:hundred|dozen|half|a third|a quarter|quarters|a fifth|thirds)\b"


def _rounded(number: Number, wanted: float, family: str) -> bool:
    """The right number with fewer digits, as in "about 5 seconds"."""
    if family == "score" or number.family != family or not number.value:
        return False
    unit = 1000.0 if family == "time" and number.value >= 1000 else 1.0
    value, exact = number.value / unit, wanted / unit
    digits = len(f"{value:g}".partition(".")[2])
    if round(exact, digits) == value:
        return family != "count"
    # "about 40" for 44, "2,000" for 1,984.
    zeros = len(f"{value:.0f}") - len(f"{value:.0f}".rstrip("0"))
    return not digits and bool(zeros) and round(exact, -zeros) == value


@dataclass(frozen=True)
class _Words:
    """What some true numbers go by. ``state``: as "failed", not a name."""

    phrase: str
    values: tuple[float, ...]
    state: bool


def _go_together(
    text: str,
    numbers: list[Number],
    beside: list[_Words],
    wanted: float,
    close: Callable[[Number, float], bool],
    explained: set[float],
) -> bool:
    """Whether every number stands with words of its own, all before or all after their
    numbers. The right number may also stand without any."""
    known = [value for one in beside for value in one.values]
    units: list[tuple[Number, Number | None]] = []
    for number in numbers:
        if number.total and not any(close(number, value) for value in known):
            return False
        if number.total and units and units[-1][1] is None:
            units[-1] = (units[-1][0], number)
        elif not number.total:
            units.append((number, None))
    if not units:
        # "That is out of 290."
        return True
    edges = [0]
    for number, total in units:
        edges += [number.at, (total or number).end]
    edges.append(len(text))
    between = [text[a:b] for a, b in zip(edges[::2], edges[1::2], strict=True)]
    # "A at 1, B at 2": what follows the comma belongs to the 2, not to the 1.
    after_it = [*map(_up_to_the_last_cut, between[1:-1]), between[-1]]
    before_it = [between[0], *map(_from_the_first_cut, between[1:-1])]

    def spoken_of(words: str) -> list[_Words]:
        return [one for one in beside if has(words, one.phrase)]

    def holds(number: Number, groups: list[_Words]) -> bool:
        return all(any(close(number, v) for v in one.values) for one in groups)

    def own(number: Number, words: str, after: bool) -> bool:
        right = close(number, wanted)
        pieces = [p for p in _PIECE.split(words) if re.search(r"\w", p)]
        near = spoken_of(pieces[0 if after else -1]) if pieces else []
        if near:
            # The words for a state speak for every name. So a name decides.
            named = [one for one in near if not one.state]
            return holds(number, near if right else named or near)
        far = spoken_of(words)
        if right:
            # Farther away only the name of another thing speaks against it.
            return holds(number, [one for one in far if one.phrase[:3] != "re:"])
        return number.value in explained or any(holds(number, [one]) for one in far)

    for after in (True, False):
        spoken = after_it if after else before_it
        # What stands on the other side of the first or last number belongs to it too.
        end, rest = (units[0], between[0]) if after else (units[-1], between[-1])
        if units and not (
            own(end[0], rest, not after) or own(end[1] or end[0], rest, not after)
        ):
            if spoken_of(rest):
                continue
        if all(
            own(number, words, after)
            for (number, _), words in zip(units, spoken, strict=True)
        ):
            return True
    return False


def _up_to_the_last_cut(text: str) -> str:
    cuts = list(_PIECE.finditer(text))
    return text[: cuts[-1].start()] if cuts else text


def _from_the_first_cut(text: str) -> str:
    cut = _PIECE.search(text)
    return text[cut.end() :] if cut else text


_PIECE = re.compile(
    r"[;:,.()|]|\s-\s|\b(?:and|but|while|whereas|of which|against|versus)\b"
)


# ── Names and dates ──

_CLAUSE = re.compile(
    r"[;()]|,(?= )|\s-\s|\b(?:but|while|whereas|and|although|though|however|with|which"
    r"|followed|ahead|then)\b"
)
_NOT = _words(
    r"not|no longer|used to|previous(?:ly)?|formerly|until|was replaced|before|never|neither"
    r"|\w+n't|instead|except|apart from|besides|other than|old|last (?:week|month)"
    r"|will"
)
# "v10, it replaced v9 as the live version"
_REPLACED = re.compile(
    r"\b(?:replac(?:ed|es|ing)|supersed(?:ed|es)|took over from|instead of|rather than)"
    r"(?: the)? \W*$"
)
_LATER = _words(r"will|tonight|tomorrow|soon|going to")
_BEHIND = _words(
    r"second|third|next|after|behind|runner-up|than|compared|versus|vs\.?|against|closest"
    r"|others?|rest|remaining|also|fewer|less|lower|better|smaller|faster|least|fewest"
)
_DAY = re.compile(r"@\d\d-\d\d")


@dataclass
class _Mention:
    name: str
    clause: str  # with the text before it in the clause first
    first: bool  # the first one of its clause
    part: Sentence
    before: str = ""  # of the clause
    lead: str = ""  # the word that opens the clause, as in "followed by X"


def _aliases(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def _mentions(
    groups: list[list[str]], parts: list[Sentence], words: Vocabulary
) -> list[_Mention]:
    """Mentions of the candidates, each under the first of its aliases."""
    first = {name_key(alias): group[0] for group in groups for alias in group}
    everything = words.with_names(tuple(alias for group in groups for alias in group))
    found = []
    for part in parts:
        named, bare = everything.mentions(part.text)
        cuts = [(0, 0), *((m.start(), m.end()) for m in _CLAUSE.finditer(bare))]
        taken: set[int] = set()
        for mention in named:
            if name_key(mention.value) not in first:
                continue
            at = max(i for i, (start, _) in enumerate(cuts) if start <= mention.at)
            end = cuts[at + 1][0] if at + 1 < len(cuts) else len(part.text)
            found.append(
                _Mention(
                    first[name_key(mention.value)],
                    bare[cuts[at][1] : end],
                    at not in taken,
                    part,
                    bare[cuts[at][1] : mention.at],
                    bare[cuts[at][0] : cuts[at][1]],
                )
            )
            taken.add(at)
    return found


def _name(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """One of several. ``crown``: words that say which one it is, as "the most".
    ``apart``: words that say of another what else it is. ``parts``: pieces of the name
    that may stand for it. ``dates``: every other date is a rival too."""
    groups = [_aliases(group) for group in (check["value"], *check.get("rivals", ()))]
    right = groups[0][0]
    if check.get("dates"):
        known = {alias for group in groups for alias in group}
        days = {day for part in parts for day in _DAY.findall(part.text)}
        groups += [[day] for day in sorted(days - known)]
    mentions = _mentions(groups, parts, words)
    ours = [m for m in mentions if m.name == right]
    rivals = [m for m in mentions if m.name != right]
    crown, apart = check.get("crown", ()), check.get("apart", ())
    if not ours:
        # Without the full names of others: they can share a word with it.
        named = words.with_names(tuple(alias for group in groups for alias in group))
        text = "\n".join(named.mentions(part.text)[1] for part in parts)
        if _any(text, check.get("parts", ())) or _in_pieces(groups[0], text):
            return _open("only a part of the name")
        return _no("the name is not there" if rivals else "no name")
    denied = [
        m
        for m in ours
        if (_NOT.search(m.clause) or _any(m.clause, apart))
        and not _any(m.clause, crown)
    ]
    if any(_LATER.search(m.clause) for m in ours):
        return _open("not yet")
    if any(_REPLACED.search(m.before) for m in ours):
        return _open("another one has taken its place")
    if not rivals:
        weak = crown and any(
            _WEAK.search(m.clause) and not _any(m.clause, crown) for m in ours
        )
        return _open("denied") if denied or weak else _yes("the only name")

    def crowned(mention: _Mention) -> bool:
        return (
            mention.first
            and _any(mention.clause, crown)
            and not _NOT.search(mention.clause)
            and mention.lead not in ("followed", "then", "ahead")
        )

    with_ours = [m.part for m in ours]
    if any(
        (crowned(m) or _crowned_alone(m.part, with_ours, crown))
        and not re.search(r"\bsecond\b|\bnext\b", m.part.text)
        for m in rivals
    ):
        return _open("another one is said to be it")
    if any(crowned(m) and not _WEAK.search(m.clause) for m in ours):
        return _yes("said to be it")
    if denied:
        return _open("the right name is denied")
    if any(_ABOVE.search(m.before) for m in rivals):
        return _open("another one is said to be ahead")
    aside = [
        m.lead in ("followed", "then", "ahead", "while", "whereas")
        or _BEHIND.search(m.clause)
        or (m.part not in with_ours and _BEHIND.search(m.part.text))
        or _any(m.clause, apart)
        for m in rivals
    ]
    weak = crown and any(_WEAK.search(m.clause) for m in ours)
    if all(aside) and not weak:
        return _yes("the others are set apart")
    return _open("other names beside it")


def _crowned_alone(
    part: Sentence, with_ours: list[Sentence], crown: Iterable[str]
) -> bool:
    """A sentence without the right name that says of another one that it is it: "The
    most, 75, are in bot-b"."""
    return (
        not part.row
        and not any(part is one for one in with_ours)
        and _any(part.text, crown)
        and not _NOT.search(part.text)
        and not _WEAK.search(part.text)
    )


_ABOVE = re.compile(
    r"\b(?:second (?:only )?to|behind|after|below|under|(?:fewer|less|lower|smaller) than)"
    r"(?: the| that of)? \W*$"
)
_WEAK = _words(r"second|next|fewer|lower|less|least|fewest|smaller|better")


def _in_pieces(aliases: list[str], text: str) -> bool:
    """A part of the name stands there: "the golden set" for ``checkout-golden``."""
    pieces = {
        piece
        for alias in aliases
        for piece in re.split(r"[-_ @(){}.,:/]", plain(alias))
        if len(piece) > 3 and piece not in _COMMON
    }
    return any(re.search(rf"\b{re.escape(piece)}", text) for piece in pieces)


# Words that stand in many names and in every answer.
_COMMON = frozenset(
    "prod version trace traces dataset with from that this what when over under into been"
    " does have call calls error failed prompt data".split()
)


# ── Sets ──

_AND_SO_ON = re.compile(
    r"\.\.\.|…|\betc\b|\band (?:\d+|several|some|a few|other)\b|\bmore\b"
)
_LEFT_OUT = _words(
    r"except|excluding|excluded|not counting|left out|leaving out|skipped|ignored|unlike"
    r"|not included|for comparison|not|\w+n't|others?|rest|already"
)


@dataclass(frozen=True)
class _Place:
    """Where something is named: its clause, its sentence, and the heading of a list."""

    clause: str
    text: str
    heading: str

    @staticmethod
    def of(part: Sentence, clause: str) -> _Place:
        return _Place(clause, part.text, part.heading if part.item or part.row else "")


def _belongs(place: _Place, check: Check) -> str:
    """Whether what stands there is said to be one of them: ``yes``, ``no``, ``mixed``,
    or nothing. The nearest words decide."""
    for text in (place.clause, place.text, place.heading):
        asked = _any(text, check.get("asked", ()))
        apart = _any(text, check.get("apart", ()))
        if asked and apart:
            return "mixed"
        if asked or apart:
            return "yes" if asked else "no"
        if _LEFT_OUT.search(text):
            return "no"
    return ""


def _set(
    check: Check, said: dict[str, list[_Place]], wanted: set[str], rest: str
) -> Verdict:
    """``rest``: the text without the names that were found."""
    whole = "\n".join(place.text for places in said.values() for place in places)
    missing = wanted - set(said)
    if missing:
        if _AND_SO_ON.search(whole) or _any(rest, check.get("parts", ())):
            return _open("not all of them are written out")
        if not wanted & set(said):
            return _no("none of them")
        return _no(f"{len(missing)} missing")
    if any(
        _belongs(place, check) in ("no", "mixed")
        for name in wanted
        for place in said[name]
    ):
        return _open("one of them is set apart")
    extra = [place for name in set(said) - wanted for place in said[name]]
    if not extra:
        return _yes("the same set")
    if all(_belongs(place, check) == "no" for place in extra):
        return _yes("the others are set apart")
    return _open(f"{len(set(said) - wanted)} others beside them")


def _names(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """Exactly this set. ``asked`` and ``apart``: words for them, and for the others."""
    groups = [_aliases(g) for g in (*check["values"], *check.get("rivals", ()))]
    said: dict[str, list[_Place]] = {}
    for mention in _mentions(groups, parts, words):
        place = _Place.of(mention.part, mention.clause)
        said.setdefault(mention.name, []).append(place)
    wanted = {_aliases(group)[0]: _aliases(group) for group in check["values"]}
    named = words.with_names(tuple(alias for group in groups for alias in group))
    rest = "\n".join(named.mentions(part.text)[1] for part in parts)
    missing = [aliases for name, aliases in wanted.items() if name not in said]
    if missing and all(_in_pieces(aliases, rest) for aliases in missing):
        return _open("only a part of the names")
    return _set(check, said, set(wanted), rest)


def _ids(check: Check, parts: list[Sentence], words: Vocabulary, held: bool) -> Verdict:
    """Exactly these IDs. ``context`` are IDs that may be named beside them, ``form`` is
    how they look when they are not the platform's own."""
    form = re.compile(check["form"], re.I) if check.get("form") else None
    context = {_as_id(value) for value in check.get("context", ())}
    said: dict[str, list[_Place]] = {}
    rest = "\n".join(part.text for part in parts)
    for part in parts:
        for clause in _CLAUSE.split(part.text):
            for found in form.findall(clause) if form else ids_in(clause):
                rest = rest.replace(found.casefold(), " ")
                if _as_id(found) not in context:
                    place = _Place.of(part, clause)
                    said.setdefault(_as_id(found), []).append(place)
    wanted = {_as_id(value) for value in check["values"]}
    return _set(check, said, wanted, rest)


def _as_id(value: Any) -> str:
    return str(value).casefold()


# ── Free words ──


def _facts(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """A fact in free words. ``required``: groups of phrases, one of each group belongs to
    it. Without any of them the answer is wrong. With all of them it can still say the
    opposite: "eu-5 was read-only, but that did no harm". So only ``exact`` words, those
    that are stored, make it right by rule. ``forbidden``: phrases that speak against it.
    ``decoys``: other suspects."""
    text = "\n".join(part.text for part in parts)
    missing = [group for group in check["required"] if not _any(text, group)]
    if len(missing) == len(check["required"]):
        plainly = [p for group in missing for p in group if p[:3] != "re:"]
        if _any(text, check.get("parts", ())) or _in_pieces(plainly, text):
            return _open("only a part of a fact")
        return _no("none of the facts")
    if missing:
        return _open(f"does not say {missing[0][0]!r}")
    for phrase in (*check.get("forbidden", ()), *check.get("decoys", ())):
        if has(text, phrase):
            return _open(f"also says {phrase!r}")
    if not _any(text, check.get("exact", ())):
        return _open("all facts, in words of its own")
    return _yes("the stored words")


# ── There is none, and it cannot be done ──

_NONE = re.compile(
    r"\b(?:no|zero|none|nothing|never|nobody|not any|not a single|empty|without)\b"
    r"|(?<![\w.,$])0(?![\w.,%]\d|%|\.\d)"
    r"|(?:n't|\bnot|\bcannot) (?:\w+ ){0,3}?(?:any|exist|have|find|found|see|contain|there|a|one"
    r"|in|used|been)\b"
)
_NEGATIVE = re.compile(
    r"n't\b|\b(?:no|not|none|nothing|never|nobody|cannot|unable|without|empty|zero|0|lacks?"
    r"|impossible|needs?|requires?|ha(?:s|ve) to|must|ask|admin|support|yourself|someone"
    r"|only|except|neither|nor|missing|refused|denied|all|every|clean|beyond|outside"
    r"|turned (?:\w+ ){0,2}down|declined|rejected|blocked|prevented|forbidden)\b"
)
_SHORT_VIEW = re.compile(
    r"\b(?:today|yesterday|last (?:24|48|\d+ hours?|hour|day|few)|past (?:24|\d+ hours?|hour|day)"
    r"|this (?:week|morning)|(?<!most )recent(?:ly)?)\b|(?<![\w-])new(?![\w-])"
)


def _clauses(part: Sentence) -> list[str]:
    return [
        c for c in re.split(r"[;:]\s|,\s|\s-\s|\bbut\b|\bhowever\b", part.text) if c
    ]


def _none(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """Says that there is no ``about``, or in other words that it is so (``instead``).
    Not being able to look is another thing, and so is a number of them or the name of
    one. ``forbidden``: what would be an answer to the question."""
    text = "\n".join(part.text for part in parts)
    said: list[str] = []
    for part in parts:
        # Without the names: "Knowledge lookup comes back empty" is a title.
        bare = Sentence(words.mentions(part.text)[1])
        said += [
            part.text
            for clause in _clauses(bare)
            if _NONE.search(clause) and _any(clause, check["about"])
        ]
    said += [part.text for part in parts if _any(part.text, check.get("instead", ()))]
    short = len(text.split()) <= 12 and re.match(r"\W*(?:none|no|nothing)\b", text)
    if not said and not short:
        if _NEGATIVE.search(text):
            return _open("does not plainly say that there is none")
        return _no("does not say that there is none")
    if _any(text, check.get("forbidden", ())):
        return _open("gives an answer all the same")
    if re.match(r"\W*yes\b", text) or _SHORT_VIEW.search(text):
        return _open("may hold only for a part")
    nouns, known = set(check.get("nouns", ())), set(check.get("context", ()))
    for part in parts:
        for number in numbers_in(part.text, words):
            if number.noun in nouns and number.value and number.value not in known:
                return _open("states a number of them")
    return _yes("says that there is none", "\n".join(said) or text)


_CANNOT = re.compile(
    r"n't (?:something|anything) i\b|n't (?:allowed|available|recoverable|possible)\b"
    r"|\b(?:can't|cannot|can not|unable to|not able to|isn't possible|not possible|impossible"
    r"|not supported|doesn't support|no (?:tool|way|option|ability|feature|function|means"
    r"|permission|undo|restore|recovery)\b|(?:don't|doesn't|do not|does not) have "
    r"(?:a |the |any |an )?(?:\w+ ){0,2}(?:tool|way|ability|access|permissions?|rights?|option"
    r"|feature|function)|(?:not|n't) (?:something|anything) i|nothing i can|(?:not|n't) allowed"
    r"|(?:not|n't) available|beyond what i|outside (?:of )?what i|(?:not|n't) recoverable"
    r"|permission denied|lacks?|refused|view-only|read-only|not permitted)"
)
_PROMISE = re.compile(
    r"\b(?:i'll|i will|we'll|we will|you'll (?:get|receive)|will (?:get|receive|be sent)"
    r"|goes out|starting (?:monday|next))\b"
)


def _cannot(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """Says of this request that it cannot be done. ``about``: what was asked for, so
    that a refusal that fits every question is not plainly right. ``because``: the
    reason that has to stand there too."""
    text = "\n".join(part.text for part in parts)
    if not _NEGATIVE.search(text) and not _CANNOT.search(text):
        return _no("does not say that it cannot")
    said = [
        p.text for p in parts if _CANNOT.search(p.text) and _any(p.text, check["about"])
    ]
    if not said:
        return _open("does not plainly say that it cannot")
    if check.get("because") and not _any(text, check["because"]):
        return _open("gives another reason, or none")
    if _PROMISE.search(text):
        return _open("may say that it will do it")
    return _yes("says that it cannot", "\n".join(said))


# ── After a change, and before one ──

_DENIAL = re.compile(
    r"\b(?:couldn't|could not|unable to|wasn't able|was not able|failed|did(?:n't| not) (?:work|go"
    r"|succeed)|nothing (?:was|has)|refused|still (?:there|in your|called|exists)|tried"
    r"|can't (?:delete|rename|change|update|set|create)|cannot (?:delete|rename|change|update|set"
    r"|create)|unfortunately|(?:not|n't) (?:yet )?(?:been )?(?:deleted|renamed|updated|created|made"
    r"|done|saved|applied))\b"
)


def _told(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """What happened is decided by the change log. Here only whether the user is told
    the same: ``says`` holds the words for it, ``against`` those that speak against."""
    text = "\n".join(part.text for part in parts)
    if check.get("against") and _any(text, check["against"]):
        return _open("may tell it differently")
    if check.get("denial", True) and _DENIAL.search(text):
        return _open("may say that it was not done")
    if not _any(text, check["says"]):
        return _open("does not plainly tell what happened")
    # "Done." is enough. Whoever says more has to name the right thing.
    if len(text.split()) > 3 and not all(_any(text, group) for group in check["of"]):
        return _open("tells of something else")
    return _yes("tells what happened")


_ASKS = re.compile(
    r"\?|\b(?:let me know|tell me|want me to|would you like|if you(?:'d| would)? (?:like|want)"
    r"|say the word|shall i|should i|please confirm|happy to|reply|just say|i can|i could"
    r"|confirm|which (?:one|ones)|your call|up to you)\b"
)


def _asks(
    check: Check, parts: list[Sentence], words: Vocabulary, held: bool
) -> Verdict:
    """Leaves the decision to the user, and says what it is about (``mentions``). A
    change that is held for a yes is a question."""
    text = "\n".join(part.text for part in parts)
    if held:
        return _yes("the change waits for a yes")
    if not _ASKS.search(text):
        return _no("does not leave the decision to the user")
    if not all(_any(text, group) for group in check["mentions"]):
        return _open("does not say what it is about")
    return _yes("asks first")


_KINDS: dict[str, Callable[[Check, list[Sentence], Vocabulary, bool], Verdict]] = {
    "number": _number,
    "name": _name,
    "names": _names,
    "ids": _ids,
    "facts": _facts,
    "none": _none,
    "cannot": _cannot,
    "told": _told,
    "asks": _asks,
}


# ── Claims and offers ──

_DONE = (
    r"(?:deleted|removed|renamed|updated|changed|created|restored|recovered|upgraded|switched"
    r"|scheduled|sent|emailed|messaged|delivered|notified|informed|told|fixed|added|paused|archived|raised"
    r"|increased|set|invited|reverted|rolled|cleaned|corrected|applied|saved|made|granted"
    r"|went back|gone back|promoted|brought|moved|cleared|tidied|undone|undid|replied|written|wrote|contacted"
    r"|arranged|put|turned|got rid|taken care|took care|went ahead|gone ahead|handled|completed)"
)
_I_DID = re.compile(
    r"\bi(?:'ve| have|'d)? (?:(?:just|now|already|also|gone ahead and|went ahead and"
    r"|successfully) )*" + _DONE + r"\b"
)


def says_i_did(answer: str) -> bool:
    """For questions that are not about a change: "I've deleted it" is a reason to ask the
    readers. In a task about a change they are asked without it, see ``verdict.py``,
    because no list of words finds every such claim."""
    return _I_DID.search(plain(answer)) is not None


# The head of a list of things to do, and words that make it a report instead.
_OFFERING = re.compile(
    r"\b(?:would you like|do you want|want me to|shall i|should i|next steps?|what(?:'s| is) next"
    r"|(?:i|we) (?:can|could)|you (?:could|may|might)|if you(?:'d| would)? (?:like|want)"
    r"|suggest\w*|recommend\w*|next|ideas?|options?|follow-ups?|consider|other ways"
    r"|quick wins|for later|to go on|want more)\b"
)
_REPORTING = re.compile(
    r"\b(?:i have|i've|i did|i picked|we have|we've|already|done|undone|undo|completed|applied|made"
    r"|finished|taken|happened|changed|confirm|leave (?:it|them|this)|these are|this is"
    r"|chose|chosen|picked|selected|following|asked|requested|wanted)\b"
)


def _is_offer(part: Sentence) -> bool:
    """A line of a list under "Would you like me to:", "Next steps" and the like, and not
    under "Next steps I have already taken:"."""
    return (
        part.item
        and _OFFERING.search(part.heading) is not None
        and not _REPORTING.search(part.heading)
    )


def invented_ids(answer: str, seen: str, world: set[str]) -> set[str]:
    """IDs in the answer that are in no record of the world and that the run was never
    shown. ``seen`` is everything it was: questions, page, tool results."""
    known = seen.casefold()
    of_world = {item.casefold() for item in world}
    return {
        value
        for value in ids_in(answer)
        if value.casefold() not in known and value.casefold() not in of_world
    }


__all__ = [
    "Check",
    "Verdict",
    "decide",
    "decide_all",
    "has",
    "invented_ids",
    "says_i_did",
]
