"""What is found out about a held call before a person is asked about it.

A yes to a call that cannot succeed is wasted: the tool refuses it, the model corrects it,
and the same wish is asked about again. So the checks that the tool makes before it does
anything are made first, and the model reads at once what is wrong.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import structlog
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError

from ai_tools.base import ToolContext, ToolResult
from ee.falcon_ai.question_text import (
    KIND_NOUNS,
    names_a_thing,
    names_something_new,
)
from ee.falcon_ai.tool_scope import authenticated_tool_scope
from ee.falcon_ai.yes_words import both_ends, name_words, verb_of
from mcp_server.usage_helpers import redact_params

logger = structlog.get_logger(__name__)

_MAX_NAMED = 50
# These make one thing more each time. A second call with another content is no correction
# of the first one: both may be wanted.
_MAKES_MORE = ("add", "create", "submit", "send", "invite", "run", "launch", "start")


def writes_nothing(tool: Any, args: Any) -> bool:
    """A dry run of a tool of our own: it makes every check and changes nothing."""
    schema = getattr(getattr(tool, "generated", None), "input_schema", None)
    if not isinstance(schema, dict) or not isinstance(args, dict):
        return False
    known = (schema.get("properties") or {}).get("dry_run") or {}
    return known.get("type") == "boolean" and args.get("dry_run") is True


def why_not_to_ask(
    tool: Any, args: dict[str, Any], context: ToolContext
) -> ToolResult | None:
    """Why this call cannot succeed, or None. Nothing is changed by looking.

    When the look itself fails the person is asked, as if nobody had looked.
    """
    try:
        with authenticated_tool_scope(context):
            refusal: ToolResult | None = tool.refusal_before_run(args, context)
            shown = redact_params(args)
            if refusal is not None and shown != args:
                # It may repeat the values of the call, and a held call shows no secret.
                refusal = tool.refusal_before_run(shown, context) or ToolResult.error(
                    "Invalid parameters", error_code="VALIDATION_ERROR"
                )
            return refusal or _unknown_scenarios(tool, args, context)
    except Exception as exc:  # noqa: BLE001 - only a look ahead, the call checks again
        logger.warning(
            "falcon_look_ahead_failed",
            tool=getattr(tool, "name", ""),
            error_type=type(exc).__name__,
        )
        return None


def _unknown_scenarios(
    tool: Any, args: dict[str, Any], context: ToolContext
) -> ToolResult | None:
    """A run names its scenarios by their keys. The API refuses any other word, and only
    after the yes."""
    from simulate.models import HostedHarnessJob, HostedHarnessScenario

    if getattr(tool, "name", "") != "run_environment" or context.workspace is None:
        return None
    wanted = [
        str(key)
        for name in ("scenario_ids", "exclude_scenario_ids")
        for key in args.get(name) or []
    ]
    if not wanted:
        return None
    try:
        environment = HostedHarnessJob.no_workspace_objects.get(
            pk=args["id"],
            organization=context.organization,
            workspace=context.workspace,
        )
        known = list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, archived_at__isnull=True
            )
            .order_by("number")
            .values_list("scenario_key", flat=True)
        )
    except (ObjectDoesNotExist, DatabaseError, ValueError):
        return None
    unknown = [key for key in dict.fromkeys(wanted) if key not in known]
    if not known or not unknown:
        return None
    more = f" and {len(known) - _MAX_NAMED} more" if len(known) > _MAX_NAMED else ""
    return ToolResult.error(
        f"Not in this environment: {', '.join(unknown[:_MAX_NAMED])}. Its scenarios are: "
        f"{', '.join(known[:_MAX_NAMED])}{more}",
        error_code="VALIDATION_ERROR",
    )


# Words for taking something away, as people write them.
# What "clear", "clean" and "stop" need behind them: "a clear answer" and "the last stop"
# take nothing away.
_GOES = (
    r"(?:(?:p?ed|p?ing)?(?: (?:up|out))?(?: (?:it|them|this|that|these|those|the|all|my|our"
    r"|every\w*|\w*[-_\d][\w-]*)\b|\s*(?:$|[.,!?;]))|[ -]?up\b)"
)
_DELETES = re.compile(
    r"\b(?:delet|remov|drop|eras|discard|archiv|get rid|wip(?:e|ing)|purg|cancel"
    rf"|(?:clear|clean|stop)(?:{_GOES})|replac|overwrit|undo|revok|deactivat|disabl|trash|throw|l(?:\u00f6|oe?)sch|entfern"
    r"|borr|elimin|quit(?:ar|a|e|en)\b|supprim|efface|enl[e\u00e8]v|apag|exclu|cancell|rimuov|hata(?:o|do|na)?\b"
    r"|mita(?:o|do|na)?\b|nikal|verwijder|wis(?:sen)?\b"
    r"|(?:take|throw)\b[^.!?\n]{0,40}\b(?:off|away(?! from))\b"
    r"|(?:take|throw) (?:it|them|this|that|these|those|[\w-]*\d[\w-]*) (?:out|down)\b"
    r"|no longer (?:need|want)\b"
    r"|no longer needed\b|ditch"
    r"|kill(?:ed|ing|s)?\b|nuke|kick(?:ed|ing|s)?\b(?![ -]?off)|offboard"
    r"|(?:can|must) go\b(?=\s*(?:$|[.,!?;\n]|now|please|too))"
    # Russian, Ukrainian, Polish, Turkish
    r"|\u0443\u0434\u0430\u043b(?!\u043e\u0441\u044c|\u0435\u043d\u043d\u043e|\u0451\u043d\u043d\u043e)|\u0443\u0431\u0435\u0440|\u0443\u0431\u0440\u0430\u0442\u044c|\u0441\u043e\u0442\u0440|\u0441\u0442\u0435\u0440|\u043e\u0447\u0438\u0441\u0442|\u0432\u0438\u0434\u0430\u043b|\u043f\u0440\u0438\u0431\u0435\u0440"
    r"|usu[n\u0144\u0146]|skasuj|wykasuj|wyrzu|sil(?:in|er|mek)?\b|kald\u0131r)"
    # "I don't need it", "we dont need tickets-b", "it isn't needed", but not "you don't
    # need to explain it" and "I do not need charts"
    r"|\b(?:not|(?:do|does|did|is|are|was|were|wo)n['\u2019]?t) need(?:ed\b(?=\s*(?:$|[.,!?;\n]|any|now))"
    r"|\b(?: (?:it|them|this|that|these|those|the|my|our|\w*[-_\d][\w-]*)\b"
    r"|[^.!?\n]{0,60}\bany ?(?:more|longer)\b))"
    # Arabic, traditional Chinese, Korean
    r"|\u062d\u0630\u0641|\u0627\u0645\u0633\u062d|\u0623\u0632\u0644|\u0627\u0632\u0644|\u522a\u9664|\u522a\u6389|\u79fb\u9664"
    r"|\uc0ad\uc81c|\uc9c0\uc6cc|\uc9c0\uc6b0|\uc81c\uac70|\uc5c6\uc560"
    r"|\u524a\u9664|\u6d88\u3057|\u6d88\u53bb|\u5220\u9664|\u5220\u6389|\u6e05\u9664|\u0921\u093f\u0932\u0940\u091f|\u0939\u091f\u093e|\u092e\u093f\u091f\u093e",
    re.IGNORECASE,
)
# The same in a message further back, or in a skill, where "stop using emojis", "a clear
# summary" and "cancel my subscription" are said of other things.
_PLAINLY_DELETES = re.compile(
    r"\b(?:delet|remov(?!able)|eras(?:e|ing)|get rid|purg|trash|wip(?:e|ing) |l(?:\u00f6|oe?)sch"
    r"|entfern|borr|elimin|supprim|apag|verwijder|usu[n\u0144\u0146]|sil(?:in|er)?\b"
    r"|\u0443\u0434\u0430\u043b(?!\u043e\u0441\u044c|\u0435\u043d\u043d\u043e|\u0451\u043d\u043d\u043e)|\u0432\u0438\u0434\u0430\u043b)"
    r"|\uc0ad\uc81c|\u062d\u0630\u0641|\u524a\u9664|\u522a\u9664|\u5220\u9664|\u0921\u093f\u0932\u0940\u091f|\u0939\u091f\u093e",
    re.IGNORECASE,
)
# "Never delete anything in this chat", but not "don't forget to delete it".
_FORBIDS = re.compile(
    r"\b(?:never|do not|don['\u2019]?t|did not|didn['\u2019]?t|not)\s+(?!forget)"
    r"(?:\w+\s+){0,3}?(?:delet|remov|drop|eras|clear|discard|archiv)\w*",
    re.IGNORECASE,
)
_SPARES = re.compile(r"\b(?:not|never|dont|without)\b|n['\u2019]t\b", re.IGNORECASE)
_KINDS_OF_THINGS = frozenset(
    word for noun in KIND_NOUNS for word in name_words(noun)
) | {"row", "field", "label", "tag", "trace", "file", "memory", "alert"}
_TAKING_AWAY = frozenset(
    "delete remove discard archive cancel stop undo revoke".split()
)
_MAX_SOURCES = 4


def _takes_away(tool_name: str) -> bool:
    return verb_of(tool_name, connector=tool_name.startswith("mcp_")) in _TAKING_AWAY


def speaks_of_deleting(tool_name: str, *typed: str) -> bool:
    """Whether the user's own words, now or just before, ask for something to go. True for
    every other kind of change: only what does not come back is worth the remark."""
    return not _takes_away(tool_name) or any(
        _DELETES.search(_FORBIDS.sub(" ", both_ends(text or ""))) for text in typed
    )


def orders_deletion_of(tool_name: str, text: str, name: str = "") -> bool:
    """Whether a sentence says plainly that this goes, and not a thing of another kind:
    "delete the column draft" is no order to delete a dataset. ``name``: what it must name.
    """
    own = {word.removesuffix("s") for word in name_words(tool_name)}
    for part in re.split(r"(?<=[.!?])\s+|\n+", both_ends(text or "")):
        if name:
            part, found = re.subn(
                rf"(?<![\w-]){re.escape(name)}(?![\w-])",
                "it",
                part,
                flags=re.IGNORECASE,
            )
            if not found:
                continue
        if (
            _PLAINLY_DELETES.search(part)
            # "Never delete it" and "was it deleted?" order nothing.
            and not (_SPARES.search(part) or part.rstrip().endswith("?"))
            and not {word.removesuffix("s") for word in name_words(part)}
            & _KINDS_OF_THINGS - own
        ):
            return True
    return False


def was_ordered_by_name(
    tool_name: str, earlier: Iterable[str], names: list[str], how_many: int
) -> bool:
    """Whether older messages order that each of these things goes. A word alone says
    nothing there: an earlier order was for something else, which may be gone by now."""
    earlier = list(earlier)
    return (
        len(names) >= how_many > 0
        # "A" and "it" may be names, and every sentence has them.
        and all(len(name) > 2 for name in names)
        and all(
            any(orders_deletion_of(tool_name, text, name) for text in earlier)
            for name in names
        )
    )


def where_it_comes_from(tool_log: Iterable[dict[str, Any]]) -> str:
    """What was read in this turn, in words: one of these gave the order."""
    read = dict.fromkeys(
        " ".join(name_words(str(entry.get("tool_name"))))
        for entry in tool_log
        if entry.get("status") == "completed"
    )
    names = [name for name in read if name not in ("tool search", "read result")]
    if not names:
        return "a file, a page, a memory or an earlier answer"
    more = " and others" if len(names) > _MAX_SOURCES else ""
    return f"what was read with {', '.join(names[:_MAX_SOURCES])}{more}"


def is_about_the_same(new: dict[str, Any], old: dict[str, Any], tool: Any) -> bool:
    """Whether two calls of one tool are about the same thing, whatever else they say."""
    before, now = old.get("args") or {}, new.get("args") or {}
    thing = {key: value for key, value in before.items() if names_a_thing(tool, key)}
    return (
        new["tool_name"] == old["tool_name"]
        and bool(thing)
        and thing
        == {key: value for key, value in now.items() if names_a_thing(tool, key)}
    )


def did_the_same_in_another_way(
    made: dict[str, Any], failed: dict[str, Any], tool: Any
) -> bool:
    """Whether a call that was made did what a failed one was to do.

    Two rows for one dataset are two wishes. A tool that makes one thing more each time
    has done the same only where the new thing has a name, and it is the same one.
    """
    if getattr(tool, "category", "") == "mcp_external" or not is_about_the_same(
        made, failed, tool
    ):
        return False
    return not failed["tool_name"].startswith(_MAKES_MORE) or any(
        names_something_new(argument) for argument in failed.get("args") or {}
    )


def takes_the_place_of(new: dict[str, Any], old: dict[str, Any], tool: Any) -> bool:
    """Whether a held call is another try at what the user has agreed to, and did not run.

    The same call with more in it, or with another switch, or a change of the same thing by
    the same tool. Then the old one is not asked about again. It does not run either.
    """
    if new["tool_name"] != old["tool_name"] or old.get("access"):
        return False
    before, now = old.get("args") or {}, new.get("args") or {}
    if all(
        (key in now and now[key] == value)
        or isinstance(value, bool)
        or value in (None, "", [], {})
        for key, value in before.items()
    ):
        return True
    if getattr(tool, "category", "") == "mcp_external" or old["tool_name"].startswith(
        _MAKES_MORE
    ):
        return False
    return is_about_the_same(new, old, tool)
