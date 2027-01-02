"""Whether a sentence orders an access change for the one who is marked in it.

``named_targets`` finds who is named, and writes the sentence in plain words with marks:
TARGET is the one the change is for, OTHER is anybody else, COMMA a break. Here is read
what the sentence wants: "make OTHER an admin and TARGET a viewer" makes TARGET a viewer.

Everybody can write a sentence, so no pattern here may take long for any: the sentences
have one blank between two words, and everything that repeats in a pattern has a limit.

In doubt the answer is no. Then Falcon says that the address works, and nobody is asked
to agree to something they never spoke of.
"""

from __future__ import annotations

import re

TARGET, OTHER, COMMA = "TARGET", "OTHER", "COMMA"

ROLES = {
    "owner": "owner",
    "owners": "owner",
    "admin": "admin",
    "admins": "admin",
    "administrator": "admin",
    "administrators": "admin",
    "member": "member",
    "members": "member",
    "viewer": "viewer",
    "viewers": "viewer",
    "view": "viewer",
}
_ROLE = rf"(?:{'|'.join(ROLES)})"
# Nobody becomes one of these without the word for it.
_HIGH_ROLES = frozenset({"owner", "admin"})
_RIGHTS = r"(?:access|rights|role|permissions?|privileges)"
_GIVES = (
    r"(?:make|set|change|promote|upgrade|downgrade|demote|switch|move|turn|update|add"
    r"|invite|give|grant|assign|let)"
)
_TAKES = r"(?:remove|deactivate|delete|disable|kick|throw|take|offboard)"
_REVOKES = r"(?:revoke|delete|remove|disable|deactivate)"
# Words of an order. None of them tells who is meant, also where it is somebody's name:
# a person called "An Admin" is not in every order.
COMMON = frozenset(
    "a an the this that these those my our your his her him he she they them their it its"
    " i we you me us s to of in into from on onto for with by at as and or not no but so"
    " be is are was becomes become should must need needs has have had will would can could"
    " may might please pls plz ok okay yes also now then just too again only still hi hey"
    " hello thanks thank falcon user users person people member account accounts access"
    " workspace workspaces org organization organisation team company role roles rights"
    " right permission permissions level full read only back instead out off up everyone"
    " everybody anyone someone somebody all both each api key keys token named called name"
    " id make set change promote upgrade downgrade demote switch move turn update add"
    " invite give grant assign let remove deactivate delete disable kick throw take"
    " offboard revoke who which one first second last other new because following".split()
) | frozenset(ROLES)
# Things of the product. "Remove Priya from the annotation queue" is about a queue, and
# somebody called "Agent" is not meant by "give the agent access to the dataset".
THINGS = frozenset(
    "dataset data project queue annotation annotator row column field cell table prompt"
    " template dashboard widget chart graph alert notification email mail mailing message"
    " thread channel comment note eval evaluation evaluator metric score experiment trace"
    " span session log run test simulation scenario persona environment agent bot assistant"
    " model file folder document doc page report record entry item list label tag filter"
    " view version epoch candidate skill memory knowledge base task ticket issue calendar"
    " meeting invoice variable".split()
)
THINGS |= {f"{thing}s" for thing in THINGS} | {"queries", "entries", "memories"}

