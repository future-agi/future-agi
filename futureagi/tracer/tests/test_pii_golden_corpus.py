"""Golden corpus for the PII scrubber, for parity with its Go port.

This module pins what the Python scrubber in ``tracer.utils.pii_scrubber``
does with the real Presidio 2.2.362 engines and the ``en_core_web_sm`` spaCy
model. The Go collector checks its port against the same fixtures, with the
differences listed in ``fi-collector/pkg/piiscrub/DIVERGENCES.md``.

Fixtures, in ``fixtures/pii_golden/``:

* ``inputs.json``: the corpus, in three separate layers. ``strings`` are plain
  texts, ``values`` go through ``scrub_pii_in_value`` and ``attributes``
  through ``scrub_span_attributes``. The Go port checks all three layers:
  ``golden_test.go`` checks strings and ``golden_layers_test.go`` checks
  values and attributes.
* ``expected.json``: generated, never hand-written. For each string, the
  scrubbed text and the analyzer findings (code-point and UTF-8 byte offsets,
  score rounded to 4 places, recognizer name); for each value and attribute
  dict, the scrubbed result.

Producing or updating ``expected.json``: run this test in CI. When
``expected.json`` is missing or differs from what the scrubber produces, the
test fails and prints the canonical JSON between the lines
``PII_GOLDEN_EXPECTED_BEGIN`` and ``PII_GOLDEN_EXPECTED_END``. Commit that
output verbatim as ``expected.json`` (strip any per-line log timestamp
prefixes). The JSON is ASCII-escaped (``\\uXXXX``), so invisible or look-alike
characters in the corpus survive the copy. A change to it is a behaviour change
of the scrubber and needs review as one.

A scrub that raises is recorded as ``{"raises": "<exception type>"}`` in the
``scrubbed`` field instead of stopping the run. In a ``strings`` input, two
findings of different entity types on the same span with the same rounded
score are refused: an exact tie can make the scrubbed text depend on hash
order. The ``values`` and ``attributes`` layers are not tie-checked.
"""

import copy
import importlib.metadata
import json
import re
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "pii_golden"
INPUTS_PATH = FIXTURE_DIR / "inputs.json"
EXPECTED_PATH = FIXTURE_DIR / "expected.json"

PRESIDIO_VERSION = "2.2.362"
SPACY_MODEL = "en_core_web_sm"
LAYERS = ("strings", "values", "attributes")
HEADER_KEYS = ("presidio_version", "spacy_model")
BEGIN_MARKER = "PII_GOLDEN_EXPECTED_BEGIN"
END_MARKER = "PII_GOLDEN_EXPECTED_END"
MAX_REPORTED_IDS = 50

ENGINES_MISSING = "Presidio engines did not initialise (uv sync --all-extras)"
HELPER_FAILED = "the test's _findings helper raised (a test bug) for"
TIED = "equal-span, equal-score ties between entity types (hash order); drop:"
MISMATCH = "expected.json differs from the scrubber; review, then commit the print"

_KEBAB_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@pytest.fixture(autouse=True)
def _reset_engines() -> Iterator[None]:
    """Reset module-level singletons between tests."""
    from tracer.utils import pii_scrubber

    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _load_inputs() -> dict[str, Any]:
    return json.loads(INPUTS_PATH.read_text(encoding="utf-8"))


def _finding_key(finding: dict[str, Any]) -> tuple[int, int, str, str]:
    recognizer = finding["recognizer"] or ""
    return finding["start"], finding["end"], finding["entity_type"], recognizer


def _findings(text: str) -> list[dict[str, Any]]:
    """The analyzer results of the call the scrubber itself makes."""
    from tracer.utils import pii_scrubber

    results = pii_scrubber._analyzer.analyze(
        text=text,
        language="en",
        entities=list(pii_scrubber._ENTITY_OPERATORS),
    )
    findings = []
    for result in results:
        metadata = result.recognition_metadata or {}
        start, end = result.start, result.end
        findings.append(
            {
                "entity_type": result.entity_type,
                "start": start,
                "end": end,
                "byte_start": len(text[:start].encode("utf-8")),
                "byte_end": len(text[:end].encode("utf-8")),
                "score": round(result.score, 4),
                "recognizer": metadata.get("recognizer_name") or None,
            }
        )
    return sorted(findings, key=_finding_key)


def _outcome(call: Callable[[], Any]) -> Any:
    """The call's result, or the type of the exception it raised (never its text)."""
    try:
        return call()
    except Exception as exc:
        # Recorded as data so the rest of the corpus still runs.
        return {"raises": type(exc).__name__}


def _hash_order_tie(findings: Any) -> bool:
    """True when two entity types share a span and a score."""
    if not isinstance(findings, list):
        return False
    seen: dict[tuple[int, int, float], str] = {}
    for finding in findings:
        key = (finding["start"], finding["end"], finding["score"])
        if seen.setdefault(key, finding["entity_type"]) != finding["entity_type"]:
            return True
    return False


def _actual(inputs: dict[str, Any]) -> dict[str, Any]:
    from tracer.utils import pii_scrubber

    scrub_string = pii_scrubber.scrub_pii_in_string
    scrub_value = pii_scrubber.scrub_pii_in_value
    scrub_attributes = pii_scrubber.scrub_span_attributes

    strings: dict[str, Any] = {}
    for entry in inputs["strings"]:
        text = entry["text"]
        strings[entry["id"]] = {
            "scrubbed": _outcome(partial(scrub_string, text, strict=True)),
            "findings": _outcome(partial(_findings, text)),
        }

    values: dict[str, Any] = {}
    for entry in inputs["values"]:
        value = copy.deepcopy(entry["value"])
        values[entry["id"]] = {
            "scrubbed": _outcome(partial(scrub_value, value, strict=True)),
        }

    attributes: dict[str, Any] = {}
    for entry in inputs["attributes"]:
        attrs = copy.deepcopy(entry["attributes"])
        attributes[entry["id"]] = {
            "scrubbed": _outcome(partial(scrub_attributes, attrs, strict=True)),
        }

    return {
        "presidio_version": PRESIDIO_VERSION,
        "spacy_model": SPACY_MODEL,
        "strings": strings,
        "values": values,
        "attributes": attributes,
    }


