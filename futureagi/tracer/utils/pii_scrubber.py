"""
PII Scrubber — Presidio-powered server-side PII redaction.

Replaces detected PII with <ENTITY_TYPE> tokens (e.g., <EMAIL_ADDRESS>).
Low-level helpers preserve their historical fail-open behavior for explicit
callers.  Batch ingestion never stores a raw value of a project that enables PII
redaction: a value that can never be scanned (too long, undecodable) is stored
as ``UNSCANNABLE_VALUE``, and when the engines are unavailable or fail for any
other reason, the batch is rejected before anything is stored. Trace ingestion
then retries it a bounded number of times.
"""

import base64
import binascii
import json
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

import structlog

from tracer.utils.skill_attributes import (
    LANGFUSE_SKILLS,
    NATIVE_AVAILABILITY,
    READ_NAME,
)

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Lazy singleton initialisation — engines are created on first use so that
# import-time failures don't block startup when Presidio/spaCy isn't installed.
#
# ``_INIT_FAILED`` is a process-lifetime latch.  Because batch ingestion fails
# closed when the engines are unavailable, the latch is only set for failures
# that cannot resolve without a rebuild/restart (see ``_is_permanent_init_error``).
# Anything else (OOM during model load, transient file contention, ...) is
# retried on the next call instead of turning into a per-worker outage.
# ---------------------------------------------------------------------------
_analyzer = None
_anonymizer = None
_INIT_FAILED = False

# spaCy's error code for "model package not installed / not a valid path".
_SPACY_MISSING_MODEL_CODE = "E050"
# spaCy's error code for text longer than the model's ``max_length``.
_SPACY_TEXT_TOO_LONG_CODE = "E088"
# What a value of a PII-enabled project becomes when it can never be scanned.
UNSCANNABLE_VALUE = "[REDACTED: could not be scanned]"
# Replaces a content value of a project whose redaction mode is ``hide_io``
# (``pii_hide_io``). The collector and the shared trace view write the same text.
HIDDEN_IO = "[hidden: io]"


def _is_permanent_init_error(exc: BaseException) -> bool:
    """Return True for engine-init failures that will never succeed in this process.

    * ``ImportError`` — presidio / spaCy not installed (``pii`` extra missing).
    * spaCy ``OSError`` E050 — the ``en_core_web_sm`` model package is absent.
    """
    if isinstance(exc, ImportError):
        return True
    if isinstance(exc, OSError) and _SPACY_MISSING_MODEL_CODE in str(exc):
        return True
    return False


def _ensure_engines() -> bool:
    """Lazily initialise Presidio engines. Returns True if ready."""
    global _analyzer, _anonymizer, _INIT_FAILED  # noqa: PLW0603
    if _INIT_FAILED:
        return False
    if _analyzer is not None and _anonymizer is not None:
        return True
    try:
        from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer
        from presidio_anonymizer import AnonymizerEngine

        # Custom recognizer for API keys (sk-live-..., pk_test-..., etc.)
        api_key_recognizer = PatternRecognizer(
            supported_entity="API_KEY",
            name="api_key_recognizer",
            patterns=[
                Pattern(
                    name="api_key",
                    regex=r"\b(?:sk|pk)[-_](?:live|test|prod)[-_][A-Za-z0-9]{20,}\b",
                    score=0.9,
                ),
            ],
        )

        from presidio_analyzer.nlp_engine import NlpEngineProvider

        nlp_config = {
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
        }
        nlp_engine = NlpEngineProvider(nlp_configuration=nlp_config).create_engine()
        analyzer = AnalyzerEngine(nlp_engine=nlp_engine)
        analyzer.registry.add_recognizer(api_key_recognizer)
        anonymizer = AnonymizerEngine()
    except Exception as exc:
        permanent = _is_permanent_init_error(exc)
        if permanent:
            _INIT_FAILED = True
        logger.warning(
            "pii_scrubber_init_failed",
            permanent=permanent,
            will_retry=not permanent,
            exc_info=True,
        )
        return False

    # Only publish both engines once both initialised, so a failure between
    # the two can never leave a half-initialised singleton behind.
    _analyzer = analyzer
    _anonymizer = anonymizer
    logger.info("pii_scrubber_engines_initialized")
    return True


# ---------------------------------------------------------------------------
# Entity → replacement-token mapping.
# Presidio built-in entity types → our <TOKEN> convention.
# ---------------------------------------------------------------------------
_ENTITY_OPERATORS = {
    "EMAIL_ADDRESS": "replace",
    "PHONE_NUMBER": "replace",
    "CREDIT_CARD": "replace",
    "US_SSN": "replace",
    "IP_ADDRESS": "replace",
    "IBAN_CODE": "replace",
    "CRYPTO": "replace",
    "API_KEY": "replace",
}

# Map Presidio entity types to our token names
_TOKEN_NAMES = {
    "EMAIL_ADDRESS": "<EMAIL_ADDRESS>",
    "PHONE_NUMBER": "<PHONE_NUMBER>",
    "CREDIT_CARD": "<CREDIT_CARD>",
    "US_SSN": "<SSN>",
    "IP_ADDRESS": "<IP_ADDRESS>",
    "IBAN_CODE": "<IBAN_CODE>",
    "CRYPTO": "<CRYPTO>",
    "API_KEY": "<API_KEY>",
}


def _get_operator_config() -> dict:
    """Build Presidio operator config dict."""
    from presidio_anonymizer.entities import OperatorConfig

    return {
        entity: OperatorConfig(
            "replace", {"new_value": _TOKEN_NAMES.get(entity, f"<{entity}>")}
        )
        for entity in _ENTITY_OPERATORS
    }


# ---------------------------------------------------------------------------
# Content-key heuristic — only scan attribute values that are likely to
# contain user content (messages, input/output values).  Skip structural
# keys like model names, span kinds, roles, etc.
#
# Conversion stores the values of the ``fi.llm.*`` and ``raw.*`` keys in
# ``_CONTENT_KEYS_EXACT`` as a span's input and output; ``query`` and
# ``response`` are where the adapters copy the last user message and the first
# output message.  The OTel GenAI adapter keeps ``gen_ai.*`` attributes as sent;
# the ones listed here hold model or user text or personal data: tool-call
# arguments and results, tool and agent descriptions and tool definitions,
# system instructions, model choice text, audio and voice transcripts, call
# summaries, caller and callee phone numbers, retrieval and reranker queries and
# documents, computer-use text and results, evaluation explanations and
# guardrail results and rewritten output.  Ids, counts, costs, token usage,
# model names, durations, request parameters, URLs and media are left out.
# Every key in the set is matched by its whole name in any letter case (the set
# holds lower-case names), before the other rules, so no structural suffix can
# exclude it and siblings such as ``fi.llm.input_messages`` keep the handling
# the rules below give them.
#
# A tool call's ``.function.arguments`` hold model or user text, so they are
# content under any prefix, including one with no other content marker, and
# are not among the structural suffixes; ``.function.name`` is.
# ---------------------------------------------------------------------------
_CONTENT_KEYS_EXACT = frozenset(
    {
        "fi.llm.input",
        "fi.llm.output",
        "raw.input",
        "raw.output",
        "query",
        "response",
        "gen_ai.choice",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.tool.description",
        "gen_ai.tool.definitions",
        "gen_ai.agent.description",
        "gen_ai.system_instructions",
        "gen_ai.audio.transcript",
        "gen_ai.voice.transcript",
        "gen_ai.voice.summary",
        "gen_ai.voice.from_number",
        "gen_ai.voice.to_number",
        "gen_ai.retrieval.query",
        "gen_ai.retrieval.documents",
        "gen_ai.reranker.query",
        "gen_ai.reranker.input_documents",
        "gen_ai.reranker.output_documents",
        "gen_ai.computer_use.text",
        "gen_ai.computer_use.result",
        "gen_ai.evaluation.explanation",
        "gen_ai.guardrail.result",
        "gen_ai.guardrail.modified_output",
        # A skill name taken from a tool call's arguments, which are content.
        READ_NAME,
        # Native skill availability under the key it is sent with, which is how
        # the single-span path stores it; see ``_scrub_skill_metadata``.
        NATIVE_AVAILABILITY,
        # Names other conventions use for the attributes above.
        "llm.tools",
        "audio.transcript",
        "retrieval.documents",
        "reranker.query",
        "reranker.input_documents",
        "reranker.output_documents",
    }
)

_CONTENT_KEY_SUBSTRINGS = (
    "input.value",
    "output.value",
    ".content",
    ".text",
    ".body",
    "message",
    "user.query",
    "completion",
    "prompt",
    "function.arguments",
)

_STRUCTURAL_KEY_SUFFIXES = (
    ".role",
    ".kind",
    ".model",
    ".name",
    ".type",
    ".status",
    ".finish_reason",
    ".tool_call_id",
    ".function.name",
    ".embedding.model",
)


def _is_content_key(key: str) -> bool:
    """Return True if *key* is likely to contain user-generated text."""
    lower = key.lower()
    if lower in _CONTENT_KEYS_EXACT:
        return True
    # Fast reject — structural keys never contain PII worth scanning.
    if any(lower.endswith(suffix) for suffix in _STRUCTURAL_KEY_SUFFIXES):
        return False
    return any(sub in lower for sub in _CONTENT_KEY_SUBSTRINGS)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class PIIScrubError(RuntimeError):
    """A batch of a PII-enabled project could not be scrubbed. Never carries a value."""


