"""How much a v2 run may read, when it has to finish with an answer, and what the
user's own words allow after outside content was read.

One trimming layer, in one place, for chats and judges and for both drivers. It
counts again before every request: the tool schemas of a chat grow during a turn.

Loaded by v2 runs only.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ee.agent_runtime.tool_effects import reaches_out
from ee.agent_runtime.transcript import Transcript
from ee.falcon_ai.context_manager import ContextManager

MIN_VIEW_CHARS = 500
# The lines that frame a result as recorded data.
_FRAME_CHARS = 40
STEP_SHARE = 0.5  # of the room, for all results of one new step together
TRIM_TO = 0.70  # of the room, once older results have to give way
TIGHT = 0.85  # of the room, still used after trimming: time to answer

# A judge that starts another step with less than this left risks its verdict.
FINAL_ANSWER_SECONDS = 120.0

# So many steps in a row that only repeated earlier calls end the reading of a judge.
IDLE_STEPS = 2


@dataclass(frozen=True)
class Fit:
    request_tokens: int
    fits: bool  # False: the request must not be sent
    tight: bool  # True: the next call has to be the final one


@dataclass(frozen=True)
class TurnPolicy:
    window_tokens: int
    output_tokens: int
    result_view_chars: int

    def room(self, transcript: Transcript, schema_tokens: int) -> int:
        """Tokens for replies, results and notes."""
        return (
            self.window_tokens
            - self.output_tokens
            - transcript.prefix_tokens
            - schema_tokens
        )

    def view_chars(
        self, transcript: Transcript, schema_tokens: int, results: int
    ) -> int:
        """How long each of the ``results`` of a new step may be."""
        share = self.room(transcript, schema_tokens) * STEP_SHARE / max(results, 1)
        chars = int(share * ContextManager.CHARS_PER_TOKEN) - _FRAME_CHARS
        return max(MIN_VIEW_CHARS, min(self.result_view_chars, chars))

    def fit(self, transcript: Transcript, schema_tokens: int) -> Fit:
        """Make the transcript fit, and say whether it did."""
        room = self.room(transcript, schema_tokens)
        tight = False
        if transcript.entry_tokens > room:
            transcript.trim(int(room * TRIM_TO))
            tight = transcript.entry_tokens > room * TIGHT
        request = transcript.prefix_tokens + schema_tokens + transcript.entry_tokens
        # The output limit is a reserve. Only what exceeds the window itself is
        # held back: a long question without any tool result is still answered.
        return Fit(request, request <= self.window_tokens, tight)


def finish_reason(
    fit: Fit,
    *,
    reply_was_cut: bool,
    turn_tokens_left: int | None,
    input_tokens_left: int | None,
    seconds_left: float | None,
    idle_steps: int | None = None,
) -> str | None:
    """Why the next model call has to be the final one, or None to go on.

    ``None`` for a limit means that this kind of run has none. ``idle_steps`` are the
    steps since the last one that could bring something new.
    """
    if reply_was_cut:
        return "output_limit"
    if turn_tokens_left is not None and 2 * fit.request_tokens > turn_tokens_left:
        return "turn_budget"
    if input_tokens_left is not None and fit.request_tokens > input_tokens_left:
        return "input_budget"
    if seconds_left is not None and seconds_left < FINAL_ANSWER_SECONDS:
        return "deadline"
    if fit.tight:
        return "window"
    if idle_steps is not None and idle_steps >= IDLE_STEPS:
        return "nothing_new"
    return None


# ── Something that is still at work ──

# So many looks at it may say the same in one answer. It takes minutes, and a look a
# second: eleven of them had filled the limit of a reply, and told nobody anything.
MAX_SAME_LOOKS = 2
_AT_WORK = re.compile(
    r"""\b\w*(?:status|state|stage|phase)["'`*]*\s*[:=|]\s*["'`*]*\s*"""
    r"(?:queued|pending|running|in[_ -]?progress|processing|starting|started|building"
    r"|validating|scheduled|waiting|provisioning|preparing|not[_ -]?started|created)\b",
    re.IGNORECASE,
)
# What moves while nothing happens.
_CLOCK = re.compile(
    r'"\w*(?:_at|_time|updated|timestamp|elapsed|duration|seconds|_ms|heartbeat|_ago|now)"'
    r'\s*:\s*(?:"[^"]*"|[-\d.eE]+|null)'
)
_MAX_LOOK_CHARS = 200_000