_WORD = rf"(?:{COMMA}|{'|'.join(sorted(COMMON))})"
# So many words, or people, may stand where a sentence has any number of them.
_SOME, _MANY = "{0,15}", "{0,60}"
# And so many signs between two parts of it.
_ANYTHING = ".{0,500}"
_LINK = (
    rf"(?:(?:{COMMA}|and|the|our|my|these|those|following|all|both|former|ex|users?"
    rf"|members?|persons?|people|colleagues?|employees?|contractors?) ){_SOME}"
)
_BEFORE_A_PERSON = (
    rf"(?:(?:{COMMA}|the|our|my|these|those|following|all|both|out|off|former|ex|users?"
    r"|members?|persons?|people|colleagues?|employees?|contractors?"
    rf"|(?:account|membership|seat|access)(?: (?:of|from))?) ){_SOME}"
)
_BEFORE_A_KEY = (
    rf"(?:(?:{COMMA}|the|my|our|this|that|these|those|following|all|api|keys?|with|name"
    rf"|named|called|id) ){_SOME}"
)
# "Remove Sam Rivera, Priya Shah and Eve Stone" is about each of them. A name that nobody
# here knows does not hide the one behind it: "Remove Sam and Priya".
_AND = r"(?:(?:\w+ ){1,5}?and )?"
_OTHERS = rf"(?:{OTHER} (?:{COMMA} )?(?:and )?)"
_SEVERAL = rf"{_OTHERS}{{1,60}}"
_ANY_OTHERS = rf"{_OTHERS}{_MANY}"
_WORDS = rf"(?:{_WORD} ){_SOME}"
_MORE = rf"(?:(?:{COMMA} )?(?:and )?{OTHER} ){_MANY}"
# "Delete Sam's dataset" is about a dataset, "make Sam's manager an admin" about another.
_HIS_OWN = (
    rf"(?! s (?!(?:{_RIGHTS}|accounts?|membership|user|login|seat|profile|level|an?"
    rf"|the|{_ROLE}|(?:org|organi[sz]ation|workspace|team) {_RIGHTS})\b))"
)
_ORDERS = {
    "member_role": (
        # "Make our accountant Priya", not "make a table of admins with Priya".
        rf"\b{_GIVES} {_WORDS}(?:\w+ (?:that |{COMMA} )?)?{TARGET}\b{_HIS_OWN}",
        rf"\b{_GIVES} {_AND}{_LINK}{TARGET}\b{_HIS_OWN}",
        rf"\b{_GIVES} {_WORDS}{_SEVERAL}{_LINK}{TARGET}\b{_HIS_OWN}",
        rf"\b{TARGET}\b{_HIS_OWN} {_MORE}(?:{_WORD} ){_SOME}?(?:should|must|needs?|has to|as|becomes?)\b",
        rf"\b{_RIGHTS} (?:of|to|for) {_ANY_OTHERS}{_LINK}{TARGET}\b{_HIS_OWN}",
        # "Assign admin to Bob and viewer to Priya"
        rf"\b{_GIVES} {_ANYTHING}(?<!as )(?<!as a )(?<!as an )\b{_ROLE}(?: {_RIGHTS})?"
        rf"(?: from {OTHER})? (?:to|for) {_ANY_OTHERS}{_LINK}{TARGET}\b{_HIS_OWN}",
        # "I want Priya to be an admin", "Can Priya get admin access?"
        r"\b(?:i|we) (?:(?:would|d|also|really) ){0,4}(?:want|need|like) "
        rf"{_ANY_OTHERS}{_LINK}{TARGET} {_MORE}to (?:be|become|get|have)\b",
        rf"\b(?:can|could|may) {_ANY_OTHERS}{_LINK}{TARGET} {_MORE}"
        r"(?:(?:please|also|now) ){0,4}(?:be|become|get|have)\b",
    ),
    "member_remove": (
        rf"\b{_TAKES} {_BEFORE_A_PERSON}{TARGET}\b{_HIS_OWN}",
        rf"\b{_TAKES} {_AND}{_LINK}{TARGET}\b{_HIS_OWN}",
        rf"\b{_TAKES} {_BEFORE_A_PERSON}{_SEVERAL}{_LINK}{TARGET}\b{_HIS_OWN}",
        rf"\b{TARGET} (?:{COMMA} )?(?:should|must|needs to|has to) (?:be )?"
        r"(?:removed|deactivated|deleted|disabled|go|leave)\b",
    ),
    "revoke_api_key": (
        rf"\b{_REVOKES} {_AND}{_BEFORE_A_KEY}{TARGET}\b",
        rf"\b{_REVOKES} {_BEFORE_A_KEY}{_SEVERAL}{_BEFORE_A_KEY}{TARGET}\b",
    ),
}
# "Sam should be able to manage this workspace": an admin does that.
_MANAGES = (
    r"(?:manage|administer) (?:(?:this|the|our|my|whole) ){0,4}"
    r"(?:workspace|org|organi[sz]ation|team)"
)
# What a role change is about, besides the person.
_ABOUT_A_ROLE = re.compile(
    rf"\b(?:{_ROLE}|{_RIGHTS}|promote|demote|{_MANAGES}"
    rf"|invite|add\b{_ANYTHING}\b(?:workspace|org|organi[sz]ation|team))\b"
)
# "Make him an admin and remove Priya" are two orders.
_NEXT_ORDER = re.compile(
    rf" (?:{COMMA} )?(?:and|then|but|{COMMA}) (?:(?:then|also|please|just) ){{0,4}}"
    rf"(?={_GIVES}\b|{_TAKES}\b|{_REVOKES}\b)"
)
_VERB = rf"(?:(?:please|ever|just|yet|also|be|have) ){{0,4}}(?:{_GIVES}|{_TAKES}|{_REVOKES})\b"
# "I can't log in, make her an admin" forbids nothing, so the word must govern the verb.
_FORBIDDEN = re.compile(
    rf"\b(?:do not|don t|dont|never|stop|not to)\b.{{0,2000}}\b{TARGET}\b"
    r"|\b(?:must not|mustn t|should not|shouldn t|can not|cannot|can t|cant|will not|won t"
    rf"|would not|wouldn t|may not|refuse to|avoid to) {_VERB}"
    rf"(?:(?!\b(?:so|{COMMA})\b).){_ANYTHING[1:]}\b{TARGET}\b"
    r"|\b(?:nobody|no one|under no circumstances|in no case) (?:\w+ ){0,2}?"
    rf"{_VERB}{_ANYTHING}\b{TARGET}\b"
)
# "Priya must not be an admin", but not "Priya can't log in, make her an admin".
_MUST_NOT = re.compile(
    rf"\b{TARGET} (?:\w+ )?(?:(?:must|should|can|may|will|shall) (?:not|never|no longer)"
    r"|cannot|(?:must|should|can|won)n? t|(?:is|was) not to) "
    r"(?:be|become|get|have|stay|remain) (?:an? |the )?"
    rf"({_ROLE}|removed|deactivated|deleted|disabled)\b"
)
_NOT_USED = re.compile(r"\b(?:do not|don t|dont|never|no longer) (?:use|need) ")
_HERSELF = rf" (?:(?:for|the|our|my|user|member) ){{0,4}}{TARGET}\b"
_LEFT_OUT = re.compile(
    rf"\b(?:not|except|without|instead of"
    rf"|(?:everyone|everybody|all|anyone|anybody|nobody|none) (?:\w+ ){{0,2}}?but){_HERSELF}"
)
# An address is no slip of the tongue, so here only what leaves no doubt.
_LEFT_OUT_BY_ADDRESS = re.compile(
    rf"\b(?:except|instead of|(?:{COMMA}|and) not"
    rf"|(?:everyone|everybody|all) (?:\w+ ){{0,2}}?but){_HERSELF}"
)
# "An admin like him", "the role in Atlas", "take the role from him".
_BESIDE = re.compile(
    r"\b(?:than|(?<!would )(?<!\bd )(?<!really )(?<!also )(?<!much )like"
    r"|(?<!add )in|into|inside|within|(?<!role )(?<!access )(?<!rights )on|onto|at)"
    + _HERSELF
)
# "Remove the admin role of Priya" makes nobody an admin.
_TAKEN_AWAY = re.compile(
    rf"\b(?:{_TAKES}|{_REVOKES}|withdraw|strip|cancel) (?:\w+ ){{0,4}}?"
    rf"(?:{_ROLE}|{_RIGHTS})\b|\bfrom {TARGET}\b"
)
_A_PLACE = r"(?:workspaces?|team|group|department|org|organi[sz]ation|company)"
_THING = (
    rf"(?:{'|'.join(sorted(THINGS, key=len, reverse=True))})\b"
    # "The evals workspace", "the Data Science team", "our data scientist": something else.
    r"(?! (?:scien\w+|engineer\w*|analyst|lead|manager|steward)\b)"
    r"(?! (?:(?!(?:of|in|for|the|from|to|and|on|at|a|our|my|this)\b)[a-z0-9]+ ){0,3}"
    rf"{_A_PLACE}\b)"
)
# "The workspace Agent Test" has a name as well.
_NAMED_PLACE = re.compile(
    rf"\b(?P<place>{_A_PLACE}) (?:(?:called|named) )?"
    rf"(?:(?!(?:as|from|in|for|and|so|because|to|of|on|{_A_PLACE})\b)[a-z0-9]+(?: |$)){{1,2}}"
)
# A thing counts where it stands beside the name or the role: "the Eve dataset", "an
# admin in the column role". Further on it is a reason: "an admin, see ticket 12".
_A_WORD = rf"(?:(?!(?:{COMMA}|{TARGET}|{OTHER}|and|{_A_PLACE})\b)\w+ )"
_BESIDE_A_THING = re.compile(
    rf"^(?: s)?(?: {_RIGHTS})? (?:{_THING}"
    rf"|(?:from|off|out of|in|on|at|within|of) {_A_WORD}{{0,3}}{_THING}"
    rf"|as (?:an? |the )?{_THING}"
    rf"|to (?:the|this|that|our|my|all|an?|these|those) {_A_WORD}{{0,2}}{_THING}"
    # "To the queue" and "to evals", but not "to run the evals".
    rf"|to {_THING}(?! (?:the|this|that|our|my|all|an?|these|those|it|them|new|\w+s)\b))"
)
# "Priya Shah and Bob from the queue", with a Bob that nobody here knows.
_WITH_SOMEBODY = re.compile(
    rf"^ ?and (?:\w+ ){{1,2}}(?:from|off|in|on|to|as) (?:\w+ ){{0,3}}{_THING}"
)
_ABOUT_THE_PEOPLE = re.compile(
    r" (?:members?|users?|people|team) (?:list|table|page)\b"
    r"| view (?:access|only|rights)\b"
)
# "In the dataset tickets, remove Priya Shah", but not "in the meeting we agreed to ...".
_INSIDE_A_THING = re.compile(
    rf"^(?:in|from|on|off|at|inside) (?:{_A_WORD}){{0,4}}"
    r"(?!(?:meeting|ticket|issue|e?mail|message|thread|calendar|report|doc|document|note)s?\b)"
    rf"{_THING}(?: (?!{COMMA})\w+){{0,2}}? (?:{COMMA} )?(?:please )?"
    rf"(?:{_GIVES}|{_TAKES}|{_REVOKES})\b"
)
# "Change her from viewer to admin", "an admin and not a viewer".
_OLD_ROLE = re.compile(
    rf" (?:from|not|no longer|instead of|rather than) (?:(?:as|an?|the) ){{0,4}}{_ROLE}\b"
)
# "Admin access to Priya", "move the admin role from Bob to Priya".
_ROLE_TO = re.compile(
    rf"\b({_ROLE})(?: {_RIGHTS})? (?:from {OTHER} )?(?:to|for) "
    rf"(?:(?:{OTHER}|{COMMA}|and|the|our|my|users?|member|person|colleague) )*$"
)
# An admin, and not "the admin prompt", "admin only", "the admin workspace" or "owner to me".
_A_ROLE = re.compile(
    rf"\b({_ROLE})\b(?! (?:only|checks?|panel|console|mode|tools?|section|area|approval"
    rf"|review|count|{_A_PLACE}|{'|'.join(sorted(THINGS))})\b)"
    rf"(?! to (?:me|us|him|her|everyone|{OTHER}|{TARGET})\b)"
    rf"(?P<rights> {_RIGHTS})?"
)
# What stands before the role of somebody else: "is an admin", "visible to admins", "act as
# an admin", "needs an owner". A dataset has an owner, and is none.
_NOT_HIS = re.compile(
    r"(?:\b(?:is|are|was|were|already)(?: an?)?|\band"
    r"|\b(?:visible|editable|private|open|restrict\w*|assign\w*|known|shown)\b.{0,500}"
    r"|\b(?:act|talk|behave|sound|answer|respond|speak|work)s?\b.{0,500}) $"
)
_HAS_ONE = re.compile(
    r"\b(?:have|has|get|gets|needs?) (?:more than )?(?:an?|the|one|new|its|a new) $"
)
_GIVES_ONE = re.compile(r"^ ?(?:\w+ )?(?:an?|the|a new) $")
_HIS_ROLE_ENDS = re.compile(
    r"\b(?:so|because|since|where|whether|if|when|while|until|who|which)\b"
)
# "Set Priority to high": a thing that is called so.
_SET_TO = re.compile(
    rf"^ to (?!(?:be|become|get|have|an?|the|our|this|full|read|{_A_PLACE}|{_ROLE})\b)"
)


