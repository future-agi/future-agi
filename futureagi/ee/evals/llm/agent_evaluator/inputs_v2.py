"""What the first message of a v2 judge run holds.

Nothing is cut silently. An input the criteria do not show is given in full, and an
empty or missing one says so. Below the criteria the judge also finds the name of
every input they show, with its value when that is short. Otherwise a value such as
"A B C D" in brackets is taken for a placeholder that nobody filled in, and the judge
says that there is nothing to judge. A longer one stands between tags with its name
where the criteria print it. The message may
use half of the judge's window, and media never push its text below a quarter
(``text_room``). When it is larger, its parts give way in a fixed order: feedback
examples, reference examples, inputs the criteria do not show, then long shown
values. What gives way stays readable behind a handle, except the examples. A run
without tools cannot follow a handle. There the inputs that the criteria do not
show and a long row are shortened, and the message says so. Only a text that the
criteria show is refused when it is too large, before any model call.

A template computes with the same values as in a legacy run (``template_value``).
What differs is how they are printed: whole, with a word for what is not there,
and without the base64 of files (``MediaAsText``).

``fit_first_message_v2`` is also what simulate asks before it starts a grading,
so that check and the grading cannot disagree.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import filetype
import jinja2
import jinja2.meta
import jinja2.nodes
from jinja2.sandbox import SandboxedEnvironment
from jinja2.visitor import NodeTransformer

from agentic_eval.core.utils.jinja_utils import (
    PLACEHOLDER_PATTERN,
    SPACED_FIELD_PREFIX,
    is_printed_only,
)
from ee.evals.llm.agent_evaluator.context.budget import (
    CHARS_PER_TOKEN,
    budgets_for_model,
    content_tokens,
)
from ee.evals.llm.agent_evaluator.context.first_message import (
    FEEDBACK_LABEL_PREFIXES,
    split_ground_truth_examples,
)
from ee.evals.llm.agent_evaluator.prompts import ATTACHED_MEDIA
from ee.evals.llm.agent_evaluator.prompts_v2 import (
    EMPTY_INPUT,
    INPUT_BLOCK_CLOSE,
    INPUT_BLOCK_OPEN,
    NOT_PROVIDED_INPUT,
)
from ee.falcon_ai.user_content import join_user_content

# A shown value up to this length always stays whole in the message, and a longer
# one that gives way keeps about this much of its beginning.
SHOWN_VALUE_CHARS = 8_000
# What stays in the message of an input the criteria do not show.
MOVED_INPUT_CHARS = 1_000
# A value the criteria show is repeated below them up to this length.
REPEATED_VALUE_CHARS = 200
# A shorter text, such as "0" or "True", can stand in a prompt by accident.
_TELLING_CHARS = 40

# Keeps a text under a handle: (name, text, max_chars) -> what the judge sees.
Hold = Callable[[str, str, int], str]


def hold_in(toolkit: Any, handles: set[str] | None = None) -> Hold:
    """Keep texts in the result store of a judge's toolkit. Their handles are added
    to ``handles``."""

    def hold(name: str, text: str, max_chars: int) -> str:
        stored = toolkit.results.hold(name, text, max_chars=max_chars)
        if handles is not None:
            handles.add(stored.handle)
        view: str = stored.view
        return view

    return hold


class AbsentInput(str):
    """An input without content. For a template it is the empty (or blank) text it
    is, whatever is done with it. Only where it is printed itself, a word says so."""

    shown: str

    def __new__(cls, shown: str, text: str = "") -> AbsentInput:
        value = super().__new__(cls, text)
        value.shown = shown
        return value


class AbsentVariable(jinja2.ChainableUndefined):
    """A required input that is no text and has no content, inside a template.

    Undefined, as in a legacy run, so ``default(...)`` and ``is defined`` do what
    their author meant. Printing it, or a field or method of it, shows the word;
    joined with a text it is empty, and it is neither above nor below any number.
    So the judge learns that the input is not there and still gives a verdict.
    """

    __slots__ = ("shown",)

    def __init__(self, shown: str, name: str) -> None:
        super().__init__(name=name)
        self.shown = shown

    def __str__(self) -> str:
        return ""

    def __call__(  # type: ignore[override]
        self, *args: Any, **kwargs: Any
    ) -> AbsentVariable:
        return self

    # Jinja types these as never returning, because its own always raise.
    def __int__(self) -> int:  # type: ignore[override]
        return 0

    def __float__(self) -> float:  # type: ignore[override]
        return 0.0

    def __eq__(self, other: object) -> bool:
        return other == "" or super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = jinja2.ChainableUndefined.__hash__

    def _is_not(self, other: Any) -> bool:
        return False

    __lt__ = __le__ = __gt__ = __ge__ = _is_not  # type: ignore[assignment]


def in_words(value: Any) -> Any:
    """``value`` for a place where it can only be printed."""
    return value.shown if isinstance(value, (AbsentInput, AbsentVariable)) else value


def _json_text(value: Any, indent: int | None = None) -> str:
    try:
        return json.dumps(value, default=str, ensure_ascii=False, indent=indent)
    except (TypeError, ValueError, RecursionError):
        return str(value)


def input_text(value: Any) -> str:
    """A value as the judge reads it."""
    return _json_text(value) if isinstance(value, (dict, list)) else str(value)


# ── Files inside a text ──

# Also as it stands in JSON. Bounded: "\\n\\n\\n" is a run of breaks and of letters.
_BREAK = r"(?:\\r|\\n|[\r\n]){1,8}"
_LINE_END = r"(?=[\"'\\\r\n]|$)"
# Base64 as mail programs break it: short lines that hold nothing else. A line behind
# a file that is in one piece, or one with other text in it, is no part of the file.
_IN_LINES = (
    rf"[A-Za-z0-9+/]{{1,100}}(?:{_BREAK}[A-Za-z0-9+/]{{40,100}}{_LINE_END})+"
    rf"(?:{_BREAK}[A-Za-z0-9+/]{{1,100}}={{1,2}}{_LINE_END})?={{0,2}}"
)
# The lengths are bounded and ``*+`` never gives back what it took, so that no text
# makes the search slow.
_DATA_URL = re.compile(
    r"\bdata:([a-z0-9.+-]{1,80})\\?/([a-z0-9.+-]{1,80})"
    r"(?:;(?!base64,)[^,;\s<>\"'`)\]}]{1,200}){0,8}"
    rf"(?:;base64,(?:{_IN_LINES}|(?:[A-Za-z0-9+/=_%-]++|\\/)*+)|,[^\s<>\"'`)\]}}]*)",
    re.IGNORECASE,
)
_LONG_LETTERS = re.compile(
    rf"(?<![A-Za-z0-9+/=_-])(?:{_IN_LINES}|[A-Za-z0-9+/_-]{{120,}}={{0,2}})"
)


# In front of the icon of a page, or of a data URL that a sentence talks about. Nobody
# gave these as a file.
_IN_A_TEXT = re.compile(r"(?:[(=]\s*\\*[\"']?|\w[ \t]+)\Z")


class MediaAsText:
    """Replaces the base64 of files in a text by words.

    Nobody can judge a picture by the letters of its base64, and the client withholds
    data URLs from every text it sends. Left in, they would still be counted: one
    photo is longer than everything a judge may read. ``attached`` are the URLs that
    are sent as media beside the text. For any other file the words say that the
    judge does not have it, and ``not_attached`` counts those that were given as files.
    """

    def __init__(self, attached: Iterable[str] = ()) -> None:
        self.not_attached: set[tuple[int, str]] = set()
        self._attached: dict[str, str] = {}
        for url in attached:
            # Only base64 becomes an attachment.
            if (
                isinstance(url, str)
                and url.lstrip()[:5].lower() == "data:"
                and ";base64," in url[:300]
            ):
                # What stands on the lines behind it is not sent with it.
                url = url.strip().split("\n")[0]
                kind = "pdf" if "/pdf" in url[:40].lower() else url[5:10]
                self._attached[url] = ATTACHED_MEDIA.get(
                    kind.lower(), ATTACHED_MEDIA["image"]
                )

    def __call__(self, text: str) -> str:
        if "data:" in text.lower():
            text = _DATA_URL.sub(self._for_url, text)
        return _LONG_LETTERS.sub(self._for_letters, text)

    def _words_for(self, piece: str) -> str | None:
        """The words of the attached file that ``piece`` is or is cut out of."""
        if piece in self._attached:
            return self._attached[piece]
        return next(
            (
                words
                for url, words in self._attached.items()
                if piece in url or piece.startswith(url)
            ),
            None,
        )

    def _for_url(self, match: re.Match[str]) -> str:
        url = match.group().replace("\\/", "/")
        words = self._words_for(url)
        if words is None:
            before = match.string[max(0, match.start() - 20) : match.start()]
            if not _IN_A_TEXT.search(before):
                self.not_attached.add((len(url), url[:80]))
            words = f"[{match[1]}/{match[2]} data, not attached to this message]"
        return words

    def _for_letters(self, match: re.Match[str]) -> str:
        letters = re.sub(_BREAK, "", match.group())
        words = self._words_for(letters)
        if words is not None:
            return words
        head = letters[:352].replace("-", "+").replace("_", "/").rstrip("=")
        kind = filetype.guess(base64.b64decode(head[: len(head) // 4 * 4]))
        if kind is None or not re.match("image|audio|video|application/pdf", kind.mime):
            return match.group()
        self.not_attached.add((len(letters), letters[:80]))
        return f"[{kind.mime} data, not attached to this message]"


def _pretty_json(text: str) -> str | None:
    """``text`` as the renderer prints it when a template loads it as JSON."""
    if text[:1] not in ("[", "{"):
        return None
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
    except (ValueError, RecursionError):
        return None


def absent_input(value: Any, *, given: bool = True) -> AbsentInput | None:
    """How to show ``value`` when there is nothing in it, else None."""
    if not given:
        return AbsentInput(NOT_PROVIDED_INPUT)
    if isinstance(value, str):
        return None if value.strip() else AbsentInput(EMPTY_INPUT, value)
    return AbsentInput(EMPTY_INPUT) if value in (None, [], {}) else None


def template_value(
    value: Any, *, name: str, given: bool = True, optional: bool = False
) -> Any:
    """What a template computes with: what the legacy renderer hands it.

    Numbers, booleans and every other type stay what they are, so ``turns > 5`` and
    ``if escalated`` mean what they say. A list or an object is its JSON, which a
    Jinja template gets back as an object. Only long values differ: they are whole.
    """
    absent = absent_input(value, given=given)
    if absent is None:
        return input_text(value) if isinstance(value, (dict, list)) else value
    if given and (optional or isinstance(value, str)):
        return absent
    return AbsentVariable(absent.shown, name)


def new_mark(texts: Iterable[str]) -> str:
    """A word that is in none of ``texts`` and that nobody can guess. It stands in our
    tags and lines around what is judged, so that no text can end its own place: "---
    End Input Data ---" or "</output>" inside an answer closes nothing."""
    texts = [*texts]
    while True:
        mark = secrets.token_hex(4)
        if not any(mark in text for text in texts):
            return mark