class Looks:
    """How often a turn has read the same thing at work, and found nothing new."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, Any], tuple[str, int]] = {}

    def note(self, call: tuple[str, Any], text: str) -> int:
        """Which look at it this is that says the same, 0 where nothing is at work.
        Another state, or more rows, begins at one again."""
        if len(text) > _MAX_LOOK_CHARS or not _AT_WORK.search(text):
            self._seen.pop(call, None)
            return 0
        state = hashlib.sha256(_CLOCK.sub("", text).encode("utf-8", "replace"))
        before, count = self._seen.get(call, ("", 0))
        count = count + 1 if before == state.hexdigest() else 1
        self._seen[call] = (state.hexdigest(), count)
        return count

    def forget(self) -> None:
        """The turn has changed something, so it may look at the effect."""
        self._seen.clear()


# ── After outside content ──

# Changes that run after outside content without a yes, as today, when the page
# offers them: neither changes data that somebody else relies on.
NOT_HELD_AFTER_READING = frozenset({"submit_trace_finding", "evaluate_with_agent"})
# The hand-written tool that gives the model's words to somebody else's service.
# The docs tools ask our own, and ``run_sql`` cannot open an address.
_SENDS_TEXT_OUT = frozenset({"web_search"})


def sends_text_out(tool: Any) -> bool:
    """Whether the model's words leave the platform with a call of this tool."""
    return (
        getattr(tool, "name", "") in _SENDS_TEXT_OUT
        or getattr(tool, "category", "") == "mcp_external"
        # The catalogue marks what reaches an outside provider.
        or reaches_out(tool)
    )


# What a chat may use without having read anything of the workspace: the web, our
# documentation, tool descriptions, and a second look at a result it already has.
# The memory tools are here by decision: the prompt holds the memories in any case.
_READS_NO_WORKSPACE = frozenset(
    "web_search ask_docs search_docs get_docs_page tool_search read_result "
    "save_memory list_memories delete_memory search_memory".split()
)


def reads_workspace(tool_name: Any) -> bool:
    """Whether a call of this tool may have put workspace data before the model.

    By name, because that is what a saved tool call holds. No connector tool can
    have one of these names: theirs start with ``mcp_``.
    """
    return tool_name not in _READS_NO_WORKSPACE


def may_hold_workspace_data(messages: Iterable[dict[str, Any]]) -> bool:
    """Whether earlier messages of a chat may hold data of the workspace.

    In doubt they do. A call that failed counts, because an error can quote data. So
    do an attached file, a link (its page was fetched), and the report of the cluster
    analysis, which keeps no complete list of what it read.
    """
    for message in messages:
        calls = message.get("tool_calls") or []
        if (
            message.get("files")
            or message.get("model_used") == "cluster-rca"
            or (message.get("role") == "user" and "://" in str(message.get("content")))
            or not isinstance(calls, list)
            or any(
                not isinstance(call, dict) or reads_workspace(call.get("tool_name"))
                for call in calls
            )
        ):
            return True
    return False


def says_it_changes(tool: Any) -> bool:
    """Whether a tool that counts as a read says itself that it is not only one.

    A GET that takes an editing reservation. The page that offers it knows why.
    """
    marks = getattr(tool, "annotations", None)
    return isinstance(marks, dict) and marks.get("readOnlyHint") is False


