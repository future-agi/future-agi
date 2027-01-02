"""Finds the pages that fit a question in the public list of documentation pages.

The list holds a title, a path, a one-line summary and a section for each page,
not its text. So the title and the section decide, and the search is BM25 over
these few words with small rules for what this site contains.
"""

import math
import re
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass

_STOP_WORDS = frozenset(
    "a about all an and another any are as at be by can do does every for from get "
    "have how i if in into is it its long me my new no not of on one or our own see "
    "should so that the their them then there this to too two up use using want was "
    "we what when where which who why will with you your".split()
)
# Two words that are one word on the site.
_PHRASES = (
    ("setting up", "setup"),
    ("set up", "setup"),
    ("fall back", "fallback"),
    ("back up", "backup"),
    ("sign in", "signin"),
    ("log in", "signin"),
    ("turn off", "disable"),
    ("self-host", "selfhost"),
    ("self host", "selfhost"),
    ("k8s", "kubernetes"),
)
# What people ask for, and the word the site has for it.
_RELATED = {
    "teammate": ("member",),
    "colleague": ("member",),
    "hide": ("mask",),
    "redact": ("mask",),
    "kept": ("retention",),
    "keep": ("retention",),
    "fallback": ("failover", "routing"),
    "change": ("manage",),
    "openai": ("provider",),
    "anthropic": ("provider",),
    "gemini": ("provider",),
    "bedrock": ("provider",),
}
_ENDINGS = tuple(
    "ations ating ation ators ator ated ates ate ings ing ers ed es s e".split()
)
_TITLE, _SECTION, _PATH, _SUMMARY = 3.0, 1.0, 1.0, 1.0
# BM25: how fast more of one word stops counting, and how much a long entry is
# held back.
_SATURATION, _LENGTH_SHARE = 1.2, 0.3
# How much more a page counts when the question has every word of its title, and
# how much of its score needs the other words of the question.
_TITLE_BONUS, _COVER_SHARE = 0.5, 0.6
# Parts of the site that are right only when the question is about them. Omega
# is a framework of its own, beside the platform these tools belong to.
_OMEGA = re.compile(r"\bomega\b")
_API = re.compile(r"\b(api(?! keys?\b)|endpoints?|rest|http|curl)\b")
_OMEGA_SHARE, _API_SHARE, _REFERENCE_SHARE = 0.5, 0.7, 0.6


@dataclass(frozen=True)
class DocsPage:
    title: str
    path: str
    summary: str = ""
    section: str = ""


def _stem(word: str) -> str:
    """One form for "evaluate", "evaluation" and "evals"; not a real stemmer."""
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            break
    return "evalu" if word == "eval" else word


def _words(text: str) -> set[str]:
    text = text.lower()
    for phrase, word in _PHRASES:
        text = text.replace(phrase, word)
    return {_stem(w) for w in re.findall(r"\w+", text) if w not in _STOP_WORDS}


_RELATED_STEMS = {
    _stem(word): {_stem(other) for other in others} for word, others in _RELATED.items()
}


class PageSearch:
    """One list of pages, prepared once and then asked many times."""

    def __init__(self, pages: Collection[DocsPage]) -> None:
        self._pages = list(pages)
        self._titles = [_words(page.title) for page in self._pages]
        self._weights = [self._weigh(page) for page in self._pages]
        self._places: dict[str, list[int]] = defaultdict(list)
        for place, weights in enumerate(self._weights):
            for word in weights:
                self._places[word].append(place)
        self._usual_length = sum(map(len, self._weights)) / max(len(self._pages), 1)

    @staticmethod
    def _weigh(page: DocsPage) -> dict[str, float]:
        """The weight of every word of an entry, added up over its parts."""
        weights: dict[str, float] = {}
        path = re.sub(r"[/-]", " ", page.path.removeprefix("docs/"))
        for text, weight in (
            (page.title, _TITLE),
            (page.section, _SECTION),
            (path, _PATH),
            (page.summary, _SUMMARY),
        ):
            for word in _words(text):
                weights[word] = weights.get(word, 0) + weight
        return weights

    def _rarity(self, word: str) -> float:
        """A word that many pages have says little about any of them."""
        found = len(self._places.get(word, ()))
        return math.log(1 + (len(self._pages) - found + 0.5) / (found + 0.5))

    def _score(self, place: int, rarity: dict[str, float]) -> float:
        weights, title = self._weights[place], self._titles[place]
        length = 1 - _LENGTH_SHARE + _LENGTH_SHARE * len(weights) / self._usual_length
        found = [word for word in rarity if word in weights]
        score = sum(
            rarity[word] * weights[word] / (weights[word] + _SATURATION * length)
            for word in found
        )
        covered = sum(rarity[word] for word in found) / sum(rarity.values())
        score *= 1 - _COVER_SHARE + _COVER_SHARE * covered
        if matched := sum(rarity[word] for word in title & rarity.keys()):
            score *= 1 + _TITLE_BONUS * matched / sum(map(self._rarity, title))
        return score

    def best(self, query: str, limit: int) -> list[DocsPage]:
        wanted = _words(query)
        for word in tuple(wanted):
            wanted |= _RELATED_STEMS.get(word, set())
        # Sorted, so that equal sums come out equal in every process.
        rarity = {word: self._rarity(word) for word in sorted(wanted)}
        lowered = query.lower()
        shares = {"reference/": _REFERENCE_SHARE}
        if not _OMEGA.search(lowered):
            shares["docs/omega"] = _OMEGA_SHARE
        if not _API.search(lowered):
            shares["docs/api"] = _API_SHARE

        def order(place: int) -> tuple[float, int, str]:
            path = self._pages[place].path
            score = self._score(place, rarity)
            for start, share in shares.items():
                if path.startswith(start):
                    score *= share
            return -score, len(path), path

        found = {place for word in wanted for place in self._places.get(word, ())}
        return [self._pages[place] for place in sorted(found, key=order)[:limit]]
