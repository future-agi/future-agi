"""Whether the user's own words order an access change for a person or a key by its name.

The gate knows a target by its address or ID. People write "Make Samira Patel an admin"
and "Revoke the key old-key". A name is no proof of who is meant: two people may have the
same one, and everybody chooses their own, also "bob@acme.com" or "Agent". So it never
lets a change run. It only decides whether Falcon may ask, with the address and the role
in the question, or refuses. Here is found who is named; ``order_forms`` reads the order.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ee.falcon_ai.order_forms import (
    COMMA,
    COMMON,
    OTHER,
    ROLES,
    TARGET,
    THINGS,
    has_an_order,
    is_left_out,
    is_ordered,
)
from ee.falcon_ai.yes_words import both_ends

_PRONOUNS = {
    "person": frozenset("him her them he she they".split()),
    "key": frozenset("it".split()),
}
_SEVERAL = frozenset({"them", "they"})
# Scripts that put no space between words: the name stands somewhere in the text.
_UNSPACED = re.compile("[\u0e00-\u0eff\u3040-\u30ff\u3400-\u9fff]")
# An order is short. A longer message is mostly pasted.
_MAX_CHARS = 2000
# The answer to "Which Sam?": the name, and nothing that wants something else. "Keep Sam"
# and "Show me Sam" are no answer.
_MAX_ANSWER_WORDS = 12
_OF_AN_ANSWER = frozenset(
    "the a an one ones first second third last i we mean meant yes yeah please pls it is s"
    " its that this him her sure ok okay with address email mail of from and both thanks"
    " thank you sorry number option with user person".split()
)
# The answer to a question about several: "Only Priya", "Yes to Priya, no to Bob".
_OF_A_CHOICE = _OF_AN_ANSWER | frozenset(
    "only just for to go ahead start do now fine but course".split()
)
# "Skip Priya" begins with no first name.
_PASSES_OVER = frozenset({"skip", "leave"})
_NOT_THE_OTHER = re.compile(
    rf"(?:\b(?:{COMMA}|but|and) ){{0,3}}\b(?:no|not|skip|leave|without)(?: (?:to|for))? "
    rf"{OTHER}(?: out)?\b"
    rf"|(?:\b{COMMA} )?\b{OTHER} (?:is )?(?:no|not)\b|\bthen {OTHER}\b"
)
_NOT_THIS_ONE = re.compile(
    rf"\b(?:no|not|skip|leave|without) (?:to |for )?{TARGET}\b"
    rf"|\b{TARGET} (?:is )?(?:no|not)\b"
)
# An address says who is meant, all of it at once. Its parts are nobody's name, and a name
# that looks like an address is no address.
_ENDS_AN_ADDRESS = (
    '\\s<>"(),;:\\[\\]`\u2018\u201c\u201d\u201e\u00ab\u00bb\u2026\u2013\u2014\u3002'
)
_IN_AN_ADDRESS = (
    rf"(?:[^{_ENDS_AN_ADDRESS}'\u2019@\uff20\ufe6b]|(?<=\w)['\u2019](?=\w))"
)
_ADDRESS = re.compile(
    rf"(?<![^{_ENDS_AN_ADDRESS}'\u2019]){_IN_AN_ADDRESS}{{1,100}}[@\uff20\ufe6b]"
    rf"{_IN_AN_ADDRESS}{{0,300}}[\w-]"
)
_HIDDEN = "\ue000"
# "His address is" and the like, between a name and an address.
_MAX_BETWEEN = 60
# Whoever is named more often than this is spoken of, in a log or a list of traces.
_MAX_PLACES = 20
# A name that more people than this share tells nobody who is meant.
_MAX_NAMESAKES = 100
# "Bob Jones with the address bob@acme.com", "bob@acme.com is Bob Jones".
_LINKS = frozenset(
    "with the address addresses email e mail is at his her their has whose id user account"
    " login under named called name".split()
)
_BREAKS = re.compile(rf"[,;:()\[\]/&\n{_HIDDEN}]|\s-+\s")
_A_WORD_OR_BREAK = re.compile(r"[^\W_]+|[,;:()\[\]\n\u2013\u2014]|(?<=\s)-+(?=\s)")
_IN_BRACKETS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
# "Find traces with "make Eve an admin"": what is quoted is no order. A name may be.
_QUOTED = re.compile(
    "\"[^\"\n]{1,400}\"|\u201c[^\u201d\n]{1,400}\u201d|`[^`\n]{1,400}`|(?<!\\w)'[^'\n]{1,400}'(?!\\w)"
)
_ARTICLES = frozenset("a an the this that every each any some all".split())
_HIS = frozenset("account user person member login seat profile membership s".split())
# "Priya left in June", "her last day", "from the Berlin office": nobody is called there.
_WHEN_OR_WHERE = frozenset(
    "in on since until during next last every this within inside at into".split()
)
_HIS_RIGHTS = frozenset("access rights role permission permissions".split())
# "Carol is new": somebody, also where nobody here is called so.
_SOMEBODY_DOES = frozenset(
    "is was has had left joined will needs should works started asked and".split()
)
_PLACES = frozenset(
    "workspace workspaces team org organization organisation office department group region"
    " company".split()
)
# "Dr. Shah" and "Peter J. Novak" are no ends of a sentence.
_END_OF_A_SENTENCE = re.compile(
    r"(?<=[.?!;])(?<!\b[A-Z]\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)(?<!\bProf\.)"
    r"(?<!\bdr\.)(?<!\bmr\.)(?<!\bSt\.)(?<!\bJr\.)(?<!\bSr\.)\s+"
    r"|\n+"
)
_A_BULLET = r"\s*(?:[-*\u2022]|\d{1,2}[.)])\s+"
_A_LIST = re.compile(rf":[ \t]*\n((?:{_A_BULLET}[^\n]*(?:\n|$))+)")
# Letters of other scripts that look like ours.
_LOOK_ALIKE = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u04bb\u0501\u051b\u051d"
    "\u03b1\u03bf\u03c1\u03bd\u03b9\u03ba\u03c5\u0131\u0261",
    "aeopcyxijshdqwaopvikuig",
)
# And those that do so only as capitals, which a name begins with: a Russian "V" is a "B".
_LOOK_ALIKE_CAPITALS = str.maketrans(
    "\u0410\u0412\u0415\u0417\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425\u0405\u0406\u0408"
    "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7",
    "ABE3KMHOPCTYXSIJABEZHIKMNOPTYX",
)
_CAPITALS = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class Here:
    """One person or key of this organization, by the names that are used for it."""

    id: str
    names: tuple[str, ...]
    address: str = ""
    # Of a key: the workspace it is for. "" for one of the whole organization.
    workspace: str = ""


@dataclass(frozen=True)
class _Word:
    plain: str
    start: int
    end: int
    capital: bool


@dataclass(frozen=True)
class _Place:
    """Where somebody is named, and the words there that tell who it is."""

    start: int
    end: int
    said: frozenset[str]

    def overlaps(self, other: _Place) -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class _Read:
    """One sentence, as it is and with its addresses hidden, and who is named where."""

    text: str
    hidden: str
    target: list[_Place]
    others: list[_Place]


@dataclass(frozen=True)
class _Named:
    """Who was named last, for "make her an admin"."""

    marks: frozenset[str] = frozenset()
    # "Which datasets did Priya make?" and then "delete them".
    with_things: bool = False


def _plain(text: str) -> str:
    """Lower case, without accents."""
    parts = unicodedata.normalize("NFKD", text)
    bare = "".join(c for c in parts if not unicodedata.combining(c))
    return unicodedata.normalize("NFKC", bare).casefold()


@functools.lru_cache(maxsize=64)
def _words(text: str) -> tuple[_Word, ...]:
    """Everybody here is looked for in the same few sentences."""
    return tuple(
        _Word(_plain(m.group()), m.start(), m.end(), m.group()[0].isupper())
        for m in re.finditer(r"[^\W_]+", text)
    )


@functools.lru_cache(maxsize=50_000)
def _words_of_a_name(name: str) -> tuple[str, ...]:
    return tuple(word.plain for word in _words(_without_addresses(name)))


def _telling(names: Iterable[str], *, is_key: bool) -> set[str]:
    """Which of its words tell who it is. A number does for a key: "old-key-2"."""
    return {
        w
        for name in names
        for w in _words_of_a_name(name)
        if w not in COMMON and (is_key or not (w.isdigit() or w in THINGS))
    }


def _without_addresses(text: str) -> str:
    """Of the same length, so that a place in it is the same place in the text."""
    return _ADDRESS.sub(
        lambda found: _HIDDEN * len(found[0]), text.replace(_HIDDEN, " ")
    )


def as_address(text: Any) -> str:
    """An address as two are compared. Only A to Z have a small form that is the same
    address: "\u212a" is no "k" and "\u0131" no "i", though Python takes them for it."""
    return str(text or "").strip().translate(_CAPITALS)


def address_in(address: str) -> re.Pattern[str]:
    """Finds this address, and not "bob@acme.com" where "ob@acme.com" is looked for."""
    return re.compile(
        rf"(?<![\w.+%&=/!#$*?^{{|}}~@-])(?<!\w')(?ai:{re.escape(address)})(?![\w@-])(?!\.\w)"
    )


def address_as_written(address: str) -> re.Pattern[str]:
    """The same where the text puts signs around it: "**bob@acme.com**", "bob@acme.com->admin",
    "email=bob@acme.com". Good enough to ask about, and never to let a change run."""
    return re.compile(
        rf"(?<![\w.%+-])(?<!\w')_*(?ai:{re.escape(address)})(?!\w*@)(?![A-Za-z0-9])"
        r"(?!-[A-Za-z0-9])(?!\.\w)"
    )


def other_addresses_out(text: str) -> str:
    """A text without the addresses in it."""
    return _without_addresses(text).replace(_HIDDEN, " ")


def addresses_in(text: str) -> list[str]:
    return [as_address(found[0]) for found in _ADDRESS.finditer(text)]


def has_address(text: str, address: str) -> bool:
    return (
        bool(address)
        and as_address(address) in as_address(text)
        and address_in(address).search(text) is not None
    )


def looks_like_an_address(name: str) -> bool:
    return "@" in unicodedata.normalize("NFKC", name)


def sounds_like(names: Iterable[str], *, is_key: bool) -> frozenset[str]:
    """What tells who it is, the same for "Patel Samira", "Sam\u00edra Patel" and letters that
    only look like these. Empty where nothing tells it."""
    ours = [name.translate(_LOOK_ALIKE_CAPITALS) for name in names]
    return frozenset(
        word.translate(_LOOK_ALIKE) for word in _telling(ours, is_key=is_key)
    )


def is_named(text: str, effect: dict[str, str], here: Sequence[Here]) -> bool | None:
    """Whether the text names the one this change is for. False where it names somebody
    else, or one whom the words fit better. None where it names nobody."""
    is_key = effect.get("kind") == "revoke_api_key"
    wanted = effect.get("key_id" if is_key else "user_id", "")
    address = effect.get("email", "")
    if (wanted and wanted in text.lower()) or (
        address and address_as_written(address).search(text)
    ):
        return True
    text = both_ends(text)
    if not is_key and addresses_in(text):
        return False
    said = {word.plain for word in _words(text)}
    found = {one.id: _telling(one.names, is_key=is_key) & said for one in here}
    mine = found.pop(wanted, set())
    if any(theirs > mine for theirs in found.values()):
        return False
    return True if mine else None


def is_only_a_name(name: str) -> bool:
    """A first and a last name, and no word that says more: for the reply "yes, ...". Not
    "provided Legal agrees": whoever writes that means it."""
    words = _words(name)
    return (
        len(words) > 1
        and re.fullmatch(r"[^\W\d_]+(?:[ .'\u2019-]+[^\W\d_]+)+\.?", name.strip())
        is not None
        and not any(name[word.start].islower() for word in words)
        and {word.plain for word in words} == _telling([name], is_key=False)
    )


def names_here(effects: list[dict[str, str]], tool_context: Any) -> list[Here]:
    """Everybody, or every key, of the organization that one of ``effects`` may mean."""
    from accounts.models.user import OrgApiKey, User
    from accounts.services.workspace_members import org_member_user_ids

    organization = getattr(tool_context, "organization", None)
    kinds = {effect.get("kind") for effect in effects}
    found: list[Here] = []
    if organization is None:
        return found
    if kinds & {"member_role", "member_remove"}:
        people = User._base_manager.filter(
            pk__in=org_member_user_ids(organization)
        ).values_list("pk", "name", "email")
        found += [
            Here(str(pk), (name or "", (email or "").partition("@")[0]), email or "")
            for pk, name, email in people
        ]
    if "revoke_api_key" in kinds:
        keys = (
            OrgApiKey.no_workspace_objects.filter(
                organization=organization, enabled=True
            )
            .exclude(type="platform_emit")
            .values_list("pk", "name", "workspace_id")
        )
        found += [
            Here(str(pk), (name or "",), workspace=str(workspace or ""))
            for pk, name, workspace in keys
        ]
    return found


def _is_of_a_longer_name(text: str, start: int, end: int) -> bool:
    """ "old-key" in "old-key-2"."""
    return bool(
        re.match(r"[-_./][^\W_]", text[end:])
        or re.search(r"[^\W_][-_./]$", text[:start])
    )


def _places(
    text: str, who: Here, known: Collection[str], *, is_key: bool
) -> list[_Place]:
    """Where the text names them. ``known`` are the words of all the names here: "Samira,
    Raj and Priya" are three."""
    for name in who.names:
        if len(name) > 1 and _UNSPACED.search(name) and name in text:
            at = text.index(name)
            return [_Place(at, at + len(name), frozenset({_plain(name)}))]
    words = _words(text)
    names = [[*_words_of_a_name(name)] for name in who.names]
    telling = _telling(who.names, is_key=is_key)
    all_words = {word for name in names for word in name}

    def apart(left: int) -> bool:
        """Whether a comma stands behind the word at ``left``."""
        one, between = words[left], text[words[left].end : words[left + 1].start]
        # "Peter J. Novak" and "Dr. Shah" go on.
        ends = one.end - one.start > 2 and re.match(r"[.!?]\s", between)
        return bool(ends) or _BREAKS.search(between) is not None

    def whole_name_at(at: int) -> int:
        """Of how many words: "Larry Page" is one, whatever a page is."""
        for name in names:
            last = at + len(name)
            if (
                len(name) > 1
                and [word.plain for word in words[at:last]] == name
                and telling & set(name)
                and not any(apart(one) for one in range(at, last - 1))
                # "Make new hire Bob Jones an admin", with a member called "New Hire".
                and not (
                    last < len(words)
                    and words[last].capital
                    and words[last].plain not in COMMON
                    and not apart(last - 1)
                    and not words[at].capital
                )
            ):
                return len(name)
        return 0

    def is_another(at: int, left: int, first: int) -> bool:
        """ "Make Raj Patel an admin" does not speak of Samira Patel."""
        word = words[at]
        if word.plain in COMMON | _PASSES_OVER or (apart(left) and word.plain in known):
            return False
        return word.capital or not words[first].capital

    def is_a_word(first: int, last: int) -> bool:
        """ "The lead", "in June", "the Berlin office": a word, and nobody's name."""
        before = words[first - 1].plain if first and not apart(first - 1) else ""
        behind = words[last].plain if last < len(words) and not apart(last - 1) else ""
        if before in _ARTICLES and behind not in _HIS:
            if not any(word.capital for word in words[first:last]):
                return True
            if last - first == 1 and behind and behind not in COMMON - _PLACES:
                return True
        # "Make Priya org admin" is about Priya, and "the Priya workspace" is not.
        further = words[last + 1].plain if last + 1 < len(words) else ""
        return last - first == 1 and (
            before in _WHEN_OR_WHERE
            or (
                behind in _PLACES
                and further not in ROLES
                and further not in _HIS_RIGHTS
            )
        )

    found, at = [], 0
    name = who.names[0].strip()
    if is_key and _telling([name], is_key=True):
        # "CI/CD" and "a/b test" are names with signs in them.
        for m in re.finditer(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE):
            if not _is_of_a_longer_name(text, m.start(), m.end()):
                said = frozenset(_telling([name], is_key=True))
                found.append(_Place(m.start(), m.end(), said))
        if found:
            return found
    while at < len(words):
        whole = 0 if is_key else whole_name_at(at)
        first, last = at, at + whole
        if not whole:
            while (
                last < len(words)
                and words[last].plain in all_words
                and (last == first or not apart(last - 1))
            ):
                last += 1
        at = max(last, at + 1)
        # "Make Sam an admin" for "Sam An": what is at the edges of it may be no name.
        while (
            first < last and words[first].plain not in telling and not (is_key or whole)
        ):
            first += 1
        while (
            last > first
            and words[last - 1].plain not in telling
            and not (is_key or whole)
        ):
            last -= 1
        there = {word.plain for word in words[first:last]}
        said = frozenset(there & telling)
        if not said:
            continue
        place = _Place(words[first].start, words[last - 1].end, said)
        if is_key:
            if _is_of_a_longer_name(text, place.start, place.end):
                continue
        elif is_a_word(first, last):
            continue
        if (
            whole
            or any(len(name) > 1 and {*name} <= there for name in names)
            or not (
                (first > 0 and is_another(first - 1, first - 1, first))
                or (last < len(words) and is_another(last, last - 1, first))
            )
        ):
            found.append(place)
    return found