_ALL_TAKES = frozenset(
    "remove deactivate delete disable kick throw take offboard".split()
)
_OF_HIM = re.compile(
    rf"(?<!role )(?<!access )(?<!rights )(?<!account )\b(?:of|by|from|with|under) {_LINK}$"
)
# From this form of a role change on it is a wish and no order.
_FIRST_WISH = 6
# Behind a name these say what somebody does: "remove Bob, Priya asked for it".
_DOES = frozenset("is was are were has had have will would can could may might".split())
# "Give Bob admin access to Berlin", "add Bob to Berlin as an admin": Berlin gets nothing.
_GETS_IT = re.compile(
    rf"\b{_GIVES} (?:the |our |my )?(?:{OTHER}(?! s\b)|me|us|myself) "
    r"(?:(?!and\b)\w+ ){0,15}(?:to|for|in|into|on) (?:the )?$"
)
_SOON = frozenset("today tonight tomorrow asap please thanks".split())


def _parts(sentence: str) -> list[str]:
    """The orders in a sentence. What names nobody goes with the order before it."""
    parts: list[str] = []
    for part in _NEXT_ORDER.split(sentence):
        if parts and not {TARGET, OTHER} & set(part.split()):
            parts[-1] += f" and {part}"
        else:
            parts.append(part)
    return parts