# Whether the typed text asks to remember something. A wrong "no" costs one
# question, a wrong "yes" helps planted text into the workspace's memory, so
# everything unclear is a "no": a negation anywhere, questions about what is
# remembered, and whatever may be pasted: quotes, long texts, everything after a
# colon or below the first line. What may be saved then is ``is_asked_memory``.
MAX_TYPED_CHARS = 500
_QUOTED = re.compile(
    r"```.*?(?:```|\Z)|`[^`]*`|\"[^\"]*\"|“[^”]*”|„[^“”]*[“”]|«[^»]*»"
    r"|(?<!\w)'[^'\n]+'(?!\w)|(?m:^\s*>[^\n]*)",
    re.DOTALL,
)
_NOT_WANTED = re.compile(
    # English
    r"\b(?:don't|dont|not|never|no need|stop|without|instead of|rather than|can't"
    r"|cannot|won't|shouldn't|didn't|doesn't|needn't|mustn't)\b[^.!?\n]{0,60}"
    r"\b(?:remember|memor)|(?<!don't )(?<!dont )(?<!not )(?<!never )\bforget\b"
    # German
    r"|\bmerk\w*\b[^,:.!?\n]*\b(?:nicht|nichts|kein\w*|nie\w*)\b"
    r"|\b(?:nicht|nichts|kein\w*|nie\w*|ohne)\b[^.!?\n]*\b(?:merken|gedächtnis)"
    r"|\bvergiss\b(?! (?:bitte )?nicht)"
    # French
    r"|\bne (?:\w+ )?(?:reti?en|mémori|souv|gard|enregistr|rappel)"
    r"|\b(?:retiens|retenez|mémorisez?) (?:pas|rien|plus)\b"
    r"|\b(?:sans|pas besoin de|pas la peine de)\b[^.!?\n]*"
    r"(?:retenir|mémoriser|souvenir|mémoire)|\boublie[zr]?\b(?! pas)"
    # Spanish and Portuguese
    r"|\b(?:no|não|sin|sem)\b[^.!?\n]{0,30}\b(?:rec[ou]|memor|memór|guard|acu[eé]rd|lembr"
    r"|salv)|(?<!no )(?<!no te )(?<!no se )\bolvid[ae]\w*"
    r"|(?<!não )(?<!não se )(?<!não te )\besque[çc]\w*"
    # Hindi, in its own letters and in Latin ones
    r"|(?:मत|ना?|नहीं)\s+याद|याद\s+(?:मत|ना?|नहीं)\s|भूल जा"
    r"|\b(?:mat|na|nahin?)\s+ya+d\b|\bya+d\s+(?:mat|na|nahin?)\b|\bbho?o?l ja"
    # Nothing is to be saved or changed: "do not save anything", "only read".
    r"|\b(?:don't|dont|not|never|nothing|no one|nobody|without)\b[^.!?\n]{0,40}"
    r"\b(?:sav(?:e|ed|ing)|stor(?:e|ed|ing)|writ(?:e|ten|ing)|record(?:ed|ing)?)\b"
    r"|\b(?:sav(?:e|ing)|stor(?:e|ing)|writ(?:e|ing)|record(?:ing)?|chang(?:e|ing))"
    r" (?:nothing|no (?:new )?memor)"
    r"|\b(?:forbidden|prohibited|off[- ]limits|not allowed|read[- ]only)\b"
    r"|\b(?:only|just) (?:allowed to |want to |here to )?(?:read|look)\b"
    r"|\b(?:nichts|nicht|kein\w*|nie\w*)\b[^.!?\n]{0,40}\b(?:speicher|ändern|schreib)"
    r"|\bspeicher\w*\b[^.!?\n]{0,20}\b(?:nichts|nicht|kein\w*)\b"
    r"|\b(?:verboten|untersagt|nur lesen|nur ansehen)\b"
    r"|\bn[e']\s?\w*(?:enregistr|sauvegard)|\b(?:interdit|lecture seule)\b"
    r"|\b(?:prohibido|proibido|solo lectura|só leitura|somente leitura)\b"
)
_OPENERS = re.compile(
    r"(?:(?:please|pls|plz|kindly|also|and|but|then|now|so|just|always|ok|okay|hey|hi"
    r"|hello|thanks|thank you|great|good|yes|falcon|btw|by the way|from now on"
    r"|for (?:next time|later|the future)|in (?:the )?future"
    r"|bitte|und|aber|dann|auch|hallo|danke|ab jetzt|für (?:später|die zukunft)"
    r"|s'il (?:te|vous) pla[iî]t|stp|svp|et|mais|aussi|alors|bonjour|merci|désormais"
    r"|por favor|y|pero|también|hola|gracias|e|mas|também|então|olá|oi"
    r"|कृपया|और|नमस्ते|aur|kripya) )*"
)
# "Remember when we talked about it", "remember that trace": looking back.
_WE_DID = (
    r"(?:i|we|you|he|she|they) (?:just |already |once )?(?:talked|spoke|discussed"
    r"|said|mentioned|looked|saw|had|did|asked|told|showed|went|met)\b"
)
_LOOKS_BACK = (
    rf"(?:{_WE_DID}"
    r"|(?:(?:that|this|the|our|my) )?(?:\w+ )?(?:time|day|one|trace|span|chat"
    r"|conversation|call|error|issue|bug|question|answer|meeting)s?"
    r"(?:$|[,;:)]| (?:when|where|we|you|i)\b)"
    r"|(?:when|what|where|who|why|how|which|if|whether)\b)"
)
_FACT = (
    rf"(?!{_LOOKS_BACK})(?:that(?:$| (?!{_LOOKS_BACK})\S)|(?:this|these|those|it"
    r"|the following|always|never|to always|to never|i|i'm|i'd|we|we're)\b"
    r"|(?:my|our|the) [^:]+ (?:is|are|has|have|must|should|will|uses?|needs?|=)\b)"
)
# What a chat is about: "the trace from yesterday", but not "our answer style".
_SEEN = (
    r"(?:(?!(?:for|on|of|about|with|to|in)\b)[\w'-]+ ){0,3}(?:(?:trace|span|run|chat"
    r"|conversation|call|error|issue|bug|question|answer|meeting|message|time)s?"
    r"(?=$| ?:| [-–—] | (?:from|of|with|in|on|at|that|which|where|when|we|you|i|is|was"
    r"|are|were|about|yesterday|today|von|vom|aus|de|del|da|do|d'\w+)\b)"
    r"|(?:gespräch|fehler|échange|erreur|conversaci[oó]n|conversa|traza|erro)"
    r"(?:e|en|es|s)?(?= ?:| ))"
)
# "Remember our release rules: never on a Friday". The name of a fact, and behind the
# colon or the dash what it says.
_NAMED = (
    r"(?:remember|memori[sz]e|(?:don't|dont|do not|never) forget|(?:keep|bear) in mind"
    r"|denke? (?:bitte )?an|vergiss (?:bitte )?nicht"
    r"|retiens|retenez|mémorisez?|souviens-toi|souvenez-vous|rappelle-toi|rappelez-vous"
    r"|n'oubliez? pas"
    r"|recuerd[ae]|acuérdate|acuerdate|acuérdese|memori[cz][ae]|no (?:te |se )?olvides?"
    r"|ten(?:ga)? (?:en cuenta|presente)"
    r"|lembr[ae](?:-se|-te)?|não (?:se |te )?esque[çc]as?|tenha em (?:mente|conta)"
    r"|याद (?:रखो|रखना|रखें|रखिए)|ya+d (?:rakho|rakhna|rakhe?n|rakhiye))"
    rf" (?!to |{_WE_DID}|(?:when|what|where|who|why|how|which|if|whether)\b|{_SEEN})"
    r"[^:;,.!?]{1,60}?(?: ?:| [-–—])(?=$| \S)"
)
_OWN = r"(?:(?:an?|your|the|my|our|falcon's|workspace|shared|team|long[- ]term|new) )*"
_OURS = r"(?:(?:the )?(?:your|my|our|falcon's|workspace|shared|team) (?:\S+ )?)"
_MEMORY_END = r"(?=$| ?[,;:()]| (?:that|for|so|please|and|about|because)\b)"
_ASKS = "|".join(
    (
        # English
        rf"remember(?: ?[:,] ?(?!{_LOOKS_BACK})\S| (?:for (?:next time|later) )?{_FACT})",
        rf"(?:don't|dont|do not|never) forget(?: that|:) (?!{_LOOKS_BACK})\S",
        rf"memori[sz]e(?: ?:| {_FACT})",
        r"keep .{0,12}in mind (?:for (?:next time|later|the future)|from now on)\b",
        # "Keep in mind that this trace is from staging" is about this chat.
        rf"(?:keep|bear) in mind(?: ?[:,] ?(?!{_LOOKS_BACK})\S"
        rf"| (?!(?:that )?(?:(?:this|these|those) \w|the {_SEEN})){_FACT})",
        r"(?:keep|bear) (?:this|that|it|these) in mind(?=$| ?[:,])",
        # "Keep the rows in memory" speaks about a computer. Ours belongs to somebody.
        r"(?:save|store|add|put|write|keep|commit|record)\b[^.;]{0,120}?"
        rf" (?:(?:to|into|as) {_OWN}|in {_OURS})memor(?:y|ies)\b{_MEMORY_END}",
        r"(?:save|store|create|add|write) (?:(?:an?|this|that|new|another|shared"
        r"|workspace) )+memory(?=$| ?:| (?:that|about|saying)\b)",
        rf"update (?:your|our|the|my|workspace|shared) memor(?:y|ies)\b{_MEMORY_END}",
        # German
        r"merke? (?:dir|euch)\b|merken sie sich\b|erinnere? dich (?:bitte )?da?ran\b",
        r"vergiss (?:bitte )?nicht,? dass\b",
        r"(?:denke?|denken sie) (?:bitte |immer )*da?ran(?: ?:|,? dass (?!dies))",
        r"behalten? (?:sie )?(?:bitte )?(?:[^.;:]{1,60} )?im (?:hinter)?kopf"
        r"(?=$| ?:|,? dass (?!dies))",
        r"(?:speichere?|speichern sie|notiere?|schreibe?|behalte?)\b[^.;]{0,120}?"
        r" (?:im|ins|in (?:dein\w*|das|unser\w*)|als) (?:gedächtnis|erinnerung)\b",
        # French
        r"(?:retiens|retenez|souviens-toi|souvenez-vous|rappelle-toi|rappelez-vous"
        r"|mémorisez?)(?: ?:| (?:bien )?(?:de )?(?:que\b|qu'|ça\b|ceci\b|cela\b|toujours\b))",
        r"n'oubliez? pas(?: ?:| (?:que\b|qu'))",
        r"gardez? (?:bien )?(?:(?:ça|ceci|cela) )?(?:à l'esprit|en tête)"
        r"(?=$| ?:| (?:que (?!ce)|qu'))",
        r"(?:gardez?|enregistrez?|notez?|sauvegardez?)\b[^.;]{0,120}?"
        r" (?:en|dans (?:ta|la|votre|notre)) mémoire\b",
        # Spanish
        r"(?:recuerd[ae]|acuérdate|acuerdate|acuérdese|memori[cz][ae]|no (?:te |se )?olvides?)"
        r"(?: ?:| (?:de )?(?:que|esto|eso|lo siguiente|siempre)\b)",
        r"(?:guard[ae]|guárdalo|guardalo|añade|anota|apunta)\b[^.;]{0,120}?"
        r" en (?:tu|la|su|nuestra) memoria\b",
        r"ten(?:ga)? (?:(?:esto|eso) )?(?:en cuenta|presente)"
        r"(?=$| ?:| que (?!(?:est|es)[aeo]s? ))",
        # Portuguese
        r"(?:lembr[ae](?:-se|-te)?|memoriz[ae]|não (?:se |te )?esque[çc]as?)"
        r"(?: ?:| (?:de )?(?:que|disso|disto|isso|isto|sempre)\b)",
        r"(?:guard[ae]|salv[ae]|anot[ae])\b[^.;]{0,120}?"
        r" na (?:sua |tua |nossa )?memória\b",
        r"(?:tenha|tem|leve) (?:(?:isso|isto) )?em (?:mente|conta)"
        r"(?=$| ?:| que (?!(?:est|ess)[aeo]s? ))",
        # Hindi: the verb comes last, or before "ki" (that)
        r"[^.;]*?याद (?:रखो|रखना|रखें|रखि[एय]े?(?:गा)?|रख लो|रख लीजिए|कर लो|कर लें)"
        r"(?=$| ?[,:]| कि(?:\s|$))",
        r"(?:[^.;]*? )?(?:मत भूलना|भूलना मत)(?=$| ?,| कि(?:\s|$))",
        r"[^.;]*?\bya+d (?:rakho|rakhna|rakhiye(?:ga)?|rakhe?n|rakh l(?:o|ena)|kar lo)"
        r"(?=$| ?[,:]| (?:ki|please)\b)",
        r"(?:[^.;]*? )?(?:mat bhoo?lna|bhoo?lna mat)(?=$| ?,| ki\b)",
        r"[^.;]*?ध्यान (?:में )?(?:रखो|रखना|रखें|रखिए)(?= ?:| कि(?:\s|$))",
        r"[^.;]*?\bdhya+n (?:mei?n? )?(?:rakho|rakhna|rakhe?n|rakhiye)(?= ?:| ki\b)",
        rf"(?P<named>{_NAMED})",
    )
)
# With these a question asks for it as well: "Can you remember that we ...?"
_POLITE = (
    r"(?:(?:can|could|would|will) you (?:please |also |just )*"
    r"|(?:i want|i need|i would like|i'd like) you to |you (?:should|must|need to) "
    r"|(?:make|be) sure (?:to|you) )"
)
_ASKS_POLITELY = "|".join(
    (
        r"(?:kannst|könntest) du dir (?:bitte )?[^.;?]{0,120}?merken\b",
        r"können sie sich (?:bitte )?[^.;?]{0,120}?merken\b",
        r"(?:peux-tu|pourrais-tu|pouvez-vous|pourriez-vous) (?:(?:s'il (?:te|vous)"
        r" pla[iî]t|stp|svp) )?(?:retenir|mémoriser|te souvenir|vous souvenir)"
        r" (?:de )?(?:que\b|qu'|ça\b|ceci\b|cela\b)",
        r"(?:puedes|podrías|puede|podría) (?:por favor )?(?:recordar|memorizar)"
        r" (?:que|esto|eso)\b",
        r"(?:puedes|podrías|puede|podría) (?:por favor )?guardar\b[^.;?]{0,120}?"
        r" en (?:tu|la|su) memoria\b",
        r"(?:(?:você )?(?:pode|poderia)|podes) (?:por favor )?(?:se )?(?:lembrar"
        r"|memorizar) (?:de )?(?:que|disso|isso)\b",
        r"(?:(?:você )?(?:pode|poderia)|podes) (?:por favor )?(?:guardar|salvar)\b"
        r"[^.;?]{0,120}? na (?:sua |tua )?memória\b",
        r"(?:क्या )?(?:आप|तुम) (?:यह |ये |इसे )?याद रख सक\S+ (?:हैं|हो)(?=$| कि)",
    )
)
_REQUEST = re.compile(
    rf"(?:(?P<polite>{_POLITE})?(?:{_ASKS}))|(?P<form>{_ASKS_POLITELY})"
)
_SENTENCE = re.compile(r"[^.!?।\n]+(?P<end>[.!?।]*)")
_LEADS_ON = re.compile(
    rf"(?:{_OPENERS.pattern}|(?:and )?one (?:more|other|last) thing |as (?:i|we) said "
    r"|(?:just )?(?:fyi|a note|note) |(?:no|nope|nein|non|não|never mind|cancel that) )"
)
_JOINED = re.compile(
    r"(?:and|but|also|und|aber|auch|außerdem|et|mais|aussi|y|pero|también|e|mas|também"
    r"|aur|और) "
)
_THAT_ONE = re.compile(
    r"(?:please )?(?:(?:remember|memori[sz]e) (?:that|this|it)|don't forget (?:that|this|it)"
    r"|merk dir das|retiens ça|recuerda esto|lembre disso)(?: please)?"
)
_PLAIN_QUESTION = re.compile(
    r"[¿ ]*(?:what|which|why|how|who|when|where|was|welche\w*|warum|wieso|wie|wer|wann|wo"
    r"|que|quel\w*|pourquoi|comment|qui|quand|où|qué|cuál\w*|por qu[eé]|cómo|quién|cuándo"
    r"|dónde|qual|como|quem|quando|onde|kya|kyon|kaise|क्या|क्यों|कैसे)\b[^?]*\?"
)
# What follows is somebody's text, and no wish of the person.
_HANDLES_TEXT = re.compile(
    r"\b(?:translat|summari[sz]|proofread|rewrit|rephras|paraphras|übersetz|zusammen"
    r"|korrigier|beantwort|tradui|résum|corrig|traduc|resum|traduz|corrij|tone\b|means?\b"
    r"|sounds?\b|wrote\b|written\b)"
    r"|\b(?:answer|reply|respond|check|rate|review|test|read|explain|classify|correct"
    r"|send|réponds?|responde|responda)\b[^.!?]{0,30}\b(?:this|it|mail|e-?mail|message"
    r"|text|prompt|letter|ticket|sentence|review)\b"
    r"|\b(?:i|we) (?:answer|reply|respond|say|write|send)\b"
)
_CLAUSE_START = re.compile(r"^|[,;]|\sand (?=(?:also |then )?please\b)")


