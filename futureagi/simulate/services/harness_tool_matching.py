"""Pairs an agent's tools with a ready world's by rules, before any model is asked (the fit,
`harness_fit.model_pairing`).

Each world tool is scored against each of the agent's tools on four things, all read in one
vocabulary (camelCase, snake_case and kebab-case split; plurals folded; synonyms such as zip and
postal code, ticket and case, freeze and lock made one word):

- the action its name says (get, list, create, cancel, lock…), else the first its description
  says: two tools that do different things (cancel an order, read an order) never pair however
  alike their nouns;
- the things its name names (order, return, card…), and any thing the agent's name names that
  the world tool never mentions, a sign of another job (product reviews, not the product);
- its arguments: the world tool's required ones the agent's can fill, and the agent's the world
  tool explains, weighted by how rare each argument is in the world (every banking tool takes a
  session, so a session says little);
- its description, as words weighted by how rare they are.

A world tool whose name is the agent tool's, as written or in another case, pairs at once. A
pair that scores high and clearly ahead of the next is taken, unless the agent tool lacks an id
the world tool needs or names none of its things (`doubts`); a world tool nothing scores near is
left without one. The rest are `undecided` and go to the model together, each with its closest
candidates. The rules say "no match" only when they can read the agent: when they pair almost
none of its tools, or one of its tools shares no word with the world (another language), every
world tool left goes to the model with those tools as candidates. A tool that does two of the world's jobs (lock a card and open a dispute) is
offered for the second only to the model, or taken without one when its description names both.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

# A pair is taken at this score when nothing else is within `_MARGIN` of it, left unpaired
# below `_REJECT_BELOW`, and between the two it is the model's to decide. Without a model an
# undecided pair is taken from `_FALLBACK_AT`.
_ACCEPT_AT = 0.55
_MARGIN = 0.12
_REJECT_BELOW = 0.15
# How much a pair whose actions differ still counts towards showing it to the model.
_RELATED_WEIGHT = 0.7
_FALLBACK_AT = 0.5
# How many candidates the model sees for an undecided world tool.
_CANDIDATES = 3
# Below this share of the agent's tools (or the world's, if fewer) paired, the rules can't read the agent well enough to
# say a world tool has no match: the model is shown every free agent tool instead.
_FEW_PAIRED = 1 / 4
# An argument this share of the world's tools require (a session, the signed-in customer) says
# little of a tool's job when an agent tool leaves it out.
_COMMON_ARGUMENT = 0.4

# Actions, each a set of the words that say it. A name's first action word decides; a tool
# whose name says none takes the first one its description says.
_ACTIONS: dict[str, set[str]] = {
    "read": {
        "get",
        "read",
        "fetch",
        "show",
        "view",
        "retrieve",
        "lookup",
        "look",
        "detail",
        "info",
        "describe",
        "explain",
        "see",
        "load",
        "track",
        "trace",
        "display",
    },
    "find": {"find", "search", "list", "query", "browse", "filter"},
    "verify": {
        "verify",
        "validate",
        "authenticate",
        "auth",
        "identify",
        "login",
        "authorize",
        "authorise",
    },
    "evaluate": {
        "evaluate",
        "assess",
        "quote",
        "preview",
        "estimate",
        "calculate",
        "eligibility",
        "eligible",
    },
    "check": {"check", "confirm"},
    "create": {
        "create",
        "add",
        "new",
        "open",
        "make",
        "start",
        "submit",
        "file",
        "raise",
        "log",
        "register",
        "request",
        "place",
        "issue",
        "initiate",
        "claim",
        "ask",
        "report",
        "upsert",
        "append",
        "write",
        "draft",
        "record",
        "setup",
    },
    "update": {
        "update",
        "change",
        "edit",
        "modify",
        "set",
        "amend",
        "patch",
        "adjust",
        "replace",
        "save",
        "apply",
        "move",
    },
    "cancel": {
        "cancel",
        "void",
        "stop",
        "abort",
        "withdraw",
        "revoke",
        "rescind",
        "retract",
        "terminate",
    },
    "delete": {"delete", "remove", "clear", "erase", "unlabel", "purge", "drop"},
    "book": {"book", "schedule", "reserve", "hold"},
    "reschedule": {"reschedule", "rebook", "postpone"},
    "escalate": {
        "escalate",
        "escalation",
        "handoff",
        "hand",
        "transfer",
        "route",
        "refer",
        "talk",
        "connect",
        "pass",
    },
    "lock": {"lock", "freeze", "block", "suspend", "disable"},
    "unlock": {"unlock", "unfreeze", "unblock", "enable", "reactivate"},
    "send": {
        "send",
        "email",
        "text",
        "notify",
        "sms",
        "message",
        "remind",
        "reminder",
    },
    "label": {"label", "tag"},
    "refund": {"refund", "reimburse", "pay", "payout"},
    "close": {"close", "deactivate"},
}
_ACTION_OF = {word: action for action, words in _ACTIONS.items() for word in words}
# Actions that do the same thing, or nearly: how alike (1 is the same action).
_NEAR_ACTIONS = {
    frozenset({"read", "find"}): 0.75,
    frozenset({"read", "check"}): 0.6,
    frozenset({"verify", "check"}): 0.85,
    frozenset({"evaluate", "check"}): 0.75,
    frozenset({"verify", "read"}): 0.35,
    frozenset({"cancel", "delete"}): 0.6,
    frozenset({"create", "book"}): 0.6,
    frozenset({"update", "reschedule"}): 0.75,
    frozenset({"book", "reschedule"}): 0.35,
    frozenset({"create", "send"}): 0.35,
    frozenset({"create", "escalate"}): 0.35,
    frozenset({"create", "update"}): 0.3,
    frozenset({"create", "evaluate"}): 0.2,
    frozenset({"lock", "update"}): 0.3,
    frozenset({"cancel", "lock"}): 0.2,
}
# Actions that change nothing; one of these never pairs with one that changes something.
_READS = {"read", "find", "verify", "evaluate", "check"}

# Words that name the same thing.
_SYNONYMS = {
    "zip": "postal",
    "zipcode": "postal",
    "postcode": "postal",
    "postal": "postal",
    "purchase": "order",
    "rma": "return",
    "client": "customer",
    "caller": "customer",
    "owner": "customer",
    "subscriber": "customer",
    "member": "customer",
    "identity": "customer",
    "guest": "customer",
    "visit": "appointment",
    "appt": "appointment",
    "opening": "slot",
    "availability": "slot",
    "available": "slot",
    "insurer": "payer",
    "instalment": "installment",
    "paperwork": "form",
    "human": "staff",
    "specialist": "staff",
    "package": "shipment",
    "parcel": "shipment",
    "delivery": "shipment",
    "shipping": "shipment",
    "tracking": "shipment",
    "bill": "invoice",
    "receipt": "invoice",
    "rule": "policy",
    "term": "policy",
    "terms": "policy",
    "chargeback": "dispute",
    "charge": "transaction",
    "payment": "transaction",
    "mail": "email",
    "emails": "email",
    "inbox": "email",
    "mailbox": "email",
    "conversation": "thread",
    "tag": "label",
    "document": "file",
    "doc": "file",
    "phone": "contact",
    "setting": "control",
    "ticket": "case",
    "engineer": "technician",
    "tech": "technician",
    "outage": "incident",
    "problem": "issue",
    "troubleshooting": "diagnostic",
    "troubleshoot": "diagnostic",
    "booking": "reservation",
    "confirm": "confirmed",
    "confirmation": "confirmed",
    "cause": "reason",
    "title": "subject",
    "body": "detail",
    "details": "detail",
    "description": "detail",
    "notes": "detail",
    "note": "detail",
    "lines": "item",
    "line": "item",
    "items": "item",
    "dob": "birth",
    "birthdate": "birth",
    "birthday": "birth",
    "begin": "start",
    "until": "end",
}
# Words a name says that name no thing.
_FILLER = {
    "a",
    "an",
    "the",
    "of",
    "for",
    "to",
    "by",
    "my",
    "me",
    "in",
    "on",
    "and",
    "or",
    "with",
    "it",
    "is",
    "be",
    "this",
    "that",
    "its",
    "at",
    "as",
    "from",
    "into",
    "one",
    "each",
    "any",
    "id",
    "near",
    "next",
    "current",
    "existing",
    "new",
    "status",
    "now",
    "all",
    "up",
    "out",
    "api",
    "tool",
    "v1",
    "v2",
    "do",
    "does",
    "can",
    "not",
    "no",
    "only",
    "when",
    "after",
    "before",
    "their",
    "they",
    "them",
    "your",
    "you",
    "we",
    "our",
    "if",
    "else",
    "then",
    "whether",
    "how",
    "what",
    "which",
    "who",
    "are",
    "was",
    "has",
    "have",
    "will",
    "may",
    "must",
    "should",
    "there",
    "so",
    "than",
    "also",
    "e",
    "g",
    "eg",
    "ie",
    "etc",
    "way",
}
# Words whose whole meaning is their action.
_ACTION_ONLY = set(_ACTION_OF) - {
    "file",
    "email",
    "text",
    "message",
    "charge",
    "label",
    "log",
    "record",
    "draft",
    "pay",
    "hold",
}
# Words in a name that say nothing of what it acts on.
_NAME_FILLER = {"detail", "info", "data", "information", "result", "own", "owned"}
# Things so many tools act on that naming them says little of the job.
_GENERIC = {"customer", "staff", "id"}
# Words a description may open with that are not its action.
_NOT_AN_ACTION = {
    "file",
    "email",
    "text",
    "message",
    "label",
    "record",
    "log",
    "report",
    "draft",
    "charge",
    "pay",
    "hold",
}


def _split(text: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    found = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", spaced) if w]
    # "set up" sets something up: one word, so it isn't read as "set" (update).
    return re.sub(r"\bset up\b", "setup", " ".join(found)).split()


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def words(text: str) -> list[str]:
    """`text` as lower-case words, camelCase and snake_case split, plurals folded."""
    return [_singular(word) for word in _split(text)]


def _canon(word: str) -> str:
    return _SYNONYMS.get(word, word)


def _parameters(tool: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    schema = tool.get("parameters") or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    required = schema.get("required") if isinstance(schema, dict) else None
    return (
        properties if isinstance(properties, dict) else {},
        {str(r) for r in required} if isinstance(required, list) else set(),
    )


# Words that, ending an argument's name, say it identifies a thing (`order_number`, `case_ref`).
# Only there: elsewhere "number" or "code" is a thing of its own (a phone number, a promo code).
_ID_SUFFIXES = {"id", "number", "no", "num", "ref", "reference", "identifier"}


def _argument_key(name: str) -> str:
    """An argument as one key: `order_id`, `orderId`, `order` and `order_number` are `order`."""
    kept = [_canon(w) for w in words(name)]
    if len(kept) > 1 and kept[-1] in _ID_SUFFIXES:
        kept = [*kept[:-1], "id"]
    return " ".join([w for w in kept if w not in {"id", "new", "the", "a"}] or kept)


def _identifies(name: str) -> bool:
    found = words(name)
    return len(found) > 1 and found[-1] in _ID_SUFFIXES


def _first_clause(description: str) -> list[str]:
    return words(re.split(r"[.;:(]", description, maxsplit=1)[0])


@dataclass
class _Tool:
    name: str
    # What its name says it does, and every action its description's first clause says: a
    # coarse tool says two ("lock a card and open a dispute").
    action: str
    said: set[str]
    opening: list[str]
    nouns: set[str]
    text: Counter
    arguments: dict[str, str | None]
    required: set[str]
    # The arguments that identify a thing (`order_id`, `customerId`).
    ids: set[str] = field(default_factory=set)


def _action_of(name: list[str], raw: list[str], opening: list[str]) -> str:
    """The action a name says. "order" leads a name as an action only before what is ordered
    (`orderReplacementCard`, not `order_details`). A name that says none takes the verb its
    description opens with, else it reads (`returns_policy`), or lists when it names many
    (`bills`, `my_appointments`)."""
    if (
        len(name) > 1
        and name[0] == "order"
        and name[1] not in _NAME_FILLER | _FILLER | {"history", "line", "item"}
    ):
        return "create"
    # Handing off is the job whatever verb leads (`create_handoff`, `transferToSpecialist`).
    if any(word in _ACTIONS["escalate"] for word in name):
        return "escalate"
    for word in name:
        if word in _ACTION_OF:
            return _ACTION_OF[word]
    for word in opening[:2]:
        if word in _ACTION_OF and word not in _NOT_AN_ACTION:
            return _ACTION_OF[word]
    if raw and raw[-1] != _singular(raw[-1]):
        return "find"
    return "read"


def _read(tool: dict[str, Any]) -> _Tool:
    raw = _split(tool["name"])
    name = [_singular(w) for w in raw]
    description = str(tool.get("description") or "")
    opening = _first_clause(description)
    action = _action_of(name, raw, opening)
    # A plural thing read is a list of them: `getTransactions` lists, `getTransaction` reads one.
    if action == "read" and raw and raw[-1] != name[-1] and name[-1] not in _ACTION_OF:
        action = "find"
    # The action word leading a name is its verb; a later one names a thing (`guest_request`).
    verb = next((i for i, w in enumerate(name) if w in _ACTION_OF), None)
    nouns = {
        _canon(w)
        for i, w in enumerate(name)
        if w not in _FILLER
        and w not in _NAME_FILLER
        and not (w in _ACTION_ONLY and (verb is None or i <= verb))
        and not (action == "create" and w == "order" and name[0] == "order")
        and not w.isdigit()
    } - {"id"}
    # A name that names a handoff is about staff, whatever verb it uses; one that adds a label
    # labels.
    if action == "escalate" or nouns & {"handoff", "escalation"}:
        action = "escalate"
        nouns = (nouns - {"handoff", "escalation"}) | {"staff"}
    if action == "create" and "label" in nouns:
        action, nouns = "label", nouns - {"label"}
    if action == "delete" and "label" in nouns:
        nouns = nouns - {"label"}
    if "track" in name:
        nouns.add("shipment")
    # Verifying, with nothing named, verifies the person (`authenticate`, `login`).
    if action == "verify" and not nouns - _GENERIC:
        nouns.add("customer")
    properties, required = _parameters(tool)
    arguments = {
        _argument_key(argument): spec.get("type") if isinstance(spec, dict) else None
        for argument, spec in properties.items()
    }
    text = Counter(
        _canon(w)
        for w in [
            *name,
            *words(description),
            *(w for a in properties for w in words(a)),
        ]
        if w not in _FILLER and len(w) > 1
    )
    return _Tool(
        name=tool["name"],
        action=action,
        said={
            _ACTION_OF[w]
            for w in opening
            if w in _ACTION_OF and w not in _NOT_AN_ACTION
        },
        opening=opening,
        nouns=nouns,
        text=text,
        arguments=arguments,
        required={_argument_key(argument) for argument in required},
        ids={
            _argument_key(argument) for argument in properties if _identifies(argument)
        },
    )


def _idf(documents: list[Counter]) -> dict[str, float]:
    count = Counter(word for document in documents for word in set(document))
    total = len(documents) or 1
    return {word: math.log((1 + total) / (1 + n)) + 1 for word, n in count.items()}


def _cosine(one: Counter, other: Counter, idf: dict[str, float]) -> float:
    shared = set(one) & set(other)
    if not shared:
        return 0.0
    dot = sum(one[w] * other[w] * idf.get(w, 1) ** 2 for w in shared)
    norm = math.sqrt(sum((n * idf.get(w, 1)) ** 2 for w, n in one.items())) * math.sqrt(
        sum((n * idf.get(w, 1)) ** 2 for w, n in other.items())
    )
    return dot / norm if norm else 0.0


def _action_likeness(world: str, agent: str) -> float:
    """1 for the same action, a fraction for a near one, 0 for another."""
    if world == agent:
        return 1.0
    return _NEAR_ACTIONS.get(frozenset({world, agent}), 0.0)


@dataclass
class Pair:
    world: str
    agent: str | None
    score: float
    reason: str
    # Not `decided`: the model chooses between `candidates`, or none.
    decided: bool = True
    candidates: list[str] = field(default_factory=list)
    # Without the model: the candidate the rules would take, if any.
    fallback: str | None = None


@dataclass
class Matching:
    pairs: dict[str, Pair]

    @property
    def undecided(self) -> list[Pair]:
        return [pair for pair in self.pairs.values() if not pair.decided]


def _normalized_name(name: str) -> str:
    # Plurals kept: `getTransactions` is not `get_transaction`.
    return "_".join(_split(name))


class _Scorer:
    def __init__(
        self, world_tools: list[dict[str, Any]], agent_tools: list[dict[str, Any]]
    ) -> None:
        self.world = {tool["name"]: _read(tool) for tool in world_tools}
        self.agent = {tool["name"]: _read(tool) for tool in agent_tools}
        everything = [*self.world.values(), *self.agent.values()]
        self.text_idf = _idf([tool.text for tool in everything])
        self.argument_idf = _idf(
            [Counter(tool.arguments) for tool in self.world.values()]
        )
        self.world_text = {
            name: set(tool.text) | tool.nouns for name, tool in self.world.items()
        }
        self.world_vocabulary = set().union(*self.world_text.values())
        # Arguments most of the world's tools take (a session, the signed-in customer): leaving
        # one out says little of the job.
        taken_by = Counter(key for tool in self.world.values() for key in tool.required)
        self.common_arguments = {
            key
            for key, n in taken_by.items()
            if n >= len(self.world) * _COMMON_ARGUMENT
        } | _GENERIC

    def unread(self, agent_name: str) -> bool:
        """Whether the agent tool's name shares no word with any world tool (another language,
        or words the rules don't know): the rules can't judge it, only the model can."""
        named = {
            _canon(w)
            for w in words(agent_name)
            if w not in _FILLER and w not in _NAME_FILLER and w not in _ACTION_OF
        } - _GENERIC
        return bool(named) and not named & self.world_vocabulary

    def doubts(self, world_name: str, agent_name: str) -> list[str]:
        """Why a pair that scores well should still be checked: the world tool acts on a thing
        by an id the agent tool never takes (`update_shipping_address` needs an order;
        `update_customer_address` changes a profile), or on things the agent tool never
        names at all."""
        world, agent = self.world[world_name], self.agent[agent_name]
        found = []
        missing_ids = sorted(
            key
            for key in world.required - set(agent.arguments) - self.common_arguments
            if key in world.ids
        )
        if missing_ids:
            found.append("it takes no " + ", ".join(missing_ids))
        things = world.nouns - _GENERIC
        if things and not things & (agent.nouns | set(agent.text)):
            found.append("it never names " + ", ".join(sorted(things)))
        return found

    def score(self, world_name: str, agent_name: str) -> tuple[float, float, list[str]]:
        """How alike two tools are, 0 to 1; how related their things, words and arguments are
        whatever their actions (what a model is shown); and what a reviewer should know."""
        world, agent = self.world[world_name], self.agent[agent_name]
        notes: list[str] = []
        union = world.nouns | agent.nouns
        nouns = len(world.nouns & agent.nouns) / len(union) if union else 0.0
        # A thing the agent's name names that the world tool never mentions: another job.
        foreign = sorted(
            noun
            for noun in agent.nouns - world.nouns
            if noun not in self.world_text[world_name] and noun not in _GENERIC
        )
        weight = lambda key: self.argument_idf.get(key, 2.0)  # noqa: E731
        world_arguments, agent_arguments = set(world.arguments), set(agent.arguments)
        required_total = sum(weight(k) for k in world.required)
        required_filled = sum(weight(k) for k in world.required & agent_arguments)
        explained_total = sum(weight(k) for k in agent_arguments)
        explained = sum(weight(k) for k in agent_arguments & world_arguments)
        if world.required or agent_arguments:
            arguments = 0.5 * (
                required_filled / required_total if required_total else 1.0
            ) + 0.5 * (explained / explained_total if explained_total else 0.5)
        else:
            arguments = 0.5
        text = min(1.0, 1.6 * _cosine(world.text, agent.text, self.text_idf))
        related = 0.4 * nouns + 0.4 * text + 0.2 * arguments
        likeness = _action_likeness(world.action, agent.action)
        if world.action in agent.said:
            likeness = max(likeness, 0.8)
        if likeness == 0.0 or (
            likeness < 0.5 and (world.action in _READS) != (agent.action in _READS)
        ):
            return (
                0.0,
                related,
                [f"it does something else ({agent.action}, not {world.action})"],
            )
        missing = sorted(world.required - agent_arguments)
        if missing and agent_arguments:
            notes.append(
                "its tool has no " + ", ".join(m.replace(" ", "_") for m in missing)
            )
        retyped = sorted(
            key
            for key in world_arguments & agent_arguments
            if world.arguments[key]
            and agent.arguments[key]
            and world.arguments[key] != agent.arguments[key]
        )
        if retyped:
            notes.append(
                "other types for " + ", ".join(k.replace(" ", "_") for k in retyped)
            )
        if foreign:
            notes.append("it is about " + ", ".join(foreign))
        score = (
            0.32 * nouns
            + 0.18 * likeness
            + 0.18 * arguments
            + 0.32 * text
            - 0.25 * len(foreign)
            - 0.03 * len(retyped)
        )
        return max(0.0, min(1.0, score)), related, notes

    def coarse(self, agent_name: str, world_name: str) -> bool:
        """Whether the agent tool says it does this world tool's job besides another: its
        description's first clause says two actions, and this one's verb (or a near one) is
        followed closely by this one's thing (`report_lost_card`: "Lock a lost card and open a
        dispute"; `manage_appointment`: "Book, move or cancel an appointment")."""
        world, agent = self.world[world_name], self.agent[agent_name]
        if len(agent.said) < 2:
            return False
        things = world.nouns - _GENERIC
        clause = agent.opening
        return any(
            word in _ACTION_OF
            and word not in _NOT_AN_ACTION
            and (
                _ACTION_OF[word] == world.action
                # A near action counts only between two that change something.
                or (
                    world.action not in _READS
                    and _ACTION_OF[word] not in _READS
                    and _action_likeness(world.action, _ACTION_OF[word]) >= 0.75
                )
            )
            # "an open return" is a return that is open, and "to read a meter" the purpose of
            # another action, not an action of their own.
            and (i == 0 or clause[i - 1] not in {"a", "an", "the", "to"})
            and things & {_canon(w) for w in clause[i + 1 : i + 8]}
            for i, word in enumerate(clause)
        )


