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

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import structlog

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
# output message.  The OTel GenAI adapter keeps ``gen_ai.*`` attributes, and its
# tool-call arguments and result and its system instructions are model or user
# text too.  All of them are matched by their whole name, before the other
# rules, so no structural suffix can exclude them and siblings such as
# ``fi.llm.input_messages`` keep the handling the rules below give them.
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
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.system_instructions",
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
    if key in _CONTENT_KEYS_EXACT:
        return True
    lower = key.lower()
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
        results = _analyzer.analyze(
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


# Names and places are personal data once a conversation becomes test text,
# though ingestion's opt-in scrubbing leaves them in the trace.
_FINDABLE_ENTITIES = (*_ENTITY_OPERATORS, "PERSON", "LOCATION")

# What find_pii_basic recognises when Presidio is not installed: values with a
# fixed shape, earlier patterns winning an overlap. Names and addresses have no
# fixed shape, so it cannot find them.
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


def find_pii(texts: Sequence[str]) -> list[list[PiiFinding]] | None:
    """The personal data Presidio finds in each of *texts*, in order and
    without overlaps (the likelier reading of a span wins), analysed in one
    batch. ``None`` when nothing could look: the engines are missing or the
    analysis failed. Unlike the scrubbers, this does not fail open, so a caller
    can tell "nothing found" from "not looked at". A name or place the model
    reads into a reference ID or token (an order number, a ticket id, a run
    slug) is not reported; see ``_is_reference_id``."""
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
    # Reference IDs are dropped before overlaps are settled, so a dropped name
    # never hides a value it overlapped, such as an API key.
    return [
        _without_overlaps(
            text,
            (
                (r.entity_type, r.start, r.end, r.score)
                for r in found
                if not _is_reference_id(text, r.entity_type, r.start, r.end)
            ),
        )
        for text, found in zip(texts, results, strict=True)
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


# The entities a language model finds, which it can read into a reference ID.
_NAME_ENTITIES = frozenset({"PERSON", "LOCATION"})
# A token around such a finding: ASCII letters, digits and the characters
# reference IDs join their parts with. Anything else ends it (spaces, quotes,
# dots, apostrophes, accented or non-Latin letters, superscripts, ...), so a
# name in JSON or a query string is a token of its own and "O'Brien" is two.
# Such letters cast no verdict here, so a finding that holds one is kept whole.
_ID_TOKEN = re.compile(r"[\w#-]+", re.ASCII)
_ID_JOINERS = "_-#"
_ID_PARTS = re.compile(r"[^_#-]+")
# A lowercase slug of three or more parts, such as "nightly-refund-check".
_SLUG = re.compile(r"[a-z]+(?:-[a-z]+){2,}")


def _is_reference_id(text: str, entity: str, start: int, end: int) -> bool:
    """Whether a PERSON or LOCATION finding at ``text[start:end]`` sits in
    reference IDs or tokens rather than a name: every token it overlaps, taken
    whole, reads as one (``e2e-sim55-refund-x7k2q``, ``ORDER-8841-AB``,
    ``INV_2024_77``). A finding that also overlaps a plain word, or holds a
    letter outside ASCII (``张伟25岁``, ``Иванов-42``), is kept whole: a dropped
    name is a leak, while part of an ID redacted only garbles it. Linear in the
    length of the tokens around the finding."""
    if entity not in _NAME_ENTITIES:
        return False
    if any(ch.isalpha() and not ch.isascii() for ch in text[start:end]):
        return False
    left, right = start, end
    while left > 0 and _ID_TOKEN.match(text[left - 1]):
        left -= 1
    while right < len(text) and _ID_TOKEN.match(text[right]):
        right += 1
    verdicts = []
    for match in _ID_TOKEN.finditer(text, left, right):
        raw = match.group()
        token = raw.strip(_ID_JOINERS)
        token_start = match.start() + len(raw) - len(raw.lstrip(_ID_JOINERS))
        token_end = token_start + len(token)
        if not token or token_end <= start or token_start >= end:
            continue
        partial = token_start < start or token_end > end
        verdicts.append(_is_reference_token(token, entity, partial))
    return bool(verdicts) and all(verdicts)


def _is_reference_token(token: str, entity: str, partial: bool) -> bool:
    """Whether one token, its edge joiners stripped, reads as part of a
    reference ID; *partial* when the finding covers only part of it. A
    person's name has no digit, and a name the model reads into part of a
    lowercase slug of three or more parts (``refund-check`` in
    ``nightly-refund-check``) is a run name; a slug read whole
    (``mary-jane-watson`` in a profile URL) stays a name. A place can carry a
    number (``221B``, ``Sector-62``, ``Unit#12B``) or be a lowercase three-part
    name (``stratford-upon-avon``), so a place counts only when the model reads
    it into part of a token of three or more parts with a digit
    (``paris`` in ``e2e-paris-x7k2``)."""
    has_digit = any("0" <= ch <= "9" for ch in token)
    if entity == "PERSON":
        return has_digit or (partial and _SLUG.fullmatch(token) is not None)
    return has_digit and partial and len(_ID_PARTS.findall(token)) >= 3


# Characters scanned on each side of a cut, so a value the cut would split is seen
# whole: longer than an address, a card or a key that redaction replaces.
STRADDLE_CHARS = 256


def cut_clear(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, moved back before any value
    redaction would replace that the cut would split. Part of an address or a card
    number is too short for redaction to recognise, so no part of one is kept.
    Only the STRADDLE_CHARS on each side of the cut are scanned."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    start = max(0, limit - STRADDLE_CHARS)
    window = text[start : limit + STRADDLE_CHARS]
    found = find_pii([window])
    hits = (found if found is not None else find_pii_basic([window]))[0]
    cut = limit - start
    end = min([cut, *(hit.start for hit in hits if hit.start < cut < hit.end)])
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
    """``(entity, start, end, score)`` hits as findings, the higher score
    winning where two overlap."""
    kept: list[PiiFinding] = []
    for entity, start, end, _ in sorted(hits, key=lambda h: (-h[3], h[1], h[2])):
        if any(start < f.end and f.start < end for f in kept):
            continue
        kept.append(
            PiiFinding(
                entity=entity,
                start=start,
                end=end,
                value=text[start:end],
                replacement=_TOKEN_NAMES.get(entity, f"<{entity}>"),
            )
        )
    return sorted(kept, key=lambda f: f.start)


_MEDIA_PREFIXES = (
    "data:image/",
    "data:audio/",
    "data:video/",
    "data:application/octet-stream",
)


def scrub_pii_in_value(value: Any, *, strict: bool = False) -> Any:
    """Recursively scrub PII from *value*.

    Handles str (including JSON-encoded strings), dict, list.
    Skips binary/media data (base64 images, audio, video).
    *strict* is passed to ``scrub_pii_in_string``.
    """
    if isinstance(value, str):
        # Skip base64-encoded media data
        if value.startswith(_MEDIA_PREFIXES):
            return value
        # Attempt JSON parse — attribute values are often JSON-encoded.
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (dict, list)):
                scrubbed = scrub_pii_in_value(parsed, strict=strict)
                return json.dumps(scrubbed)
        except (json.JSONDecodeError, TypeError):
            pass
        return scrub_pii_in_string(value, strict=strict)
    if isinstance(value, dict):
        scrubbed = {}
        next_suffix: dict[str, int] = {}
        for key, item in value.items():
            name = key
            if isinstance(key, str):
                base = scrub_pii_in_string(key, strict=strict)
                name = base
                if base != key:
                    # Reserve original names even if their turn comes later.
                    suffix = next_suffix.get(base, 2)
                    while name in value or name in scrubbed:
                        name = f"{base}_{suffix}"
                        suffix += 1
                    next_suffix[base] = suffix
            scrubbed[name] = scrub_pii_in_value(item, strict=strict)
        return scrubbed
    if isinstance(value, list):
        return [scrub_pii_in_value(item, strict=strict) for item in value]
    return value


def scrub_span_attributes(attributes: dict, *, strict: bool = False) -> dict:
    """Walk *attributes* dict and scrub content-bearing keys."""
    scrubbed = {}
    for key, value in attributes.items():
        if _is_content_key(key):
            scrubbed[key] = scrub_pii_in_value(value, strict=strict)
        else:
            scrubbed[key] = value
    return scrubbed


def scrub_pii_in_span_batch(
    otel_data_list: list[dict],
    project_pii_settings: dict[str, bool],
) -> None:
    """Scrub PII in-place across a batch of span dicts.

    Only scrubs spans whose project has PII redaction enabled, and never keeps
    one of their raw values. A value that can never be scanned is replaced with
    ``UNSCANNABLE_VALUE`` and the batch goes on. Unavailable engines and any
    other scrub failure raise ``PIIScrubError``, so the caller stores nothing of
    the batch and can retry it.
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

    for span_data in otel_data_list:
        project_name = span_data.get("project_name")
        if not project_name or not project_pii_settings.get(project_name, False):
            continue
        # Scrub attributes
        attrs = span_data.get("attributes")
        if isinstance(attrs, dict):
            span_data["attributes"] = scrub_span_attributes(attrs, strict=True)
        # Scrub resource attributes (may also contain content). The OTLP parser
        # keeps them under "resource"; the flat key is scrubbed for other callers.
        resource = span_data.get("resource")
        if isinstance(resource, dict) and isinstance(resource.get("attributes"), dict):
            scrubbed = scrub_span_attributes(resource["attributes"], strict=True)
            span_data["resource"] = {**resource, "attributes": scrubbed}
        res_attrs = span_data.get("resource_attributes")
        if isinstance(res_attrs, dict):
            span_data["resource_attributes"] = scrub_span_attributes(
                res_attrs, strict=True
            )
