"""The one rule that finds memories by their words.

``search_memory``, the memories of a chat turn and ``recall_check`` all use it. It is
BM25, the usual word ranking, over word stems and without the filler words of a
question. It runs in Python and not in Postgres, so it finds the same whatever the
locale of the database is, and the check measures what is shipped.

A chat message is often longer than its question: there is a story around it, or a log
below it. Summed up, all those words outweigh the few that matter. So each sentence is
a question of its own, a memory counts by the one it answers best, and it answers a
sentence the better the more of its words it has.

The stemmer and the filler words are our own and short. Those of ``nltk`` would do, but
its import takes seconds, more than a turn may wait for its memories, and its list of
filler words is a download.
"""

from __future__ import annotations

import math
import re
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from operator import add
from typing import TypeVar

Id = TypeVar("Id")

# How fast a repeated word stops counting, and how much a long text has to hold more.
_K1, _B = 1.2, 0.75

# So few texts may always share a word.
_FEW = 5

# A sentence ends here. One of more words than this is taken in pieces that overlap,
# because people forget the full stop before their question.
_SENTENCE = re.compile(r"(?<=[.!?\u061f\u06d4])\s+|[\n\u3002\uff01\uff1f\uff61\u0964]+")
_PIECE_WORDS, _PIECE_STEP = 16, 8

# As much of a word is the start of a longer one. An encoded file has no spaces either.
_LONGEST_START = 40

# Words that shape an English question and say nothing about its subject.
_FILLER = frozenset(
    """a about after again all also am an and any are as at be because been before being
    but by can could did do does doing done down each else every few for from further
    get gets getting got had has have having he her here hers him his how i if in into
    is it its just let like ll made make many may me might more most much must my need
    no nor not now of off on once only or other our ours out over own per please re
    same shall she should so some still such than that the their them then there these
    they thing this those through to too under until up upon us ve very want was we
    well were what when where whether which while who whom whose why will with without
    would yes yet you your yours""".split()
)

# Thai, Lao, Burmese, Khmer, Japanese and Chinese put no spaces between words, and
# Korean puts none between a word and its particle.
_SMALL_LETTERS = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff"
_SIGNS = (
    "\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\uac00-\ud7a3\U00020000-\U0003ffff"
)
_NO_SPACES = re.compile(f"[{_SIGNS}]+|[{_SMALL_LETTERS}]+")
_IS_SIGN = re.compile(f"[{_SIGNS}]")
# Hebrew and Arabic write "the" and "in" as the first letters of the next word.
_GLUED = re.compile("[\u0590-\u06ff]")
_VOWEL = re.compile("[aeiouy]")
_LATE_ENDING = re.compile(r"(?<=[a-z]{5})(?:ly|al|ion|or)$")
# An ending that is cut off so that the rest can be the start of a longer word.
_ENDING = re.compile(r"(?<=[a-z]{4})(?:ies|y)$|(?<=[a-z]{3})s$")


