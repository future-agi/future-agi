"""Whether an order is about the one whose address has the name in it.

Priya Shah has the address priya@acme.com, and people write "Get rid of Priya", "Put Priya
and Bob in this workspace" or "Mach Priya zum Admin". ``order_forms`` knows the plain English
forms. Here any sentence will do that names her, somebody's role or a removal, and nothing
and nobody else. Like there, this only decides whether Falcon may ask: the question shows
the address and the role, and nothing runs without a yes.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from ee.falcon_ai.before_asking import _DELETES
from ee.falcon_ai.named_targets import (
    _HIDDEN,
    _MAX_CHARS,
    Here,
    _sentences,
    _telling,
    _without_addresses,
    _without_quotes,
    _words,
)
from ee.falcon_ai.order_forms import (
    _BESIDE,
    _FORBIDDEN,
    _HIGH_ROLES,
    _HIS_OWN,
    _LEFT_OUT,
    _RIGHTS,
    _ROLE,
    COMMON,
    ROLES,
    TARGET,
    THINGS,
    _parts,
)

# "Administradora" and "read-only" too.
_A_ROLE = re.compile(r"\b(admin|owner|member|viewer|view|read)")
_VIEWERS = {"view": "viewer", "read": "viewer"}
_AWAY = re.compile(
    r"\b(?:fire|terminat|ban|block|suspend|lock|close|cut|end|strip|uninvit|expel|exclu"
    r"|retire|rimuovi|leav|left|gone|longer|remov|revok|(?:turn|shut|switch)(?:ed)? off\b"
    r"|(?:get|kick|throw|take|move)\b.{0,80}\bout\b)"
)
_IN = re.compile(
    r"\b(?:(?:add|invite|put|bring|include|onboard|share|assign|move|let|access|join"
    r"|workspace|team|should (?:see|use))\b|einlad|zugriff|zugang|hinzu|acces|invit|convid|ajout|agreg|anad)"
)
# A look-up, or a text to write: "Show me the admins Priya invited".
_LOOKS = re.compile(
    r"^(?:(?:please|pls|can|could|you|now|ok|falcon|hey|hi)\s+)*"
    r"(?:show|list|find|count|check|tell|explain|write|ask|send|search|see|look|describe"
    r"|compare|draft|summari[sz]e|translate)\b"
)
# The role is for a place, "we need an admin for Support", or it is told what was done:
# "Priya was removed by mistake".
_NOT_FOR_HER = re.compile(
    rf"\b(?:an?|one|new)\s+{_ROLE}\s+(?:for|in|at|of|from)\s+{TARGET}\b"
    rf"|\b{TARGET}\s+(?:\w+\s+)?(?:needs?|has|have|requires?)\s+(?:an?|one|new)\s+{_ROLE}\b"
    rf"(?!\s+{_RIGHTS})"
    rf"|\b{TARGET}\s+(?:already|(?:is|was)\s+(?:no(?! longer)|not|already|still))\b"
    rf"|\b{TARGET} are (?:\w+ ){{0,3}}already\b|\blet {TARGET} (?:know|check|decide)\b"
    rf"|\b(?:leave|keep) {TARGET}\b"
    rf"|\b{TARGET}\s+(?:said|says|asked(?! for\b.{{0,80}}\b(?:please|grant|give)\b)"
    r"|wants?\s+to\s+leave)\b"
    rf"|\bby\s+mistake\b|\b{TARGET}\s+(?:removed|deleted|closed|ended|deactivated|cut"
    r"|blocked|dropped|cancell?ed)\b"
    r"|\b(?:was|were)\s+(?:removed|deleted|deactivated|disabled)\b"
)
# "The manager of Priya", but "get rid of Priya" and "the role of Priya".
_OF_HER = re.compile(
    rf"(?<!rid )(?<!role )(?<!access )(?<!rights )(?<!account )(?<!accounts )\b(?:of|by|from|under)\s+"
    rf"{TARGET}\b"
)

# "Remove Bob's admin rights", "Bob should no longer be an admin": a member is left.
_TAKEN = re.compile(
    rf"\b(?:remove|revoke|take away|withdraw|strip|cancel)\b.{{0,300}}\b{TARGET} s {_ROLE}\b"
    rf"|\b{TARGET} (?:is|are|should|must) (?:no longer|not) (?:be )?(?:an? )?{_ROLE}\b"
    rf"|\bstrip {TARGET} of (?:\w+ )?{_ROLE}\b"
    rf"|\b(?:take|remove|revoke|withdraw)\b.{{0,60}}\b{_ROLE}\b.{{0,60}}"
    rf"\b(?:from|for|of) {TARGET}\b"
    rf"|\b(?:remove|revoke) {TARGET} as (?:an? |the )?{_ROLE}\b"
)
_LOWERS = re.compile(r"\b(?:demote|downgrade)\b")
# "Priya's manager" is somebody else, and "Priya's rights" are hers.
_HERSELF = re.compile(rf"{TARGET}\b{_HIS_OWN}")
_PROMOTES = re.compile(r"\b(?:promote|upgrade)\b")
_AND = frozenset("and und y et e our the".split())
# What may follow a list that has only commas. "Remove Bob, Priya asked for it" is none.
_BEHIND_A_LIST = frozenset("to from as in into a an".split()) | ROLES.keys() | {""}


def _as_one(words: Sequence[str], name: set[str], people: set[str]) -> str:
    """The sentence with TARGET for the name, or for a list with the name in it: "Priya
    Shah, Bob and Eve Stone"."""
    out: list[str] = []
    at = 0
    while at < len(words):
        last, linked, several = at, False, False
        while words[at] in people and last + 1 < len(words):
            step = last + 1
            while step < len(words) - 1 and (
                words[step] in _AND or (words[step] == "s" and step == last + 1)
            ):
                step += 1
            if words[step] not in people:
                break
            linked |= step > last + 1
            several |= step > last + 1 or words[step] not in name
            last = step
        behind = words[last + 1] if last + 1 < len(words) else ""
        run = words[at : last + 1]
        if name & {*run} and (not several or linked or behind in _BEHIND_A_LIST):
            out.append(TARGET)
        else:
            out += run
        at = last + 1
    return " ".join(out)


