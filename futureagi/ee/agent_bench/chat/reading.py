"""Reads an answer: which numbers, names, dates and IDs it states, and of what.

Nothing here decides. It only finds what stands in a text, in the many ways people and
models write it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_HEX = re.compile(
    r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])(?:[0-9a-f]{32}|[0-9a-f]{16})\b", re.I
)
_ISSUE = re.compile(r"\b[SEK]-[0-9A-F]{8}\b", re.I)

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
# The point of "Dec. 24" belongs to it, that of "19 December. The next" does not.
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?:t?\.(?= \d)|[a-z]*)"
_NTH = r"(?:st|nd|rd|th)?"
_TO = r" ?(?:to|-|and|until|till|through|or|/|,) ?(?:the )?"
_CLOCK = r"(?:[t ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:z|[+-]\d{2}:?\d{2})?)?"
# (pattern, how its groups are read). Ranges first, or their first day is a number.
_DATES = (
    (re.compile(rf"\b(\d{{4}})-(\d{{2}})-(\d{{2}}){_CLOCK}\b"), "ymd"),
    (
        re.compile(
            rf"\b(\d{{1,2}}){_NTH}{_TO}(\d{{1,2}}){_NTH} {_MONTH}(?:,? \d{{4}})?"
        ),
        "ddm",
    ),
    (
        re.compile(
            rf"\b{_MONTH} (\d{{1,2}}){_NTH}{_TO}(\d{{1,2}}){_NTH}(?:,? \d{{4}})?(?![\w:])"
        ),
        "mdd",
    ),
    (
        re.compile(rf"\b(\d{{1,2}}){_NTH}\.?(?: of)? {_MONTH}(?:,? \d{{4}})?(?!\w)"),
        "dm",
    ),
    (re.compile(rf"\b{_MONTH} (\d{{1,2}}){_NTH}(?:,? \d{{4}})?(?![\w:])"), "md"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(?:20)?\d{2}\b"), "slash"),
    (re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?:20)?\d{2}(?!\d)"), "dotted"),
    (re.compile(r"\bthe (\d{1,2})(?:st|nd|rd|th)\b"), "nth"),
)
_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?: ?(?:am|pm|utc|z))?\b")
_YEAR = re.compile(r"\b20[2-3]\d\b")

_WORDS = {
    word: number
    for number, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
_TENS = dict(
    zip(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(),
        range(20, 100, 10),
        strict=True,
    )
)
_WORDS |= _TENS | {
    f"{ten}-{word}": tens + one
    for ten, tens in _TENS.items()
    for word, one in list(_WORDS.items())[1:10]
}


def in_words(number: int) -> str:
    """16 is "sixteen"."""
    return next((word for word, n in _WORDS.items() if n == number), str(number))


_NUMBER = re.compile(
    r"(?<![\w.,/@-])(?P<money>[$€] ?)?"
    r"(?P<digits>\d{1,3}(?:[ ,]\d{3})+(?!\d)|\d+)(?P<rest>\.\d+)?"
    r"(?: ?(?P<unit>%|percent\b|per cent\b|milliseconds?\b|msecs?\b|ms\b|seconds?\b"
    r"|secs?\b|s\b|minutes?\b|mins?\b|hours?\b|usd\b|dollars?\b|eur\b|euros?\b|cents?\b"
    r"|k\b|m\b|million\b))?(?![\w]|\.\d|-\d)"
)
_WORD_NUMBER = re.compile(
    rf"\b(?P<word>{'|'.join(sorted(_WORDS, key=len, reverse=True))})\b(?!-)"
    r"(?: (?P<unit>percent|per cent|milliseconds?|seconds?|minutes?|hours?|dollars?|cents?)\b)?"
)
# "3 days", "page 2": numbers of other things than the one that was asked for.
OTHER_NOUNS = frozenset(
    "day hour week month year minute second page span session user people person project "
    "dataset column version workspace release region token row item trace call run ticket "
    "issue prompt experiment member step tool model customer reviewer annotator annotation "
    "label queue agent attempt time retry retries record occurrence request error failure "
    "eval task char character space entry entries reply message participant scenario "
    "candidate result sample line passage field sentence bot admin viewer owner account "
    "article warning alternative option reason thing case name word key note draft log "
    "piece event id copy copies set other others more".split()
)
_BEFORE = re.compile(
    r"\b(page|step|version|attempt|row|top|last|first|past|next|span|limit|csat|line|csat of"
    r"|numbered|attempts numbered) ?(?:from )?(?:\d+ (?:to|-|and) )?#?$"
)


def plain(text: str) -> str:
    """Lower case, without Markdown marks, typographic spaces, dashes and quotes."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.translate(
        {
            0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: " - ",
            0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2248: "~",
        }
    )  # fmt: skip
    text = re.sub(r"\[([^\]]*)\]\([^)\s]*\)", r"\1", text)
    text = re.sub(
        r"\*\*|`|(?<!\w)[*_]{1,2}(?=\w)|(?<=\w)[*]{1,2}(?!\w)|(?<=[.!?:)])[*_]{1,2}",
        "",
        text,
    )
    return text.casefold()