def match_tools(
    agent_tools: list[dict[str, Any]], world_tools: list[dict[str, Any]]
) -> Matching:
    """Each world tool paired with an agent tool, left without one, or left to the model."""
    scorer = _Scorer(world_tools, agent_tools)
    agent_names = [tool["name"] for tool in agent_tools]
    pairs: dict[str, Pair] = {}
    taken: set[str] = set()
    # The same name, as written, then in another case.
    by_normal: dict[str, str] = {}
    for name in agent_names:
        by_normal.setdefault(_normalized_name(name), name)
    for tool in world_tools:
        name = tool["name"]
        same = name if name in agent_names else by_normal.get(_normalized_name(name))
        if same and same not in taken:
            notes = scorer.score(name, same)[2]
            reason = (
                "the same name"
                if same == name
                else "the same name, written differently"
            )
            pairs[name] = Pair(name, same, 1.0, "; ".join([reason, *notes]))
            taken.add(same)
    rest = [tool["name"] for tool in world_tools if tool["name"] not in pairs]
    free = [name for name in agent_names if name not in taken]
    scored = {(w, a): scorer.score(w, a) for w in rest for a in free}
    scores = {key: (s, notes) for key, (s, _related, notes) in scored.items()}
    ranked = {
        w: sorted(((scores[(w, a)][0], a) for a in free), key=lambda x: (-x[0], x[1]))
        for w in rest
    }
    # What the model is shown for a world tool: the best scoring, then the most related.
    shown = {
        w: sorted(
            (
                (max(scored[(w, a)][0], _RELATED_WEIGHT * scored[(w, a)][1]), a)
                for a in agent_names
                if (w, a) in scored
            ),
            key=lambda x: (-x[0], x[1]),
        )
        for w in rest
    }
    # The best pairs first, each agent tool to one world tool, when clearly ahead of every
    # other pairing either tool could make.
    for s, world, agent in sorted(
        ((s, w, a) for (w, a), (s, _notes) in scores.items()),
        key=lambda item: (-item[0], item[1], item[2]),
    ):
        if s < _ACCEPT_AT or world in pairs or agent in taken:
            continue
        runner_up = max(
            [x for x, other in ranked[world] if other != agent and other not in taken]
            + [
                scores[(other, agent)][0]
                for other in rest
                if other != world and other not in pairs
            ],
            default=0.0,
        )
        if s - runner_up < _MARGIN or scorer.doubts(world, agent):
            continue
        pairs[world] = Pair(
            world,
            agent,
            s,
            "; ".join(["it does the same job", *scores[(world, agent)][1]]),
        )
        taken.add(agent)
    # The rules close a world tool as unpaired only when they can read the agent: when they
    # paired almost nothing, or an agent tool shares no word with the world, every world tool
    # left goes to the model with every free agent tool (or the unread ones) as candidates.
    unread = [name for name in agent_names if name not in taken and scorer.unread(name)]
    paired = sum(1 for pair in pairs.values() if pair.agent)
    broad = paired < min(len(world_tools), len(agent_names)) * _FEW_PAIRED
    for world in rest:
        if world in pairs:
            continue
        candidates = [a for s, a in shown[world] if s >= _REJECT_BELOW][:_CANDIDATES]
        if broad:
            candidates = [a for _s, a in shown[world] if a not in taken]
        candidates += [a for a in unread if a not in candidates]
        # A tool already paired is offered again when it says it does this job too.
        coarse = [
            agent
            for agent in agent_names
            if agent not in candidates and scorer.coarse(agent, world)
        ]
        if not candidates and not coarse:
            top = ranked[world][0] if ranked[world] else (0.0, None)
            notes = scores[(world, top[1])][1][:1] if top[1] else []
            pairs[world] = Pair(
                world, None, top[0], "; ".join(["none of its tools does this", *notes])
            )
            continue
        options = candidates + coarse
        pairs[world] = Pair(
            world,
            None,
            ranked[world][0][0] if candidates else 0.0,
            "undecided between " + ", ".join(options),
            decided=False,
            candidates=options,
        )
    # Without the model, an undecided world tool takes its best candidate only when it scores
    # well, is clearly ahead, names nothing the world tool doesn't and is still free; or a coarse
    # tool that says this job.
    claims = sorted(
        (
            (ranked[p.world][0][0], p.world, ranked[p.world][0][1])
            for p in pairs.values()
            if not p.decided
            and ranked[p.world]
            and ranked[p.world][0][1] in p.candidates
        ),
        key=lambda item: (-item[0], item[1]),
    )
    for s, world, agent in claims:
        second = ranked[world][1][0] if len(ranked[world]) > 1 else 0.0
        notes = scores[(world, agent)][1]
        if (
            s >= _FALLBACK_AT
            and s - second >= _MARGIN / 2
            and agent not in taken
            and not any(note.startswith("it is about") for note in notes)
            # It takes the world tool's ids and names its thing.
            and not scorer.doubts(world, agent)
        ):
            pairs[world].fallback = agent
            taken.add(agent)
    for pair in pairs.values():
        if not pair.decided and pair.fallback is None:
            pair.fallback = next(
                (a for a in pair.candidates if scorer.coarse(a, pair.world)), None
            )
    return Matching({tool["name"]: pairs[tool["name"]] for tool in world_tools})


def rules_pairing(matching: Matching) -> dict[str, str | None]:
    """The pairing the rules alone make: an undecided world tool takes its fallback."""
    return {
        world: pair.agent if pair.decided else pair.fallback
        for world, pair in matching.pairs.items()
    }