def _unscannable_reason(exc: BaseException) -> str | None:
    """Why this input fails on every attempt, or None for a failure a retry may clear.

    * spaCy ``ValueError`` E088: the text is longer than the model's limit.
    * ``UnicodeError``: the value cannot be encoded or decoded.
    """
    if isinstance(exc, UnicodeError):
        return "undecodable"
    if isinstance(exc, ValueError) and _SPACY_TEXT_TOO_LONG_CODE in str(exc):
        return "too_long"
    return None


def scrub_pii_in_string(text: str, *, strict: bool = False) -> str:
    """Analyse and anonymize PII in *text* using Presidio.

    Best effort by default: a failure returns *text* unchanged. With *strict*,
    no failure returns *text*: input that fails on every attempt (too long,
    undecodable) becomes ``UNSCANNABLE_VALUE``, and any other failure raises
    ``PIIScrubError`` so the caller can retry.
    """
    if not text or not _ensure_engines():
        return text
    try:
        # Ready engines (checked above) include the analyzer.
        analyzer = _analyzer
        assert analyzer is not None
        results = analyzer.analyze(
            text=text,
            language="en",
            entities=list(_ENTITY_OPERATORS.keys()),
        )
        if not results:
            return text
        anonymized = _anonymizer.anonymize(
            text=text,
            analyzer_results=results,
            operators=_get_operator_config(),
        )
        return anonymized.text
    except Exception as exc:
        if strict:
            reason = _unscannable_reason(exc)
            if reason is not None:
                # A retry would fail the same way and drop the rest of the batch with
                # it: mask this value and keep the others. Neither the log nor the
                # error ever carries the value.
                logger.warning("pii_scrub_value_masked", reason=reason)
                return UNSCANNABLE_VALUE
            # `from None`: the original exception's text can quote the value, and a
            # chained cause travels with this error into logs and task failures.
            raise PIIScrubError(
                f"PII redaction failed ({type(exc).__name__}); the value is not stored."
            ) from None
        logger.warning("pii_scrub_string_failed", exc_info=True)
        return text


IdSigner = Callable[[str], str]


def id_token(name: str, value: str, sign: IdSigner | None) -> str:
    """Render an id token. Without a signer, it identifies only the entity."""
    return f"<{name}>" if sign is None else f"<{name}:{sign(value)}>"


def scrub_pii_in_id(text: str, sign: IdSigner | None) -> str:
    """Replace findings in an id with plain or project-keyed entity tokens.

    Strict, like ``scrub_pii_in_string(strict=True)``: text that can never be
    scanned (too long, undecodable) becomes one token (``<UNSCANNABLE>``
    in plain mode, ``<UNSCANNABLE:digest>`` when keyed),
    and any other failure raises ``PIIScrubError``, as do unavailable engines.
    Neither the log nor the error ever carries the value.
    """
    if not text:
        return text
    if not _ensure_engines():
        raise PIIScrubError(
            "PII redaction is enabled, but its engines are unavailable. "
            "Rebuild the backend image with EXTRAS=pii."
        )
    try:
        # Ready engines (checked above) include the analyzer.
        analyzer = _analyzer
        assert analyzer is not None
        results = analyzer.analyze(
            text=text,
            language="en",
            entities=list(_ENTITY_OPERATORS.keys()),
        )
        hits = [(r.entity_type, r.start, r.end, r.score) for r in results]
    except Exception as exc:  # noqa: BLE001 - analyzer boundary, the value is refused
        reason = _unscannable_reason(exc)
        if reason is None:
            # `from None`: the original exception's text can quote the value.
            raise PIIScrubError(
                f"PII redaction failed ({type(exc).__name__}); the value is not stored."
            ) from None
        logger.warning("pii_scrub_value_masked", reason=reason)
        return id_token("UNSCANNABLE", text, sign)
    # Replace merged findings from the end so earlier offsets remain valid.
    for finding in reversed(_without_overlaps(text, hits)):
        name = finding.replacement.strip("<>")
        token = id_token(name, finding.value, sign)
        text = text[: finding.start] + token + text[finding.end :]
    return text


# Names and places are personal data once a conversation becomes test text,
# though ingestion's opt-in scrubbing leaves them in the trace.
_FINDABLE_ENTITIES = (*_ENTITY_OPERATORS, "PERSON", "LOCATION")

# Replacement token -> entity type mapping for all entities redaction can emit.
REDACTION_TOKENS: dict[str, str] = {
    **{
        _TOKEN_NAMES.get(entity, f"<{entity}>"): entity for entity in _FINDABLE_ENTITIES
    },
    "<ADDRESS>": "ADDRESS",
}

# What find_pii_basic recognises when Presidio is not installed: values with a
# fixed shape, overlapping matches merged and named for the earlier pattern.
# Names and addresses have no fixed shape, so it cannot find them.
_BASIC_PATTERNS = (
    ("EMAIL_ADDRESS", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    (
        "API_KEY",
        re.compile(r"\b(?:sk|pk)[-_](?:live|test|prod)[-_][A-Za-z0-9]{20,}\b"),
    ),
    ("CREDIT_CARD", re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")),
    ("US_SSN", re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")),
    (
        "IP_ADDRESS",
        re.compile(
            r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])"
        ),
    ),
    (
        "PHONE_NUMBER",
        re.compile(
            r"(?<![\w+])(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?!\w)"
        ),
    ),
)


@dataclass(frozen=True)
class PiiFinding:
    """One value redaction would replace: where it sits in the text, what kind
    of value it is, and the token that would replace it."""

    entity: str
    start: int
    end: int
    value: str
    replacement: str


def find_pii(
    texts: Sequence[str], *, start_may_be_cut: bool = False
) -> list[list[PiiFinding]] | None:
    """The personal data Presidio finds in each of *texts*, in order and
    without overlaps (overlapping hits merge into one finding named for the
    likelier reading), analysed in one batch. ``None`` when nothing could look:
    the engines are missing or the analysis failed. Unlike the scrubbers, this
    does not fail open, so a caller can tell "nothing found" from "not looked
    at". A name the model reads into a reference ID or token (an order number,
    a tool-call id, a session label) is not reported unless the token looks
    like a secret or a joined name, or touches the end of the text, where it
    may have been cut, or its start when *start_may_be_cut* (a scan window
    that starts inside a text), or touches a marker a recorded turn put in
    place of media or a long base64 run, which may have taken part of it; see
    ``_is_reference_id`` and ``_settle_findings``. Every other entity is."""
    if not any(texts):
        return [[] for _ in texts]
    if not _ensure_engines():
        return None
    try:
        from presidio_analyzer import BatchAnalyzerEngine

        results = list(
            BatchAnalyzerEngine(analyzer_engine=_analyzer).analyze_iterator(
                list(texts),
                language="en",
                entities=list(_FINDABLE_ENTITIES),
                batch_size=64,
            )
        )
    except Exception:
        logger.exception(
            "pii_find_failed", values=len(texts), chars=sum(len(t) for t in texts)
        )
        return None
    return [
        _settle_findings(text, list(analyzed), start_may_be_cut=start_may_be_cut)
        for text, analyzed in zip(texts, results, strict=True)
    ]


def find_pii_basic(texts: Sequence[str]) -> list[list[PiiFinding]]:
    """What a fixed-shape match finds in each of *texts*: emails, API keys,
    card numbers (that pass the Luhn check), US SSNs, IP addresses and phone
    numbers. For a server without Presidio; it finds no names or addresses."""
    found = []
    for text in texts:
        hits = []
        for rank, (entity, pattern) in enumerate(reversed(_BASIC_PATTERNS)):
            for match in pattern.finditer(text or ""):
                if entity == "CREDIT_CARD" and not _luhn(match.group()):
                    continue
                hits.append((entity, match.start(), match.end(), float(rank)))
        found.append(_without_overlaps(text or "", hits))
    return found


# The reference-ID rule applies to PERSON findings only. Every other entity,
# places included, is reported as the analyzer finds it.
_ID_RULE_ENTITY = "PERSON"
# The characters of a token around a name finding: ASCII letters, digits and
# the characters reference IDs join their parts with. Anything else ends it
# (whitespace, quotes, dots, colons, "=", "&", "@", apostrophes, accented or
# non-Latin letters, ...), so a name in JSON, a query string, an email address
# or a CJK sentence never joins a longer token.
_ASCII_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_DIGITS = frozenset("0123456789")
_ID_JOINERS = "_-#"
_ID_CHARS = _ASCII_LETTERS | _DIGITS | frozenset(_ID_JOINERS)
# A token at least this long that mixes letters and digits reads as an ID.
_ID_MIN_LENGTH = 8
# Prefixes of provider IDs that traces carry: OpenAI tool-call and
# chat-completion IDs and Anthropic message IDs. Key prefixes are not IDs: they
# are secret shapes (below).
_ID_PREFIXES = ("call_", "chatcmpl-", "msg_")

# Secret shapes. A name finding on a token of one of these shapes is kept, so
# the token stays redacted, even when the token is ID-shaped. The key recognizer
# matches only ``sk``/``pk`` live, test and prod keys; these shapes guard the
# name rule only and add no entity of their own. All match case-sensitively.
#
# Tool-call input and output reach the scan as raw JSON or URL-encoded text, so
# an escape can glue a letter or digit onto a prefix: ``token:\nghp_...`` gives
# the token ``nghp_...`` and ``%20sk-...`` the token ``20sk-...``. So the
# distinctive prefixes and the AWS shape match anywhere in a token, accepting
# the rare word that holds one (``ghs_`` in ``laughs_``). The short ``sk``,
# ``pk`` and ``rk`` match only at a boundary: the start of the token, after a
# joiner, or right after a JSON escape (``\b``, ``\f``, ``\n``, ``\r``, ``\t``,
# ``\uXXXX``), a Python escape (``\xHH``), a URL escape (``%XX``) or a doubly
# URL-encoded one (``%25XX``). The search is run from the character before the
# token, so the escape's backslash or percent sign is seen. Other glue still
# hides a short prefix: quoted-printable (``=3Dsk-``), an ANSI color code
# (``\u001b[32msk-``), URL encoding three or more times, or any other letter
# or digit.
_SECRET_SHAPE = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[bfnrt])|(?<=\\u[0-9A-Fa-f]{4})"
    r"|(?<=\\x[0-9A-Fa-f]{2})|(?<=%[0-9A-Fa-f]{2})|(?<=%25[0-9A-Fa-f]{2}))"
    r"(?:sk|pk|rk)[-_]"  # OpenAI-style keys; Stripe secret/publishable/restricted
    r"|whsec_"  # Stripe webhook signing secrets
    r"|gh[oprsu]_|github_pat_"  # GitHub tokens
    r"|glpat-"  # GitLab personal access tokens
    r"|xox[abposr]-|xapp-"  # Slack tokens and Slack app-level tokens
    r"|npm_"  # npm access tokens
    r"|pypi-"  # PyPI API tokens
    r"|hf_"  # Hugging Face access tokens
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}"  # AWS access key IDs
)
# A JSON Web Token: three base64url segments joined by dots, the first holding
# ``eyJ`` with at least one character after it (the signature may be empty). A
# dot ends a token, so this is read on the run around the token with dots
# included. ``eyJ`` may sit anywhere in the first segment, so an escape glued on
# before it (``neyJ...`` from ``\neyJ...``) does not hide it. The match starts
# only at a segment start and looks ahead for ``eyJ`` inside that segment, which
# keeps the search linear.
_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?eyJ[A-Za-z0-9_-])"
    r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\."
)
_JWT_CHARS = _ID_CHARS | frozenset(".")
# A token at least this long with an upper-case letter, a lower-case letter and
# a digit reads as a random key. Lower-case or hex IDs (UUIDs, trace IDs) do not.
_SECRET_MIN_LENGTH = 32

