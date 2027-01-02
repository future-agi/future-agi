"""A held call as one sentence a person can judge: what happens, and to which thing.

The name of a thing is looked up by its ID, with the rights the call itself has. What the
model writes about it is never used: a name that is not found is said to be missing.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from email import message_from_bytes
from email.errors import MessageError
from email.header import decode_header, make_header
from email.message import Message
from functools import cached_property
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from django.apps import apps
from django.db import DatabaseError
from django.db.models import Q, Value
from django.db.models.functions import Coalesce, NullIf

from ee.agent_runtime.tool_effects import reaches_out
from ee.falcon_ai._compat import accessible_workspace_selections, workspace_scope_q
from ee.falcon_ai.named_targets import (
    Here,
    is_only_a_name,
    looks_like_an_address,
    names_here,
    sounds_like,
)
from ee.falcon_ai.question_forms import (
    ALSO,
    QUIET,
    TOLD,
    fill,
    is_blank,
    left_out,
    told,
    value_at,
)
from ee.falcon_ai.schema_parts import SchemaPart
from ee.falcon_ai.yes_words import may_be_said, name_words, verb_of
from mcp_server.usage_helpers import REDACTED

logger = structlog.get_logger(__name__)

_MAX_NAME = 80
# What leaves the platform is read at once, not behind "Details", up to this length.
_MAX_SENT = 600


@dataclass(frozen=True)
class _Kind:
    noun: str
    model: str
    name: Any = "name"
    # From the row to the one that belongs to an organization and a workspace.
    owner: str = ""
    # Whether the owner has an organization of its own, or only its workspace has.
    has_organization: bool = True
    # Rows that ship with the platform belong to nobody.
    shared: bool = False
    # Fields that an ID of it may be: a run is known by its execution as well.
    keys: tuple[str, ...] = ("pk",)
    # Before a name that is only a number: "v3".
    before: str = ""


_KINDS = {
    "dataset": _Kind("dataset", "model_hub.Dataset"),
    "column": _Kind("column", "model_hub.Column", owner="dataset__"),
    "prompt": _Kind("prompt", "model_hub.PromptTemplate"),
    "eval": _Kind("eval", "model_hub.EvalTemplate", shared=True),
    "dataset eval": _Kind("eval", "model_hub.UserEvalMetric"),
    "experiment": _Kind("experiment", "model_hub.ExperimentsTable", owner="dataset__"),
    "queue": _Kind("annotation queue", "model_hub.AnnotationQueue"),
    "knowledge base": _Kind("knowledge base", "model_hub.KnowledgeBaseFile"),
    "skill": _Kind("skill", "model_hub.HubSkill"),
    "project": _Kind("project", "tracer.Project"),
    "eval task": _Kind("eval task", "tracer.EvalTask", owner="project__"),
    "dashboard": _Kind("dashboard", "tracer.Dashboard", has_organization=False),
    "widget": _Kind(
        "widget", "tracer.DashboardWidget", owner="dashboard__", has_organization=False
    ),
    "agent": _Kind("agent", "simulate.AgentDefinition", name="agent_name"),
    "agent version": _Kind(
        "agent version", "simulate.AgentVersion", name="version_name"
    ),
    "persona": _Kind("persona", "simulate.Persona", shared=True),
    "run": _Kind(
        "run",
        "simulate.HostedHarnessJob",
        name=Coalesce(NullIf("environment__name", Value("")), "name"),
        keys=("pk", "test_execution_id"),
    ),
    "epoch": _Kind("Epoch", "simulate.AgentFixRun", name="environment__name"),
    "candidate": _Kind(
        "candidate", "simulate.AgentFixCandidate", name="attempt", owner="fix_run__"
    ),
    "environment version": _Kind(
        "environment version",
        "simulate.HarnessEnvironmentVersion",
        name="version_number",
        before="v",
    ),
    "suite version": _Kind(
        "suite version",
        "simulate.HarnessSuiteVersion",
        name="version_number",
        before="v",
    ),
    "locked version": _Kind(
        "locked version",
        "simulate.HarnessLockedVersion",
        name="label",
        owner="environment__",
    ),
    "test run": _Kind(
        "test run", "simulate.TestExecution", name="run_test__name", owner="run_test__"
    ),
    "run prompt": _Kind("prompt", "model_hub.RunPrompter"),
    "alert rule": _Kind("alert rule", "tracer.ErrorFeedAlertRule"),
    "metric alert rule": _Kind("alert rule", "tracer.UserAlertMonitor"),
    "environment": _Kind("environment", "simulate.HostedHarnessJob"),
    "key": _Kind("API key", "accounts.OrgApiKey"),
    "workspace": _Kind(
        "workspace",
        "accounts.Workspace",
        name=Coalesce(NullIf("display_name", Value("")), "name"),
    ),
    "person": _Kind("person", "accounts.User", name="email"),
    "person's name": _Kind("person", "accounts.User"),
}
KIND_NOUNS = frozenset(kind.noun.casefold() for kind in _KINDS.values())
_BY_ARGUMENT = {
    "dataset_id": "dataset",
    "dataset_ids": "dataset",
    "column_id": "column",
    "template_id": "eval",
    "eval_template": "eval",
    "eval_template_id": "eval",
    "user_eval_template_ids": "eval",
    "user_eval_ids": "dataset eval",
    "experiment_id": "experiment",
    "start_from_experiment_id": "experiment",
    "carry_over_from_experiment_id": "experiment",
    "run_prompt_ids": "run prompt",
    "queue_id": "queue",
    "kb_id": "knowledge base",
    "skill_id": "skill",
    "project_id": "project",
    "project": "project",
    "project_ids": "project",
    "rule_id": "alert rule",
    "production_project_id": "project",
    "eval_id": "dataset eval",
    "eval_task_id": "eval task",
    "eval_task_ids": "eval task",
    "dashboard_id": "dashboard",
    "dashboard_pk": "dashboard",
    "agent_id": "agent",
    "agent_version_id": "agent version",
    "source_version_id": "agent version",
    "version_id": "agent version",
    "persona_id": "persona",
    "source_run_id": "run",
    "test_execution_id": "test run",
    "execution_id": "test run",
    "environment_id": "environment",
    "environment_version_id": "environment version",
    "suite_version_id": "suite version",
    "locked_version_id": "locked version",
    "candidate_id": "candidate",
    "key_id": "key",
    "workspace_id": "workspace",
    "workspace_ids": "workspace",
    "user_id": "person",
    "recipient_ids": "person",
}
# A plain "id" belongs to what stands before it in the path of the request.
_BY_PATH = {
    "prompt-templates": "prompt",
    "dashboard": "dashboard",
    "widgets": "widget",
    "harness-environments": "environment",
    "harness-jobs": "environment",
    "agent-fix-runs": "epoch",
    "agent-definitions": "agent",
    "agent": "agent version",
    "versions": "agent version",
    "eval-templates": "eval",
}
_NEW_NAME = re.compile(r"^(?:name|title|(?:new|agent)_\w*name)$")
_IS_A_SOURCE = re.compile("source_|start_from_|carry_over_from_")
_AN_ID = re.compile(r"(?:^|_)(?:id|ids|pk|uuid)$")
# Numbers that say how much a change does or costs.
_HOW_MUCH = re.compile(
    r"(?:rows|limit|credits|budget|cost|minutes|count)", re.IGNORECASE
)
_BEFORE_THE_REST = {
    "add": "to",
    "attach": "to",
    "configure": "on",
    "run": "on",
    "rerun": "on",
}
# How a message to others is laid out: who gets it and what it is about, then its text.
_HEAD = "to recipient recipients cc bcc channel receiver subject title summary".split()
_BODY = {"body", "text", "message", "content", "description", "comment", "raw"}
# Fields that say who or what gets it, by the word that their name ends with.
_RECEIVER = frozenset(
    "to cc bcc recipient recipients receiver receivers attendee attendees assignee"
    " assignees invitee invitees participant participants reviewer reviewers guest guests"
    " follower followers watcher watchers subscriber subscribers audience contact contacts"
    " member members user users username email emails mail phone mobile address channel"
    " channels chat room group groups webhook callback endpoint url uri share shared dm"
    " signer signers signatory signatories approver approvers destination destinations"
    " mailing distribution list lists".split()
)
# What may stand behind that word: "channel_id", "attendee_emails", "mailing_list".
_WHICH = frozenset(
    "id ids name names address addresses number numbers handle handles login value list"
    " lists".split()
)
# "from_email", "sender", "created_by_user", "in_reply_to".
_NO_RECEIVER = re.compile(r"\b(?:from|sender|by)\b|\breply to\b(?!.{0,200}\bchannel\b)")
# Settings that may open a thing to everybody: Drive's "type: anyone", "visibility: public".
_WHO_MAY = frozenset(
    "type visibility access scope audience privacy share sharing permission permissions"
    " role acl who level".split()
)
_MAX_RECEIVERS = 10
# Scenarios, labels or tags that a sentence names one by one.
_MAX_LISTED = 5
_MAX_IDS = 3
_A_UUID = re.compile(r"[0-9a-fA-F-]{32,36}")
# Whoever is named in a text: an address, a link, @name, #channel, a phone number.
_ADDRESS = re.compile(
    r"(?<![^\s@<>,;:\"'()\[\]])(?:[^\s@<>,;:\"'()\[\]]|(?<=\w)'(?=\w)){1,100}"
    r"@[^\s@<>,;:\"'()\[\]]{1,254}\.\w+"
    r"|(?:[a-z][a-z0-9+.-]{0,30}://|www\.)[^\s<>\"']+"
    r"|(?<![\w@.])@[\w.-]{2,}|<!\w+>|(?<![\w#&])#[^\W\d][\w-]+"
    r"|\+\d[\d\s().-]{6,}\d|\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b",
    re.IGNORECASE,
)
# A mail as it is sent: header lines, one of them with a receiver. Often in base64.
_MAIL = re.compile(
    rb"(?:[\w-]+:[^\n]*\n(?:[ \t][^\n]*\n)*)*?(?:to|cc|bcc):", re.IGNORECASE
)
_ENCODED = re.compile(r"[\w+/-]{24,}={0,2}")
_RAW = frozenset("raw mime eml rfc822 encoded base64".split())
CANNOT_BE_READ = "[encoded, cannot be shown]"
# Letters and signs that show nothing: Hangul fillers and the empty Braille sign.
_BLANK = "\u115f\u1160\u3164\uffa0\u2800"
# Whatever closes a text in quotes, or looks like it: straight, curly, low and angle.
_QUOTE_SIGNS = re.compile(
    '["\u201c-\u201f\u00ab\u00bb\u2039\u203a\u02ba\u02dd\u02ee\u05f4\u2033\u2036'
    "\u275d\u275e\u301d-\u301f\uff02]"
)


@dataclass
class HeldCall:
    """What is known of one call before its question is written."""

    tool: Any
    tool_name: str
    # As the person may see them: secrets are hidden.
    args: dict[str, Any]
    # For an access change: who becomes what (see ``build_access_change_effects``).
    effects: list[dict[str, str]] = field(default_factory=list)
    # Arguments the tool does not have, by name. The model chose these names itself.
    ignored: dict[str, Any] = field(default_factory=dict)
    # Of a memory to be saved: what it ``replaces`` (see ``about_memory``).
    memory: dict[str, Any] = field(default_factory=dict)
    # Where it sends what it finds later (see ``where_it_sends``).
    sends_to: str | None = None


@dataclass(frozen=True)
class Sentence:
    text: str
    # The sentence alone is not enough: it does not name everything, or not in full.
    details_open: bool
    # What others will read, laid out as they will. Elsewhere the arguments say it.
    details: str
    # What a typed yes may say: the action, the kind of thing, and its name or names.
    verb: str
    nouns: list[str]
    named: list[str]
    # What else it may be called: the name of a person, who is ``named`` by the address.
    also: list[str]
    # How the sentence goes on as an order: "send it" and "to #eng", "make" "him" "an
    # admin". Lists of verbs, of what else names the thing, and of such ends.
    order: dict[str, list[str]]
    # Arguments that the tool does not have.
    ignored: list[str]


def one_line(text: Any, limit: int = _MAX_NAME) -> str:
    """Text of customers inside a sentence of ours: one line, cut, without markup."""
    plain = "".join(
        " " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c
        for c in str(text)
        if unicodedata.category(c) not in ("Cf", "Co", "Cs") and c not in _BLANK
    )
    plain = (
        re.sub(r"[`*<>\[\]|~\\]", "", plain).replace("://", " ").replace("www.", "www ")
    )
    plain = " ".join(_QUOTE_SIGNS.sub("'", plain).split())
    return plain if len(plain) <= limit else plain[: limit - 1].rstrip() + "\u2026"


def quoted(name: Any) -> str:
    """A name, in quotes unless it is one plain word: it may read like a sentence."""
    plain = one_line(name)
    return plain if re.fullmatch(r"[\w.@+#-]+", plain) else f'"{plain}"'


def _exact(text: str) -> str:
    """The text itself. Signs that are not seen, or turn it around, are written out."""
    return "".join(
        f"\\u{ord(c):04x}"
        if c in _BLANK
        or (unicodedata.category(c) in ("Cc", "Cf") and c not in "\n\t\u200c\u200d")
        else c
        for c in text
    )


def _is_text(value: Any) -> bool:
    """A text or a list of texts."""
    if isinstance(value, list):
        return all(isinstance(item, str) for item in value)
    return isinstance(value, str)


def _on_one_line(value: Any) -> str:
    """A value that cannot look like the line below it."""
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        value = ", ".join(value)
    if not isinstance(value, str) or len(value.splitlines()) > 1:
        value = json.dumps(value, ensure_ascii=False, default=str)
    return _exact(value)


def _names_a_receiver(field_name: str) -> bool:
    """ "to", "channel_id", "toRecipients", "users_to_invite", but not "text_to_post"."""
    words = name_words(field_name)
    if not words or _NO_RECEIVER.search(" ".join(words)):
        return False
    if words[0] in ("share", "shared"):
        return True
    if "to" in words[1:-1]:
        words = words[: words.index("to", 1)]
    while len(words) > 1 and words[-1] in _WHICH:
        words.pop()
    return words[-1] in _RECEIVER


def _leaves(value: Any, below: bool = False) -> Iterator[tuple[str, bool]]:
    """Each text and number of the arguments, and whether its field names a receiver."""
    if isinstance(value, dict):
        for key, item in value.items():
            key = str(key)
            # The address itself may be the key: {"sam@acme.com": {"name": "Sam"}}.
            for address in _ADDRESS.findall(key):
                # "@odata.type" is a word of the service.
                if address[0] not in "@#<":
                    yield address, True
            says_who = below and name_words(key)[-1:] and name_words(key)[-1] in _WHICH
            yield from _leaves(item, _names_a_receiver(key) or bool(says_who))
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _leaves(item, below)
    elif value is not None and not isinstance(value, bool):
        text = str(value)
        yield text, below
        if _MAIL.match(text.encode(errors="replace")):
            head = text.partition("\n\n")[0]
            for line in re.findall(r"^(?:to|cc|bcc):(.*)$", head, re.I | re.M):
                yield line, True


def _open_to_all(args: Any) -> Iterator[str]:
    """Who else gets it where a setting opens it to everybody."""
    if isinstance(args, list | tuple):
        for item in args:
            yield from _open_to_all(item)
    for key, value in args.items() if isinstance(args, dict) else ():
        words, said = set(name_words(str(key))), []
        if isinstance(value, dict | list | tuple):
            yield from _open_to_all(value)
        elif isinstance(value, str) and (words & _WHO_MAY or _names_a_receiver(key)):
            said = name_words(value)[:4]
        if (value is True and "public" in words) or (
            value is False and "private" in words
        ):
            said = ["public"]
        if {"not", "non", "no"} & {*said}:
            continue
        if "anyone" in said:
            yield "everyone with the link"
        elif {"public", "everyone", "everybody"} & {*said}:
            yield "everyone (public)" if "public" in said else "everyone"


def _receivers(args: dict[str, Any]) -> list[str]:
    """Everybody and everything that gets this, whatever the tool calls the field."""
    found = []
    for text, is_receiver in _leaves(args):
        for part in re.split(r"[,;\n]+", text) if is_receiver else ():
            found += _ADDRESS.findall(part) or [part.strip()]
    found = list(dict.fromkeys(name for name in found if name and name != "me"))
    if len(found) > _MAX_RECEIVERS:
        # A stranger among many colleagues comes first.
        of = Counter(name.rpartition("@")[2].lower() for name in found)
        found.sort(key=lambda name: of[name.rpartition("@")[2].lower()])
    return found


def _layout(args: dict[str, Any]) -> tuple[list[str], str, list[str]]:
    """The arguments of a message: its head, its body, and all the rest."""

    def rank(argument: str) -> int | None:
        words = name_words(argument)
        if _names_a_receiver(argument):
            words = [w for w in words if w in _HEAD] or ["receiver"]
        else:
            words = [w for w in words[-1:] if w in ("subject", "title", "summary")]
        return min(map(_HEAD.index, words), default=None)

    place = {a: at for a in args if (at := rank(a)) is not None}
    head = sorted(place, key=place.__getitem__)
    body = next(
        (
            argument
            for argument, value in args.items()
            if argument not in head
            and isinstance(value, str)
            and not _BODY.isdisjoint(name_words(argument)[-1:])
        ),
        "",
    )
    return head, body, [a for a in args if a not in head and a != body]


def _as_message(args: dict[str, Any]) -> str:
    """What others will read: "To: ...", "Subject: ...", an empty line, the text.

    Empty where the call sends no message. Nothing is left out: what has no place in a
    message follows below. Who gets it always stands above the text, however long that is.
    """
    head, body, rest = _layout(args)
    receivers = [*_open_to_all(args), *_receivers(args)]
    if not head and not body and len(receivers) <= _MAX_RECEIVERS:
        return ""

    def line(argument: str) -> str:
        label = " ".join(name_words(argument)) or argument
        return f"{label}: {_on_one_line(args[argument])}"

    lines = [line(argument) for argument in head]
    above = " ".join(lines)
    if any(name not in above for name in receivers):
        lines.insert(0, f"Goes to: {_on_one_line(list(dict.fromkeys(receivers)))}")
    parts = ["\n".join(text[:1].upper() + text[1:] for text in lines)]
    parts += [_exact(args[body])] if body else []
    parts += ["\n".join(f"Also: {line(argument)}" for argument in rest)]
    return "\n\n".join(part for part in parts if part)


def _ids(value: Any) -> list[str]:
    return [str(v) for v in (value if isinstance(value, list) else [value]) if v]


def _path_of(tool: Any) -> dict[str, str]:
    """What stands before each argument in the path of the request: "items/{id}"."""
    request = getattr(getattr(tool, "generated", None), "request", None)
    path = request.get("path", "") if isinstance(request, dict) else ""
    found = re.findall(r"/([\w-]+)/\{(\w+)\}", path)
    return {argument: segment for segment, argument in found}


def names_a_thing(tool: Any, argument: str) -> bool:
    """Whether an argument says which thing a call is about, not what happens to it."""
    return (
        argument in _path_of(tool)
        or argument in _BY_ARGUMENT
        or bool(_AN_ID.search(argument) or _NEW_NAME.match(argument))
    )


def names_something_new(argument: str) -> bool:
    """Whether an argument is the name that a new thing gets."""
    return _NEW_NAME.match(argument) is not None


def _things(call: HeldCall) -> dict[str, tuple[str, list[str]]]:
    """The things a call names by ID: argument -> (kind, IDs)."""
    kinds = {
        argument: _BY_PATH[segment]
        for argument, segment in _path_of(call.tool).items()
        if segment in _BY_PATH and _AN_ID.search(argument)
    }
    kinds = {**_BY_ARGUMENT, **kinds}
    piece = f"{call.args.get('piece')} version"
    if "version_id" in call.args and piece in _KINDS:
        # "versions/{piece}/{version_id}": of the agent, the environment or the suite.
        kinds["version_id"] = piece
    if "alert_kind" in call.args:
        is_metric = call.args["alert_kind"] == "metric"
        kinds["alert_id"] = "metric alert rule" if is_metric else "alert rule"
    return {
        argument: (kinds[argument], _ids(value))
        for argument, value in call.args.items()
        if argument in kinds and _ids(value)
    }


def _look_up(kind: str, ids: set[str], context: Any) -> dict[str, str] | None:
    """The names of these things, as far as the caller may see them. One query.

    None where nobody can look: that is not the same as a thing that is not there.
    """
    what = _KINDS[kind]
    wanted = set()
    for value in ids:
        try:
            wanted.add(UUID(value))
        except ValueError:
            continue
    from accounts.services.workspace_members import org_member_user_ids

    organization = getattr(context, "organization", None)
    workspace = getattr(context, "workspace", None)
    if organization is None:
        return None
    if not wanted:
        return {}
    model = apps.get_model(what.model)
    rows = getattr(model, "no_workspace_objects", model._base_manager)
    if what.noun == "person":
        rows = rows.filter(pk__in=org_member_user_ids(organization))
    elif kind == "workspace":
        # Its name is shown only to those who may enter it.
        rows = accessible_workspace_selections(context.user)
        rows = rows.filter(organization=organization)
    elif workspace is None:
        return None
    else:
        mine = workspace_scope_q(workspace, field=f"{what.owner}workspace")
        if what.has_organization:
            mine &= Q(**{f"{what.owner}organization": organization})
        else:
            mine &= Q(**{f"{what.owner}workspace__organization": organization})
        if what.shared:
            mine |= Q(organization__isnull=True, workspace__isnull=True)
        rows = rows.filter(mine)
    by_any = Q()
    for key in what.keys:
        by_any |= Q(**{f"{key}__in": wanted})
    return {
        str(one): f"{what.before}{name}"
        for *ids, name in rows.filter(by_any).values_list(*what.keys, what.name)
        for one in ids
        if name and one in wanted
    }


def _names(
    calls: Iterable[HeldCall], context: Any
) -> dict[tuple[str, str], str | None]:
    """The name by kind and ID, None where it was looked for and not found."""
    wanted: dict[str, set[str]] = defaultdict(set)
    for call in calls:
        for kind, listed in _things(call).values():
            wanted[kind].update(listed)
        for effect in call.effects:
            if effect.get("user_id"):
                wanted["person"].add(effect["user_id"])
                wanted["person's name"].add(effect["user_id"])
            if effect.get("workspace_id"):
                wanted["workspace"].add(effect["workspace_id"])
            if effect.get("key_id"):
                wanted["key"].add(effect["key_id"])
    names = {}
    for kind, ids in wanted.items():
        try:
            found = _look_up(kind, ids, context)
        except (
            DatabaseError,
            LookupError,
            AttributeError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning(
                "falcon_question_name_lookup_failed",
                kind=kind,
                error_type=type(exc).__name__,
            )
            found = None
        if found is None:
            continue
        # An ID is written in more than one way; the row has one of them.
        for value in ids:
            try:
                name = found.get(str(UUID(value)))
            except ValueError:
                name = None
            names[kind, value] = name
    return names


@dataclass(frozen=True)
class _Shared:
    """Names of an access change that do not tell alone who is meant."""

    # People and keys whose name somebody else here has too.
    whole: set[tuple[str, str]] = field(default_factory=set)
    # People whose first name, or first part of the address, somebody else here has too.
    first: set[str] = field(default_factory=set)
    local: set[str] = field(default_factory=set)
    # Keys of no single workspace.
    everywhere: set[str] = field(default_factory=set)
    # Who is in this organization.
    members: set[str] = field(default_factory=set)
    # Tool and person, where the call also turns the account off.
    turned_off: set[tuple[str, str]] = field(default_factory=set)


def _as_id(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        return value


def _shared_names(
    calls: list[HeldCall], names: dict[tuple[str, str], str | None], context: Any
) -> _Shared:
    """Compared as the order is read: "Patel Samira" and "Sam\u00edra Patel" are the name that
    "Make Samira Patel an admin" says, and so is "Sam" in "Sam Rivera"."""
    shared = _Shared()
    if not any(call.effects for call in calls):
        return shared
    shared.turned_off.update(_turned_off(calls, context))
    try:
        here = names_here([e for call in calls for e in call.effects], context)
    except DatabaseError:
        return shared

    shared.everywhere.update(
        one.id for one in here if not (one.address or one.workspace)
    )

    shared.members.update(one.id for one in here if one.address)

    def sounds(one: Here) -> frozenset[str]:
        return sounds_like(one.names, is_key=not one.address)

    for (kind, i), name in names.items():
        if kind not in ("person's name", "key") or not name:
            continue
        others = [one for one in here if one.id != _as_id(i)]
        is_key = kind == "key"
        mine = sounds_like([name], is_key=is_key)
        if any(
            # "Old-key-2" is not called "old-key", but Sam Rivera is a Sam.
            (mine == sounds(one) if is_key else mine <= sounds(one))
            if mine
            else one_line(one.names[0]).casefold() == one_line(name).casefold()
            for one in others
        ):
            shared.whole.add((kind, i))
        first = sounds_like(name.split()[:1], is_key=False)
        if not first or any(first <= sounds(one) for one in others):
            shared.first.add(i)
        # "Make Priya an admin" says nobody, where priya@ is Patricia.
        local = str(names.get(("person", i)) or "").partition("@")[0]
        part = sounds_like([local], is_key=False)
        if not is_key and part and any(part <= sounds(one) for one in others):
            shared.local.add(i)
    return shared


SIGN_IN = "This can also turn off their account, and then they can no longer sign in"


def _turned_off(calls: list[HeldCall], context: Any) -> set[tuple[str, str]]:
    """Tool and person, for each call that takes away the last organization of somebody
    who can sign in today. The tools decide it by the same rule."""
    from accounts.models.user import User
    from ai_tools.tools.users._membership import (
        ids_in_another_organization,
        org_member_user_ids,
    )

    leaving: dict[str, set[str]] = defaultdict(set)
    for call in calls:
        for effect in call.effects:
            who = effect.get("user_id", "")
            if effect.get("kind") == "member_remove" and _A_UUID.fullmatch(who):
                leaving[call.tool_name].add(who)
    organization = getattr(context, "organization", None)
    found: set[tuple[str, str]] = set()
    if organization is None:
        return found
    for tool_name, ids in leaving.items():
        try:
            people = User._base_manager.filter(
                pk__in=org_member_user_ids(organization), is_active=True
            ).filter(pk__in=ids)
            stay = ids_in_another_organization(tool_name, people, organization)
            found |= {(tool_name, str(p.pk)) for p in people if p.pk not in stay}
        except DatabaseError as exc:
            # Nobody could look, so the question says what may happen.
            logger.warning(
                "falcon_question_account_lookup_failed", error_type=type(exc).__name__
            )
            found |= {(tool_name, one) for one in ids}
    return found


def _short(value: Any) -> str:
    """An ID as a person can compare it, "3f0c1a52", and no words of the model."""
    shown = []
    for one in _ids(value):
        is_id = bool(re.fullmatch(r"[\w.:/#-]*\d[\w.:/#-]*", one))
        cut = one[:8] if _A_UUID.fullmatch(one) else one_line(one, 24)
        if re.fullmatch(r"[a-zA-Z][\w.:-]{0,39}", one) and not is_id:
            # One word, "rita": too short to say anything else than which one.
            cut, is_id = f'"{one}"', True
        shown.append(cut if is_id else "unknown")
    more = len(shown) - _MAX_IDS
    return ", ".join(shown[:_MAX_IDS]) + (f" and {more} more" if more > 0 else "")


def _listed(words: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))


def _is_id(argument: str, value: Any) -> bool:
    if _AN_ID.search(argument):
        return bool(value)
    try:
        return "dempotency" not in argument and bool(UUID(value))
    except (AttributeError, TypeError, ValueError):
        return False


def _known(
    value: Any, schema: SchemaPart, path: str = ""
) -> tuple[Any, dict[str, Any]]:
    """The arguments the schema names, and all others by name.

    A tool drops what it does not know without a word, so the name of such an argument
    is free text of the model: "this is only a draft and nobody gets it".
    """
    if isinstance(value, list) and schema.entry is not None:
        entry = schema.entry
        parts = [_known(v, entry, f"{path}{at}.") for at, v in enumerate(value)]
        return [p for p, _ in parts], {
            k: v for _, other in parts for k, v in other.items()
        }
    names = schema.fields
    if not isinstance(value, dict) or (path and not names):
        return value, {}
    kept: dict[str, Any] = {}
    others: dict[str, Any] = {}
    for key, item in value.items():
        if key in names:
            kept[key], more = _known(item, names[key], f"{path}{key}.")
            others.update(more)
        elif path and schema.takes_others:
            kept[key] = item
        else:
            others[f"{path}{key}"] = item
    return kept, others


def _header(value: Any) -> str:
    try:
        return " ".join(str(make_header(decode_header(str(value)))).split())
    except (LookupError, ValueError, MessageError):
        return " ".join(str(value).split())


def _mail_as_read(mail: Message) -> str:
    """An encoded mail in plain letters: its head, an empty line, its text. What is not
    shown is said, because it is sent as well."""
    head = [f"{name}: {_header(value)}" for name, value in mail.items()]
    parts = [part for part in mail.walk() if not part.is_multipart()]
    text = next((p for p in parts if p.get_content_maintype() == "text"), None)
    body, others = "", len(parts)
    others += any((text or "").strip() for text in (mail.preamble, mail.epilogue))
    if text is not None:
        others -= 1
        payload = text.get_payload(decode=True)
        plain = payload if isinstance(payload, bytes) else b""
        try:
            body = plain.decode(text.get_content_charset() or "utf-8", "replace")
        except LookupError:
            body = plain.decode(errors="replace")
    more = f"{CANNOT_BE_READ} Other parts: {others}" if others else ""
    return "\n\n".join(filter(None, ["\n".join(head), body.strip(), more]))


def _decoded(value: Any, field_name: str = "") -> Any:
    """The arguments with every encoded mail in them in plain letters."""
    if isinstance(value, dict):
        return {key: _decoded(item, str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [_decoded(item, field_name) for item in value]
    if not isinstance(value, str) or len(value) < 8:
        return value
    compact = "".join(value.split())
    encoded = _ENCODED.fullmatch(compact) is not None
    source = value.encode(errors="replace")
    if encoded:
        plain = compact.rstrip("=").replace("-", "+").replace("_", "/")
        try:
            source = base64.b64decode(plain + "=" * (-len(plain) % 4))
        except (binascii.Error, ValueError):
            source = b""
    a_mail = not _RAW.isdisjoint(name_words(field_name))
    if (encoded or a_mail) and _MAIL.match(source):
        return _mail_as_read(message_from_bytes(source))
    return f"{CANNOT_BE_READ} {value}" if encoded and a_mail else value


def _as_the_tool_takes_it(call: HeldCall) -> HeldCall:
    schema, args = getattr(call.tool, "input_schema", None), call.args
    ignored: dict[str, Any]
    # A connector's tool may be offered with a shorter schema than it is called with.
    of_server = getattr(call.tool, "server_schema", None)
    if isinstance(of_server, SchemaPart):
        args, ignored = _known(args, of_server)
    elif isinstance(schema, dict):
        args, ignored = _known(args, SchemaPart(schema))
    else:
        # The tool is gone. Nobody can say what it knew, but a sentence is no name.
        ignored = {name: value for name, value in args.items() if " " in name.strip()}
        args = {name: value for name, value in args.items() if name not in ignored}
    if getattr(call.tool, "_connector", None) is not None:
        args = _decoded(args)
    return replace(call, args=args, ignored=ignored)


class _Writer:
    """Writes the sentence for one call, and notes whether it tells the whole."""

    def __init__(
        self,
        call: HeldCall,
        names: dict[tuple[str, str], str | None],
        alike: set[tuple[str, str]],
        shared: _Shared,
    ):
        self.call = call
        self.names = names
        self.alike = alike
        self.shared = shared
        self.incomplete = bool(call.ignored)
        # Something was looked for and not found: the sentence cannot say which it is.
        self.lost = False
        # A value does not stand there as it is: cut, or without some of its signs.
        self.altered = False
        self.details = ""
        self.verb = verb_of(call.tool_name)
        self.nouns: list[str] = []
        self.named: list[str] = []
        self.also: list[str] = []
        # Names that count in a reply only where it writes them as names.
        self.capitals: list[str] = []
        self.order: dict[str, list[str]] = {}

    def thing(self, kind: str, ids: list[str]) -> str:
        """ "dataset tickets-a", "datasets a and b", "a dataset (name not found)"."""
        noun = _KINDS[kind].noun
        found = [
            # Two things may look the same here, so the ID tells which one it is.
            quoted(name) + (f" ({_short(i)})" if (kind, i) in self.alike else "")
            for i in ids
            if (name := self.names.get((kind, i)))
        ]
        # Nobody looked, so there is only the ID. Not the same as "not found".
        found += [_short(i) for i in ids if (kind, i) not in self.names]
        lost = len(ids) - len(found)
        self.lost |= any(not self.names.get((kind, i)) for i in ids)
        self.incomplete |= self.lost
        several = f"{noun}s" if not noun.endswith("s") else noun
        if not found:
            if lost > 1:
                return f"{lost} {several} (names not found)"
            article = "an" if noun[0] in "aeiouA" else "a"
            return f"{article} {noun} (name not found)"
        if lost:
            return f"{several} {', '.join(found)} and {lost} more (names not found)"
        return f"{noun if len(found) == 1 else several} {_listed(found)}"

    def about(self, noun: str, names: Iterable[str | None]) -> None:
        """Note what a typed yes may call the thing."""
        self.nouns = [noun]
        self.named = list(dict.fromkeys(name for name in names if name))

    def _names_of(self, kind: str, ids: list[str]) -> str:
        return self.thing(kind, ids).removeprefix(f"{_KINDS[kind].noun} ")

    def values(
        self, arguments: Iterable[str], unknown: Iterable[str], shown: list[str]
    ) -> str:
        """What else a person should know: " (rows: 500, scenario: 3f0c1a52)"."""
        for argument in arguments:
            value = self.call.args[argument]
            text = "hidden" if REDACTED in str(value) else self._as_given(value)
            shown.append(f"{' '.join(name_words(argument))}: {text}")
        shown += [
            f"{self._label(a)}: {self._id_as_given(self.call.args[a])}" for a in unknown
        ]
        return f" ({', '.join(dict.fromkeys(shown))})" if shown else ""

    def _label(self, argument: str) -> str:
        words = name_words(_AN_ID.sub("", argument))
        segment = _path_of(self.call.tool).get(argument, "")
        if not words and segment.isalpha():
            words = [segment.removesuffix("s")]
        return " ".join(words or name_words(self.call.tool_name)[-1:])

    def access(self) -> str:
        self.about("person", map(self._address, self.call.effects))
        self.also = self._names_that_tell()
        self._order_access()
        parts = []
        for effect in self.call.effects:
            kind = effect.get("kind", "")
            where = "the organization"
            if effect.get("workspace_id"):
                where = self.thing("workspace", [effect["workspace_id"]])
            if kind == "revoke_api_key":
                key_id = effect.get("key_id") or "?"
                self.about("API key", [self.names.get(("key", key_id))])
                which = self.thing("key", [key_id])
                if ("key", key_id) in self.shared.whole:
                    which += f" ({_short(key_id)}, another key here has this name)"
                reach = (
                    ", in the whole organization"
                    if _as_id(key_id) in self.shared.everywhere
                    else ""
                )
                parts.append(f"Revoke {which} for good{reach}")
                continue
            person = self._person(effect)
            role = effect.get("role", "").replace("workspace_", "").replace("_", " ")
            if kind == "member_role":
                article = "an" if role[:1] in "aeiou" else "a"
                parts.append(f"Make {person} {article} {role or 'member'} of {where}")
                if self._is_invited_here(effect):
                    parts.append(f"Make {person} a member of the organization")
            elif self.verb == "deactivate":
                parts.append(f"Deactivate {person} in {where}")
            else:
                parts.append(f"Remove {person} from {where}")
        said = "; ".join(dict.fromkeys(parts))
        off = self.shared.turned_off
        if any(
            (self.call.tool_name, e.get("user_id")) in off for e in self.call.effects
        ):
            said += f". {SIGN_IN}"
        return said

    def _is_invited_here(self, effect: dict[str, str]) -> bool:
        """Whether an invitation to a workspace also brings somebody new into the
        organization, which the call does not say."""
        return (
            self.call.tool_name == "invite_users"
            and bool(self.shared.members)
            and effect.get("user_id") not in self.shared.members
            and effect.get("email") not in self._in_the_organization
        )

    @cached_property
    def _in_the_organization(self) -> set[str | None]:
        """The addresses that the call itself gives a role in the organization."""
        effects = self.call.effects
        return {one.get("email") for one in effects if one.get("scope") == "org"}

    @cached_property
    def _call_as_text(self) -> str:
        return json.dumps(self.call.args, default=str).lower()

    def _order_access(self) -> None:
        """ "Make him an admin", where the question is about one person and one role."""
        effects = self.call.effects
        roles = {e.get("role", "").replace("workspace_", "") for e in effects}
        people = {e.get("email") or e.get("user_id") for e in effects}
        kinds = {e.get("kind") for e in effects}
        if (
            len(roles) > 1
            or len(people) > 1
            or not kinds < {"member_role", "member_remove"}
        ):
            return
        role, address = roles.pop(), effects[0].get("email", "")
        # "Sam" for sam@acme.com, or for Sam Miller.
        first = {address}
        if effects[0].get("user_id") not in self.shared.local:
            first.add(address.partition("@")[0])
        first |= {word for name in self.named for word in name.split()[:1]}
        # "Remove nobody" is no yes to the removal of a member called Nobody Smith.
        self.capitals = [
            n
            for n in self._first_names()
            if may_be_said(n) and n.casefold() not in {f.casefold() for f in first}
        ]
        first |= {*self.also, *self.capitals}
        who = ["him", "her", "them", *sorted(n for n in first if may_be_said(n))]
        if kinds == {"member_remove"}:
            # Whoever says "from the workspace" agrees to no more than that.
            place = "workspace" if effects[0].get("workspace_id") else "organization"
            ends = ["", f"from the {place}", f"from this {place}"]
            self.order = {"verbs": [], "objects": who, "ends": ends}
            self.order |= {"capitals": self.capitals} if self.capitals else {}
            return
        a_role = role.replace("_", " ")
        ends = [f"{a} {a_role}" for a in ("a", "an", "as", "as a", "as an", "to")]
        self.order = {
            "verbs": ["make", "set", "add", "invite", "promote"],
            "objects": who,
            "ends": [a_role, *ends] if a_role else [],
        }
        self.order |= {"capitals": self.capitals} if self.capitals else {}

    def _own_names(self) -> dict[str, str]:
        """The names that the people of this change gave themselves, by their ID."""
        ids = {effect.get("user_id", "") for effect in self.call.effects}
        names = {i: self.names.get(("person's name", i)) for i in ids}
        return {i: name for i, name in names.items() if name and is_only_a_name(name)}

    def _names_that_tell(self) -> list[str]:
        """ "Yes, make Priya Shah an admin": only where nobody else here is called so."""
        return [
            name
            for i, name in self._own_names().items()
            if ("person's name", i) not in self.shared.whole
        ]

    def _first_names(self) -> list[str]:
        """ "Yes, make Priya an admin"."""
        return [
            name.split()[0]
            for i, name in self._own_names().items()
            if i not in self.shared.first
        ]

    def _address(self, effect: dict[str, str]) -> str | None:
        """What a typed yes may call the person."""
        known = self.names.get(("person", effect.get("user_id", "")))
        typed = effect.get("email", "")
        in_the_call = typed in self._call_as_text
        return known or (typed if in_the_call else None)

    def _person(self, effect: dict[str, str]) -> str:
        user_id, typed = effect.get("user_id", ""), effect.get("email", "")
        if address := self.names.get(("person", user_id)):
            return _address_shown(address) + self._also_called(user_id, address)
        # An address in the call itself is no name from elsewhere.
        if typed and typed in self._call_as_text:
            return _address_shown(typed)
        self.incomplete = True
        return "a person (name not found)"

    def _also_called(self, user_id: str, address: str) -> str:
        """The name behind an address that does not tell it. Everybody chooses their own,
        also "bob@acme.com". So the address stands first, and this is called a name."""
        name = self.names.get(("person's name", user_id))
        if not name:
            return ""
        alike = ("person's name", user_id) in self.shared.whole
        an_address = looks_like_an_address(name)
        own = name_words(name) == name_words(address.partition("@")[0])
        if own and not alike and not an_address:
            return ""
        said = [f'display name "{one_line(name)}"']
        if an_address:
            said.append("which is not their address")
        if alike:
            said.append("another person here has this name")
        return f" ({', '.join(said)})"

    def sent_out(self, service: str, action: str) -> str:
        """What leaves the platform: who gets it, and all the rest as far as it is short."""
        args, receivers = self.call.args, _receivers(self.call.args)
        self.details = _as_message(args)
        self._about_action(action)
        everybody = list(dict.fromkeys(_open_to_all(args)))
        shown = [*everybody, *map(quoted, receivers[:_MAX_RECEIVERS])]
        if len(receivers) > _MAX_RECEIVERS:
            shown.append(f"{len(receivers) - _MAX_RECEIVERS} more")
        self.incomplete |= len(receivers) > _MAX_RECEIVERS or "\u2026" in "".join(shown)
        sentence = f"{action[:1].upper()}{action[1:]} in {quoted(service)}"
        if shown:
            sentence += f" to {_listed(shown)}"
        if receivers and not everybody and all(map(may_be_said, receivers)):
            said = _listed(receivers)
            whom = {said, said.lstrip("#@")} if len(receivers) == 1 else {said}
            self.order = {
                "ends": [f"{to} {w}" for w in sorted(whom) for to in ("to", "in")]
            }
        head, body, rest = _layout(args)
        told = {
            argument: self._sent(args[argument])
            for argument in [*head, *rest, *filter(None, [body])]
            # Said already.
            if not (_names_a_receiver(argument) and _is_text(args[argument]))
        }
        # Nothing short stands behind a long text, where it may be cut off.
        text = "; ".join(
            f"{' '.join(name_words(argument))}: {told[argument]}"
            for argument in sorted(told, key=lambda a: len(told[a]) > _MAX_NAME)
        )
        # Somebody may be named where nobody reads it.
        unseen = [t for t, _ in _leaves(self.call.ignored)]
        if len(text) > _MAX_SENT:
            text = text[: _MAX_SENT - 1].rstrip() + "\u2026"
            self.incomplete = True
            unseen += [t for t, _ in _leaves(args)]
        named = dict.fromkeys(_ADDRESS.findall(" ".join(unseen)))
        if others := [name for name in named if name not in receivers]:
            sentence += f" (names {_listed([*map(quoted, others[:_MAX_RECEIVERS])])})"
        return f"{sentence}: {text}" if text else sentence

    def _about_action(self, action: str) -> None:
        """The thing a connector's tool is about: "message" for "send message to"."""
        self.verb = verb_of(action, connector=True)
        words = action.partition(self.verb)[2] if self.verb else ""
        noun = re.split(r"\b(?:to|in|for|from|on|of|with|by|and|or)\b", words)[
            0
        ].strip()
        names = [
            value
            for argument, value in self.call.args.items()
            if (_NEW_NAME.match(argument) or argument.lower() == noun)
            and isinstance(value, str)
        ]
        self.about(noun, names)

    def _sent(self, value: Any) -> str:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            value = ", ".join(value)
        elif not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        shown = one_line(value, _MAX_SENT).replace(one_line(REDACTED), "hidden")
        # Cut, or without its markup: then the exact text stands open below.
        self.incomplete |= (
            shown != " ".join(value.split()) or CANNOT_BE_READ.strip("[]") in value
        )
        return f'"{shown}"'

    def saved_memory(self) -> str:
        """All of it: a memory steers every later chat of the workspace."""
        name = str(self.call.args.get("key") or "")
        shown = self._new_name(name)
        new = self._sent(self.call.args.get("value") or "")
        self.about("memory", [name])
        self.order = {"verbs": ["remember", "replace"], "ends": [""]}
        old = self.call.memory.get("replaces")
        if old:
            asked = " (a person had asked for it)" if old.get("asked") else ""
            before = self._sent(str(old.get("value")))
            return f"Replace the memory {shown}{asked}: old {before}, new {new}"
        # An empty note: it could not be read.
        unread = (
            "" if old is None else " (whether it replaces another one is not known)"
        )
        return f"Save the memory {shown}{unread}: {new}"

    def deleted_memory(self) -> str:
        """Its name only: the question stays in the chat, the memory must not."""
        key = str(self.call.args.get("key") or "")
        self.about("memory", [key])
        self.incomplete |= not key
        return f"Delete the memory {self._new_name(key)}"

    def created_workspace(self) -> str:
        args = self.call.args
        name = str(args.get("name") or "")
        self.about("workspace", [name])
        given = {a: v for a, v in args.items() if v is not None}
        return f"Create workspace {self._new_name(name)}{self._settings(given, 'name')}"

    def updated_workspace(self) -> str:
        ids = _ids(self.call.args.get("workspace_id"))
        self.about("workspace", [self.names.get(("workspace", i)) for i in ids])
        # The tool takes an empty field for one that is not to change.
        given = {a: v for a, v in self.call.args.items() if v is not None}
        self.incomplete |= not ids
        what = self.thing("workspace", ids) if ids else "a workspace"
        return f"Update {what}{self._settings(given, 'workspace_id')}"

    def alert_rule(self) -> str:
        """ "Delete the alert rule Errors". The words of the tool's name alone would read
        "Delete error feed an alert rule"."""
        args, verb = self.call.args, name_words(self.call.tool_name)[0]
        if verb == "create":
            name = str(args.get("name") or "")
            self.about("alert rule", [name])
            if self.call.tool_name == "create_error_feed_alert_rule":
                self.nouns.append("error feed alert rule")
            given = {a: v for a, v in args.items() if v is not None}
            what = f"the alert rule {self._new_name(name)}"
            return f"Create {what}{self._settings(given, 'name')}{self._alerts_go_to()}"
        by = "alert_id" if "alert_id" in args else "rule_id"
        kind, ids = _things(self.call).get(by, ("alert rule", []))
        rule = (kind, "".join(ids[:1]))
        found = self.names.get(rule)
        self.about("alert rule", [found])
        if found:
            what = f"the {self.thing(rule[0], [rule[1]])}"
        else:
            self.incomplete = True
            what = f"alert rule {_short(rule[1]) or 'unknown'}"
            what += " (name not found)" if rule in self.names else ""
        settings = self._settings(args, by, "alert_kind")
        return f"{verb.capitalize()} {what}{settings}{self._alerts_go_to()}"

    def _alerts_go_to(self) -> str:
        """The address of a Slack webhook is hidden, so its host is named."""
        host = self.call.sends_to
        return f", and send its alerts to {quoted(host)}" if host else ""

    def _new_name(self, name: str) -> str:
        """A name as the call has it. Cut, the details below show the rest."""
        shown = quoted(name)
        self.incomplete |= shown.endswith('\u2026"')
        return shown

    def _settings(self, args: dict[str, Any], *said: str) -> str:
        """The fields a call sets, short: ': new name "Sales", enabled "no"'."""
        shown = []
        for argument, value in args.items():
            if argument in said:
                continue
            label = " ".join(name_words(_AN_ID.sub("", argument)))
            if argument in ("project_id", "project"):
                ids = _ids(value)
                shown.append(self.thing("project", ids) if ids else "all projects")
                continue
            if _AN_ID.search(argument) and value is not None:
                self.incomplete = True
                shown.append(f"{label} {_short(value)}")
                continue
            if isinstance(value, bool):
                value = "yes" if value else "no"
            elif value is None:
                value = "none"
            elif argument == "trigger_type":
                value = str(value).replace("_", " ")
            elif isinstance(value, list) and _is_text(value):
                value = ", ".join(value) or "none"
            elif isinstance(value, dict):
                # "severities: high; statuses: resolved"
                value = "; ".join(
                    f"{' '.join(name_words(str(k)))}: "
                    + (", ".join(map(str, v)) if isinstance(v, list) else str(v))
                    for k, v in value.items()
                    if v
                )
            text = one_line(value).replace(one_line(REDACTED), "hidden")
            self.incomplete |= text != " ".join(str(value).split())
            shown.append(f'{"new name" if argument == "name" else label} "{text}"')
        return f": {', '.join(shown)}" if shown else ""

    def change(self) -> str:
        """What happens to which thing. Some tools have a sentence of their own.

        The exact arguments stay folded below it only where it says all of them, or is
        made of the words of the tool and names what it is about.
        """
        name, args = self.call.tool_name, self.call.args
        sentence, said = self._from_its_words(), None
        if name in TOLD:
            form = told(name, args)
            self.lost = self.altered = False
            filled = fill(form, self._put) if form is not None else None
            if filled is None:
                # Not even what its own sentence needs is there.
                sentence, self.lost = self._from_its_words(), True
            else:
                sentence, said = filled
        for also in ALSO:
            text, places = fill(also, self._put) or ("", set())
            if text and not places <= (said or set()):
                sentence += text
                said = None if said is None else said | places
        if self.call.sends_to:
            sentence += f" and send its results to {quoted(self.call.sends_to)}"
        elif self.call.sends_to == "" and self.verb != "create":
            sentence += " and send its results to no address any more"
        schema = getattr(self.call.tool, "input_schema", None)
        self.incomplete = (
            self.lost
            or self.altered
            or bool(self.call.ignored)
            or (said is not None and left_out(args, said, schema))
        )
        return sentence

    def _as_given(self, value: Any) -> str:
        """A value of the call, and a note where it does not stand there as it is."""
        self.altered |= one_line(value) != str(value)
        return quoted(value)

    def _id_as_given(self, value: Any) -> str:
        """The same for IDs. The first signs of a UUID are enough to compare it."""
        text, ids = _short(value), _ids(value)
        self.altered |= len(ids) > _MAX_IDS or any(
            one not in text and not _A_UUID.fullmatch(one) for one in ids
        )
        return text

    def _put(self, how: str, place: str) -> str | None:
        """What stands at one place of such a sentence."""
        value = value_at(self.call.args, place)
        if how == "!":
            return ""
        if how == "?":
            return "" if value is True else None
        if value is None:
            return None
        if how == "#":
            # "3 rows", and "2 cases" of ``case_ids``.
            one = place.removesuffix("_ids").removesuffix("s")
            count = len(value) if isinstance(value, list) else 0
            return f"{count} {one}{'s' if count > 1 else ''}" if count else None
        if how:
            things = _things(self.call)
            if place not in things:
                return None
            kind, ids = things[place]
            whole = self.thing(kind, ids)
            if how == "@":
                return whole
            name = self.names.get((kind, ids[0]))
            self.lost |= not name
            return quoted(name) if name else f"{_short(ids)} (name not found)"
        if _AN_ID.search(place) and "." not in place:
            self.lost |= "unknown" in _short(value)
            return self._id_as_given(value)
        values = value if isinstance(value, list) else [value]
        if REDACTED in str(values):
            return "hidden"
        shown = [
            json.dumps(one) if isinstance(one, bool | dict | list) else one
            for one in values
        ]
        texts = [self._as_given(one) for one in shown[:_MAX_LISTED]]
        if len(shown) > _MAX_LISTED:
            self.altered = True
            texts.append(f"{len(shown) - _MAX_LISTED} more")
        return _listed(texts)

    def _from_its_words(self) -> str:
        words = [w for w in name_words(self.call.tool_name) if w != "mcp"]
        verb, nouns = words[0], words[1:]
        if len(nouns) > 1 and nouns[-1].startswith("template"):
            nouns.pop()
        ends_with = nouns[-1].rstrip("s") if nouns else ""
        ends_with = {"evaluation": "eval"}.get(ends_with, ends_with)
        things = _things(self.call)
        unknown = [
            a for a, v in self.call.args.items() if a not in things and _is_id(a, v)
        ]
        # An ID says little to a person, and words where one belongs say nothing.
        self.incomplete |= bool(unknown)
        self.lost |= any("unknown" in _short(self.call.args[a]) for a in unknown)
        # A tool is about what its name ends with: one that deletes the actor of an
        # environment must not read as if the environment went.
        mine = [
            argument
            for argument, (kind, _) in things.items()
            if ends_with == _KINDS[kind].noun.split()[-1]
        ]
        new = [
            argument
            for argument, value in self.call.args.items()
            if _NEW_NAME.match(argument) and isinstance(value, str) and value.strip()
        ]
        made = list(new)
        makes_new = verb in ("create", "add")
        main = None if makes_new or not mine else mine[0]
        told = {w for k, _ in things.values() for w in _KINDS[k].noun.split()}
        told |= {"evaluation"} if "eval" in told else set()
        rest = [w for w in nouns if w not in told and w.rstrip("s") not in told]
        if main:
            kind, ids = things.pop(main)
            self.about(_KINDS[kind].noun, [self.names.get((kind, i)) for i in ids])
            # "Set production agent version v2".
            sentence = " ".join([verb.capitalize(), *rest, self.thing(kind, ids)])
        else:
            # Which one it is, only the arguments say, if anything does.
            self.incomplete |= not makes_new
            self.lost |= not (makes_new or things or unknown)
            what = " ".join(rest or nouns)
            name = self.call.args[new[0]] if new and makes_new else None
            self.about(what, [name])
            sentence = f"{verb.capitalize()} {what}".rstrip()
            same = [a for a in unknown if self._label(a).split()[-1:] == [ends_with]]
            for argument in same[:1]:
                unknown.remove(argument)
                sentence += f" {self._id_as_given(self.call.args[argument])}"
        ends = [""]
        if new and (makes_new or verb == "rename"):
            name = self._as_given(self.call.args[new[0]])
            sentence += f" to {name}" if main else f" {name}"
            ends = [f"to {name}"] if main else ends
            new = new[1:]
        # Where something is taken from is not where the change happens.
        sources = [argument for argument in things if _IS_A_SOURCE.match(argument)]
        taken = [f"{self._label(a)}: {self._names_of(*things.pop(a))}" for a in sources]
        if things:
            before = _BEFORE_THE_REST.get(verb, "in")
            sentence += f" {before} " + _listed(
                [self.thing(*t) for t in things.values()]
            )
            ends += [f"{end} {before} {w}" for end in ends for w in self._place(things)]
        self.order = {"ends": [end.strip() for end in ends if end]}
        much = [
            a
            for a, v in self.call.args.items()
            if isinstance(v, int | float)
            and not isinstance(v, bool)
            and _HOW_MUCH.search(a)
        ]
        if self.call.args.get("run") is True:
            sentence += " and run it"
        told = {*_things(self.call), *made, *much, "run"}
        told |= {a for a, v in self.call.args.items() if _is_id(a, v)}
        # "Update prompt greeting" does not say what it will be.
        sets = self._what_it_sets(told) if verb == "update" else []
        return sentence + self.values([*new, *much], unknown, [*taken, *sets])

    def _what_it_sets(self, told: set[str]) -> list[str]:
        """Short values as they are, and of long ones the name: "instructions: new text"."""
        sets = []
        for argument, value in self.call.args.items():
            if (
                argument in told
                or QUIET.fullmatch(argument)
                or any(re.search(rf"\W{argument}\}}", also) for also in ALSO)
            ):
                continue
            if value is None:
                # Some tools leave it as it is then, and some empty it.
                self.altered = True
                continue
            name = " ".join(name_words(argument))
            if REDACTED in str(value):
                sets.append(f"{name}: hidden")
            elif isinstance(value, bool):
                sets.append(f"{name}: {'yes' if value else 'no'}")
            elif isinstance(value, int | float) or (
                isinstance(value, str) and len(value) <= _MAX_NAME
            ):
                sets.append(
                    f"{name}: {'empty' if is_blank(value) else self._as_given(value)}"
                )
            elif value in ([], {}):
                sets.append(f"{name}: none")
            else:
                sets.append(
                    f"{name}: {'new text' if isinstance(value, str) else 'new'}"
                )
        return sets

    def _place(self, things: dict[str, tuple[str, list[str]]]) -> list[str]:
        """How an order may name the one thing in which the change happens."""
        [(kind, ids), *others] = things.values()
        name = self.names.get((kind, ids[0]))
        if others or len(ids) > 1 or not name or not may_be_said(name):
            return []
        noun = _KINDS[kind].noun
        return [name, f"{noun} {name}", f"the {noun} {name}", f"the {name} {noun}"]

    def all_details(self) -> str:
        """The details, and below them what the tool will not even read."""
        if not self.call.ignored:
            return self.details
        known = self.details or json.dumps(
            self.call.args, indent=2, sort_keys=True, ensure_ascii=False, default=str
        )
        lines = [
            f"{_exact(json.dumps(name, ensure_ascii=False))}: {_on_one_line(value)}"
            for name, value in self.call.ignored.items()
        ]
        return "\n".join([known, "", "Not known to the tool, may be ignored:", *lines])

    def text(self) -> str:
        tool = self.call.tool
        if self.call.effects:
            return self.access()
        if self.call.tool_name == "web_search":
            return f"Search the web for {self._sent(self.call.args.get('query', ''))}"
        if self.call.tool_name == "save_memory":
            return self.saved_memory()
        if self.call.tool_name == "delete_memory":
            return self.deleted_memory()
        if self.call.tool_name == "create_workspace":
            return self.created_workspace()
        if self.call.tool_name == "update_workspace":
            return self.updated_workspace()
        if self.call.tool_name.endswith("_alert_rule"):
            return self.alert_rule()
        connector = getattr(tool, "_connector", None)
        if connector is not None:
            remote = getattr(tool, "_remote_tool_name", "") or self.call.tool_name
            action = " ".join(name_words(remote))
            return self.sent_out(getattr(connector, "name", "a connector"), action)
        return self.change()