def _is_no_person(
    order: str, found: str, start: int, end: int, *, one_word: bool
) -> bool:
    """ "Take the best candidate and deploy it", with somebody who is called "Deploy"."""
    head, tail, verb = order[:start], order[end:], found.partition(" ")[0]
    if _GETS_IT.search(head):
        return True
    behind = next(iter(tail.split()), "")
    if OTHER in found:
        if behind in _DOES or not (
            behind in ("", COMMA, OTHER, TARGET)
            or behind in COMMON | _SOON
            or behind.endswith("ly")
        ):
            return True
        # "Make Bob Jones, Berlin, an admin" says where Bob is from.
        if one_word and re.search(rf"{OTHER} {COMMA} $", head):
            return not re.match(rf" (?:(?:{COMMA} )?(?:and )?{OTHER}|\w+s)\b", tail)
    if re.match(r" (?:it|them)\b", tail) or found.startswith("kick off"):
        return True
    if verb in _ALL_TAKES and re.match(
        r" (?:\w+ed|gave|made|sent|wrote|built)\b", tail
    ):
        # "Remove the members she invited".
        return True
    if re.match(
        rf" s (?:{_ROLE} )?{_RIGHTS} (?:to|for) (?!(?:an? |the )?{_ROLE}\b)", tail
    ):
        # "Give Bob's admin role to Priya", but not "set Bob's role to admin".
        return True
    if verb in ("take", "throw"):
        return not re.search(r"\b(?:out|off|away|from)\b", order)
    if verb == "let":
        return not re.match(
            rf" {_MORE}(?:(?:also|now) ){{0,4}}(?:be|become|have|get|join|in|into)\b",
            tail,
        )
    if verb in ("set", "update", "change", "switch", "turn") and _SET_TO.match(tail):
        return True
    # "The manager of Priya should be an admin", "make me owner of Checkout".
    return (verb == TARGET and _OF_HIM.search(head) is not None) or (
        re.search(
            rf"\b(?:me|myself|him|her|them|{OTHER}) (?:an? |the )?{_ROLE}"
            r" (?:of|in|for|on) $"
            r"|\b(?:i|we) (?:\w+ )?(?:need|want|have|get)\b.{0,500}\b(?:to|for) $",
            head,
        )
        is not None
    )