# One capitalized word, optionally after a surname particle (``McDonald``,
# ``MacLeod``, ``DeLuca``, ``DiMaggio``, ``LaToya``); a single capital (an
# initial); and the parts of a token, split where letters meet digits, so
# ``Doe1985`` is the parts ``Doe`` and ``1985``.
_NAME_PART = re.compile(r"(?:Mac|Mc|D[aeiu]|L[ae])?[A-Z][a-z]+")
_INITIAL = re.compile(r"[A-Z]")
_TOKEN_PART = re.compile(r"[A-Za-z]+|[0-9]+")

# The markers a recorded turn (``tracer.selectors.observe_evidence``) puts in
# place of a data URI and of a run of 200 or more base64 characters, before
# any scan. Neither pattern crosses ``-``, ``_``, ``.`` or ``#``, so a longer
# token can lose a segment to a marker and leave fragments on either side.
MEDIA_MARKER = "[media]"
BINARY_MARKER = "[binary data]"
_TURN_MARKERS = (MEDIA_MARKER, BINARY_MARKER)


def _run(text: str, left: int, right: int, chars: frozenset) -> tuple[int, int]:
    """``text[left:right]`` widened over the *chars* on each side."""
    while left > 0 and text[left - 1] in chars:
        left -= 1
    while right < len(text) and text[right] in chars:
        right += 1
    return left, right


def _looks_like_secret(text: str, left: int, right: int) -> bool:
    """Whether the token ``text[left:right]`` has a secret shape: a secret
    prefix or an AWS access key ID in it (``sk``, ``pk`` and ``rk`` only at a
    boundary, see ``_SECRET_SHAPE``), at least ``_SECRET_MIN_LENGTH``
    characters mixing upper- and lower-case letters and digits with no known
    ID prefix (a ``chatcmpl-`` ID is that long), or part of a JSON Web Token."""
    # From the character before the token: an escape's backslash or "%".
    if _SECRET_SHAPE.search(text[max(left - 1, 0) : right]):
        return True
    token = text[left:right].strip(_ID_JOINERS)
    if (
        len(token) >= _SECRET_MIN_LENGTH
        and not token.startswith(_ID_PREFIXES)
        and any(ch.isupper() for ch in token)
        and any(ch.islower() for ch in token)
        and any(ch in _DIGITS for ch in token)
    ):
        return True
    left, right = _run(text, left, right, _JWT_CHARS)
    return _JWT.search(text[left:right]) is not None


def _in_joined_name(token: str, start: int, end: int) -> bool:
    """Whether the finding at ``token[start:end]`` overlaps two adjacent parts
    of *token* joined by one ``_`` or ``-``, the second one capitalized word
    and the first one too or an initial (``Jane_Doe`` in ``Jane_Doe_2024``,
    ``Jane_Doe1985``, ``Jane_McDonald_42`` and ``J_Smith_2024``)."""
    parts = _TOKEN_PART.finditer(token)
    return any(
        token[a.end() : b.start()] in ("_", "-")
        and (_NAME_PART.fullmatch(a.group()) or _INITIAL.fullmatch(a.group()))
        and _NAME_PART.fullmatch(b.group())
        and a.start() < end
        and start < b.end()
        for a, b in pairwise(parts)
    )


def _touches_marker(
    text: str, left: int, right: int, *, start_may_be_cut: bool = False
) -> bool:
    """Whether the run ``text[left:right]`` touches a marker a recorded turn
    put in place of a long base64 run or a data URI (``_TURN_MARKERS``): one
    ends at *left* or starts at *right*. A cut can split a marker too, so the
    run also touches one when the text after it is a start of a marker that
    reaches the end of *text*, or, when *start_may_be_cut*, the text before it
    is an end of a marker. Only these exact strings count."""
    for marker in _TURN_MARKERS:
        if text.endswith(marker, 0, left) or text.startswith(marker, right):
            return True
        if len(text) - right < len(marker) and marker.startswith(text[right:]):
            return True
        if start_may_be_cut and left < len(marker) and marker.endswith(text[:left]):
            return True
    return False


def _is_reference_id(
    text: str, entity: str, start: int, end: int, *, start_may_be_cut: bool = False
) -> bool:
    """Whether a PERSON finding at ``text[start:end]`` sits on a token shaped
    like a reference ID. The finding must hold only token characters (so no
    whitespace and no letter outside ASCII), and the whole token around it,
    edge joiners stripped, must either mix letters and digits and be at least
    ``_ID_MIN_LENGTH`` long (``e2e-sim55-refund-xkqwz``, ``ORDER-8841-AB``) or
    start with a known ID prefix and go on past it (``call_``). The shape is
    read on the token, not the finding: the model can read a name into part of
    an ID (``refund-xkqwz``). The guards that keep such a finding anyway are
    ``_keeps_name``. Linear in the length of the run around the finding.

    A token that may have been cut is never an ID: one whose run, dots
    included (``_JWT_CHARS``, as a JWT is read), touches the end of *text*,
    or its start when *start_may_be_cut*. A caller can scan text cut at its
    end, and ``cut_clear`` scans a window that can also start inside a token,
    so the prefix, length or JWT shape that made the token a secret may lie
    past the cut. Such a name is settled as without this rule. A caller's
    text never starts at a cut (every cut keeps a prefix), so only
    ``cut_clear`` sets *start_may_be_cut*, for a window that does not start
    the text. A run that touches no edge that may be a cut is bounded there
    by the same characters as in the text it was cut from, so every check
    here and in ``_keeps_name`` reads it the same in both.

    A run that touches a marker a recorded turn put in place of a long base64
    run or a data URI (``_touches_marker``) is never an ID either: the marker
    may have taken a segment of the token (a ``-`` or ``_`` joined key, a JWT
    segment of 200 or more characters), so it is read as cut there. A marker
    that a cut split counts at the text's end, and at its start when
    *start_may_be_cut*."""
    if entity != _ID_RULE_ENTITY or start >= end:
        return False
    if not all(ch in _ID_CHARS for ch in text[start:end]):
        return False
    left, right = _run(text, start, end, _ID_CHARS)
    run_left, run_right = _run(text, left, right, _JWT_CHARS)
    if run_right == len(text) or (start_may_be_cut and run_left == 0):
        return False
    if _touches_marker(text, run_left, run_right, start_may_be_cut=start_may_be_cut):
        return False
    token = text[left:right].strip(_ID_JOINERS)
    if any(token.startswith(p) and len(token) > len(p) for p in _ID_PREFIXES):
        return True
    return (
        len(token) >= _ID_MIN_LENGTH
        and any(ch in _ASCII_LETTERS for ch in token)
        and any(ch in _DIGITS for ch in token)
    )


def _keeps_name(text: str, start: int, end: int) -> bool:
    """Whether a guard keeps a name finding at ``text[start:end]`` on an
    ID-shaped token: the token looks like a secret (``_looks_like_secret``), or
    the finding overlaps a joined capitalized name in it (``_in_joined_name``)."""
    left, right = _run(text, start, end, _ID_CHARS)
    return _looks_like_secret(text, left, right) or _in_joined_name(
        text[left:right], start - left, end - left
    )