def _is_told_by_an_address(text: str, place: _Place) -> bool:
    """Whether an address of somebody else stands with the name: "Bob Jones
    (bob@acme.com)" is that Bob Jones, whoever else is called so."""
    found = [*_ADDRESS.finditer(text)]
    before = [one for one in found if one.end() <= place.start][-1:]
    behind = [one for one in found if one.start() >= place.end][:1]
    for one in (*before, *behind):
        between = (
            text[one.end() : place.start]
            if one in before
            else text[place.end : one.start()]
        )
        if len(between) > _MAX_BETWEEN or not (
            {word.plain for word in _words(between)} <= _LINKS
        ):
            continue
        # In a list each may be another one, if nothing says that they are the same.
        if not re.search("[,;&]", between) or place.said & _telling(
            [one[0].partition("@")[0]], is_key=False
        ):
            return True
    return False


def _without_quotes(text: str) -> str:
    """Without what is quoted, if it wants something and is no name."""
    return _QUOTED.sub(
        lambda found: " , " if has_an_order(_plain(found[0])) else found[0], text
    )


def _sentences(text: str) -> list[str]:
    """A list under "make these people admins:" belongs to that sentence."""
    text = _A_LIST.sub(
        lambda found: ": " + re.sub(rf"(?:^|\n){_A_BULLET}", ", ", found[1]), text
    )
    return [part for part in _END_OF_A_SENTENCE.split(text) if part.strip()]