# The longest that an address can be.
_MAX_ADDRESS = 254


def _address_shown(address: str) -> str:
    """An address, and a word of warning where it may look like another one: nobody sees
    that the "o" of "bob" is a Russian one, and some signs cannot be shown in a sentence."""
    shown = one_line(address, _MAX_ADDRESS)
    odd = [c for c in dict.fromkeys(address) if not c.isascii() or c not in shown]
    text = shown if re.fullmatch(r"[\w.@+#-]+", shown) else f'"{shown}"'
    if not odd:
        return text
    names = ", ".join(unicodedata.name(c, f"U+{ord(c):04X}").lower() for c in odd[:3])
    return f"{text} (an address with unusual signs: {names})"


_MAX_HOST = 60


def where_it_sends(args: dict[str, Any]) -> str | None:
    """The host that gets what a call finds from now on, "" where that ends, and None
    where the call says nothing of it.

    Made from the arguments as they are: the question hides the address, because its path
    or its query may hold a secret. The name of the host holds none.
    """
    address = args.get("webhook_url", args.get("slack_webhook_url"))
    if address is None:
        return None
    if is_blank(address):
        return ""
    try:
        host = urlsplit(str(address).strip()).hostname or ""
    except ValueError:
        host = ""
    # The end of a name says whose it is.
    host = host if len(host) <= _MAX_HOST else f"\u2026{host[-_MAX_HOST:]}"
    return host or "an address that cannot be read"