def _uncovered(
    start: int, end: int, spans: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """The runs of ``start..end`` that none of the ``(start, end)`` *spans*
    holds, in order."""
    runs = []
    pos = start
    for s, e in sorted(spans):
        if s >= end:
            break
        if e <= pos:
            continue
        if s > pos:
            runs.append((pos, s))
        pos = e
        if pos >= end:
            break
    if pos < end:
        runs.append((pos, end))
    return runs


# The score of a settled finding that no analyzer result of its entity lies
# inside: the top of the analyzer's score range, so it is kept and redacted.
_MISS_SCORE = 1.0


def _span_score(
    hits: Sequence[tuple[str, int, int, float]], entity: str, start: int, end: int
) -> float:
    """The score behind a settled finding of *entity* at ``start..end``, from
    the ``(entity, start, end, score)`` *hits*: the highest of the hits with
    exactly that entity and span; else, as a settle may merge overlapping hits
    into one wider finding, the highest of the hits of *entity* inside the
    span; else ``_MISS_SCORE``. Never raises, so a finding is never skipped."""
    exact = [s for e, a, b, s in hits if e == entity and a == start and b == end]
    if exact:
        return max(exact)
    inside = [s for e, a, b, s in hits if e == entity and start <= a and b <= end]
    return max(inside, default=_MISS_SCORE)


def _settle_findings(
    text: str, found: Sequence[Any], *, start_may_be_cut: bool = False
) -> list[PiiFinding]:
    """The analyzer results *found* on *text* as findings without overlaps,
    after the reference-ID rule, in four passes. *start_may_be_cut* goes to
    ``_is_reference_id`` in each of them.

    (a) Every finding except a name on an ID-shaped token
    (``_is_reference_id``) is settled at its own score, as without this rule:
    the higher score wins where two overlap. A name on an ID-shaped token is
    dropped, so it never hides a value it overlapped, unless a guard keeps it
    (``_keeps_name``). Places are not subject to the rule, so every place
    finding is settled here.

    (b) Each name a guard keeps is added only over the characters that no
    finding so far holds: each run of its text outside them is reported as a
    name finding of its own, and a name wholly inside such a finding adds
    nothing. Guard-kept names are added highest score first, a later one only
    over characters an earlier one did not take.

    (c) All findings are settled once more as without this rule, names on
    ID-shaped tokens included. Each finding of that settle other than such a
    name is added, with its own entity, over the runs of its text that no
    finding so far holds. A name left out of (a) can let a value there knock
    out a third finding that the settle without this rule kept (a kept name
    over a key over a place); this pass gives that finding its characters
    back. Each finding takes its score from ``_span_score``, so one the
    settle merged from several overlapping results is added too.

    (d) Each analyzer result that is not a name, highest score first, is added,
    with its own entity, over the runs of its text that a name on an ID-shaped
    token held in the settle of (c) and that no finding so far holds. A value
    that loses in both settles (a phone that loses to a dropped name in the
    settle of (c) and to a place in (a)) keeps what the dropped name redacted
    of it.

    So every finding of (a) is reported as it is, with its own entity and
    span, and the result redacts every character that the settle without this
    rule redacts, except characters that settle gave to a dropped name on an
    ID-shaped token and that no analyzer result other than a name covers. A
    guard-kept name is redacted in full. A finding added in (b), (c) or (d) is
    reported in parts, around what earlier passes hold (a phone or a key inside
    a secret), and a part can be as short as one joiner. Parts of one value
    touch, so a cut must treat touching findings as one (``cut_clear``)."""
    every = [(r.entity_type, r.start, r.end, r.score) for r in found]
    # (a) Everything but the names on ID-shaped tokens.
    hits = []
    kept_names = []
    for hit in every:
        entity, start, end, _ = hit
        if _is_reference_id(
            text, entity, start, end, start_may_be_cut=start_may_be_cut
        ):
            if _keeps_name(text, start, end):
                kept_names.append(hit)
            continue
        hits.append(hit)
    settled = _without_overlaps(text, hits)
    if len(hits) == len(every):
        # No name on an ID-shaped token: this is the settle without the rule.
        return settled
    taken = [(f.start, f.end) for f in settled]
    parts: list[tuple[str, int, int, float]] = []
    # (b) Guard-kept names, highest score first.
    for entity, start, end, score in sorted(
        kept_names, key=lambda h: (-h[3], h[1], h[2])
    ):
        runs = _uncovered(start, end, taken)
        parts.extend((entity, s, e, score) for s, e in runs)
        taken.extend(runs)
    # (c) What the settle without the rule redacts, names on ID-shaped tokens
    # aside. Its findings never overlap each other.
    held = []
    for f in _without_overlaps(text, every):
        if _is_reference_id(
            text, f.entity, f.start, f.end, start_may_be_cut=start_may_be_cut
        ):
            held.append((f.start, f.end))
            continue
        runs = _uncovered(f.start, f.end, taken)
        score = _span_score(every, f.entity, f.start, f.end)
        parts.extend((f.entity, s, e, score) for s, e in runs)
        taken.extend(runs)
    # (d) What that settle gave to names on ID-shaped tokens, where a value
    # that is not a name covers it.
    for entity, start, end, score in sorted(every, key=lambda h: (-h[3], h[1], h[2])):
        if entity == _ID_RULE_ENTITY:
            continue
        for left, right in held:
            if start < right and left < end:
                runs = _uncovered(max(start, left), min(end, right), taken)
                parts.extend((entity, s, e, score) for s, e in runs)
                taken.extend(runs)
    # The parts never overlap each other or a settled finding, so all are kept.
    return sorted([*settled, *_without_overlaps(text, parts)], key=lambda f: f.start)


# Characters scanned on each side of a cut, so a value the cut would split is seen
# whole: longer than an address, a card or a key that redaction replaces.
STRADDLE_CHARS = 256


def _merged_spans(findings: Sequence[PiiFinding]) -> list[tuple[int, int]]:
    """The ``(start, end)`` spans of *findings*, in order, with findings that
    touch (one ends where the next starts) or overlap joined into one span."""
    spans: list[tuple[int, int]] = []
    for finding in sorted(findings, key=lambda f: (f.start, f.end)):
        if spans and finding.start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], finding.end))
        else:
            spans.append((finding.start, finding.end))
    return spans


def cut_clear(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, moved back before any value
    redaction would replace that the cut would split. Part of an address or a card
    number is too short for redaction to recognise, so no part of one is kept.

    Findings that touch or overlap count as one value: ``find_pii`` can report
    one value in several touching parts (a name on a secret, split around a phone
    number in it), so a cut inside such a group, or on a boundary between two of
    its parts, moves back to the group's start. Findings with at least one
    character between them are cut apart, each on its own. Only the
    STRADDLE_CHARS on each side of the cut are scanned. That window is the text
    ``find_pii`` sees, so a token at its end, or at its start when the window
    does not start the text, may have been cut by it and is never read as an
    ID (``_is_reference_id``); so is one beside a turn marker, whole or split
    by the window's edge (``_touches_marker``)."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    start = max(0, limit - STRADDLE_CHARS)
    window = text[start : limit + STRADDLE_CHARS]
    found = find_pii([window], start_may_be_cut=start > 0)
    hits = (found if found is not None else find_pii_basic([window]))[0]
    cut = limit - start
    spans = _merged_spans(hits)
    end = min([cut, *(left for left, right in spans if left < cut < right)])
    return text[: start + end] if end == cut else text[: start + end].rstrip()


def redact(text: str, findings: Sequence[PiiFinding]) -> str:
    """``text`` with each finding replaced by its token."""
    for finding in sorted(findings, key=lambda f: f.start, reverse=True):
        text = text[: finding.start] + finding.replacement + text[finding.end :]
    return text


def _luhn(number: str) -> bool:
    digits = [int(d) for d in number if d.isdigit()]
    checksum = sum(digits[-1::-2]) + sum(sum(divmod(2 * d, 10)) for d in digits[-2::-2])
    return checksum % 10 == 0


def _without_overlaps(text: str, hits) -> list[PiiFinding]:
    """``(entity, start, end, score)`` hits as findings, in order. Hits that
    overlap, directly or through a chain of others, become one finding covering
    all of them, so no part of any hit is left as it was; it takes the entity of
    the highest-scoring hit, the earliest one on a tie. Hits that only touch stay
    apart."""
    # [start, end, rank of the best hit so far, its entity]; a lower rank is better.
    groups: list[list] = []
    for entity, start, end, score in sorted(hits, key=lambda h: (h[1], h[2])):
        rank = (-score, start, end)
        if groups and start < groups[-1][1]:
            group = groups[-1]
            group[1] = max(group[1], end)
            if rank < group[2]:
                group[2], group[3] = rank, entity
        else:
            groups.append([start, end, rank, entity])
    return [
        PiiFinding(
            entity=entity,
            start=start,
            end=end,
            value=text[start:end],
            replacement=_TOKEN_NAMES.get(entity, f"<{entity}>"),
        )
        for start, end, _, entity in groups
    ]


# Media sent inline: a base64 data URI of image, audio or video media or of
# application/octet-stream, with optional ``;name=value`` parameters. Names,
# values and subtypes are MIME tokens, which hold no ";", ",", "=", "@" or
# whitespace, so a bare ";base64" can never be read as a parameter. The payload
# is the standard base64 alphabet with at most two "=" of padding; its length
# and first bytes are checked in ``_media_payload_start``. No run of characters
# can take the character that ends it, so each run is possessive (giving one
# back never helps), each parameter ends at a ";" and the match is linear in
# the length of the text.
_MIME_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]++"
_MEDIA_DATA_URI = re.compile(
    rf"data:(?P<mime>(?:image|audio|video)/{_MIME_TOKEN}|application/octet-stream)"
    rf"(?:;{_MIME_TOKEN}={_MIME_TOKEN})*"
    r";base64,(?P<payload>[A-Za-z0-9+/]++={0,2})"
)