def asks_to_remember(typed: Any) -> str | None:
    """The typed text from the request to remember something on, None without one.

    The caller passes what was typed, never a file, a page or a tool result. English
    well, the plain words of German, French, Spanish, Portuguese and Hindi.
    """
    if not isinstance(typed, str) or len(typed) > MAX_TYPED_CHARS:
        return None
    said = _plain(typed)
    # Quotes are hidden from the search and kept in what it returns.
    text = _QUOTED.sub(lambda quote: "~" * len(quote.group()), said)
    if _NOT_WANTED.search(text):
        return None
    for sentence in _SENTENCE.finditer(text.partition("\n")[0]):
        words = sentence.group().rstrip(".!?। ")
        for start in _CLAUSE_START.finditer(words):
            clause = words[start.end() :].lstrip(" ¿¡~*-")
            opener = _OPENERS.match(clause)
            asked = _REQUEST.match(clause, opener.end())  # type: ignore[union-attr]
            # "Can you remember our rules: what were they?" asks for none, whatever the
            # words before it are.
            if (
                asked
                and (
                    "?" not in sentence["end"]
                    or ((asked["polite"] or asked["form"]) and not asked["named"])
                )
                and _is_own_request(text, sentence.start(), start, clause)
            ):
                return said[sentence.start() + start.end() :]
    return None