def _is_somebody_unknown(sentence: str, found: re.Match[str]) -> bool:
    """A name of nobody here: "Carol is new. Make her an admin"."""
    word, behind = found[0], sentence[found.end() :]
    if not word[0].isupper() or _plain(word) in COMMON or _plain(word) in THINGS:
        return False
    following = re.match(r"\s+([^\W_]+)", behind)
    if sentence[: found.start()].strip():
        return True
    return following is not None and (
        following[1] in _SOMEBODY_DOES
        or (following[1][0].isupper() and following[1] not in (TARGET, OTHER))
    )


def _with_marks(
    one: _Read, pronouns: frozenset[str] = frozenset(), named: _Named = _Named()
) -> tuple[str, _Named]:
    """The sentence in plain words with its marks, and who is named last behind it.

    "Her" is anybody of the nearest sentence that names somebody. Two of them may be meant
    by "Priya replaces Bob, make her an admin", and the question says which one it is."""
    sentence = one.hidden
    marks = [(place.start, place.end, TARGET) for place in one.target]
    marks += [(place.start, place.end, OTHER) for place in one.others]
    for start, end, mark in sorted(marks, reverse=True):
        # "James' manager" is somebody else, as "Priya's manager" is.
        own = re.match(r"['\u2019]\s+\w", sentence[end:])
        quoted = sentence[:start].rstrip()[-1:] in ("'", "\u2018")
        owns = " s" if own and not quoted else ""
        sentence = f"{sentence[:start]} {mark}{owns} {sentence[end:]}"
    words: list[str] = []
    here = _Named()
    for found in _A_WORD_OR_BREAK.finditer(sentence):
        word = found[0]
        if word in (TARGET, OTHER):
            here = _Named(here.marks | {word}, here.with_things)
        elif not word[0].isalnum():
            word = COMMA
            if words[-1:] in ([], [COMMA]):
                continue
        else:
            word = _plain(word)
            last = here if here.marks else named
            if (
                word in pronouns
                and TARGET in last.marks
                and not (word in _SEVERAL and (last.with_things or here.with_things))
            ):
                word = TARGET
            elif word in THINGS or word in ("key", "keys"):
                here = _Named(here.marks, True)
            elif _is_somebody_unknown(sentence, found):
                here = _Named(here.marks | {OTHER}, here.with_things)
        words.append(word)
    return " ".join(words), here if here.marks else named