def _starts_with(*signatures: bytes, offset: int = 0) -> Callable[[bytes], bool]:
    """A check that bytes hold one of *signatures* at *offset*."""

    def check(head: bytes) -> bool:
        return head.startswith(signatures, offset)

    return check


def _riff(form: bytes) -> Callable[[bytes], bool]:
    """A check for a RIFF file of *form*: "RIFF" at 0 and *form* at 8."""

    def check(head: bytes) -> bool:
        return head.startswith(b"RIFF") and head.startswith(form, 8)

    return check


def _mpeg_audio(head: bytes) -> bool:
    """An ID3 tag, or an MPEG audio frame: 0xFF, then a byte whose top three
    bits are set."""
    if head.startswith(b"ID3"):
        return True
    return len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0


# The first bytes of media of each declared type (compared in lower case).
_MEDIA_SIGNATURES: dict[str, Callable[[bytes], bool]] = {
    mime: check
    for mimes, check in (
        (("image/png",), _starts_with(b"\x89PNG\r\n\x1a\n")),
        (("image/jpeg", "image/jpg"), _starts_with(b"\xff\xd8\xff")),
        (("image/gif",), _starts_with(b"GIF87a", b"GIF89a")),
        (("image/webp",), _riff(b"WEBP")),
        (("image/bmp",), _starts_with(b"BM")),
        (("audio/wav", "audio/x-wav", "audio/wave"), _riff(b"WAVE")),
        (("audio/mpeg", "audio/mp3"), _mpeg_audio),
        (("audio/ogg", "video/ogg"), _starts_with(b"OggS")),
        (("audio/flac", "audio/x-flac"), _starts_with(b"fLaC")),
        (
            ("audio/mp4", "audio/m4a", "audio/x-m4a", "video/mp4"),
            _starts_with(b"ftyp", offset=4),
        ),
        # A QuickTime movie need not start with ftyp: older files open with
        # one of these atoms instead.
        (
            ("video/quicktime",),
            _starts_with(
                b"ftyp", b"wide", b"mdat", b"moov", b"free", b"skip", b"pnot", offset=4
            ),
        ),
        (
            ("audio/webm", "video/webm", "video/x-matroska"),
            _starts_with(b"\x1a\x45\xdf\xa3"),
        ),
        (("video/x-msvideo", "video/avi"), _riff(b"AVI ")),
    )
    for mime in mimes
}
# Text sent in base64 (an SVG image is XML): never kept as media.
_TEXT_MEDIA_TYPES = frozenset({"image/svg+xml"})
# A declared type with no signature above is kept as media only when its
# payload has at least this many characters.
_UNSIGNED_MEDIA_MIN_PAYLOAD = 256
# Payload characters decoded to check a signature: a multiple of 4, so the
# prefix decodes on its own, and more than the longest check needs (12 bytes).
_SIGNATURE_PREFIX_CHARS = 64


def _media_payload_start(text: str) -> int | None:
    """Where the base64 payload starts if *text* is kept as media, else None.

    *text* is kept as media only when the whole of it is one base64 data URI
    of media and its payload looks like media of the declared type: its first
    bytes carry that type's signature or, for a type with no signature listed,
    it has at least ``_UNSIGNED_MEDIA_MIN_PAYLOAD`` characters. An SVG image is
    text and is never kept as media. Text that merely starts like a data URI
    can carry anything after its prefix, and a short payload can be text that
    is also valid base64 (a card or phone number), so both are scanned like any
    other text. Only the first ``_SIGNATURE_PREFIX_CHARS`` characters of the
    payload are decoded."""
    match = _MEDIA_DATA_URI.fullmatch(text)
    if match is None:
        return None
    start, end = match.span("payload")
    if (end - start) % 4:
        return None
    mime = match.group("mime").lower()
    if mime in _TEXT_MEDIA_TYPES:
        return None
    check = _MEDIA_SIGNATURES.get(mime)
    if check is None:
        return start if end - start >= _UNSIGNED_MEDIA_MIN_PAYLOAD else None
    # The payload runs to the end of the text.
    prefix = text[start : start + _SIGNATURE_PREFIX_CHARS]
    try:
        head = base64.b64decode(prefix, validate=True)
    except binascii.Error:
        return None
    return start if check(head) else None


def _is_media_data_uri(text: str) -> bool:
    """True if *text* is kept as media (see ``_media_payload_start``)."""
    return _media_payload_start(text) is not None


# ---------------------------------------------------------------------------
# Integer leaves.  A phone or card number can arrive as a JSON number, for
# example in tool-call arguments, so an integer is scanned as its decimal text
# when it could be one.  The scan sees bare digits with no context words, so
# the guards below keep ordinary numbers away from it:
#
# * 11 to 19 digits only.  A phone number with its country code and a card
#   number (13 to 19 digits) are at least that long.  Shorter integers (counts,
#   sizes, most database ids) are never scanned: the US SSN recogniser reports
#   a bare 9-digit number, and the phone recogniser, which checks several
#   regions (India and North America among them), accepts most bare 10-digit
#   numbers, for example every one from 9000000000 to 9999999999, each at a
#   low score that redaction still acts on.
# * Not a likely epoch timestamp: a value that, read as seconds, milliseconds,
#   microseconds or nanoseconds, falls between 2000-01-01 and 2**31 seconds
#   (2038-01-19, the largest signed 32-bit time and a common "never expires"
#   value).  The phone recogniser accepts many such values, and a microsecond
#   timestamp can have a card prefix and pass the card checksum.
# * Never bool, never negative; floats (costs, scores, latencies) are never
#   scanned.
#
# What these guards cost, in both directions:
# * Missed: any integer under 11 digits, so a phone number without its
#   country code and a 9-digit SSN; and any integer inside an epoch window,
#   which includes every 12-digit value from 946684800000 (so a number with a
#   country code from 95 to 99 and 9 or 10 more digits) and a 16-digit card
#   number starting 1000 to 2147 (no major card scheme issues those).
# * Redacted although not PII: an 11- to 19-digit integer outside the epoch
#   windows is replaced whenever the phone recogniser accepts it (for example
#   1 and a valid North American number, or 91 and an Indian mobile number) or
#   it has a card prefix and passes the checksum.  A numeric id of that length
#   can therefore become a token; the value alone cannot tell it from a phone
#   or card number.
#
# A token string replaces the integer only when the scan changes its text;
# otherwise the integer is kept, with its type.
# ---------------------------------------------------------------------------
_SCANNED_NUMBER_MIN = 10**10  # the smallest 11-digit integer
_SCANNED_NUMBER_LIMIT = 10**19  # the smallest 20-digit integer
_EPOCH_START = 946_684_800  # 2000-01-01T00:00:00Z in seconds
_EPOCH_END = 2**31  # 2038-01-19T03:14:08Z in seconds
_EPOCH_SCALES = (1, 10**3, 10**6, 10**9)  # s, ms, us, ns


def _may_be_pii_number(number: int) -> bool:
    """True if *number* is long enough to be a phone or card number and is not
    a likely epoch timestamp (see the guards above)."""
    if not _SCANNED_NUMBER_MIN <= number < _SCANNED_NUMBER_LIMIT:
        return False
    return not any(
        _EPOCH_START * scale <= number < _EPOCH_END * scale for scale in _EPOCH_SCALES
    )


# Scrub results of one batch: (text, strict) to the scrubbed text.
ScrubCache = dict[tuple[str, bool], str]
_ScrubCache = ScrubCache


def _scrub_text(text: str, strict: bool, cache: _ScrubCache | None) -> str:
    """``scrub_pii_in_string`` for *text*, taken from *cache* when the same text
    was already scrubbed with the same *strict*. A failure is never cached.
    ``HIDDEN_IO`` already stands for hidden content, so it is not scanned."""
    if text == HIDDEN_IO:
        return text
    if cache is None:
        return scrub_pii_in_string(text, strict=strict)
    key = (text, strict)
    if key not in cache:
        cache[key] = scrub_pii_in_string(text, strict=strict)
    return cache[key]


def _loads_json(text: str) -> tuple[Any, bool]:
    """*text* parsed as JSON, and whether any object in it repeats a key.

    Parsing keeps only the last value of a repeated key, so the text can hold
    values the parsed object does not."""
    repeated = False

    def to_dict(pairs: list[tuple[str, Any]]) -> dict:
        nonlocal repeated
        result = dict(pairs)
        if len(result) != len(pairs):
            repeated = True
        return result

    parsed = json.loads(text, object_pairs_hook=to_dict)
    return parsed, repeated