def _print_expected_block(canonical: str) -> None:
    # ``canonical`` ends with a newline, so END_MARKER starts its own line.
    print(f"{BEGIN_MARKER}\n{canonical}{END_MARKER}", flush=True)


def _differences(actual: dict[str, Any], expected: Any) -> list[str]:
    """Where *actual* and *expected* differ, as header keys and ids only."""
    if not isinstance(expected, dict):
        return ["expected.json: top level is not an object"]
    lines = []
    for key in HEADER_KEYS:
        if actual.get(key) != expected.get(key):
            lines.append(f"header: {key}")
    extra = sorted(set(expected) - set(HEADER_KEYS) - set(LAYERS))
    if extra:
        lines.append(f"unexpected top-level keys: {extra}")
    for layer in LAYERS:
        got = actual.get(layer, {})
        want = expected.get(layer)
        if not isinstance(want, dict):
            lines.append(f"{layer}: missing or not an object in expected.json")
            continue
        ids = sorted(
            key for key in set(got) | set(want) if got.get(key) != want.get(key)
        )
        if ids:
            shown = ids[:MAX_REPORTED_IDS]
            hidden = len(ids) - len(shown)
            more = f" (+{hidden} more)" if hidden else ""
            lines.append(f"{layer}: {len(ids)} differing ids: {shown}{more}")
    return lines


def test_corpus_inputs_are_well_formed() -> None:
    inputs = _load_inputs()

    assert isinstance(inputs, dict), "inputs.json: top level is not an object"
    version = inputs.get("presidio_version")
    assert version == PRESIDIO_VERSION, f"inputs.json: presidio_version is {version}"
    for layer in LAYERS:
        entries = inputs.get(layer)
        assert isinstance(entries, list), f"inputs.json: layer {layer!r} is not a list"
        assert entries, f"inputs.json: layer {layer!r} is empty"
        for index, entry in enumerate(entries):
            assert isinstance(entry, dict), f"{layer}[{index}] is not an object"
            assert isinstance(entry.get("id"), str), f"{layer}[{index}] has no id"

    ids = [entry["id"] for layer in LAYERS for entry in inputs[layer]]
    duplicates = sorted({id_ for id_ in ids if ids.count(id_) > 1})
    assert not duplicates, f"inputs.json: duplicate ids {duplicates}"
    not_kebab = sorted(id_ for id_ in ids if not _KEBAB_ID.fullmatch(id_))
    assert not not_kebab, f"inputs.json: ids not in kebab-case {not_kebab}"

    strings = inputs["strings"]
    bad_texts = [e["id"] for e in strings if not isinstance(e.get("text"), str)]
    assert not bad_texts, f"strings: text is not a string for ids {bad_texts}"
    no_value = [e["id"] for e in inputs["values"] if "value" not in e]
    assert not no_value, f"values: no value for ids {no_value}"
    bad_attributes = []
    for entry in inputs["attributes"]:
        if not isinstance(entry.get("attributes"), dict):
            bad_attributes.append(entry["id"])
    assert not bad_attributes, f"attributes: not an object for ids {bad_attributes}"


def test_presidio_golden_corpus_matches_expected() -> None:
    from tracer.utils import pii_scrubber

    # Never skip: without the engines the scrubber fails open, and unscrubbed
    # text would be recorded as golden.
    if pii_scrubber._ensure_engines() is not True:
        pytest.fail(ENGINES_MISSING, pytrace=False)
    for dist in ("presidio-analyzer", "presidio-anonymizer"):
        installed = importlib.metadata.version(dist)
        assert installed == PRESIDIO_VERSION, f"{dist} {installed} is installed"

    actual = _actual(_load_inputs())
    helper_failed = []
    tied = []
    for id_, result in actual["strings"].items():
        # The corpus has no over-length strings, so a raise from _findings where the
        # scrub returned text is a bug in the helper; it would also hide ties.
        if isinstance(result["findings"], dict):
            if isinstance(result["scrubbed"], str):
                helper_failed.append(id_)
        elif _hash_order_tie(result["findings"]):
            tied.append(id_)
    if helper_failed:
        pytest.fail(f"{HELPER_FAILED} {sorted(helper_failed)}", pytrace=False)
    if tied:
        pytest.fail(f"{TIED} {sorted(tied)}", pytrace=False)
    # ASCII-escaped on purpose: the corpus holds NBSP, BOM, combining marks and
    # look-alike letters that a copy out of a CI log could silently change.
    canonical = json.dumps(actual, indent=2, sort_keys=True, ensure_ascii=True)
    canonical += "\n"

    if not EXPECTED_PATH.exists():
        _print_expected_block(canonical)
        pytest.fail("expected.json missing; commit the printed JSON", pytrace=False)

    try:
        expected = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        _print_expected_block(canonical)
        pytest.fail("expected.json is not valid JSON; commit the print", pytrace=False)
    # Compare what would be committed, after the JSON round trip.
    committed = json.loads(canonical)
    if committed != expected:
        _print_expected_block(canonical)
        differences = _differences(committed, expected)
        if not differences:
            differences = ["(no id-level difference found)"]
        pytest.fail("\n".join([MISMATCH, *differences]), pytrace=False)