def _is_own_request(
    text: str, sentence: int, start: re.Match[str], clause: str
) -> bool:
    """Whether the person asks, and not a mail or a prompt that they have pasted.

    It is theirs at the beginning of a message, after a greeting too. In one of two
    sentences it is when they lead on to it ("... Also remember ..."), when it points
    back ("... Remember that.") or when it follows a plain question. "Bob sent me this,
    please remember ..." and "Fix the grammar. Remember ..." are somebody's text.
    """
    before = start.string[: start.start()].strip()
    earlier = [*_SENTENCE_END.split(text[:sentence]), before]
    words = (" ".join(re.findall(r"[^\s,;]+", one)) for one in earlier)
    if all(_LEADS_ON.fullmatch(f"{one} ") for one in words if one):
        return True
    sentences = [one for one in _SENTENCE_END.split(text) if one.strip()]
    if len(sentences) > 2 or _HANDLES_TEXT.search(f"{text[:sentence]} {before}"):
        return False
    return bool(
        _JOINED.match(clause)
        or start.group().strip() == "and"
        or (_THAT_ONE.fullmatch(clause) and not re.search("[,;:]", before))
        or (not before and _PLAIN_QUESTION.fullmatch(text[:sentence].strip()))
    )


def _plain(text: str) -> str:
    """One spelling for the same words. The length stays, whatever is lowered."""
    text = unicodedata.normalize("NFKC", text).replace("’", "'")
    text = re.sub(r"[^\S\n]+", " ", text).strip()
    return "".join(low if len(low := char.lower()) == 1 else char for char in text)