def orders_by_first_name(
    message: str,
    effect: dict[str, str],
    here: Sequence[Here],
    may_order: Callable[[str], bool],
) -> bool:
    target = next((one for one in here if one.id == effect.get("user_id")), None)
    if target is None or not target.address or len(message) > _MAX_CHARS:
        return False
    # Everybody chooses their own name. So it counts only where the address has it too.
    address = _telling([effect.get("email", "").partition("@")[0]], is_key=False)
    own = _telling(target.names[:1], is_key=False) or address
    called = {name for name in address & own if len(name) > 1}
    others = {
        word
        for one in here
        if one is not target
        for word in _telling(one.names, is_key=False)
    } - own
    sentences = [
        _without_addresses(one) for one in _sentences(_without_quotes(message))
    ]
    hers = [one for one in sentences if called & {word.plain for word in _words(one)}]
    return bool(hers) and all(
        may_order(one) and _is_ordered(one, called, effect, own, others) for one in hers
    )


def _is_ordered(
    sentence: str,
    called: set[str],
    effect: dict[str, str],
    own: set[str],
    others: set[str],
) -> bool:
    words = _words(sentence)
    plain = {word.plain for word in words}
    for at, word in enumerate(words):
        if word.plain not in called:
            continue
        # "Priya Kumar" and "Anna Priya" are somebody else. At the start of a sentence
        # every word has a capital: "Bump Priya".
        beside = [*words[at + 1 : at + 2], *(words[at - 1 : at] if at > 1 else ())]
        for one in beside:
            first, last = sorted((one, word), key=lambda w: w.start)
            in_one_name = not sentence[first.end : last.start].strip()
            known = own if in_one_name else own | others
            if one.capital and one.plain not in COMMON | known:
                return False
    marked = _as_one([word.plain for word in words], called | own, own | others)
    wanted = effect.get("role", "").removeprefix("workspace_")
    takes = _TAKEN.search(marked) is not None
    is_taken = takes and wanted in ("member", "viewer")
    if (
        _HIDDEN in sentence
        or plain & (THINGS - {"view"})
        or {*marked.split()} & others
        or any(
            rule.search(marked)
            for rule in (
                _FORBIDDEN,
                _LEFT_OUT,
                _LOOKS,
                *(() if is_taken else (_BESIDE, _NOT_FOR_HER, _OF_HER)),
            )
        )
    ):
        return False
    # "Make her an admin and not a viewer" is for ``order_forms``.
    if len({ROLES[word] for word in plain & ROLES.keys()} - {"member"}) > 1:
        return False
    # "Make him an admin and remove Priya" are two orders.
    marked = " ".join(one for one in _parts(marked) if TARGET in one.split())
    roles = {_VIEWERS.get(role, role) for role in _A_ROLE.findall(marked)}
    if effect.get("kind") == "member_remove":
        return not roles and bool(_AWAY.search(marked) or _DELETES.search(sentence))
    if is_taken:
        return wanted not in roles
    if (wanted in _HIGH_ROLES and (takes or _LOWERS.search(marked))) or not all(
        _HERSELF.match(marked, one.start())
        for one in re.finditer(rf"\b{TARGET}\b", marked)
    ):
        return False
    if wanted == "admin" and not roles and _PROMOTES.search(marked):
        return True
    return wanted in roles or (
        not roles and wanted not in _HIGH_ROLES and _IN.search(marked) is not None
    )
