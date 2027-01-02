"""The question Falcon asks before it changes something, and the answer to it."""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ee.falcon_ai.named_targets import address_in, addresses_in
from ee.falcon_ai.question_text import KIND_NOUNS
from ee.falcon_ai.yes_words import (
    ACTION_NOUNS,
    AGREE,
    FINE,
    GO,
    JOIN,
    LEAD,
    MAY,
    PLEASE,
    POLITE_WORDS,
    SAME_ACTION,
    SAME_THING,
    TAIL,
    THANKS_WORDS,
    WORDS,
    YES,
    Phrase,
    both_ends,
    looks_like_a_name,
    may_be_said,
    name_words,
    phrases,
    tokens,
    verb_of,
    without_echo,
)

# The open question of a chat: its held calls, or what is left of the request. An
# earlier version of the server runs whatever stands here on the next "yes", so during a
# deploy or after a rollback nothing else may. It drops the ``question_id`` whenever it
# writes here, and with it our question is over.
QUESTION_KEY = "pending_destructive_confirmation"
# All the rest that is known about the held calls of a chat.
MARKS_KEY = "held_calls"
# What the buttons need of the open question: its id, its message, its sentences.
ASKED = "asked"
# How the questions of this chat were answered, by the message that asked.
ANSWERS = "answers"
_MAX_ANSWERS = 100
# Held, but a Stop came before the question was on the screen.
UNASKED = "unasked"
# Agreed to, and in the hands of the run that took the answer.
ANSWERED = "answered"
# Asked about, and the reply was no yes.
REFUSED = "refused"
_LISTS = (UNASKED, ANSWERED, REFUSED)
_MAX_MARKS = {ANSWERED: 50, REFUSED: 200}
# A run that was cut off never ends its marks.
_MARK_SECONDS = 7 * 24 * 60 * 60
# What became of a call that the user agreed to.
RUNNING, DONE, NOT_MADE = "running", "done", "not made"
UNKNOWN, ASKED_AGAIN = "unknown", "asked again"
# The same on the card, after a click.
_RESULTS = {
    RUNNING: "confirmed",
    DONE: "confirmed",
    NOT_MADE: "not carried out",
    UNKNOWN: "not known",
    ASKED_AGAIN: "asked again",
}
_IN_PART = "carried out in part"
CONFIRMATION_RESULTS = [
    "confirmed",
    "cancelled",
    "answered in the chat",
    "not carried out",
    _IN_PART,
    "asked again",
    "not known",
]
_PARTS = {
    DONE: "Done",
    ASKED_AGAIN: "Asked again",
    NOT_MADE: "Not carried out",
    UNKNOWN: "Not known",
}

_CANCEL_RE = re.compile(
    r"\b(?:cancel|abort|stop|no(?!\s+longer)|nope|deny|reject|never\s*mind|nevermind"
    r"|don'?t|do\s+not)\b",
    re.IGNORECASE,
)