class _Letters(dict[int, str]):
    """For ``str.translate``: small letters, and a space for all that ends a word. Vowel
    signs, as in Hindi, belong to it. Of a text without spaces nothing is left."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        in_word = unicodedata.category(char)[0] in "LMN" and not _NO_SPACES.match(char)
        self[code] = char.casefold() if in_word else " "
        return self[code]


_LETTERS = _Letters()


def ranked_by_words(
    query: str,
    texts: Iterable[tuple[Id, str]],
    until: float | None = None,
    *,
    common: float = 1.0,
) -> list[Id]:
    """The IDs of the texts that share a word with ``query``, the best ones first.

    A word counts for more the fewer texts have it, and a short text needs fewer of
    them. The order given decides a tie. A word that more than the share ``common`` of
    the texts have makes no match by itself: it is a filler word of that workspace, in
    whatever language. Raises ``TimeoutError`` after ``until``, a value of
    ``time.monotonic()``.
    """

    def check_time() -> None:
        if until is not None and time.monotonic() > until:
            raise TimeoutError

    question = _Question(query)
    if not question.sentences:
        return []
    ids: list[Id] = []
    sizes: list[int] = []
    held: list[Counter[str]] = []
    seen: set[str] = set()
    found: dict[str, tuple[str, ...]] = {}
    for id_, text in texts:
        check_time()
        text = unicodedata.normalize("NFC", text)
        words = Counter(text.translate(_LETTERS).split())
        # Each different word is looked up once, however many texts have it.
        for word in words.keys() - seen:
            seen.add(word)
            if match := question.terms_in(word):
                found[word] = match
        counts = question.pieces_in(text)
        for word in words.keys() & found.keys():
            for term in found[word]:
                counts[term] += words[word]
        ids.append(id_)
        sizes.append(len(text))
        held.append(counts)

    having = Counter(term for counts in held for term in counts)
    rare = {
        term: math.log(1 + (len(ids) - having[term] + 0.5) / (having[term] + 0.5))
        for sentence in question.sentences
        for term in sentence
    }
    # The sentences by what the texts have of them. Of those that are the same then, as
    # the lines of a log are, the one with the least else in it is enough.
    asked: dict[frozenset[str], float] = {}
    for sentence in question.sentences:
        if known := sentence.intersection(having):
            whole = sum(rare[term] for term in sentence)
            asked[known] = min(whole, asked.get(known, whole))
    wholes = list(asked.values())
    places: dict[str, list[int]] = defaultdict(list)
    for place, known in enumerate(asked):
        for term in known:
            places[term].append(place)

    # In a handful of texts a quarter says nothing.
    most = max(len(ids) * common, _FEW)
    telling = {term for term, count in having.items() if count <= most}
    usual = sum(sizes) / len(sizes) if any(sizes) else 1.0
    scores: dict[Id, float] = {}
    for id_, size, counts in zip(ids, sizes, held, strict=True):
        if not counts:
            continue
        check_time()
        much = _K1 * (1 - _B + _B * size / usual)
        score: dict[int, float] = defaultdict(float)
        part: dict[int, float] = defaultdict(float)
        matched: set[int] = set()
        for term, count in counts.items():
            weight = rare[term] * count * (_K1 + 1) / (count + much)
            for place in places[term]:
                score[place] += weight
                part[place] += rare[term]
            if term in telling:
                matched.update(places[term])
        if matched:
            scores[id_] = max(score[at] * part[at] / wholes[at] for at in matched)
    return sorted(scores, key=scores.__getitem__, reverse=True)


class _Question:
    """What each sentence of a message looks for, and what of it a text has."""

    def __init__(self, message: str) -> None:
        self._stems: set[str] = set()
        self._starts: dict[str, str] = {}
        self._inside: set[str] = set()  # words that may stand anywhere in a word
        # Of texts without spaces. Nobody marks where a word starts there, so these are
        # all the pieces as long as a word: of two signs, or of four small letters.
        self._pairs: set[str] = set()
        self._fours: set[str] = set()
        self._shorter: set[str] = set()
        known: dict[str, frozenset[str]] = {}
        sentences: dict[frozenset[str], None] = {}  # in order, each one once
        for sentence in _SENTENCE.split(unicodedata.normalize("NFC", message)):
            words = sentence.split()
            for word in words:
                if word not in known:
                    known[word] = frozenset(self._terms(word))
            last = max(1, len(words) - _PIECE_WORDS + _PIECE_STEP)
            for start in range(0, last, _PIECE_STEP):
                piece = words[start : start + _PIECE_WORDS]
                sentences[frozenset().union(*(known[word] for word in piece))] = None
        sentences.pop(frozenset(), None)
        self.sentences = list(sentences)

    def _terms(self, text: str) -> Iterator[str]:
        for run in _NO_SPACES.findall(text):
            size, pieces = (2, self._pairs) if _IS_SIGN.match(run) else (4, self._fours)
            if len(run) < size:
                self._shorter.add(run)
                yield run
            for at in range(len(run) - size + 1):
                pieces.add(run[at : at + size])
                yield run[at : at + size]
        for word in text.translate(_LETTERS).split():
            if _GLUED.match(word):
                self._inside.add(word)
                yield word
            # "US" and "IT" are names, "us" and "it" are none.
            elif word not in _FILLER or (len(word) > 1 and text.isupper()):
                term = _stem(word)
                self._stems.add(term)
                # "deploy" finds "deployment". A short one would start too many.
                start = _ENDING.sub("", word)[:_LONGEST_START]
                if len(start) > 3:
                    self._starts.setdefault(start, term)
                yield term

    def terms_in(self, word: str) -> tuple[str, ...]:
        found = {term for term in self._inside if term in word}
        if (stem := _stem(word)) in self._stems:
            found.add(stem)
        if self._starts:
            most = min(len(word), _LONGEST_START)
            starts = (word[:end] for end in range(4, most + 1))
            found.update(
                self._starts[start] for start in starts if start in self._starts
            )
        return tuple(found)

    def pieces_in(self, text: str) -> Counter[str]:
        counts: Counter[str] = Counter()
        if text.isascii():
            return counts
        if self._pairs:
            pairs = map(add, text, text[1:])
            counts.update(filter(self._pairs.__contains__, pairs))
        if self._fours:
            fours = map("".join, zip(text, text[1:], text[2:], text[3:], strict=False))
            counts.update(filter(self._fours.__contains__, fours))
        for piece in self._shorter:
            if count := text.count(piece):
                counts[piece] = count
        return counts


def _stem(word: str) -> str:
    """A small form of Porter's stemmer: "policies" and "policy", "returned" and
    "returns", "approve" and "approval" become the same. What comes out need not be a
    word. Other languages pass, except for an ending or two."""
    if len(word) < 4 or not (word.isascii() and word.isalpha()):
        return word
    if word.endswith(("ies", "sses")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for ending in ("ing", "ed"):
        rest = word.removesuffix(ending)
        if rest != word and len(rest) > 2 and _VOWEL.search(rest):
            word = rest
            break
    word = _LATE_ENDING.sub("", word)
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    if len(word) > 3 and word[-1] == word[-2]:  # shipped and ship, labelled and label
        word = word[:-1]
    if len(word) > 2 and word.endswith("y") and word[-2] not in "aeiou":
        word = word[:-1] + "i"
    return word