def _tagged(name: str, text: str, mark: str) -> str:
    tag = f"{name} {mark}".rstrip()
    return f"<{tag}>{text}</{tag}>"


class LongInputs:
    """Puts a long value between tags with the name of its input, where the criteria
    print it. Inside a sentence nothing else says where it ends: "contains the code
    ZX-4471" behind 30,000 characters was taken for their last words.

    Only the value as a whole is marked, by the name under which the criteria print it:
    a field, an item of a loop or another input can hold the same text.
    """

    def __init__(self, inputs: Mapping[str, Any], mark: str = "") -> None:
        self._mark = mark
        self._forms = {
            name: {text.strip(), (_pretty_json(text) or text).strip()}
            for name, text in inputs.items()
            if not isinstance(text, AbsentInput) and len(text) > REPEATED_VALUE_CHARS
        }
        self.tagged: set[str] = set()

    def __call__(self, text: str, name: str | None) -> str:
        """``name``: None for a name with a space or hyphen, which has lost it."""
        value = text.strip()
        if name is None:
            owners = [one for one, forms in self._forms.items() if value in forms]
            name = owners[0] if len(owners) == 1 else ""
        if value not in self._forms.get(name, ()):
            return text
        self.tagged.add(name)
        return _tagged(name, text, self._mark)