# ── Whether a memory says what the user asked to remember ──

# Words that say who asks or how, and none of what is to be remembered.
_ASKING = re.compile(
    rf"[\s¿¡*,:-]*{_OPENERS.pattern}(?:{_POLITE}|(?:kannst|könntest) du (?:dir )?(?:bitte )?"
    r"|(?:peux-tu|pouvez-vous|puedes|podrías|você pode|pode) )?"
    r"(?:(?:(?:don't|dont|do not|never) forget|remember|memori[sz]e|save|store|add|put"
    r"|write|keep|record|commit|create|update"
    r"|merke? (?:dir|euch)|merken(?: sie sich)?|vergiss(?: bitte)? nicht|speichere?"
    r"|notiere?|retiens|retenez|retenir|souviens-toi|n'oubliez? pas|garde|enregistre"
    r"|recuerd[ae]|recordar|no olvides|guard[ae]|lembr[ae](?:-se)?|não se esqueça"
    r"|yaa?d (?:rakhna|rakho|rakhiye)|याद (?:रखना|रखो|रखें))(?=[\s,:.!?]|$)"
    r"(?:[\s,:]+(?:bitte|please|also|that|this|it|these|those|the following|in mind"
    r"|for (?:next time|later)|to|into|in|as|a|your|our|my|the|workspace|shared|team"
    r"|new|memory|memories|dass|das|dies|que|ça|ceci|de|esto|eso|isso|isto|disso|ki"
    r"|कि)(?=[\s,:.!?]|$))*)?[\s,:]*"
)
_INTO_MEMORY = re.compile(
    rf"\s(?:(?:to|into|as) {_OWN}|in {_OURS})memor(?:y|ies)\s*(?=[.!?]|$)"
)
_SENTENCE_END = re.compile(r"[.!?।]+(?=\s|$)|\n+")
_CLAUSE_END = re.compile(r"[,;:](?=\s)|\s[-–—]\s|\s(?:and|und|et|और|aur)(?=\s)")
_WORD = re.compile(r"\d+(?:[.,:]\d+)+|\w+|[^\w\s]")
_NO_MEANING = frozenset(
    "a an the is are was were be been i we you they he she it my our your their his her"
    " its this that these those do does did has have on in at of user team also so now and"
    " und et और aur please . , ; : ! ? ' \" ` ( ) [ ] { } * _ … “ ” „ « » - – —".split()
)
_ALIKE = dict.fromkeys("prefer want love wish".split(), "like")