def ids_in(text: str) -> set[str]:
    """Everything that has the form of one of the platform's IDs."""
    found = {m.group().lower() for m in UUID.finditer(text)}
    rest = UUID.sub(" ", text)
    found |= {m.group().lower() for m in _HEX.finditer(rest)}
    return found | {m.group().upper() for m in _ISSUE.finditer(rest)}


# ── Language ──

_ENGLISH = frozenset(
    "the is are was were of and to it has have had there that with not no on for all this "
    "by from an you i i've it's none nobody done which but them their they your been be can "
    "can't do does did at as or if so out than only".split()
)
_FOREIGN = frozenset(
    "der das ist hat und ein eine nicht den dem mit auf für von sind wurde kein keine im "
    "ich sie wir es el los las la hay del de un una y en que por está fue con para no se su "
    "les des une est sont ont dans pas sur le et du il ce au het een zijn er niet voor van "
    "naar dat je di che non sono alle nein ja jeden jetzt um per die bekommt".split()
) - {"no"}


def is_foreign(text: str) -> bool:
    """Another language than English: the rules below cannot read it."""
    found = re.findall(r"[^\W\d_]+(?:'[a-z]+)?", plain(text))
    foreign = sum(word in _FOREIGN for word in found)
    return foreign >= 2 and foreign > sum(word in _ENGLISH for word in found)


# ── Names ──

_AROUND = (r"(?<![\w-])(?:", r")(?![\w]|-\w|\s?\(copy\))")


def _body(name: str) -> str:
    """A name as people write it: ``tone_check`` is also "tone check"."""
    return "".join(
        "[-_ ]" if char in "-_ " else re.escape(char) for char in plain(name)
    )


def name_key(name: str) -> str:
    return re.sub("[-_ ]", " ", plain(name))


def name_pattern(name: str) -> re.Pattern[str]:
    return re.compile(_body(name).join(_AROUND))


@lru_cache(maxsize=512)
def _any_of(names: tuple[str, ...]) -> re.Pattern[str] | None:
    # The longest first, so that `bot-prod` is not read inside `bot-prod-eu`.
    bodies = "|".join(map(_body, sorted(names, key=lambda n: (-len(n), n))))
    return re.compile(bodies.join(_AROUND)) if names else None


@dataclass
class Mention:
    value: str
    at: int
    end: int


class Vocabulary:
    """The names of a world."""

    def __init__(self, names: Iterable[str]):
        self.names = tuple(sorted({name for name in names if name}))
        self._by_key = {name_key(name): name for name in reversed(self.names)}
        self._wider: dict[tuple[str, ...], Vocabulary] = {}

    def with_names(self, more: tuple[str, ...]) -> Vocabulary:
        if more not in self._wider:
            self._wider[more] = Vocabulary([*self.names, *more])
        return self._wider[more]

    def mentions(self, text: str) -> tuple[list[Mention], str]:
        """The names in a text, and the text with each one blanked out."""
        pattern = _any_of(self.names)
        if pattern is None:
            return [], text
        found = [
            Mention(self._by_key[name_key(m.group())], m.start(), m.end())
            for m in pattern.finditer(text)
        ]
        return found, pattern.sub(lambda m: "\0" * len(m.group()), text)


# ── Dates ──


def day_name(month: int, day: int) -> str:
    return f"@{month:02d}-{day:02d}"


def mark_dates(text: str, month: int | None = None) -> str:
    """Every date in one form, ``@12-24``. ``month`` is that of a bare "the 24th"."""

    def one(kind: str, groups: tuple[str | None, ...]) -> str | None:
        g = [part or "" for part in groups]
        number = {"ymd": (1, 2), "slash": (0, 1), "dotted": (1, 0)}.get(kind)
        if number:
            pairs = [(int(g[number[0]]), int(g[number[1]]))]
        elif kind == "nth":
            if month is None:
                return None
            pairs = [(month, int(g[0]))]
        else:
            named = next(part for part in g if part[:3] in _MONTHS)
            of = _MONTHS.index(named[:3]) + 1
            pairs = [(of, int(part)) for part in g if part.isdigit()]
        if any(not (1 <= m <= 12 and 1 <= d <= 31) for m, d in pairs):
            return None
        return " to ".join(day_name(*pair) for pair in pairs)

    def written_as(kind: str) -> Callable[[re.Match[str]], str]:
        return lambda m: one(kind, m.groups()) or m.group()

    for pattern, kind in _DATES:
        text = pattern.sub(written_as(kind), text)
    return text


# ── Sentences ──


@dataclass
class Sentence:
    text: str
    item: bool = False  # a line of a list
    heading: str = ""  # of such a line: the last text before the list
    row: bool = False  # a line of a table
    cells: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()  # the names over the cells

    def pieces(self) -> list[str]:
        """What a number in it is said of: of a table, the name of the row and of the
        column stand before each cell."""
        if not self.row:
            return [self.text]
        if len(self.cells) < 2:
            return list(self.cells)
        names = self.columns + ("",) * len(self.cells)
        return [
            f"{names[at]} {self.cells[0]} : {cell}"
            for at, cell in enumerate(self.cells)
            if at
        ]