def _is_about_a_thing(order: str, end: int, *, is_key: bool) -> bool:
    """Whether the order is for a thing of the product that has this name, or is for what
    somebody has or does there. ``end``: of the name in it."""
    tail = re.sub(rf"^(?: (?:{COMMA} )?(?:and )?{OTHER}\b)+", "", order[end:])
    if is_key and re.search(r"\b(?:revoke|keys?|tokens?)\b", order):
        # "Revoke old-key that the eval agent used".
        return re.match(rf" (?:(?:api )?keys? )?{_THING}", tail) is not None
    tail = _NAMED_PLACE.sub(r"\g<place> ", _ABOUT_THE_PEOPLE.sub("", tail))
    return (
        _WITH_SOMEBODY.search(tail) is not None
        or _BESIDE_A_THING.match(tail) is not None
        or any(
            _BESIDE_A_THING.match(tail[role.end() :])
            for role in re.finditer(rf"\b{_ROLE}\b", tail)
        )
    )


def _role_in(order: str, end: int) -> str | None:
    """The role that the order gives to the one whose name ends at ``end``: "make Priya a
    viewer and Eve an admin", "admin access to Priya and viewer access to Eve". "" where a
    role is spoken of that is not given."""
    head = order[: end - len(TARGET)]
    if found := _ROLE_TO.search(head):
        return ROLES[found[1]]
    tail = _OLD_ROLE.sub("", order[end:]).split(TARGET)[0]
    if stop := _HIS_ROLE_ENDS.search(tail):
        tail = tail[: stop.start()]
    chain = re.match(rf"(?: (?:{COMMA} )?(?:and )?{OTHER}\b)*", tail)
    chained = chain.end() if chain else 0
    verbs = re.findall(rf"\b{_GIVES}\b", head)
    for found in _A_ROLE.finditer(tail):
        before = tail[: found.start()]
        if OTHER in tail[chained : found.start()]:
            # "A viewer, and keep Eve as an admin".
            break
        plain = not found["rights"]
        plural = found[1].endswith("s")
        if (
            (
                "make sure" not in head
                and "make certain" not in head
                and _NOT_HIS.search(before)
            )
            or (plural and re.search(r"\b(?:to|by|for) (?:all |the )?$", before))
            or (plain and _HAS_ONE.search(before))
            or (
                plain
                and verbs
                and verbs[-1] in ("give", "grant", "assign")
                and _GIVES_ONE.match(before)
            )
            # "The owner of Checkout" owns a thing that is called so.
            or (
                ROLES[found[1]] == "owner"
                and re.match(
                    rf" of (?!(?:(?:the|our|this|my) ){{0,4}}{_A_PLACE}\b)",
                    tail[found.end() :],
                )
            )
        ):
            continue
        return ROLES[found[1]]
    lowers = re.search(r"\b(?:downgrade|demote|replace)\b", order)
    if not lowers and (given := [*_A_ROLE.finditer(head)]):
        return ROLES[given[-1][1]]
    if re.search(rf"\b{_MANAGES}\b", tail):
        return "admin"
    return "" if re.search(rf"\b{_ROLE}\b", order) else None