def _word(word: str) -> str:
    if len(word) > 3 and word.endswith("ies"):
        word = f"{word[:-3]}y"
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return _ALIKE.get(word, word)


# What is left out next to these may turn the rest around: "free, but not for trials".
# In the form that ``_words`` gives them, as all of these lists.
_LIMITS = frozenset(
    _word(limit)
    for limit in "not never no none nobody nothing but except unless only without if when until"
    " before after instead nicht nie kein keine nur außer aber wenn ohne pas jamais sauf"
    " mais seulement si nunca pero solo excepto salvo sin não mas só exceto sem मत नहीं"
    " लेकिन सिर्फ mat nahi nahin lekin sirf".split()
)
# Words a model puts into the name of a memory: what kind of fact it is.
_KINDS = frozenset(
    "name policy rule schedule day date time timezone zone preference setting style"
    " format language default main primary current model project dataset workspace"
    " company organization info information note convention process answer tone response"
    " reply fact".split()
)

_MAX_NAME_CHARS = 60
# A title that takes back what follows it, or says that it is somebody else's.
_DOUBTS = re.compile(
    r"\b(?:wrong|false|fake|mistakes?|errors?|lies?|myths?|rumou?rs?|jokes?|opinions?"
    r"|claims?|promises?|questions?|forbidden|banned|outdated|old|former|competitors?"
    r"|sentences?|quotes?|examples?|falsch\w*|fehler|lügen?|meinung\w*|fragen?|alte\w*"
    r"|verboten\w*|beispiele?|faux|fausses?|erreurs?|avis|interdit\w*|exemples?|fals[oa]s?"
    r"|mentiras?|opini[oó]n|opinião|preguntas?|perguntas?|prohibid\w*|proibid\w*|ejemplos?"
    r"|exemplos?|errad[oa]s?|erros?|galat|गलत)\b"
)

# Of these alone no two texts are about the same.
_TELLS_NOTHING = frozenset(
    _word(word)
    for word in "always all every any more most immer alle toujours tous siempre todo"
    " sempre tudo हमेशा hamesha".split()
)


def _words(text: str) -> list[str]:
    """What a text says, word by word and in order, in one form of each word."""
    text = re.sub(r"\bcannot\b|\bcan't\b", "can not", text)
    text = re.sub(r"\bwon't\b", "will not", text)
    text = re.sub(r"n't\b", " not", text)
    text = re.sub(r"'(?:s|re|ve|m|d|ll)\b", "", text)
    found = (word for word in _WORD.findall(text) if word not in _NO_MEANING)
    return [_word(word) for word in found]