# Each sends the words of its search to a service outside. One answer covers them all.
SEARCHES_OUT = frozenset({"web_search"})
_SEARCH_ORDER_RE = re.compile(
    r"\b(?:search|look|find|check|browse|research)\b[^.?!\n]{0,200}\b(?:web|internet|online)\b"
    r"|\bweb\s?search\b|\bgoogle\s+(?:it|this|that|them|these|for)\b",
    re.IGNORECASE,
)
_NEGATED_RE = re.compile(
    r"\b(?:no|not|never|without|stop|cannot)\b|n['\u2019]t\b|\bdont\b", re.IGNORECASE
)
_TAKES_AWAY = frozenset(
    "delete remove revoke rotate erase purge destroy wipe discard".split()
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
# One run on a text that was shown is no yes to a run over a whole dataset.
_ONLY_ITSELF = ("add_", "run_evaluation", "test_evaluation", *EDIT_PREFIXES)

FOLLOW_THROUGH_NOTE = (
    "The user confirmed. Now finish the whole request, with the other changes named "
    "in the question where it needs them, without asking again."
)


QUESTION_CLOSED = "The question is no longer open."
ANSWERED_ANOTHER_QUESTION = (
    "Your answer was to an earlier question, so it does not count for this one, which is "
    "open now."
)
ANSWERED_NO_QUESTION = (
    "This question was not on your screen, so your answer does not count for it."
)


def orders_a_search(text: Any) -> bool:
    """Whether the user typed that Falcon should search the web."""
    text = both_ends(text) if isinstance(text, str) else ""
    return (
        _SEARCH_ORDER_RE.search(text) is not None and _NEGATED_RE.search(text) is None
    )


def takes_something_away(tool_name: str) -> bool:
    """Whether the name of a tool says that its change does not come back."""
    return not _TAKES_AWAY.isdisjoint(name_words(tool_name))


# ── What a typed reply says ─────────────────────────────────────────────────────
#
# A yes has one of a few forms, and every word of it is known: agreement ("yes, go
# ahead"), the held action as an order ("delete the dataset"), or agreement and the thing
# ("yes, tickets-a"). A list of words that take a yes back is never complete, and a list of
# good words alone does not see that "yes, archive it" asks for something else.

# The held action as an order, the thing it is about, and "all three" of several.
ORDER, THING, ALL = "order", "thing", "all"
# From what was said so far, by the phrase that follows, to what is said then.
_FORMS = {
    "": {LEAD: "", JOIN: "on", PLEASE: "please", YES: "yes", GO: "yes"}
    | {ORDER: "done", THING: "the thing", FINE: "fine", MAY: "may", ALL: "done"}
    | {AGREE: "agreed"},
    "fine": {YES: "yes", GO: "yes", ORDER: "done"},
    # What it agrees to is the action. With a thing behind it, see ``_about``.
    "agreed": {YES: "yes", GO: "yes", AGREE: "agreed", TAIL: "agreed", JOIN: "on"}
    | {PLEASE: "agreed", ORDER: "done", MAY: "may"},
    # "Then ..." and "please ..." wait for more. "Please confirm" asks Falcon.
    "on": {JOIN: "on", PLEASE: "please", YES: "yes", GO: "yes", ORDER: "done"}
    | {MAY: "may", AGREE: "agreed"},
    "may": {ORDER: "done"},
    "please": {JOIN: "please", PLEASE: "please", GO: "yes", ORDER: "done"},
    "yes": {YES: "yes", GO: "yes", TAIL: "yes", JOIN: "on", PLEASE: "yes, please"}
    | {ORDER: "done", THING: "done", MAY: "may", ALL: "done", AGREE: "agreed"},
    "yes, please": {TAIL: "yes, please", JOIN: "please", GO: "yes", ALL: "done"}
    | {ORDER: "done", THING: "done"},
    "the thing": {YES: "done", GO: "done", PLEASE: "the thing"},
    "done": {YES: "done", GO: "done", TAIL: "done", PLEASE: "done", AGREE: "done"},
}
_IS_A_YES = {"yes", "yes, please", "fine", "agreed", "done"}
_THAT_IS, _CALL_IT = ("thats", "that is"), ("call it", "name it")
_CONFIRM, _APPROVE = ("confirm", "i confirm"), ("approve", "i approve")
# "Stop it" answers the question, also where stopping something is what is held.
_NO_ORDERS = {"cancel", "stop", "abort", "reject", "deny", "skip", "pause", "hold"}
_QUOTES = "[\"'\u201c\u201d\u201e\u2018\u2019\u00ab\u00bb]*"
_MAX_REPLY = 300
_NUMBERS = "zero one two three four five six seven eight nine ten".split()
# Stand for the name of the thing where the reply has it letter for letter.
_THE_NAME, _PLAIN_NAME, _ORDERED_NAME = "\ue000", "\ue001", "\ue002"


def _kinds(call: dict[str, Any]) -> set[str]:
    """What the thing of a call is: "annotation queue", "queue"."""
    nouns = call.get("nouns")
    kinds = {" ".join(tokens(str(n))) for n in nouns or ()} - {""}
    kinds |= {kind.rpartition(" ")[2] for kind in kinds}
    kinds |= {kind.removesuffix("s") for kind in kinds}
    return kinds | {SAME_THING[kind] for kind in kinds if kind in SAME_THING}


def _several(calls: list[dict[str, Any]]) -> int:
    """How many things the question is about, 0 where a count would mislead."""
    counts = [1]
    for call in calls:
        counts.append(len(_named(call)))
        args, kinds = call.get("args"), _kinds(call)
        for key, value in args.items() if isinstance(args, dict) else ():
            of_what = " ".join(name_words(key)).removesuffix(" ids").rpartition(" ")[2]
            if isinstance(value, list) and (
                not kinds
                or of_what.removesuffix("s") in kinds | {"id"}
                or takes_something_away(call["tool_name"])
            ):
                counts.append(len(value))
    if len(calls) < 2:
        return max(counts)
    return len(calls) if max(counts) == 1 else 0


def _texts(stored: Any) -> list[str]:
    return [t for t in stored if isinstance(t, str)] if isinstance(stored, list) else []


def _named(call: dict[str, Any]) -> list[str]:
    return [name for name in _texts(call.get("named")) if name]


def _names_for_it(call: dict[str, Any]) -> list[str]:
    """Also the name of a person whom the question is about by the address. That is one
    thing with two names, so ``_several`` does not count it."""
    return [*_named(call), *filter(None, _texts(call.get("also")))]


def _verbs(call: dict[str, Any], kinds: set[str]) -> tuple[set[str], set[str], str]:
    """The verbs that order this call, those that do so only behind a yes, and whole
    orders in other languages."""
    verb = call["verb"] if "verb" in call else verb_of(call["tool_name"])
    if verb in _NO_ORDERS:
        return set(), set(), ""
    own, elsewhere = SAME_ACTION.get(verb, (verb, ""))
    verbs = {verb, *own.split("|")} - {""}
    if kinds & {"issue", "ticket"} and "create" in verbs:
        verbs |= {"open", "file", "raise"}
    # By itself "change it" may ask for another proposal.
    behind_a_yes = {"change", "set"} - {verb} if "update" in verbs else set()
    behind_a_yes |= {verb} & {"change", "edit"}
    return verbs - behind_a_yes, behind_a_yes, elsewhere


def _about_all(calls: list[dict[str, Any]], count: int) -> dict[Phrase, str]:
    """What a yes to several calls or things may say: all of them, and nothing by name.

    "Delete all three" as well, but only where all are the same action on the same kind
    of thing: the words of one call are none for another.
    """
    numbers = {str(count), *_NUMBERS[count : count + 1]} if count > 1 else set()
    counted = {f"all {number}" for number in numbers}
    counted |= {"both"} if count == 2 else set()
    each = "all|all of them|all of these|all of those|every one of them|each of them"
    each += "|todos|todas|tous|toutes|alle|tutti|tutte|sab"
    if count == 2:
        each += (
            "|both of them|both of these|ambos|les deux|beide|entrambi|dono|दोनों|両方"
        )
    all_of_them = {*each.split("|"), *counted, *(f"all {n} of them" for n in numbers)}
    kinds = _kinds(calls[0]) if calls else set()
    verbs, behind_a_yes, _ = _verbs(calls[0], kinds) if calls else (set(), set(), "")
    before = ["", "to ", "for ", "with ", "do ", "confirm ", "go ahead with "]
    if not any(takes_something_away(call["tool_name"]) for call in calls):
        before.append("approve ")
    said = {ALL: {f"{word}{each}" for word in before for each in all_of_them}}

    if kinds and all(
        (_kinds(call), _verbs(call, kinds)[:2]) == (kinds, (verbs, behind_a_yes))
        for call in calls
    ):
        those = ("these", "those", "the")
        counted |= {f"{the} {number}" for the in those for number in numbers}
        with_kind = {
            f"{these} {kind.removesuffix('s')}s"
            for these in counted | {"these"}
            for kind in kinds
        }
        objects = all_of_them | counted | with_kind | {"them", "them all", "these"}
        objects |= {"them both"} if count == 2 else set()
        said[ORDER] = {f"{verb} {thing}" for verb in verbs for thing in objects}
        said[THING] = {f"{v} {thing}" for v in behind_a_yes for thing in objects}
        said[THING] |= with_kind | {f"those {number}" for number in numbers}
    return {p: kind for kind, texts in said.items() for t in texts for p in phrases(t)}


def _about(call: dict[str, Any]) -> dict[Phrase, str]:
    """What a yes to this one call may say besides: its action, its thing, its numbers."""
    kinds = _kinds(call)
    names = {_THE_NAME, _PLAIN_NAME}
    of_the_kind = {f"{kind} {name}" for kind in kinds for name in names}
    of_the_kind |= {f"{name} {kind}" for kind in kinds for name in names}
    things = {f"{the} {kind}" for the in ("the", "this", "that") for kind in kinds}
    things |= of_the_kind | {f"the {thing}" for thing in of_the_kind}
    things |= {_THE_NAME, f"the {_THE_NAME}", f"the {_THE_NAME} one"}
    things |= {"this one", "that one"}
    objects = things | {"it", "this", "that", _PLAIN_NAME, f"the {_PLAIN_NAME}"}
    # Whole sentences that point at the thing, so only behind a yes.
    things |= {f"{that} the right {kind}" for that in _THAT_IS for kind in kinds}
    things |= {f"{that} the one" for that in _THAT_IS}

    verbs, behind_a_yes, elsewhere = _verbs(call, kinds)
    things |= {f"{verb} {thing}" for verb in behind_a_yes for thing in objects}
    if "create" in verbs:
        things |= {f"{call_it} {name}" for call_it in _CALL_IT for name in names}
    if "delete" in verbs:
        things |= {f"{thing} can go" for thing in objects}
    if "run" in verbs:
        objects.add("the run")
    orders = verbs | {f"{word} {thing}" for word in verbs for thing in objects}
    orders |= {*elsewhere.split("|")} | _repeated(call, verbs | behind_a_yes, objects)
    if "delete" in verbs:
        orders |= {f"i want {thing} deleted" for thing in objects}
    around = [("", ""), *((f"{kind} ", "") for kind in kinds)]
    around += [("", f" {kind}") for kind in kinds]
    orders |= {
        f"{verb} {the}{before}{_ORDERED_NAME}{behind}"
        for verb in verbs
        for the in ("", "the ")
        for before, behind in around
    }
    nouns_of_it = {
        f"the {noun}"
        for verb in verbs & {*ACTION_NOUNS}
        for noun in ACTION_NOUNS[verb].split("|")
    }
    objects |= nouns_of_it | {n.removeprefix("the ") for n in nouns_of_it}

    said = {YES: {f"{word} {thing}" for word in _CONFIRM for thing in objects}}
    if takes_something_away(call["tool_name"]):
        # Whoever approves a dataset does not say that it may go.
        said[YES] = {f"{w} {o}" for w in _CONFIRM for o in nouns_of_it | {"it", "this"}}
        said[YES] |= {f"{word} {noun}" for word in _APPROVE for noun in nouns_of_it}
    else:
        said[YES] |= {f"{word} {thing}" for word in _APPROVE for thing in objects}
    said[GO] = {f"{w} {o}" for w in ("go ahead with", "proceed with") for o in objects}
    said[ORDER], said[THING] = orders, things
    table = {p: kind for kind, texts in said.items() for t in texts for p in phrases(t)}
    args, ignored = call.get("args"), _texts(call.get("ignored"))
    for key, value in args.items() if isinstance(args, dict) else ():
        # "200 rows": a number counts with what it counts, if the tool reads it at all.
        if (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and key not in ignored
        ):
            for number in {str(value), f"{value:,}"} if len(key) > 2 else ():
                amount = (*tokens(number), name_words(key)[-1])
                table[amount] = table["all", *amount] = THING
    return table


def _repeated(call: dict[str, Any], verbs: set[str], objects: set[str]) -> set[str]:
    """The sentence of the question as an order: "send it to #eng", "make him an admin"."""
    order = call.get("order")
    given = order if isinstance(order, dict) else {}
    more = {key: _texts(given.get(key)) for key in ("verbs", "objects", "ends")}
    things = objects | {thing.removeprefix("the ") for thing in objects}
    return {
        f"{verb} {thing} {end}".strip()
        for verb in verbs.union(more["verbs"])
        for thing in things.union(more["objects"])
        for end in more["ends"]
    }


# The longest first: an "eval task" is no "eval".
_A_KIND = re.compile(
    rf"({'|'.join(sorted(KIND_NOUNS, key=len, reverse=True))})s?[^\w\s]*(?:\s|$)",
    re.IGNORECASE,
)


def _begins_with_another_kind(name: str, call: dict[str, Any]) -> bool:
    """ "Prompt greeting" may be a prompt, where a dataset of that name is held."""
    kind = _A_KIND.match(name)
    return kind is not None and kind[1].casefold() not in _kinds(call)


def _with_names(text: str, call: dict[str, Any]) -> str:
    """The reply with a sign of ours where it has the whole name of the thing."""
    text = " ".join(text.split())
    for name in _names_for_it(call):
        whole = " ".join(name.split())
        if not may_be_said(whole) or _begins_with_another_kind(whole, call):
            continue

        def mark(found: re.Match[str], whole: str = whole) -> str:
            same_capitals = found[1] == whole and whole != whole.lower()
            clear = looks_like_a_name(whole) or same_capitals
            return f" {_THE_NAME if clear else _PLAIN_NAME} "

        text = re.sub(
            rf"(?<![^\s,;:]){_QUOTES}({re.escape(whole)}){_QUOTES}(?=[.,;:!]*(?:\s|$))",
            mark,
            text,
            flags=re.IGNORECASE,
        )
    return text


def _with_ordered_name(text: str, call: dict[str, Any]) -> str:
    """The same for "delete golden-set": a name that counts only right behind the verb.

    Nothing may stand between, no comma and no new line.
    """
    text = re.sub(r"[^\S\n]+", " ", text)
    for name in _names_for_it(call):
        whole = name.strip()
        if may_be_said(whole, ordered=True):
            text = re.sub(
                rf"(?<=\w ){_QUOTES}{re.escape(whole)}{_QUOTES}(?=[.,;:!]*(?:\s|$))",
                _ORDERED_NAME,
                text,
                flags=re.IGNORECASE,
            )
    return text


def _is_only_polite(text: str, *, unasked: bool) -> bool:
    """For a deletion that nobody may have ordered, "ok thanks" and "that's right" may be
    said to something else. To everything else they are a yes."""
    words = {w for w in tokens(text) if w.isalnum() or YES in WORDS.get((w,), ())}
    return unasked and bool(words) and words <= POLITE_WORDS | THANKS_WORDS


def _names_no_other_address(text: str, calls: list[dict[str, Any]]) -> bool:
    """ "Yes, make bob.jones@acme.com an admin" is none to a question about bob-jones@."""
    rest = text.replace("\uff20", "@").replace("\ufe6b", "@")
    if "@" not in rest:
        return True
    asked = json.dumps(
        [[call.get(key) for key in ("named", "order", "args")] for call in calls],
        ensure_ascii=False,
        default=str,
    )
    rest = rest.replace("\u2019", "'")
    for address in set(addresses_in(asked)):
        rest = address_in(address).sub(" ", rest)
    return not addresses_in(rest)


def _writes_names_as_names(text: str, calls: list[dict[str, Any]]) -> bool:
    """ "Remove nobody" is no yes, whoever is called Nobody Smith."""
    return not any(
        re.search(
            rf"(?<![\w.@-]){re.escape(name)}(?![\w.@-]*@|\w)", text, re.IGNORECASE
        )
        and not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text)
        for call in calls
        if isinstance(call.get("order"), dict)
        for name in _texts(call["order"].get("capitals"))
    )