class _FromInput(NamedTuple):
    """What the criteria print under this name."""

    value: Any
    name: str | None


def printer(
    hide: Callable[[str], str],
    printed: list[str],
    mark: Callable[[str, str | None], str] = lambda text, name: text,
) -> Callable[[Any], Any]:
    """Jinja's ``finalize`` for a v2 run. ``printed`` collects what it filled in, and
    ``mark`` may put something around it."""

    def finalize(value: Any) -> Any:
        named = isinstance(value, _FromInput)
        value, name = value if named else (value, None)
        if value is None:
            value = absent_input(None)
        value = in_words(value)
        if isinstance(value, jinja2.Undefined):
            return value
        text = hide(
            _json_text(value, indent=2)
            if isinstance(value, (dict, list))
            else str(value)
        )
        printed.append(text)
        return mark(text, name) if named else text

    return finalize


def _as_computed(value: Any) -> Any:
    """What a template puts into a value of its own: the text of a legacy run."""
    if value is None or isinstance(value, (AbsentInput, AbsentVariable)):
        return f"{value!s}"
    return value


class _TemplateChanges(NodeTransformer):
    """See ``JudgeEnvironment``."""

    def __init__(self, fields: Callable[[str, str], AbsentInput | None]) -> None:
        self._fields = fields
        self._captured = 0
        self._other_names: dict[str, str] = {}

    def visit_Assign(self, node: jinja2.nodes.Assign) -> jinja2.nodes.Node:
        self.generic_visit(node)
        if isinstance(node.target, jinja2.nodes.Name):
            if shown := self._one_input(node.node):
                self._other_names[node.target.name] = shown
        return node

    def _one_input(self, node: jinja2.nodes.Node) -> str | None:
        """The only name that ``output|trim``, ``output or 'nothing'`` or a name set to
        it reads. A field of an object is no input, a method of a text is."""
        methods = {call.node for call in node.find_all(jinja2.nodes.Call)}
        if isinstance(node, jinja2.nodes.Call):
            methods.add(node.node)
        parts = [node, *node.find_all(jinja2.nodes.Expr)]
        if any(
            isinstance(part, (jinja2.nodes.Getattr, jinja2.nodes.Getitem))
            and part not in methods
            for part in parts
        ):
            return None
        names = {part.name for part in parts if isinstance(part, jinja2.nodes.Name)}
        name = names.pop() if len(names) == 1 else None
        return self._other_names.get(name, name) if name else None

    def _capture(self, node: jinja2.nodes.Node) -> jinja2.nodes.Node:
        self._captured += 1
        changed = self.generic_visit(node)
        self._captured -= 1
        return changed

    visit_AssignBlock = visit_FilterBlock = _capture
    visit_Macro = visit_CallBlock = _capture

    def visit_Output(self, node: jinja2.nodes.Output) -> jinja2.nodes.Node:
        self.generic_visit(node)
        node.nodes = [self._printed(one) for one in node.nodes]
        return node

    def _printed(self, node: jinja2.nodes.Expr) -> jinja2.nodes.Expr:
        if isinstance(node, jinja2.nodes.TemplateData):
            return node
        path: list[str] = []
        at = node
        while isinstance(at, jinja2.nodes.Getattr):
            path.insert(0, at.attr)
            at = at.node
        if path and isinstance(at, jinja2.nodes.Name):
            absent = self._fields(at.name, ".".join(path))
            if absent is not None:
                node = jinja2.nodes.Const(absent, lineno=node.lineno)
        if self._captured:
            node = jinja2.nodes.Filter(
                node, _AS_COMPUTED, [], [], None, None, lineno=node.lineno
            )
        elif not isinstance(node, jinja2.nodes.Const):
            # The text is compared too, so a value that was changed gets no tag.
            shown = (
                ".".join([at.name, *path])
                if path and isinstance(at, jinja2.nodes.Name)
                else self._one_input(node)
            )
            if shown:
                name = jinja2.nodes.Const(shown, lineno=node.lineno)
                node = jinja2.nodes.Filter(
                    node, _FROM_INPUT, [name], [], None, None, lineno=node.lineno
                )
        return node