_ITEM = re.compile(r"^\s*(?:[-*+•]|(\d{1,2})[.)])\s+")
_STOP = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=\S)")


def sentences(text: str, month: int | None = None) -> list[Sentence]:
    """The sentences, with every date in the one form of ``mark_dates``."""
    found: list[Sentence] = []
    heading, counted = "", 0
    columns: tuple[str, ...] = ()
    for line in mark_dates(plain(text), month).splitlines():
        item = _ITEM.match(line)
        if item and item[1]:
            # "37. Twelve of them timed out." is an answer, not number 37 of a list.
            counted = counted + 1 if int(item[1]) == counted + 1 else 0
            item = item if counted else None
        line = line[item.end() :] if item else line
        line = re.sub(r"^\s*(?:#{1,6}|>)\s*", "", line).strip()
        if line.count("|") >= 2:
            cells = tuple(cell.strip() for cell in line.strip("| ").split("|"))
            if not re.search(r"\w", line):
                # The line under the names of the columns.
                columns = found.pop().cells if found and found[-1].row else ()
            else:
                found.append(
                    Sentence(line.strip("| "), False, heading, True, cells, columns)
                )
            continue
        columns = ()
        if not re.search(r"\w", line):
            continue
        for part in _STOP.split(line):
            if re.search(r"\w", part):
                found.append(Sentence(part, bool(item), heading if item else ""))
        if not item:
            heading = found[-1].text
    return found


# ── Numbers ──


@dataclass
class Number:
    value: float
    family: str  # count, time (milliseconds), money, percent
    noun: str
    at: int
    end: int
    total: bool = False  # the 300 of "44 of 300"


def _family(value: float, unit: str, money: bool) -> tuple[float, str]:
    unit = unit.strip()
    if money or re.match(r"usd|dollar|eur", unit):
        return value, "money"
    if unit.startswith("cent"):
        return value / 100, "money"
    if unit in ("%", "percent", "per cent"):
        return value, "percent"
    if unit.startswith(("ms", "milli")):
        return value, "time"
    for start, factor in (("min", 60_000), ("hour", 3_600_000), ("s", 1_000)):
        if unit.startswith(start):
            return value * factor, "time"
    return value * {"k": 1e3, "m": 1e6, "million": 1e6}.get(unit, 1), "count"


def without_names(text: str, vocabulary: Vocabulary) -> str:
    """Names, IDs, times, years and version numbers blanked out: their digits are no
    numbers. Dates are left as ``@12-24``, which no number is read from."""
    text = vocabulary.mentions(text)[1]
    for pattern in (UUID, _TIME, _YEAR, re.compile(r"\b\d+\.\d+\.\d+\b")):
        text = pattern.sub(lambda m: "\0" * len(m.group()), text)
    # Anything that mixes letters and digits: "v11", "T-71036", "sku-12345", "e4501".
    return re.sub(
        r"(?<![\w@$€])(?=[\w-]*[a-z])(?=[\w-]*\d)(?!\d+(?:ms|s|k|m|x)\b)(?!\d+(?:st|nd|rd|th)\b)"
        r"[a-z\d][\w-]*",
        lambda m: "\0" * len(m.group()),
        text,
    )


def numbers_in(text: str, vocabulary: Vocabulary) -> list[Number]:
    text = without_names(text, vocabulary)
    found = []
    for pattern in (_NUMBER, _WORD_NUMBER):
        for match in pattern.finditer(text):
            group = match.groupdict()
            if group.get("word"):
                value = float(_WORDS[group["word"]])
            else:
                value = float(
                    re.sub(r"[ ,]", "", group["digits"]) + (group["rest"] or "")
                )
            number, family = _family(
                value, group["unit"] or "", bool(group.get("money"))
            )
            noun = _noun(text, match.start(), match.end())
            if group.get("word") == "one":
                noun = "one"  # mostly no number: "the one", "one of them"
            found.append(Number(number, family, noun, match.start(), match.end()))
    found.sort(key=lambda number: number.at)
    for one in found:
        # "Of the 24 items, 9 are pending."
        one.total = bool(_OF.search(text[: one.at]))
    for one, other in zip(found, found[1:], strict=False):
        between = text[one.end : other.at]
        if re.fullmatch(
            r"(?: \w+){0,2} ?(?:out of|of|/) ?(?:the |all |its |their |a total of |those |these )*"
            r"(?:project's )?",
            between,
        ):
            other.total = True
            one.noun = one.noun or other.noun
    return found


_OF = re.compile(r"\bof (?:the |all |its |their |these |those )*$")


def _noun(text: str, start: int, end: int) -> str:
    before = _BEFORE.search(text[:start])
    if before:
        return "attempt" if "numbered" in before[1] else before[1]
    following: list[str] = re.findall(r"[a-z']+|[^\sa-z']", text[end : end + 60])
    for word in following[:4]:
        if not word[0].isalpha():
            break
        single = word.removesuffix("s")
        for form in (word, single):
            if form in OTHER_NOUNS:
                return form
        if word in ("and", "but", "in", "are", "is", "were", "was", "failed", "of"):
            break
    return ""
