"""The question Falcon asks before it changes something, and the answer to it."""

from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Iterable
from typing import Any

_YES = (
    "y|ya|yea|yeah|yep|yup|k|ok|okay|sure|fine|agreed|absolutely|definitely"
    "|certainly|of course|do (?:it|that|so|them|both|all)|run (?:it|that|them)"
    "|go|go for it|sounds good|looks good|works for me"
)
_FILLER = "please|thanks|thank you|then|now|great|good|all|thats|it is"
_SHORT_YES_RE = re.compile(
    rf"(?:(?:{_FILLER}) )*(?:{_YES})(?: (?:{_YES}|{_FILLER}))*", re.IGNORECASE
)
# A yes in a longer reply opens a part of it: "Looks right, go ahead". Elsewhere the
# same words tell something else: "I will confirm later", "I can't approve this". And
# "confirm the columns first" asks Falcon to confirm.
_LEAD = (
    f"{_YES}|{_FILLER}|i|we|it|(?:this|that)(?: is)?|you (?:can|may)|lets|let us"
    "|so|and|just|already|said|alright|perfect"
)
# "Confirm" is a yes on its own: "confirm it, thanks", "confirm and proceed". With
# anything else after it the person asks: "please confirm it's only the test rows".
_BARE_CONFIRM = (
    r"confirm(?=(?: (?:it|this|them|both|all|now|then|please|thanks|thank you))*$"
    r"| and (?:proceed|go ahead)\b| delet(?:e|ion)$)"
)
_LEADING_YES_RE = re.compile(
    rf"(?:(?:{_LEAD}) )*(?:(?:i|we) confirm|{_BARE_CONFIRM}|confirmed|yes"
    r"|approved?|proceed|go ahead)\b",
    re.IGNORECASE,
)
_PART_END_RE = re.compile(r"[.,;:!]\s|\s-\s|[\n\u2013\u2014]")
_WORD_RE = re.compile(r"[^\W_]+")
# Many people leave the question mark out: "what happens if I confirm", "tell me the
# columns before I say yes", "please confirm which dataset". "Not yet" waits as well.
_QUESTION_RE = re.compile(
    r"\?(?!\w)|^\W*(?:what|which|who|why|how|is|are|does)\b|\bnot\s+(?:yet|now)\b"
    r"|\b(?:if|when|before|until|unless|once|should|shall)\s+(?:i|we)\s+(?:\w+\s+)?"
    r"(?:confirm(?:ed)?|yes|approved?|proceed|go\s+ahead)\b"
    r"|\bconfirm\s+(?:what|which|who|why|how|whether|if)\b",
    re.IGNORECASE,
)

# For a change that only a plain yes confirms: nothing but words of agreement, and those
# that repeat the change. "Yes, but only here" and "yes, tomorrow" are none.
_AGREES = (
    rf"{_YES}|{_FILLER}|yes|(?:(?:i|we) )?(?:confirm|approve)(?: (?:it|this|that))?"
    "|confirmed|approved|proceed|go ahead"
)
_PLAIN_YES_RE = re.compile(rf"(?:{_AGREES})(?: (?:{_AGREES}))*", re.IGNORECASE)
_REPEATS_REMOVAL = frozenset(
    "him her them the user member from in whole entire organization organisation org"
    " remove deactivate".split()
)
# Any other sign may say something as well: a thumb down, an arrow.
_OTHER_SIGN_RE = re.compile(
    "[^\\w\\s.,;:!'\"`*()<>\u2013\u2014\u2018\u2019\u201c\u201d"
    "\U0001f44d\U0001f64f\u2705\ufe0f\U0001f3fb-\U0001f3ff-]"
)

# Where one answer covers further changes of the same kind: a dashboard and its
# widgets, a dataset with its columns and rows. Environments, epochs and published
# skills are not here: each step there starts something large or leaves the workspace.
ONE_ANSWER_CATEGORIES = frozenset(
    {
        "annotations",
        "dashboards",
        "datasets",
        "evaluations",
        "experiments",
        "optimization",
        "prompts",
    }
)
# Changes of something that is already there. A yes to a new thing covers none of
# them: nobody was shown what they would overwrite, stop or put live.
EDIT_PREFIXES = ("update_", "rename_", "set_", "stop_")
# Of these the question shows one target, so a yes covers no second one.
ONE_TARGET_PREFIXES = ("set_", "stop_")
# A person's own judgement of an item: only a yes to one of them covers the other.
LABEL_CHANGES = frozenset({"submit_annotation", "complete_annotation_item"})