_AS_COMPUTED = "fi_as_computed"
_FROM_INPUT = "fi_from_input"


def _from_input(value: Any, name: str) -> _FromInput:
    return _FromInput(value, None if name.startswith(SPACED_FIELD_PREFIX) else name)


class JudgeEnvironment(SandboxedEnvironment):
    """Renders the criteria of a v2 judge.

    ``{{ row.answer }}`` shows a word when the row has no answer (``roots`` are the
    data of such names, ``absent_fields`` what was found missing). But a word must
    never get into what a template computes with: ``{% set name %}{{ first }}{{ last
    }}{% endset %}`` is empty when both are, and so is ``first ~ last``.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.filters[_AS_COMPUTED] = _as_computed
        self.filters[_FROM_INPUT] = _from_input
        self.tests["none"] = lambda value: (
            value is None or isinstance(value, AbsentVariable)
        )
        self.roots: dict[str, Any] = {}
        self.absent_fields: dict[str, AbsentInput] = {}

    def _absent_field(self, root: str, path: str) -> AbsentInput | None:
        if root not in self.roots:
            return None
        absent = absent_field(self.roots[root], path)
        if absent is not None:
            self.absent_fields[f"{root}.{path}"] = absent
        return absent

    def from_string(self, source: Any, *args: Any, **kwargs: Any) -> jinja2.Template:
        tree = self.parse(source) if isinstance(source, str) else source
        tree = _TemplateChanges(self._absent_field).visit(tree)
        tree.set_environment(self)
        return super().from_string(tree, *args, **kwargs)

    def can_read(self, template: str) -> bool:
        try:
            super().from_string(template)
        except jinja2.TemplateSyntaxError:
            return False
        return True


@dataclass(frozen=True)
class TemplateNames:
    """The names a template takes from the run, and those it binds itself in a loop,
    a ``set`` or a macro. One name can be both."""

    from_run: set[str]
    own: set[str]


def template_names(template: str, env: jinja2.Environment) -> TemplateNames | None:
    """None for a template that Jinja cannot read."""
    # ``{{Field Name}}`` is ours, not Jinja's, and names nothing that matters here.
    without_spaced = PLACEHOLDER_PATTERN.sub(
        lambda match: "" if is_printed_only(match[1].strip()) else match[0], template
    )
    for text in (template, without_spaced):
        try:
            tree = env.parse(text)
            from_run = jinja2.meta.find_undeclared_variables(tree)
        except jinja2.TemplateSyntaxError:
            continue
        own = {
            node.name for node in tree.find_all(jinja2.nodes.Name) if node.ctx != "load"
        }
        return TemplateNames(from_run, own)
    return None


def absent_field(data: Any, path: str) -> AbsentInput | None:
    """How to show ``{{root.path}}`` when ``data`` holds nothing there, else None.

    A path that leaves the plain dicts is left to the template.
    """
    for name in path.split("."):
        if not isinstance(data, dict):
            return None
        if name not in data:
            return absent_input(None, given=False)
        data = data[name]
    absent = absent_input(data)
    if absent is not None and not isinstance(data, str):
        absent = AbsentInput(absent.shown, str(data))
    return absent


@dataclass
class PromptParts:
    """The criteria with their values filled in, and what they do not show."""

    text: str
    # Inputs the criteria do not show, by name, in the order they were declared.
    hidden: dict[str, str] = field(default_factory=dict)
    # Inputs the criteria show, by name, in the same order.
    filled: dict[str, str] = field(default_factory=dict)
    # Long values inside ``text``: (name, the text as it stands there).
    shown: list[tuple[str, str]] = field(default_factory=list)
    # Of ``filled``, the long ones that stand between tags with their name.
    tagged: set[str] = field(default_factory=set)
    # What stands in the tags and lines of this run around the inputs.
    mark: str = ""
    empty: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def note_absent(self, name: str, absent: AbsentInput) -> None:
        names = self.empty if absent.shown == EMPTY_INPUT else self.missing
        names.append(name)


def _names_input(template: str, name: str, tags: str) -> bool:
    """Whether one of these tags of the template uses ``name``."""
    word = re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)")
    return any(word.search(tag) for tag in re.findall(tags, template, re.DOTALL))


_ANY_TAG = r"\{\{.*?\}\}|\{%.*?%\}"
_PRINTING_TAG = r"\{\{.*?\}\}"


def prompt_parts(
    *,
    template: str,
    rendered: str,
    inputs: dict[str, Any],
    substituted: Iterable[str],
    optional: Iterable[str] = (),
    tagged: Iterable[str] = (),
) -> PromptParts:
    """Sort the inputs into those ``rendered`` shows whole and the others.

    ``substituted`` are the texts the renderer filled in, whatever they came from
    (an input, a field of a row, an item of a loop). An ``optional`` input that was
    not given is no gap: unless the criteria show it, it is left out.
    """
    may_be_missing = set(optional)
    substituted = list(substituted)
    printed = {text.strip() for text in substituted}
    parts = PromptParts(text=rendered, tagged=set(tagged))

    def shows(name: str, form: str | None) -> bool:
        if not form or form not in rendered:
            return False
        if len(form) >= _TELLING_CHARS:
            return _names_input(template, name, _ANY_TAG)
        # A template that was filled in as plain text reports nothing as printed.
        return _names_input(template, name, _PRINTING_TAG) and (
            not printed or form.strip() in printed
        )

    names_by_text: dict[str, str] = {}
    for name, value in inputs.items():
        absent = isinstance(value, AbsentInput)
        text = value.shown if absent else input_text(value)
        # Being named is not enough: a branch that was not taken, or a loop that
        # prints one field of each item, leaves the value unseen.
        forms = (text, _pretty_json(text))
        as_shown = next((form for form in forms if shows(name, form)), None)
        if as_shown is not None:
            names_by_text.setdefault(as_shown, name)
            parts.filled[name] = as_shown
        elif text == NOT_PROVIDED_INPUT and absent and name in may_be_missing:
            continue
        else:
            parts.hidden[name] = text
        if absent:
            parts.note_absent(name, value)
    seen: set[str] = set()
    for text in (*names_by_text, *substituted):
        if len(text) > SHOWN_VALUE_CHARS and text not in seen and text in rendered:
            seen.add(text)
            name = names_by_text.get(text) or f"value {len(parts.shown) + 1}"
            parts.shown.append((name, text))
    return parts


def input_block(
    hidden: dict[str, str],
    filled: dict[str, str] | None = None,
    tagged: Collection[str] = (),
    *,
    repeat: bool = True,
    mark: str = "",
) -> str:
    """Every input by its name: whole, or that it stands in the criteria above.
    ``repeat``: a short one of those stands here as well."""
    filled = filled or {}
    limit = REPEATED_VALUE_CHARS if repeat else -1
    short = {n: text for n, text in filled.items() if len(text) <= limit}
    lines = [_tagged(name, text, mark) for name, text in {**short, **hidden}.items()]
    above = [name for name in filled if name not in short]
    if marked := [name for name in above if name in tagged]:
        lines.append(
            "Filled in above, in the criteria, between tags with its name: "
            f"{', '.join(marked)}."
        )
    if rest := [name for name in above if name not in tagged]:
        lines.append(f"Filled in above, in the criteria: {', '.join(rest)}.")
    if not lines:
        return ""
    edges = [INPUT_BLOCK_OPEN, INPUT_BLOCK_CLOSE]
    if mark:
        edges = [f"{edge.removesuffix('---')}{mark} ---" for edge in edges]
    return "\n\n" + "\n".join([edges[0], *lines, edges[1]])


# ── Examples ──


def split_feedback_examples(blocks: Sequence[str], count: int | None) -> list[str]:
    """The feedback search's flat text blocks as one text per example, nearest first.

    The first text also carries the introduction in front of the examples. When the
    blocks do not split into ``count`` examples they stay together as one.
    """
    examples: list[str] = []
    current: list[str] = []
    for block in blocks:
        current.append(block)
        if block.startswith(FEEDBACK_LABEL_PREFIXES):
            examples.append("\n\n".join(current))
            current = []
    if not examples or current or (count is not None and count != len(examples)):
        whole = "\n\n".join(blocks)
        return [whole] if whole.strip() else []
    return examples


# ── Fitting ──


def judge_window_tokens(model_name: str | None) -> int:
    """The judge's window: the hard budget of its model."""
    return budgets_for_model(model_name or "")[1]