def _is_a_yes(text: Any, calls: list[dict[str, Any]]) -> bool:
    if not isinstance(text, str) or len(text) > _MAX_REPLY:
        return False
    if _is_only_polite(text, unasked=any(call.get("unasked") for call in calls)):
        return False
    if any(sign in text for sign in (_THE_NAME, _PLAIN_NAME, _ORDERED_NAME)):
        return False
    if not _names_no_other_address(text, calls) or not _writes_names_as_names(
        text, calls
    ):
        return False
    readings = [text]
    here: dict[Phrase, str] = {}
    count = _several(calls)
    if count != 1:
        here = _about_all(calls, count)
    elif calls:
        here = _about(calls[0])
        readings = [_with_names(text, calls[0]), _with_ordered_name(text, calls[0])]
    return any(_has_a_form(without_echo(tokens(r)), here) for r in readings)


def _has_a_form(words: Phrase, here: dict[Phrase, str]) -> bool:
    longest = max(map(len, (*WORDS, *here)))
    said: list[set[str]] = [{""}, *(set() for _ in words)]
    for start in range(len(words)):
        for end in range(start + 1, min(start + longest, len(words)) + 1):
            phrase = words[start:end]
            kinds = WORDS.get(phrase, set()) | {here.get(phrase, "")}
            for kind in kinds:
                said[end] |= {_FORMS[s][kind] for s in said[start] if kind in _FORMS[s]}
    return not said[-1].isdisjoint(_IS_A_YES)