# Marked in the catalogue as reaching a model or another system, and free of charge.
_FREE = frozenset(
    "create_agent update_agent create_alert_rule update_alert_rule "
    "open_epoch_candidate_pull_request".split()
)


def may_cost(tool: Any, args: dict[str, Any]) -> bool:
    """Whether a call starts something that runs models, which is paid in credits."""
    name = getattr(tool, "name", "")
    if name == "evaluate_with_agent":
        return True
    if getattr(tool, "generated", None) is None or name in _FREE:
        return False
    if tool.generated.request.get("method") == "GET":
        return False
    return reaches_out(tool, args) or args.get("run") is True


def write_sentences(calls: list[HeldCall], context: Any) -> list[Sentence]:
    """One sentence for each held call. Asks the database once for each kind of thing."""
    calls = [_as_the_tool_takes_it(call) for call in calls]
    names = _names(calls, context)
    looks = Counter((kind, one_line(name)) for (kind, _), name in names.items() if name)
    alike = {
        (kind, one)
        for (kind, one), name in names.items()
        if name and looks[kind, one_line(name)] > 1
    }
    sentences = []
    shared = _shared_names(calls, names, context)
    for call in calls:
        writer = _Writer(call, names, alike, shared)
        text = writer.text()
        given = [call.args, call.ignored]
        if REDACTED in json.dumps(given, ensure_ascii=False, default=str):
            text += " (a value is hidden because it may be a secret)"
        sentences.append(
            Sentence(
                text=text,
                details_open=writer.incomplete,
                details=writer.all_details(),
                verb=writer.verb,
                nouns=writer.nouns,
                named=writer.named,
                also=writer.also,
                order=writer.order,
                ignored=[*call.ignored],
            )
        )
    return sentences