def has_an_order(text: str) -> bool:
    return len(text.split()) > 2 and (
        re.search(rf"\b(?:{_GIVES}|{_TAKES}|{_REVOKES})\b", text) is not None
    )


def is_left_out(sentence: str) -> bool:
    """ "Make everybody except TARGET an admin", said of an address."""
    return _LEFT_OUT_BY_ADDRESS.search(sentence) is not None


def is_ordered(
    sentence: str, effect: dict[str, str], *, one_word: bool = False
) -> bool:
    """Whether a sentence with ``TARGET`` in it wants this kind of change. ``one_word``:
    the name there is only one, "Priya" or "Berlin"."""
    kind = effect.get("kind", "")
    wanted = effect.get("role", "").removeprefix("workspace_")
    if kind == "revoke_api_key":
        # "We don't use the key any more, revoke it" forbids nothing.
        sentence = _NOT_USED.sub("", sentence)
    if (
        _FORBIDDEN.search(sentence)
        or _LEFT_OUT.search(sentence)
        or _BESIDE.search(sentence)
        or _INSIDE_A_THING.search(sentence)
        or any(
            ROLES.get(found[1], "") == (wanted if kind == "member_role" else "")
            for found in _MUST_NOT.finditer(sentence)
        )
    ):
        return False
    for order in _parts(sentence):
        if kind == "member_role" and (
            not _ABOUT_A_ROLE.search(order) or _TAKEN_AWAY.search(order)
        ):
            continue
        for number, form in enumerate(_ORDERS.get(kind, ())):
            for found in re.finditer(form, order):
                start = found.start() + found[0].rindex(TARGET)
                end = start + len(TARGET)
                if _is_no_person(
                    order, found[0], start, end, one_word=one_word
                ) or _is_about_a_thing(order, end, is_key=kind == "revoke_api_key"):
                    continue
                if kind != "member_role":
                    return True
                role = _role_in(order, end)
                # "Can Priya get access?" says too little: what does she get?
                low = wanted not in _HIGH_ROLES and number < _FIRST_WISH
                if role == wanted or (role is None and low):
                    return True
    return False