def read_reply(text: Any, calls: Iterable[dict[str, Any]] = ()) -> str:
    """What a typed reply says to the held calls: confirm, cancel or other."""
    if _is_a_yes(text, list(calls)):
        return "confirm"
    if isinstance(text, str) and _CANCEL_RE.search(both_ends(text)):
        return "cancel"
    return "other"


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


def what_goes_on(held: Iterable[str]) -> Callable[[str], bool]:
    """Whether a further change belongs to what a question asks about.

    A new dataset needs its columns, its rows and its evals. One more row, or another
    value in a cell, needs nothing but more of the same, and a new column no new dataset.
    """
    begun = [name for name in held if not name.startswith(_ONLY_ITSELF)]
    # "create_dataset_with_columns" makes a dataset, like "create_dataset".
    things = [name.partition("_")[2].partition("_with_")[0] for name in begun]

    def goes_on(name: str) -> bool:
        thing = name.removeprefix("create_").partition("_with_")[0]
        # A dataset holds "dataset_column". A prompt and its template are one thing.
        holds_it = name != thing and any(
            one.startswith(f"{thing}_") and one != f"{thing}_template" for one in things
        )
        return bool(begun) and not holds_it

    return goes_on


@dataclass(frozen=True)
class Answer:
    """What a message does to the calls that wait in its chat."""

    # confirm, cancel or other. "closed": a yes to a question that is not open any more.
    # "elsewhere": the same, while another question is open.
    reply: str
    # What the user is told in these two cases.
    told: str = ""
    # The held calls of the open question, and how the question showed them.
    calls: list[dict[str, Any]] = field(default_factory=list)
    shown: list[dict[str, Any]] = field(default_factory=list)
    # Those the message agrees to: all or none.
    agreed: list[dict[str, Any]] = field(default_factory=list)
    # Exact calls that need a question of their own first.
    waiting: set[tuple[str, str]] = field(default_factory=set)
    # What the request still needs to go on: its tools, its skill.
    request: dict[str, Any] = field(default_factory=dict)
    # Whether the turn before wanted a change that needs a yes and never asked: it was
    # stopped, or the call was sent back to the model.
    wanted_more: bool = False