def _media_tokens(media_blocks: Sequence[Any] | None) -> int:
    return content_tokens(list(media_blocks or []))


def text_room(
    window_tokens: int,
    media_blocks: Sequence[Any] | None = None,
    *,
    handles: bool,
) -> int:
    """How many tokens the text of the first message may use.

    Media can neither be shortened nor moved, so they must not be the reason why an
    eval is refused. With handles the text has half of the window less the media of
    the evaluated row, but always a quarter: what is over stays readable. Without
    handles nothing could be moved, so the text keeps the whole half.
    """
    half, quarter = window_tokens // 2, window_tokens // 4
    if not handles:
        return half
    return max(half - _media_tokens(media_blocks), quarter)


def room_in_chars(
    window_tokens: int,
    media_blocks: Sequence[Any] | None = None,
    *,
    handles: bool,
) -> int:
    return int(
        text_room(window_tokens, media_blocks, handles=handles) * CHARS_PER_TOKEN
    )


def run_window_tokens(
    window_tokens: int,
    media_blocks: Sequence[Any] | None = None,
    *,
    handles: bool,
) -> int:
    """The window for the whole run, which the loop checks before every request.

    What the first message may hold beyond half of the window, because of its media,
    comes on top. Otherwise the loop would refuse the message that was just fitted,
    or leave no room to read evidence.
    """
    text = text_room(window_tokens, media_blocks, handles=handles)
    first_message = text + _media_tokens(media_blocks)
    return window_tokens + max(0, first_message - window_tokens // 2)


@dataclass
class FirstMessageV2:
    prompt: str
    ground_truth_blocks: list
    feedback_dropped: int = 0
    ground_truth_dropped: int = 0
    ground_truth_kept: int = 0
    # Inputs of which only the beginning and a handle are in the message.
    moved: list[str] = field(default_factory=list)
    # The same in a run without tools: the rest cannot be read.
    shortened: list[str] = field(default_factory=list)
    refused: bool = False

    @property
    def examples_dropped(self) -> dict[str, int] | None:
        if not (self.feedback_dropped or self.ground_truth_dropped):
            return None
        return {
            "feedback": self.feedback_dropped,
            "ground_truth": self.ground_truth_dropped,
            "ground_truth_kept": self.ground_truth_kept,
        }


def _beginning(text: str, max_chars: int) -> str:
    left = len(text) - max_chars
    return f"{text[:max_chars]}\n[cut here: {left:,} more characters are not shown]"


def fit_first_message_v2(
    parts: PromptParts,
    *,
    window_tokens: int,
    hold: Hold | None,
    context_text: str = "",
    examples: Sequence[str] = (),
    row_data: str = "",
    ground_truth_blocks: Sequence[Any] | None = None,
    media_blocks: Sequence[Any] | None = None,
) -> FirstMessageV2:
    """Decide what the first message holds, once, before any model call.

    ``context_text`` stands right after the criteria (recorded spans, a note about
    a missing context) and is bounded where it is built. ``examples`` are the few
    shots, best first. ``hold`` is None for a run without tools. ``media_blocks``
    are the evaluated row's own and always stay; images of a reference example
    count as part of that example.
    """
    media = list(media_blocks or [])
    room = text_room(window_tokens, media, handles=hold is not None)
    room += _media_tokens(media)
    kept_examples = list(examples)
    ground_truth = split_ground_truth_examples(ground_truth_blocks)
    ground_truth_total = len(ground_truth)
    criteria = parts.text
    hidden = dict(parts.hidden)
    moved: list[str] = []
    shortened: list[str] = []

    repeat = True

    def message() -> tuple[str, list]:
        shots = "\n\n".join(kept_examples)
        inputs = input_block(
            hidden, parts.filled, parts.tagged, repeat=repeat, mark=parts.mark
        )
        text = (
            f"{criteria}{inputs}{context_text}"
            f"{f'{chr(10) * 2}{shots}' if shots else ''}{row_data}"
        )
        return text, [block for example in ground_truth for block in example]

    def fits() -> bool:
        text, blocks = message()
        return content_tokens(join_user_content(text, blocks, media)) <= room

    def result(*, refused: bool = False) -> FirstMessageV2:
        text, blocks = message()
        return FirstMessageV2(
            prompt=text,
            ground_truth_blocks=blocks,
            feedback_dropped=len(examples) - len(kept_examples),
            ground_truth_dropped=ground_truth_total - len(ground_truth),
            ground_truth_kept=len(ground_truth),
            moved=moved,
            shortened=shortened,
            refused=refused,
        )

    # The least similar example is the last one of each kind.
    while kept_examples and not fits():
        kept_examples.pop()
    while ground_truth and not fits():
        ground_truth.pop()
    # No repeated value costs a part of another one.
    repeat = fits()
    if fits():
        return result()

    for name, text in sorted(hidden.items(), key=lambda item: -len(item[1])):
        if len(text) <= MOVED_INPUT_CHARS or fits():
            break
        if hold is None:
            hidden[name] = _beginning(text, MOVED_INPUT_CHARS)
            shortened.append(name)
        else:
            hidden[name] = hold(name, text, MOVED_INPUT_CHARS)
            moved.append(name)
    if hold is None:
        if len(row_data) > SHOWN_VALUE_CHARS and not fits():
            row_data = _beginning(row_data, SHOWN_VALUE_CHARS)
            shortened.append("row")
        return result(refused=not fits())

    shown = list(parts.shown)
    if len(row_data) > SHOWN_VALUE_CHARS:
        shown.append(("row", row_data))
    for name, text in sorted(shown, key=lambda item: -len(item[1])):
        if fits():
            break
        view = hold(name, text, SHOWN_VALUE_CHARS)
        if name == "row" and text == row_data:
            row_data = f"\n\n{view}"
        else:
            criteria = criteria.replace(text, view)
        moved.append(name)
    return result(refused=not fits())