def _picks_this_one(answer: str) -> bool:
    """ "Yes to Priya, no to Bob", after a question about both, is a yes to Priya alone. It
    gets a question of its own."""
    rest = set(_NOT_THE_OTHER.sub(" ", answer).split())
    return (
        TARGET in rest
        and rest - {TARGET} <= _OF_A_CHOICE | {COMMA}
        and _NOT_THIS_ONE.search(answer) is None
    )


def is_left_out_by_address(message: str, address: str) -> bool:
    """ "Make everybody except bob@acme.com an admin"."""
    found = False
    for part in _sentences(message):
        marked = address_as_written(address).sub(f" {TARGET} ", part)
        if marked != part:
            if not is_left_out(_with_marks(_Read(part, marked, [], []))[0]):
                return False
            found = True
    return found


def orders_by_address(
    message: str, effect: dict[str, str], may_order: Callable[[str], bool]
) -> bool:
    """Whether a message does not only hold the address, but orders this change for it."""
    address = address_as_written(effect.get("email", ""))
    for part in _sentences(_without_quotes(message)):
        marked = address.sub(f" {TARGET} ", part)
        if marked == part or not may_order(part):
            continue
        marked = _ADDRESS.sub(f" {OTHER} ", marked)
        if is_ordered(_with_marks(_Read(part, marked, [], []))[0], effect):
            return True
    return False