def _keys(calls: Iterable[dict[str, Any]]) -> list[tuple[str, str]]:
    return list(dict.fromkeys(key for call in calls for key in held_call_keys([call])))


def _marks_of(calls: Iterable[dict[str, Any]], **more: Any) -> list[dict[str, Any]]:
    return [{"tool_name": n, "args_digest": d, **more} for n, d in _keys(calls)]


def _without(
    calls: Iterable[dict[str, Any]], others: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    keys = held_call_keys(others)
    return [call for call in calls if not held_call_keys([call]) & keys]


def _items(stored: Any) -> list[dict[str, Any]]:
    return (
        [i for i in stored if isinstance(i, dict)] if isinstance(stored, list) else []
    )


class _Holds:
    """The held calls in a chat's metadata, read, changed in part and written back.

    Several runs and tabs share them. Each takes away only what is its own.
    """

    def __init__(self, metadata: dict[str, Any]):
        self._metadata = metadata
        self.question = _items(metadata.get(QUESTION_KEY))
        marks = metadata.get(MARKS_KEY)
        marks = marks if isinstance(marks, dict) else {}
        self.lists = {name: _items(marks.get(name)) for name in _LISTS}
        answers = marks.get(ANSWERS)
        # How each question was answered, by the message that asked it.
        self.answers: dict[str, dict[str, Any]] = (
            {key: value for key, value in answers.items() if isinstance(value, dict)}
            if isinstance(answers, dict)
            else {}
        )
        asked = marks.get(ASKED)
        asked = asked if isinstance(asked, dict) else {}
        # An earlier version may have answered it, or asked something else since.
        ids = {item.get("question_id") for item in self.question}
        self.asked: dict[str, Any] = asked if ids == {asked.get("question_id")} else {}
        ours_alone = _items(asked.get("calls"))
        if ours_alone and self.asked:
            self.question = ours_alone
        elif ours_alone:
            self.refuse(ours_alone)

    @property
    def open(self) -> list[dict[str, Any]]:
        """The calls a yes would answer, none where only a request is left."""
        return [call for call in self.question if held_call_keys([call])]

    def mark(self, name: str, calls: list[dict[str, Any]], **more: Any) -> None:
        """Add ``calls`` to a list of marks. The oldest go, but none of this batch."""
        new = _marks_of(calls, **more)
        both = _without(self.lists[name], calls) + new
        self.lists[name] = both[-max(_MAX_MARKS[name], len(new)) :]

    def refuse(self, calls: list[dict[str, Any]]) -> None:
        self.mark(REFUSED, calls)

    def drop(self, name: str, calls: list[dict[str, Any]]) -> None:
        self.lists[name] = _without(self.lists[name], calls)

    def ask(self, calls: list[dict[str, Any]], **asked: Any) -> None:
        """Make this the open question, under the message and id in ``asked``."""
        self.question = calls
        self.asked = asked

    def close(self, answer: str, **more: Any) -> None:
        """Note what became of the open question, for whoever still sees it."""
        if self.open and self.asked.get("message_id"):
            question = {"question_id": self.asked["question_id"], "answer": answer}
            question["at"] = int(time.time())
            self.answers[self.asked["message_id"]] = {**question, **more}
        self.question, self.asked = [], {}

    def end(
        self,
        run: str,
        outcomes: dict[tuple[str, str], str],
        asked_again: Iterable[tuple[str, str]] = (),
    ) -> None:
        """Note what became of each call that ``run`` had a yes for."""
        for answer in self.answers.values():
            if answer.get("run") != run:
                continue
            parts: dict[str, list[str]] = {}
            for call in _items(answer.pop("calls", None)):
                for key in held_call_keys([call]):
                    what = outcomes.get(key, NOT_MADE)
                    what = ASKED_AGAIN if key in asked_again else what
                    parts.setdefault(what, []).append(str(call.get("text")))
            only = next(iter(parts), UNKNOWN)
            answer["ended"] = parts if len(parts) > 1 else only
            del answer["run"]

    def release(self, run: str) -> None:
        """``run`` is over: its calls may be made anew."""
        self.lists[ANSWERED] = [m for m in self.lists[ANSWERED] if m.get("run") != run]

    def write(self) -> None:
        old = time.time() - _MARK_SECONDS
        self.lists[ANSWERED] = [m for m in self.lists[ANSWERED] if m.get("at", 0) > old]
        marks: dict[str, Any] = {name: c for name, c in self.lists.items() if c}
        if self.answers:
            # By their time: the database does not keep the order of the keys.
            by_time = sorted(self.answers.items(), key=lambda a: a[1].get("at", 0))
            marks[ANSWERS] = dict(by_time[-_MAX_ANSWERS:])
        question = self.question
        if self.asked:
            marks[ASKED] = {k: v for k, v in self.asked.items() if k != "calls"}
            if any(call.get("access") for call in question):
                # An earlier version refuses an access change, and must go on to.
                marks[ASKED]["calls"] = question
                question = [open_request(call) for call in question]
            asked_id = {"question_id": self.asked["question_id"]}
            question = [{**call, **asked_id} for call in question]
        for key, value in ((QUESTION_KEY, question), (MARKS_KEY, marks)):
            if value:
                self._metadata[key] = value
            else:
                self._metadata.pop(key, None)

    def why_closed(self, question_id: str, lives: Callable[[str], bool]) -> str:
        """What became of a question that somebody still answers, as far as it is known.

        The card under the question shows it as well.
        """
        found = [
            a for a in self.answers.values() if a.get("question_id") == question_id
        ]
        what = found[-1] if found else {}
        answer = what.get("answer")
        ended = _outcome(what, lives) if answer == "confirm" else None
        if ended in (RUNNING, DONE):
            why = f"This was already confirmed and is {ended}"
        elif ended == NOT_MADE:
            why = "This was confirmed, but it was not carried out"
        elif ended == UNKNOWN:
            why = (
                "This was confirmed. Whether it was carried out is not known; ask me "
                "to check"
            )
        elif isinstance(ended, dict):
            parts = [
                f"{_PARTS[k]}: {', '.join(ended[k])}" for k in _PARTS if k in ended
            ]
            why = ". ".join(["This was confirmed", *parts])
        elif answer == "cancel":
            why = "This was already cancelled"
        elif answer and (self.open or answer == "replaced" or ended == ASKED_AGAIN):
            why = "This question was replaced by a newer one"
        elif answer:
            why = "This was already answered in the chat"
        else:
            return f"{QUESTION_CLOSED} If you still want the change, tell me."
        return f"{why}. {QUESTION_CLOSED}"


def _outcome(answer: dict[str, Any], lives: Callable[[str], bool]) -> Any:
    """What became of the calls of a confirmed question: one word for all, or the calls
    by such a word. A run that was cut off could not say it."""
    if "ended" in answer:
        return answer["ended"]
    return RUNNING if lives(str(answer.get("run"))) else UNKNOWN


def take_answer(
    metadata: dict[str, Any],
    text: Any,
    *,
    run: str,
    click: dict[str, str] | None = None,
    seen: str | None = None,
    lives: Callable[[str], bool] = lambda run: False,
) -> Answer:
    """Answer the open question of a chat with one message, and note it in ``metadata``.

    A question is answered once: of two tabs, the second finds its calls in the hands of
    the first, called ``run``. A reply that is no yes lifts no hold, whether it was
    understood or not. ``seen`` is the question on the screen of the person who typed,
    "" where there is none, and None where the client does not say. ``lives`` tells
    whether a run still gives signs of life.
    """
    holds = _Holds(metadata)
    asked, unasked = holds.open, holds.lists[UNASKED]
    question_id = holds.asked.get("question_id")
    elsewhere = held_call_keys(holds.lists[ANSWERED])
    if click is not None:
        if not asked or question_id != click["question_id"]:
            why = holds.why_closed(click["question_id"], lives)
            return Answer(reply="closed", told=why)
        reply = click["answer"]
    else:
        reply = read_reply(text, asked)
        if seen is not None and seen != question_id and (seen or asked):
            # Said to another question than the one that is open, which stays open.
            if reply == "confirm" and asked:
                told = ANSWERED_ANOTHER_QUESTION if seen else ANSWERED_NO_QUESTION
                shown = _items(holds.asked.get("shown"))
                return Answer(reply="elsewhere", told=told, calls=asked, shown=shown)
            if reply == "confirm":
                return Answer(reply="closed", told=holds.why_closed(seen, lives))
            waiting = held_call_keys(holds.lists[REFUSED] + unasked + asked)
            return Answer(reply=reply, waiting=waiting | elsewhere)

    request = next(iter(holds.question or unasked), {}) if reply != "cancel" else {}
    now, clicked = int(time.time()), click is not None
    agreed = asked if reply == "confirm" else []
    if agreed:
        shown = [*_items(holds.asked.get("shown")), *[{}] * len(agreed)]
        texts = [_cut(told.get("text") or "a change") for told in shown]
        calls = [
            {**mark, "text": text}
            for call, text in zip(agreed, texts, strict=False)
            for mark in _marks_of([call])
        ]
        holds.close(reply, clicked=clicked, run=run, at=now, calls=calls)
        holds.drop(REFUSED, agreed)
        holds.mark(ANSWERED, agreed, run=run, at=now)
        holds.refuse(unasked)
    else:
        holds.close(reply, clicked=clicked)
        holds.refuse(unasked + asked)
    holds.lists[UNASKED] = []
    # "Which columns will it have?" ends no request. The next message finds its tools
    # again, but no call in it was agreed to.
    if not agreed and held_call_keys([request]):
        holds.question = [open_request(request)]
    holds.write()
    return Answer(
        reply=reply,
        calls=asked,
        agreed=agreed,
        waiting=held_call_keys(holds.lists[REFUSED]) | elsewhere,
        request=request,
        wanted_more=bool(unasked),
    )


def _cut(text: str) -> str:
    return text if len(text) <= 80 else f"{text[:79]}\u2026"


def still_to_do(
    metadata: dict[str, Any], calls: Iterable[dict[str, Any]], run: str
) -> list[dict[str, Any]]:
    """Those of the ``calls`` that ``run`` has a yes for which no other run took since."""
    marks = [m for m in _Holds(metadata).lists[ANSWERED] if m.get("run") == run]
    mine = held_call_keys(marks)
    return [call for call in calls if held_call_keys([call]) <= mine]


def hold_unasked(metadata: dict[str, Any], calls: list[dict[str, Any]]) -> None:
    """Note held calls before their question is sent: until then nobody answers them."""
    holds = _Holds(metadata)
    holds.drop(UNASKED, calls)
    holds.lists[UNASKED] += calls
    holds.write()


def open_question(
    metadata: dict[str, Any],
    calls: list[dict[str, Any]],
    *,
    shown: list[dict[str, Any]],
    message_id: str,
    run: str,
    outcomes: dict[tuple[str, str], str] | None = None,
    carried: Iterable[dict[str, Any]] = (),
    given_up: Iterable[dict[str, Any]] = (),
) -> None:
    """The question is on the screen: from here on an answer to ``calls`` counts.

    They are all that may run on a yes, so they hold what ``run`` already had a yes for
    and did not do yet (``carried``), unless another run has made it meanwhile. A
    question of another tab that this one replaces keeps its calls held. Another try took
    the place of those ``given_up``: they need a question of their own.
    """
    asked_again = held_call_keys(still_to_do(metadata, carried, run))
    made = held_call_keys(carried) - asked_again
    if made:
        kept = [not held_call_keys([call]) & made for call in calls]
        calls = [*itertools.compress(calls, kept)]
        shown = [*itertools.compress(shown, kept)]
    holds = _Holds(metadata)
    replaced = _without(holds.open, calls)
    holds.close("replaced")
    holds.refuse(replaced)
    # Made once more, it needs a question of its own.
    holds.refuse([call for call in carried if held_call_keys([call]) & made])
    holds.refuse([*given_up])
    for name in (UNASKED, REFUSED):
        holds.drop(name, calls)
    holds.end(run, outcomes or {}, asked_again)
    holds.release(run)
    question_id = str(uuid.uuid4())
    holds.ask(calls, question_id=question_id, message_id=message_id, shown=shown)
    holds.write()


def end_answer(
    metadata: dict[str, Any],
    run: str,
    outcomes: dict[tuple[str, str], str],
    *,
    cut_off: bool = False,
) -> None:
    """The run that used the answer is over: the same call may be made anew.

    Not after a Stop or an error (``cut_off``). Then nobody has read what became of it,
    so the call needs a new question.
    """
    holds = _Holds(metadata)
    holds.end(run, outcomes)
    if not cut_off:
        holds.release(run)
    holds.write()


def ask_once_more(
    metadata: dict[str, Any],
    message_id: str,
    calls: list[dict[str, Any]],
    shown: list[dict[str, Any]],
) -> str:
    """The open question again, under another message. Returns its text.

    ``calls`` are its calls, with what a typed yes may name. Empty where the question was
    answered in the meantime.
    """
    holds = _Holds(metadata)
    if held_call_keys(holds.open) != held_call_keys(calls) or not calls:
        return ""
    question_id = holds.asked.get("question_id") or str(uuid.uuid4())
    holds.ask(calls, question_id=question_id, message_id=message_id, shown=shown)
    holds.write()
    return confirmation_question(
        [c["line"] for c in shown],
        sorted(held_follow_ups(calls)),
        again=True,
        held=[call["tool_name"] for call in calls],
    )


def answer_of(
    metadata: Any, message_id: str, lives: Callable[[str], bool] = lambda run: False
) -> str | None:
    """How the question in this message was answered and, after a click on the button,
    what came of it: one of ``CONFIRMATION_RESULTS``."""
    holds = _Holds(metadata if isinstance(metadata, dict) else {})
    what = holds.answers.get(message_id) or {}
    if not what or what["answer"] == "replaced":
        return None
    if not what.get("clicked"):
        return "answered in the chat"
    if what["answer"] != "confirm":
        return "cancelled"
    ended = _outcome(what, lives)
    if isinstance(ended, dict):
        if DONE in ended:
            return _IN_PART
        ended = UNKNOWN if UNKNOWN in ended else NOT_MADE
    return _RESULTS.get(ended, "not known")


def withdraw_question(metadata: dict[str, Any], message_id: str) -> None:
    """The message with the question was not saved, so no reload shows it: no answer to
    it counts, and its calls need a new question."""
    holds = _Holds(metadata)
    if holds.asked.get("message_id") == message_id:
        holds.refuse(holds.open)
        holds.question, holds.asked = [], {}
        holds.write()


def has_question(metadata: Any) -> bool:
    """Whether a message in this chat can answer something."""
    return isinstance(metadata, dict) and bool(metadata.get(QUESTION_KEY))


def _covered(
    follow_ups: Iterable[str], held: Iterable[str] = ()
) -> tuple[list[str], bool]:
    """The further changes in words, and whether further searches are covered. What the
    question names already is not named again."""
    names, held = list(follow_ups), set(held)
    changes = [name for name in names if name not in SEARCHES_OUT]
    words = [name.replace("_", " ") for name in changes if name not in held]
    if held.intersection(changes):
        words.insert(0, "more of the same")
    return words, len(changes) < len(names)


def open_confirmation(metadata: Any) -> dict[str, Any] | None:
    """The open question as the buttons need it, or None."""
    holds = _Holds(metadata if isinstance(metadata, dict) else {})
    calls, asked = holds.open, holds.asked
    if not calls or not asked.get("question_id"):
        return None
    held = [call["tool_name"] for call in calls]
    changes, searches = _covered(sorted(held_follow_ups(calls)), held)
    shown = [*_items(asked.get("shown")), *[{}] * len(calls)]
    return {
        "question_id": asked["question_id"],
        "message_id": asked.get("message_id"),
        "calls": [
            {
                "tool_name": call["tool_name"],
                "text": told.get("text", ""),
                # The message to others, else the arguments the sentence was made of.
                "details": told.get("details")
                or json.dumps(
                    call.get("read_as", call.get("args")) or {},
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ),
                "details_open": told.get("details_open") is True,
            }
            for call, told in zip(calls, shown, strict=False)
        ],
        "also_covers": changes + (["further searches"] if searches else []),
        "destructive": any(call.get("final") is True for call in calls),
    }


def confirmation_question(
    proposals: Iterable[str],
    follow_ups: Iterable[str],
    *,
    again: bool = False,
    held: Iterable[str] = (),
) -> str:
    """The question for the held calls and the further changes a yes covers.

    ``again``: the last reply was no yes. Say what is one, or a person who always adds
    the same words is asked for ever.
    """
    lines = ["Confirmation required before running:", *proposals]
    changes, searches = _covered(follow_ups, held)
    if changes:
        lines += [
            "",
            "Your answer also covers the other changes this may need: "
            f"{', '.join(changes)}.",
        ]
    if searches:
        lines += ["", "Your answer also covers the further searches for this request."]
    if again:
        how = 'Use the buttons, or reply with just "yes" or "cancel".'
    else:
        how = 'Reply "yes" to proceed, or "cancel" to stop.'
    return "\n".join([*lines, "", how])