def _dumps_json(value: Any) -> str:
    """*value* as JSON text with non-ASCII characters kept as they are, or
    escaped when one cannot be encoded as UTF-8 (a lone surrogate)."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    return text


# How many layers of JSON encoding a single string value is decoded through
# before a strict scrub treats deeper JSON encoding as unscannable.
JSON_STRING_MAX_DEPTH = 4


class _UnscannableJsonError(Exception):
    """Raised internally when JSON text cannot be decoded or walked safely."""


def _decode_json_layers(text: str) -> tuple[Any, int, bool] | None:
    """Decode *text* through up to ``JSON_STRING_MAX_DEPTH`` JSON encodings.

    Returns ``(decoded, layers, repeated_keys)`` when *text* is JSON (an
    object, array, or JSON string literal), or ``None`` when *text* is not
    JSON text. Raises ``_UnscannableJsonError`` when the parser refuses the
    JSON or when a string remains JSON-encoded past ``JSON_STRING_MAX_DEPTH``
    layers.
    """
    current: Any = text
    layers = 0
    repeated_keys = False
    while isinstance(current, str):
        stripped = current.lstrip()
        if not stripped.startswith(("{", "[", '"')):
            break
        if layers >= JSON_STRING_MAX_DEPTH:
            raise _UnscannableJsonError
        try:
            parsed, repeated = _loads_json(current)
        except json.JSONDecodeError:
            if layers == 0:
                return None
            break
        except (ValueError, RecursionError) as exc:
            raise _UnscannableJsonError from exc
        repeated_keys = repeated_keys or repeated
        layers += 1
        current = parsed
    if layers == 0:
        return None
    return current, layers, repeated_keys


def _encode_json_layers(value: Any, layers: int) -> str:
    """Encode *value* through *layers* JSON encodings, preserving UTF-8."""
    encoded = _dumps_json(value)
    for _ in range(layers - 1):
        encoded = _dumps_json(encoded)
    return encoded


def _scrub_plain_string(text: str, strict: bool, cache: _ScrubCache | None) -> str:
    """Scrub *text* as a string leaf (inline media prefix + text scan)."""
    payload_start = _media_payload_start(text)
    if payload_start is not None:
        header = text[:payload_start]
        scrubbed_header = _scrub_text(header, strict, cache)
        if scrubbed_header == header:
            return text
        return scrubbed_header + text[payload_start:]
    return _scrub_text(text, strict, cache)


def _scrub_value(value: Any, strict: bool, cache: _ScrubCache | None) -> Any:
    if isinstance(value, str):
        # Inline media: only a string that is wholly one base64 data URI whose
        # payload looks like media of its declared type. Its payload is kept
        # as sent; the part before it (its type and parameters) is scanned like
        # any other text. Any other string takes the path below.
        payload_start = _media_payload_start(value)
        if payload_start is not None:
            header = value[:payload_start]
            scrubbed_header = _scrub_value(header, strict, cache)
            if scrubbed_header == header:
                return value
            return scrubbed_header + value[payload_start:]
        # Attempt JSON parse — attribute values are often JSON-encoded, and
        # may be JSON-encoded multiple times as a JSON string literal.
        try:
            decoded_layers = _decode_json_layers(value)
        except _UnscannableJsonError:
            # JSON the parser refuses (an integer past the digit limit, nesting
            # past the recursion limit) or JSON encoded past
            # ``JSON_STRING_MAX_DEPTH`` layers. Its leaves cannot be read, and
            # a text scan misses values written with JSON escapes, so a strict
            # scrub keeps none of it; a best-effort one scans the text.
            if strict:
                return UNSCANNABLE_VALUE
            return _scrub_text(value, strict, cache)
        if decoded_layers is not None:
            parsed, layers, repeated_keys = decoded_layers
            try:
                if isinstance(parsed, dict | list):
                    scrubbed = _scrub_value(parsed, strict, cache)
                elif isinstance(parsed, str):
                    scrubbed = _scrub_plain_string(parsed, strict, cache)
                else:
                    return _scrub_text(value, strict, cache)
                if scrubbed == parsed and not repeated_keys:
                    # Nothing redacted: keep the text exactly as it came.
                    return value
                return _encode_json_layers(scrubbed, layers)
            except RecursionError:
                if strict:
                    return UNSCANNABLE_VALUE
        return _scrub_text(value, strict, cache)
    if isinstance(value, dict):
        scrubbed = {}
        next_suffix: dict[str, int] = {}
        for key, item in value.items():
            name = key
            if isinstance(key, str):
                base = _scrub_text(key, strict, cache)
                name = base
                if base != key:
                    # Reserve original names even if their turn comes later.
                    suffix = next_suffix.get(base, 2)
                    while name in value or name in scrubbed:
                        name = f"{base}_{suffix}"
                        suffix += 1
                    next_suffix[base] = suffix
            scrubbed[name] = _scrub_value(item, strict, cache)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_value(item, strict, cache) for item in value]
    if isinstance(value, int) and not isinstance(value, bool):
        if not _may_be_pii_number(value):
            return value
        digits = str(int(value))
        redacted = _scrub_text(digits, strict, cache)
        return value if redacted == digits else redacted
    return value


# Attributes that hold only a phone number. The analyser may not recognise a
# bare number, so any non-empty string is stored as the token.
_PHONE_NUMBER_KEYS = frozenset({"gen_ai.voice.from_number", "gen_ai.voice.to_number"})
# Attributes conversion stores as a span's or an end user's metadata. They hold
# whatever the sender puts there, so their whole value is scrubbed, as the
# metadata columns are — keeping valid UUID call/run link ids intact for the
# recording gates (``scrub_pii_in_metadata``).
_METADATA_KEYS = frozenset({"metadata", "user.metadata"})
# Link keys the recording gates read from span and trace metadata
# (``tracer.services.simulation_recordings.SIMULATOR_CALL_EXECUTION_KEYS``,
# ``_NESTED_LINK_PARENT``/``_NESTED_LINK_KEYS``, and
# ``_MARK_PARENT``/``_RUN_REFERENCE_FIELDS``). A valid UUID under one of these
# keys identifies a call or run and carries no free text; keeping it intact
# stops analyzer false positives on digit runs from dropping the link, while
# non-UUID values under the same key are still scrubbed as usual.
_METADATA_LINK_ID_KEYS = frozenset(
    {
        "fi.simulator.call_execution_id",
        "fi.simulator.callExecutionId",
        "call_execution_id",
        "callExecutionId",
        "fi.simulation.run_id",
        "fi.simulation.run_test_id",
    }
)
_METADATA_NESTED_LINK_ID_KEYS: dict[str, frozenset[str]] = {
    "simulator": frozenset({"call_execution_id", "callExecutionId"}),
    "simulation": frozenset({"run_id", "run_test_id"}),
}
_UNHANDLED = object()
# Attributes conversion reads a span's model, provider, operation name, request
# parameters and tags from (``convert_otel_span_to_observation_span``), and the
# copies the adapters keep of the provider and the request parameters. Those
# columns are scrubbed whole, so these values are too, by the same rule: the
# attribute then holds what its column holds. Matched by the whole name in any
# letter case, also as the dotted path of nested keys.
_COLUMN_SOURCE_KEYS = frozenset(
    {
        "llm.model_name",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "llm.request.model",
        "gen_ai.provider.name",
        "llm.system",
        "gen_ai.system",
        "llm.vendor",
        "llm.provider",
        "gen_ai.operation.name",
        "gen_ai.request.parameters",
        "llm.invocation_parameters",
        "tag.tags",
        "trace.name",
        "langfuse.trace.name",
        "langfuse.trace.tags",
    }
)
# The same for the attributes the Langfuse adapter reads a span's model name and
# request parameters from (``adapters/langfuse.py``), named by this prefix. The
# paths that run no adapter store them under the key they were sent with.
_COLUMN_SOURCE_KEY_PREFIXES = ("langfuse.observation.model.",)
# Attributes whose whole value is scrubbed, with those named by
# ``_COLUMN_SOURCE_KEY_PREFIXES``.
_WHOLE_VALUE_KEYS = _METADATA_KEYS | _COLUMN_SOURCE_KEYS


def _is_column_source_key(path: str) -> bool:
    """Whether *path*, a key or the dotted path of nested keys, is one of
    ``_COLUMN_SOURCE_KEYS`` or starts with ``_COLUMN_SOURCE_KEY_PREFIXES``, in any
    letter case."""
    lower = path.lower()
    return lower in _COLUMN_SOURCE_KEYS or lower.startswith(_COLUMN_SOURCE_KEY_PREFIXES)


def _is_uuid_link_value(value: Any) -> bool:
    """Whether *value* is a UUID accepted by ``canonical_call_id``."""
    if isinstance(value, uuid.UUID):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def is_metadata_link_id(key: str, value: Any) -> bool:
    """Whether *key*/*value* is a valid UUID under a recording-gate link key."""
    return key in _METADATA_LINK_ID_KEYS and _is_uuid_link_value(value)


def _scrub_dict_preserving_exempt(
    mapping: dict[Any, Any],
    strict: bool,
    cache: _ScrubCache | None,
    *,
    exempt_uuid_keys: frozenset[str] = frozenset(),
    nested_scrubber: Callable[[str, Any], Any] | None = None,
) -> dict[Any, Any]:
    """Scrub *mapping* whole like ``_scrub_value``, keeping valid UUID values
    under *exempt_uuid_keys* and delegating matched keys to *nested_scrubber*."""
    scrubbed: dict[Any, Any] = {}
    next_suffix: dict[str, int] = {}
    for key, item in mapping.items():
        if (
            isinstance(key, str)
            and key in exempt_uuid_keys
            and _is_uuid_link_value(item)
        ):
            scrubbed[key] = item
            continue
        if isinstance(key, str) and nested_scrubber is not None:
            handled = nested_scrubber(key, item)
            if handled is not _UNHANDLED:
                scrubbed[key] = handled
                continue
        name = key
        if isinstance(key, str):
            base = _scrub_text(key, strict, cache)
            name = base
            if base != key:
                # Reserve original names even if their turn comes later.
                suffix = next_suffix.get(base, 2)
                while name in mapping or name in scrubbed:
                    name = f"{base}_{suffix}"
                    suffix += 1
                next_suffix[base] = suffix
        scrubbed[name] = _scrub_value(item, strict, cache)
    return scrubbed


def _scrub_metadata_dict(
    mapping: dict[Any, Any], strict: bool, cache: _ScrubCache | None
) -> dict[Any, Any]:
    """Scrub a metadata object whole while keeping valid UUID call/run links."""

    def scrub_fi_child(child_key: str, child_item: Any) -> Any:
        exempt = _METADATA_NESTED_LINK_ID_KEYS.get(child_key)
        if exempt is not None and isinstance(child_item, dict):
            return _scrub_dict_preserving_exempt(
                child_item, strict, cache, exempt_uuid_keys=exempt
            )
        return _UNHANDLED

    def scrub_fi(top_key: str, top_item: Any) -> Any:
        if top_key == "fi" and isinstance(top_item, dict):
            return _scrub_dict_preserving_exempt(
                top_item, strict, cache, nested_scrubber=scrub_fi_child
            )
        return _UNHANDLED

    return _scrub_dict_preserving_exempt(
        mapping,
        strict,
        cache,
        exempt_uuid_keys=_METADATA_LINK_ID_KEYS,
        nested_scrubber=scrub_fi,
    )


def _scrub_metadata(value: Any, strict: bool, cache: _ScrubCache | None) -> Any:
    """Scrub span or trace metadata whole while exempting valid UUID link ids.

    Handles dicts, JSON-encoded dicts, and double-encoded JSON dicts (matching
    ``simulation_recordings._decoded_object``). Every other value takes
    ``_scrub_value`` unchanged.
    """
    if isinstance(value, dict):
        return _scrub_metadata_dict(value, strict, cache)
    if isinstance(value, str) and _media_payload_start(value) is None:
        try:
            parsed, repeated_keys = _loads_json(value)
            if isinstance(parsed, dict):
                scrubbed = _scrub_metadata_dict(parsed, strict, cache)
                if scrubbed == parsed and not repeated_keys:
                    return value
                return _dumps_json(scrubbed)
            if isinstance(parsed, str):
                inner_parsed, inner_repeated = _loads_json(parsed)
                if isinstance(inner_parsed, dict):
                    scrubbed_inner = _scrub_metadata_dict(inner_parsed, strict, cache)
                    if scrubbed_inner == inner_parsed and not inner_repeated:
                        return value
                    return _dumps_json(_dumps_json(scrubbed_inner))
        except (json.JSONDecodeError, TypeError):
            pass  # not JSON metadata: fall through to _scrub_value
        except (ValueError, RecursionError):
            if strict:
                return UNSCANNABLE_VALUE
            return _scrub_text(value, strict, cache)
    return _scrub_value(value, strict, cache)


def scrub_pii_in_metadata(
    value: Any, *, strict: bool = False, cache: ScrubCache | None = None
) -> Any:
    """Recursively scrub PII from span or trace metadata *value*, keeping valid
    UUID call/run link ids under the keys read by the recording gates."""
    return _scrub_metadata(value, strict, cache)


def scrub_pii_in_value(
    value: Any, *, strict: bool = False, cache: ScrubCache | None = None
) -> Any:
    """Recursively scrub PII from *value*.

    Handles str (including JSON-encoded strings), dict, list, and integers
    that could be a phone or card number (see ``_may_be_pii_number``).
    A string that is wholly one base64 data URI of image, audio, video or
    octet-stream media, with a payload that looks like media of its declared
    type, keeps its payload as sent; only the part before the payload is
    scanned (see ``_media_payload_start``). A JSON-encoded
    string with nothing to redact is returned as the same object; one with
    something redacted is encoded again, keeping non-ASCII characters.
    *strict* is passed to ``scrub_pii_in_string``. Results are kept in, and
    taken from, *cache* when one is given (one per project and batch).
    """
    return _scrub_value(value, strict, cache)


# How many dicts and lists below an attribute's value the content-key rule is
# applied through. A dict or list nested deeper is scrubbed whole.
NESTED_KEY_MAX_DEPTH = 8


def _scrub_nested_text(
    path: str, text: str, strict: bool, cache: _ScrubCache | None, depth: int
) -> str:
    """*text*, sent under *path*, walked by ``_scrub_nested`` when it is the JSON
    text of a dict or list, including JSON encoded as a JSON string literal up
    to ``JSON_STRING_MAX_DEPTH`` layers; any other text, including text that is
    not JSON, is kept. Text whose walk changed nothing, and that repeats no key,
    is returned as it came. JSON the parser refuses (an integer past the digit
    limit, nesting past the recursion limit) or JSON encoded past
    ``JSON_STRING_MAX_DEPTH`` layers cannot be walked, so a strict scrub keeps
    none of it (``UNSCANNABLE_VALUE``, as ``_scrub_value``). The same holds for
    JSON the parser reads but that is nested too deep to walk, compare or write
    back."""
    try:
        decoded_layers = _decode_json_layers(text)
    except _UnscannableJsonError:
        return UNSCANNABLE_VALUE if strict else text
    if decoded_layers is None:
        return text
    parsed, layers, repeated_keys = decoded_layers
    if not isinstance(parsed, dict | list):
        return text
    try:
        scrubbed = _scrub_nested(path, parsed, strict, cache, depth)
        if scrubbed == parsed and not repeated_keys:
            return text
        return _encode_json_layers(scrubbed, layers)
    except RecursionError:
        return UNSCANNABLE_VALUE if strict else text


def _scrub_nested(
    path: str, value: Any, strict: bool, cache: _ScrubCache | None, depth: int
) -> Any:
    """*value*, sent under *path* (a key that is not a content key, or the dotted
    path of nested keys), with the value of every nested key that is a content
    key scrubbed. A nested key matches by its own name or by its dotted path from
    the attribute, so ``{"data": {"content": ...}}`` matches as
    ``data.content``. A key whose dotted path is a column's source
    (``_is_column_source_key``: ``{"gen_ai": {"request": {"model": ...}}}``,
    which conversion reads as ``gen_ai.request.model``) is scrubbed whole too. Dicts, lists and the JSON
    text of either are walked; keys, order and every other leaf are kept. A dict
    or list nested past ``NESTED_KEY_MAX_DEPTH`` levels is scrubbed whole."""
    if isinstance(value, str):
        return _scrub_nested_text(path, value, strict, cache, depth)
    if not isinstance(value, dict | list):
        return value
    if depth >= NESTED_KEY_MAX_DEPTH:
        return _scrub_value(value, strict, cache)
    if isinstance(value, list):
        return [_scrub_nested(path, item, strict, cache, depth + 1) for item in value]
    scrub_keys = path.lower() == "langfuse" or path.lower().startswith("langfuse.")
    scrubbed: dict[Any, Any] = {}
    next_suffix: dict[str, int] = {}
    for key, item in value.items():
        name = str(key)
        nested = f"{path}.{name}"
        out_key = key
        if scrub_keys and isinstance(key, str):
            scrubbed_key = scrub_langfuse_attribute_key(
                f"langfuse.{key}", strict=strict, cache=cache
            )
            base = scrubbed_key[len("langfuse.") :]
            out_key = _unique_scrubbed_key(base, key, value, scrubbed, next_suffix)
        if (
            _is_content_key(name)
            or _is_content_key(nested)
            or _is_column_source_key(nested)
        ):
            scrubbed[out_key] = _scrub_value(item, strict, cache)
        else:
            scrubbed[out_key] = _scrub_nested(nested, item, strict, cache, depth + 1)
    return scrubbed


# Opaque source ids kept as sent inside the retained skill metadata.
_SKILL_METADATA_KEPT_KEYS = frozenset(
    {"langfuse.project.id", "langfuse.trace.id", "langfuse.observation.id"}
)


def _scrub_skill_metadata(value: Any, strict: bool, cache: _ScrubCache | None) -> Any:
    """The retained external skill metadata, scrubbed as ``metadata`` is.

    Native skill availability is content wherever it is stored. Batch ingestion
    keeps it inside this object, and the single-span path stores the object as
    sent; both scrub it through ``_scrub_attributes``, so they share this rule.
    Every retained value is scrubbed whole, as the same values under
    ``metadata`` are. Only the opaque source ids (``_SKILL_METADATA_KEPT_KEYS``)
    are kept as sent. A value that is not an object is scanned whole:
    conversion decodes text into the same stored object.
    """
    if not isinstance(value, dict):
        return _scrub_value(value, strict, cache)
    kept = {
        key: item for key, item in value.items() if key in _SKILL_METADATA_KEPT_KEYS
    }
    rest = {
        key: item for key, item in value.items() if key not in _SKILL_METADATA_KEPT_KEYS
    }
    # The whole-object scrub covers the keys too, as it does for metadata.
    return {**_scrub_value(rest, strict, cache), **kept}


# Standard Langfuse OTel attribute names whose static namespace contains no
# user text and must remain intact when PII redaction is enabled.
_KNOWN_LANGFUSE_KEYS = frozenset(
    {
        "langfuse.environment",
        "langfuse.observation.completion_start_time",
        "langfuse.observation.cost_details",
        "langfuse.observation.id",
        "langfuse.observation.input",
        "langfuse.observation.level",
        "langfuse.observation.metadata",
        "langfuse.observation.model.name",
        "langfuse.observation.model.parameters",
        "langfuse.observation.output",
        "langfuse.observation.prompt.name",
        "langfuse.observation.prompt.version",
        "langfuse.observation.status_message",
        "langfuse.observation.type",
        "langfuse.observation.usage_details",
        "langfuse.project.id",
        "langfuse.release",
        "langfuse.session.id",
        "langfuse.trace.id",
        "langfuse.trace.input",
        "langfuse.trace.metadata",
        "langfuse.trace.name",
        "langfuse.trace.output",
        "langfuse.trace.public",
        "langfuse.trace.tags",
        "langfuse.user.id",
        "langfuse.version",
    }
)
# Static Langfuse attribute prefixes whose namespace segment carries no user text.
# Preserving the longest matching prefix keeps dot-accepting recognizers (such as
# email) from absorbing the namespace into the replacement token.
_LANGFUSE_KEY_PREFIXES = (
    "langfuse.observation.metadata.",
    "langfuse.trace.metadata.",
    "langfuse.observation.",
    "langfuse.trace.",
    "langfuse.",
)


def _unique_scrubbed_key(
    base: str,
    original: str,
    source: dict,
    scrubbed: dict,
    next_suffix: dict[str, int],
) -> str:
    """Return a collision-free key name for *base* when scrubbing *original*."""
    name = base
    if base != original:
        suffix = next_suffix.get(base, 2)
        while name in source or name in scrubbed:
            name = f"{base}_{suffix}"
            suffix += 1
        next_suffix[base] = suffix
    return name


def scrub_langfuse_attribute_key(
    key: str, *, strict: bool = True, cache: ScrubCache | None = None
) -> str:
    """Scrub PII from the non-namespace portion of a ``langfuse.*`` key name.

    Known Langfuse keys contain no PII and are returned unchanged. Keys outside
    the ``langfuse.`` prefix are returned unchanged.
    """
    lower = key.lower()
    if lower in _KNOWN_LANGFUSE_KEYS:
        return key
    for prefix in _LANGFUSE_KEY_PREFIXES:
        if lower.startswith(prefix):
            tail = key[len(prefix) :]
            if not tail:
                return key
            scrubbed_tail = _scrub_text(tail, strict, cache)
            if scrubbed_tail == tail:
                return key
            return f"{key[: len(prefix)]}{scrubbed_tail}"
    return key


def _scrub_langfuse_key_names(
    attributes: dict, strict: bool, cache: _ScrubCache | None
) -> dict:
    """Return *attributes* with PII scrubbed from any ``langfuse.*`` key name."""
    if not any(
        isinstance(k, str) and k.lower().startswith("langfuse.") for k in attributes
    ):
        return attributes
    renamed: dict = {}
    next_suffix: dict[str, int] = {}
    for key, value in attributes.items():
        out_key = key
        if isinstance(key, str) and key.lower().startswith("langfuse."):
            base = scrub_langfuse_attribute_key(key, strict=strict, cache=cache)
            out_key = _unique_scrubbed_key(base, key, attributes, renamed, next_suffix)
        renamed[out_key] = value
    return renamed


def _scrub_attributes(
    attributes: dict, strict: bool, cache: _ScrubCache | None
) -> dict:
    """*attributes* with the values of content keys and of ``_WHOLE_VALUE_KEYS``
    (metadata, and the sources of the model, provider, operation name, request
    parameters and tags columns, ``_is_column_source_key``) scrubbed, and content
    keys nested in the value of any other key (``_scrub_nested``)."""
    attributes = _scrub_langfuse_key_names(attributes, strict, cache)
    scrubbed = {}
    for key, value in attributes.items():
        if (
            isinstance(key, str)
            and key.lower() in _PHONE_NUMBER_KEYS
            and isinstance(value, str)
            and value
        ):
            scrubbed[key] = _TOKEN_NAMES["PHONE_NUMBER"]
        elif key == LANGFUSE_SKILLS:
            scrubbed[key] = _scrub_skill_metadata(value, strict, cache)
        elif str(key).lower() in _METADATA_KEYS:
            scrubbed[key] = _scrub_metadata(value, strict, cache)
        elif (
            _is_content_key(key)
            or str(key).lower() in _WHOLE_VALUE_KEYS
            or _is_column_source_key(str(key))
        ):
            scrubbed[key] = _scrub_value(value, strict, cache)
        else:
            scrubbed[key] = _scrub_nested(str(key), value, strict, cache, 0)
    return scrubbed


def scrub_column_source_values(
    attributes: dict, *, cache: ScrubCache | None = None
) -> dict:
    """*attributes* with the value of each key a column is read from
    (``_is_column_source_key``) scrubbed whole and strictly, as
    ``scrub_span_attributes`` scrubs it, and every other value kept; the dict is
    not edited. For attributes conversion may have written such a key into after
    they were scrubbed. Results are kept in, and taken from, *cache* when one is
    given."""
    return {
        key: (
            _scrub_value(value, True, cache)
            if isinstance(key, str) and _is_column_source_key(key)
            else value
        )
        for key, value in attributes.items()
    }


def scrub_span_attributes(
    attributes: dict, *, strict: bool = False, cache: ScrubCache | None = None
) -> dict:
    """Walk *attributes* dict and scrub content-bearing keys, including those
    nested in the value of another key. Results are kept in, and taken from,
    *cache* when one is given."""
    return _scrub_attributes(attributes, strict, cache)


def require_engines() -> None:
    """Raise ``PIIScrubError`` unless the engines are ready. For a caller about to
    scrub a redacting project's values one by one: without the engines, the
    single-value scrubbers return a value unchanged."""
    if not _ensure_engines():
        raise PIIScrubError(
            "PII redaction is enabled, but its engines are unavailable. "
            "Rebuild the backend image with EXTRAS=pii."
        )


def _scrub_events(events: list, cache: _ScrubCache) -> list:
    """*events* with every attribute value of each event scrubbed, strictly.

    Span events carry prompt and completion text (``gen_ai.*`` message and
    choice events) and free-text exception messages and stack traces, and their
    attribute names are not a fixed set, so every value is scanned, not only the
    values of content keys. Attribute names, the event's name (a label such as
    ``gen_ai.choice`` or ``exception``, not content) and its other fields (time,
    dropped count) are kept as sent, as are the list's order, an event that is
    not a dict and attributes that are not a dict. The OTLP single-span and bulk
    create paths scrub those other values afterwards
    (``create_otel_span._scrub_event``).
    """
    scrubbed = []
    for event in events:
        if isinstance(event, dict) and isinstance(event.get("attributes"), dict):
            attributes = {
                key: _scrub_value(value, True, cache)
                for key, value in event["attributes"].items()
            }
            event = {**event, "attributes": attributes}
        scrubbed.append(event)
    return scrubbed


def scrub_pii_in_span_batch(
    otel_data_list: list[dict],
    project_pii_settings: dict[str, bool],
    caches: dict[str, ScrubCache] | None = None,
) -> None:
    """Scrub PII in-place across a batch of span dicts.

    Only scrubs spans whose project has PII redaction enabled, and never keeps
    one of their raw values. A value that can never be scanned is replaced with
    ``UNSCANNABLE_VALUE`` and the batch goes on. Unavailable engines and any
    other scrub failure raise ``PIIScrubError``, so the caller stores nothing of
    the batch and can retry it. *caches*, when given, holds the scrub results
    of each project name, for the caller's later scrubs of the same batch.
    """
    pii_enabled = any(
        span_data.get("project_name")
        and project_pii_settings.get(span_data["project_name"], False)
        for span_data in otel_data_list
    )
    if pii_enabled and not _ensure_engines():
        raise PIIScrubError(
            "PII redaction is enabled, but its engines are unavailable. "
            "Rebuild the backend image with EXTRAS=pii."
        )

    # Scrub results for this call, or the caller's batch, one table per project:
    # identical text is scanned once and always gets the same result, and
    # different text never shares one. Nothing outlives the batch.
    if caches is None:
        caches = {}
    for span_data in otel_data_list:
        project_name = span_data.get("project_name")
        if not project_name or not project_pii_settings.get(project_name, False):
            continue
        cache = caches.setdefault(project_name, {})
        # Scrub attributes
        attrs = span_data.get("attributes")
        if isinstance(attrs, dict):
            span_data["attributes"] = _scrub_attributes(attrs, True, cache)
        # Scrub resource attributes (may also contain content). The OTLP parser
        # keeps them under "resource"; the flat key is scrubbed for other callers.
        resource = span_data.get("resource")
        if isinstance(resource, dict) and isinstance(resource.get("attributes"), dict):
            scrubbed = _scrub_attributes(resource["attributes"], True, cache)
            span_data["resource"] = {**resource, "attributes": scrubbed}
        res_attrs = span_data.get("resource_attributes")
        if isinstance(res_attrs, dict):
            span_data["resource_attributes"] = _scrub_attributes(res_attrs, True, cache)
        # Scrub span events, which conversion stores as the span's events.
        events = span_data.get("events")
        if isinstance(events, list):
            span_data["events"] = _scrub_events(events, cache)