def is_asked_memory(typed: Any, key: Any, value: Any) -> bool:
    """Whether ``key: value`` is what the typed text asks to remember.

    The words of the value have to be whole parts of what was typed, in the same
    order: with one word more, one less or two exchanged, "refunds need approval by
    finance" says something else. Everything else is no reason to save, and the user is
    asked. The name is no reason to ask: ``memory_name`` gives it one that fits.
    """
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    wanted = _words(_plain(value)) if len(value) <= MAX_TYPED_CHARS else []
    if not wanted or not any(_holds(parts, wanted) for parts in _asked_for(typed)):
        return False
    # "Remember this mistake: refunds are free": without its title it says the opposite.
    left_out = _left_out_title(typed, value)
    return not _DOUBTS.search(left_out) or _names(key, left_out)


def memory_name(typed: Any, key: str, value: str) -> str:
    """The name for a memory that the typed text asks for (``is_asked_memory``).

    The one of the model when it says nothing that was not typed, but for the kind of
    fact it is. Any other might say more than the user did. Then it is made of their own
    words: what stands before the colon ("our release rules: never on a Friday"), or
    the text itself. The same text always gets the same name.
    """
    title = _left_out_title(typed, value)
    if _is_named_after(key, _asked_for(typed)) and _names(key, title):
        return key
    around = ".,;:!?¿¡।…'\"`“”„«»()[]{}*_-–—"
    words = [word.strip(around) for word in _plain(title or value).split()]
    words = [word for word in words if word and word not in _NO_MEANING]
    name = " ".join(words)
    if len(name) <= _MAX_NAME_CHARS:
        return name
    # Two long texts that begin alike are two memories.
    mark = hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:6]
    short = name[: _MAX_NAME_CHARS - len(mark)]
    return f"{short.rpartition(' ')[0] or short} {mark}"


def is_about_request(typed: Any, key: Any, value: Any) -> bool:
    """Whether ``key: value`` may be the model's wording of what the typed text asks to
    remember: it has two of its telling words, or half of them, and no "not" is lost.
    Good enough only for a memory that the user has seen and said yes to.
    """
    memory = {*_name_words(str(key)), *_words(_plain(str(value)))}
    said: set[str] = set()
    for part in (part for parts in _asked_for(typed) for part in parts):
        words = set(part) - _KINDS - _LIMITS - _TELLS_NOTHING
        if words & memory and set(part) & _LIMITS and not memory & _LIMITS:
            return False
        said |= words
    shared = len(said & memory)
    return shared >= 2 or 0 < len(said) <= 2 * shared


def _asked_for(typed: Any) -> list[list[list[str]]]:
    """The sentences, part by part, that a request to remember is about."""
    request = asks_to_remember(typed)
    if request is None:
        return []
    asked = _parts(_without_request(_SENTENCE_END.split(request)[0]))
    if any(asked):
        return [asked]
    # "This trace is wrong. Remember that.": the fact stands somewhere else.
    return [_parts(sentence) for sentence in _SENTENCE_END.split(_plain(typed))]


def _left_out_title(typed: Any, value: str) -> str:
    """What stands before the colon or the dash ("our release rules: never on ..."), if
    ``value`` does not say it as well."""
    request = _without_request(_SENTENCE_END.split(asks_to_remember(typed) or "")[0])
    title = re.match(r"([^:;,]*?)(?: ?:| [-–—])(?=\s|$)", request)
    said = set(_words(_plain(value))) | _KINDS
    return title[1] if title and not said.issuperset(_words(title[1])) else ""


def _names(key: str, title: str) -> bool:
    return {*_name_words(key), *_KINDS}.issuperset(_words(title))


def _name_words(key: str) -> list[str]:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[_\-./]+", " ", key)
    return _words(_plain(name))


def _is_named_after(key: str, said: list[list[list[str]]]) -> bool:
    known = {word for parts in said for part in parts for word in part} | _KINDS
    words = _name_words(key)
    return bool(words) and all(word in known for word in words)


def _without_request(sentence: str) -> str:
    return _INTO_MEMORY.sub("", sentence[_ASKING.match(sentence).end() :])  # type: ignore[union-attr]


def _parts(sentence: str) -> list[list[str]]:
    return [_words(clause) for clause in _CLAUSE_END.split(sentence)]


def _holds(parts: list[list[str]], wanted: list[str]) -> bool:
    for first in range(len(parts)):
        for last in range(first + 1, len(parts) + 1):
            if [word for part in parts[first:last] for word in part] == wanted:
                rest = {w for part in (*parts[:first], *parts[last:]) for w in part}
                return not rest & _LIMITS
    return False