def orders_by_name(
    message: str,
    before: str,
    effect: dict[str, str],
    here: Sequence[Here],
    may_order: Callable[[str], bool],
) -> bool:
    """Whether the user orders this change and names its target by name.

    ``before`` is what they typed just before: "Make Sam an admin", and then, asked which
    one, "Sam Rivera". Or "Who is Priya Shah?", and then "Remove her". The name or the
    order must be in this very message: "go ahead" is neither. ``may_order`` says of one
    sentence that it asks, forbids and quotes nothing.
    """
    is_key = effect.get("kind") == "revoke_api_key"
    wanted = effect.get("key_id" if is_key else "user_id", "")
    target = next((one for one in here if one.id == wanted), None)
    if target is None or not wanted or len(message) > _MAX_CHARS:
        return False
    before = "" if len(before) > _MAX_CHARS else before
    if address := effect.get("email"):
        # "Who is sam@acme.com?", and then "Make him an admin".
        local = address.partition("@")[0]
        before = address_in(address).sub(lambda _: local, before)

    before, message = _without_quotes(before), _without_quotes(message)
    both = _without_addresses(f"{before}\n{message}")
    plain = {word.plain for word in _words(both)}
    written = f"{before}\n{message}"
    given = {
        one.id for one in here if "@" in written and has_address(written, one.address)
    }
    others = [
        other
        for other in here
        if other.id != wanted
        and (
            _telling(other.names, is_key=is_key) & plain
            or other.id in given
            or any(
                name and _UNSPACED.search(name) and name in both for name in other.names
            )
        )
    ]
    known = plain & {
        word for one in (target, *others) for word in _telling(one.names, is_key=is_key)
    }

    if (
        len(others) > _MAX_NAMESAKES
        or len(_places(both, target, known, is_key=is_key)) > _MAX_PLACES
    ):
        return False

    def is_called(who: Here, said: frozenset[str]) -> bool:
        """Whether this is a whole name of theirs."""
        return any(_telling([name], is_key=is_key) == said for name in who.names)

    def is_for_another(place: _Place, other: Here, theirs: _Place) -> bool:
        """ "Bob Jones" is the one who is called so, and not "Bob Jones Today"."""
        if not theirs.overlaps(place):
            return False
        if theirs.said > place.said:
            return theirs.start <= place.start and theirs.end >= place.end
        if any(map(_UNSPACED.search, place.said)):
            return theirs.end - theirs.start > place.end - place.start
        return (
            len(place.said) > 1
            and is_called(other, place.said)
            and not is_called(target, place.said)
        )

    def read(text: str) -> list[_Read]:
        found = []
        for part in _sentences(text):
            hidden = _without_addresses(part)
            theirs = [
                (other, place)
                for other in others
                for place in _places(hidden, other, known, is_key=is_key)
            ]
            ours = [
                place
                for place in _places(hidden, target, known, is_key=is_key)
                if is_key
                or not (
                    _is_told_by_an_address(part, place)
                    or any(is_for_another(place, *one) for one in theirs)
                )
            ]
            brackets = [found.span() for found in _IN_BRACKETS.finditer(hidden)]
            if theirs or _HIDDEN in hidden:
                # "Remove Bob Jones (Sales)" says where Bob works.
                ours = [
                    place
                    for place in ours
                    if not any(a < place.start and place.end < b for a, b in brackets)
                ]
            rest: list[_Place] = [
                _Place(m.start(), m.end(), frozenset())
                for m in re.finditer(f"{_HIDDEN}+", hidden)
            ]
            for place in sorted(
                {place for _, place in theirs}, key=lambda one: one.start - one.end
            ):
                if not any(place.overlaps(one) for one in (*ours, *rest)):
                    rest.append(place)
            found.append(_Read(part, hidden, ours, rest))
        return found

    def told(sentences: list[_Read]) -> set[str]:
        return {
            word for one in sentences for place in one.target for word in place.said
        }

    now, earlier = read(message), read(before)
    said = told(now) | told(earlier)
    if not said:
        return False
    if not is_key and any(
        one.id in given and said <= _telling(one.names, is_key=False) for one in others
    ):
        # "Make Bob Jones an admin. His address is bob@acme.com": not another Bob Jones.
        return False
    # Half the name of a key is enough only where no other key has it.
    is_half = is_key and said != _telling(target.names, is_key=True)
    for other in others:
        places = _places(both, other, known, is_key=is_key)
        # The words fit another one better, so that one is meant.
        if (places and is_half) or any(place.said > said for place in places):
            return False

    def wants(one: _Read, marked: str) -> bool:
        names = [one.hidden[place.start : place.end] for place in one.target]
        return may_order(one.text) and is_ordered(
            marked,
            effect,
            one_word=not is_key and all(len(_words(name)) == 1 for name in names),
        )

    if any(wants(one, _with_marks(one)[0]) for one in now):
        return True
    named = _Named()
    for one in earlier:
        named = _with_marks(one, named=named)[1]
    role = next((w.plain for w in _words(before) if w.plain in ROLES), "")
    for one in now:
        order, named = _with_marks(one, _PRONOUNS["key" if is_key else "person"], named)
        # "Is Priya an admin?" "Then make her one."
        if wants(one, order.replace(f"{TARGET} one", f"{TARGET} {role}")):
            return True
    # "Which Sam?" "Sam Rivera."
    answer = {word.plain for word in _words(message)}
    names = {word.plain for name in target.names for word in _words(name)}
    return (
        bool(told(now))
        and len(_words(message)) <= _MAX_ANSWER_WORDS
        and (
            answer <= names | _OF_AN_ANSWER
            or _picks_this_one(" ".join(_with_marks(one)[0] for one in now))
        )
        and all(may_order(one.text) for one in now)
        and any(wants(one, _with_marks(one)[0]) for one in earlier)
    )