FOLLOW_THROUGH_NOTE = (
    "The user confirmed. Now finish the whole request, with the other changes named "
    "in the question where it needs them, without asking again."
)


def is_question(text: str) -> bool:
    """Whether the reply asks about the change instead of agreeing to it.

    A yes makes Falcon finish the whole request, so a reply that also asks
    something ("what happens if I confirm?") is no consent.
    """
    return _QUESTION_RE.search(text) is not None


def _words(text: str) -> str:
    return " ".join(_WORD_RE.findall(re.sub("['\u2019]", "", text)))


def is_yes(text: str) -> bool:
    """Whether the reply agrees: "ok", "sure, do it", "Yes, and call it B".

    An informal yes must be the whole reply: the same words inside a longer
    message ("ok then what happens next") ask or comment.
    """
    if len(text) <= 80 and _SHORT_YES_RE.fullmatch(_words(text)):
        return True
    return any(_LEADING_YES_RE.match(_words(part)) for part in _PART_END_RE.split(text))


def is_plain_yes_to_removal(text: str, tool_name: str, address: str) -> bool:
    """Whether the reply agrees to remove or deactivate this member, and says no more."""
    if len(text) > 200:
        return False
    if address:
        # The whole address, and no longer one that ends or begins like it.
        text = re.sub(
            rf"(?<![^\s<('\"`:,*]){re.escape(address)}(?![\w@-]|\.\w)",
            " ",
            text,
            flags=re.IGNORECASE,
        )
    if "@" in text or _OTHER_SIGN_RE.search(text):
        return False
    verb = tool_name.partition("_")[0]
    other_verbs = {"remove", "deactivate"} - {verb}
    words = [
        word
        for word in _words(text).split()
        if word.lower() not in _REPEATS_REMOVAL - other_verbs
    ]
    return _PLAIN_YES_RE.fullmatch(" ".join(words)) is not None


def args_digest(canonical_args: str) -> str:
    """The stored fingerprint of one call's exact arguments."""
    return hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()


def held_call_keys(pending: Iterable[dict[str, Any]]) -> set[tuple[str, str]]:
    """(tool name, arguments digest) of each held call, old records included."""
    keys: set[tuple[str, str]] = set()
    for item in pending:
        name = item.get("tool_name")
        if not isinstance(name, str):
            continue
        if isinstance(item.get("args_digest"), str):
            keys.add((name, item["args_digest"]))
        elif isinstance(item.get("args_canonical"), str):
            keys.add((name, args_digest(item["args_canonical"])))
    return keys


def held_follow_ups(pending: Iterable[dict[str, Any]]) -> set[str]:
    """Names of the further changes the question offered, none in old records."""
    names: set[str] = set()
    for item in pending:
        follow_ups = item.get("follow_ups")
        if isinstance(follow_ups, list):
            names.update(name for name in follow_ups if isinstance(name, str))
    return names


def open_request(held: dict[str, Any]) -> dict[str, Any]:
    """What a request still needs once its question got no answer: no call to run."""
    return {
        key: held[key] for key in ("tool_name", "mode", "skill_id") if held.get(key)
    }


@functools.cache
def _builtin_workflows() -> tuple[frozenset[str], ...]:
    from ee.falcon_ai.builtin_skills_loader import load_builtin_skills

    return tuple(frozenset(skill["tool_names"]) for skill in load_builtin_skills())


def workflow_tool_names(tool_names: Iterable[str]) -> set[str]:
    """Tools of every built-in skill that works with one of ``tool_names``.

    Read from the shipped skills, never from a skill a member wrote: this list
    decides what one "yes" covers.
    """
    wanted = set(tool_names)
    return {name for tools in _builtin_workflows() if tools & wanted for name in tools}


def confirmation_question(proposals: Iterable[str], follow_ups: Iterable[str]) -> str:
    """The question for the held calls and the further changes a yes covers."""
    lines = ["Confirmation required before running:", *proposals]
    changes = ", ".join(name.replace("_", " ") for name in follow_ups)
    if changes:
        lines += [
            "",
            f"Your answer also covers the other changes this may need: {changes}.",
        ]
    return "\n".join([*lines, "", 'Reply "yes" to proceed, or "cancel" to stop.'])
