"""Naming a group of answers for Topics (CONTRACT C3): the thinking model
names it against its nearest outside answers; when the model can't be
used, the group is named by its most distinctive words ("refund · status")
and the topic records ``named_by="keywords"``.
"""

from __future__ import annotations

import numpy as np
import structlog

from ee.agenthub.insights.llm import InsightModelError

logger = structlog.get_logger(__name__)

MODEL = "model"
KEYWORDS = "keywords"
OTHER = "Other"
SEPARATOR = " · "
MAX_TERMS = 3
MIN_TERMS = 2
SMOOTHING = 1e-3
NAME_CHARS = 120
# What a group without a theme of its own is called: the namer is asked to
# answer "Mixed" for one, and the others say the same.
LEFTOVERS = frozenset(
    {
        "mixed",
        "other",
        "others",
        "misc",
        "miscellaneous",
        "general",
        "various",
        "uncategorized",
        "uncategorised",
        "unnamed",
        "none",
    }
)
# The ones that say so whatever follows ("Other retail questions"); "General
# knowledge" and "Mixed martial arts" are themes.
LEFTOVER_FIRST = frozenset(
    {"misc", "miscellaneous", "other", "uncategorized", "uncategorised"}
)
# Said to the namer beside its own rule for a group without a theme.
NO_THEME = (
    "Statements that only say that nothing was observed (no visible reaction, no "
    "request made, no feedback given) share no theme; that the agent stays silent "
    'or does not answer is one. Write "Mixed" as it stands, never translated.'
)


def is_leftover(name) -> bool:
    """Whether a name says that its group is what was left over ("Mixed",
    "Miscellaneous requests"): no topic to sort a session into."""
    words = str(name or "").casefold().replace(".", " ").split()
    return " ".join(words) in LEFTOVERS or bool(LEFTOVER_FIRST & set(words[:1]))


def is_word_list(name, description="") -> bool:
    """Whether a name is only a group's most distinctive words ("method ·
    cybercrime"), as one is given when the model can't be used: it comes in
    small letters and without a description."""
    text = str(name or "")
    return SEPARATOR in text and text == text.lower() and not description


def _clean(texts) -> list[str]:
    return [" ".join(str(t or "").split()) for t in texts or [] if str(t or "").strip()]


def keyword_terms(inside: list[str], outside: list[str]) -> list[str]:
    """The 2-3 words or word pairs that most set ``inside`` apart from
    ``outside``: frequent inside, rare outside. A term sharing a word with
    one already chosen is passed over."""
    from sklearn.feature_extraction.text import CountVectorizer

    inside, outside = _clean(inside), _clean(outside)
    if not inside:
        return []
    vectorizer = CountVectorizer(
        ngram_range=(1, 2), stop_words="english", binary=True, lowercase=True
    )
    try:
        counts = vectorizer.fit_transform(inside + outside)
    except ValueError:
        # Nothing but stop words.
        return []
    terms = vectorizer.get_feature_names_out()
    df_in = np.asarray(counts[: len(inside)].sum(axis=0)).ravel()
    df_out = (
        np.asarray(counts[len(inside) :].sum(axis=0)).ravel()
        if outside
        else np.zeros(len(terms))
    )
    p_in = df_in / len(inside)
    p_out = df_out / max(1, len(outside))
    score = ((p_in + SMOOTHING) / (p_out + SMOOTHING)) * p_in
    order = sorted(
        range(len(terms)),
        key=lambda i: (-score[i], -p_in[i], len(terms[i].split()), terms[i]),
    )
    chosen: list[str] = []
    used: set[str] = set()
    for i in order:
        if p_in[i] <= 0:
            break
        words = set(terms[i].split())
        if words & used:
            continue
        chosen.append(str(terms[i]))
        used |= words
        if len(chosen) >= MAX_TERMS:
            break
    return chosen


def keyword_name(inside: list[str], outside: list[str]) -> tuple[str, str, str]:
    terms = keyword_terms(inside, outside)
    if not terms:
        return OTHER, "", KEYWORDS
    return SEPARATOR.join(terms)[:NAME_CHARS], "", KEYWORDS


def name_group(
    inside: list[str], outside: list[str], *, context: str, spend
) -> tuple[str, str, str]:
    """``(name, description, named_by)`` for a group of answers. Without
    answers it is Other, and one of silence is "Mixed" (``NO_THEME``)."""
    inside = _clean(inside)
    if not inside:
        return OTHER, "", KEYWORDS
    try:
        from ee.agenthub.insights.clustering import name_cluster

        name, description = name_cluster(
            inside, _clean(outside), context=f"{context}\n{NO_THEME}", spend=spend
        )
    except InsightModelError:
        return keyword_name(inside, outside)
    except Exception as exc:  # noqa: BLE001 - a name is still given
        logger.warning("topics_naming_model_failed", error_type=type(exc).__name__)
        return keyword_name(inside, outside)
    name = " ".join(str(name or "").split())
    if not name:
        return keyword_name(inside, outside)
    return name, str(description or ""), MODEL
