"""Unit tests ensuring uploaded transcripts are pre-budgeted before PII analysis."""

from __future__ import annotations

import re
from unittest.mock import patch

from simulate.selectors.evidence_import import (
    MAX_IMPORT_CHARS,
    stored_transcripts,
)
from simulate.utils.transcript_parse import ParsedTranscript, ParsedTurn
from tracer.utils.pii_scrubber import STRADDLE_CHARS, PiiFinding

SELECTOR = "simulate.selectors.evidence_import"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _fake_find_pii(texts: list[str], **_kwargs) -> list[list[PiiFinding]]:
    results: list[list[PiiFinding]] = []
    for text in texts:
        hits = [
            PiiFinding(
                entity="EMAIL_ADDRESS",
                start=m.start(),
                end=m.end(),
                value=m.group(0),
                replacement="<EMAIL_ADDRESS>",
            )
            for m in EMAIL_RE.finditer(text)
        ]
        results.append(hits)
    return results


def _parsed(*texts: str) -> ParsedTranscript:
    return ParsedTranscript(
        turns=tuple(
            ParsedTurn(role="user" if i % 2 == 0 else "agent", text=text)
            for i, text in enumerate(texts)
        ),
        left_out=0,
    )


def test_twenty_large_transcripts_pass_bounded_text_to_find_pii() -> None:
    count = 20
    # 500k-char transcript per file = 10M total raw characters.
    chunk = "customer asked about billing status " * 14_000
    assert len(chunk) > 500_000
    named = [(f"call-{i}.txt", _parsed(chunk)) for i in range(count)]

    seen_lengths: list[int] = []

    def spy_find_pii(texts: list[str], **kwargs) -> list[list[PiiFinding]]:
        seen_lengths.extend(len(t) for t in texts)
        return _fake_find_pii(texts, **kwargs)

    with patch(f"{SELECTOR}.find_pii", side_effect=spy_find_pii):
        stored, redaction = stored_transcripts(named)

    assert len(stored) == count
    assert redaction.method == "presidio"
    total_scanned = sum(seen_lengths)
    max_expected = (
        MAX_IMPORT_CHARS
        + count * (STRADDLE_CHARS * 2)
        + sum(len(name) for name, _ in named)
    )
    assert total_scanned <= max_expected
    assert total_scanned < 100_000
    assert all(item.turns_truncated for item in stored)


def test_pii_inside_kept_prefix_is_fully_redacted_on_large_transcript() -> None:
    prefix = "Please send the receipt to alice@example.com right away. "
    body = prefix + ("follow up details " * 30_000)
    named = [("support.txt", _parsed(body))]

    with patch(f"{SELECTOR}.find_pii", side_effect=_fake_find_pii):
        stored, redaction = stored_transcripts(named)

    assert len(stored) == 1
    kept_text = " ".join(turn.text for turn in stored[0].turns)
    assert "alice@example.com" not in kept_text
    assert "<EMAIL_ADDRESS>" in kept_text
    assert redaction.total >= 1


def test_whitespace_boundary_cut_never_splits_token_at_boundary() -> None:
    # Place an email straddling the pre-redaction budget boundary (share + 2 * STRADDLE_CHARS).
    share = MAX_IMPORT_CHARS
    pre_budget = share + STRADDLE_CHARS * 2
    filler = "word " * ((pre_budget - 8) // 5)
    email = "boundary.user@example.com"
    body = f"{filler}{email} " + ("trailing " * 5_000)
    assert len(filler) < pre_budget < len(filler) + len(email)
    named = [("boundary.txt", _parsed(body))]

    scanned_turns: list[str] = []

    def spy_find_pii(texts: list[str], **kwargs) -> list[list[PiiFinding]]:
        scanned_turns.extend(texts[1:])
        return _fake_find_pii(texts, **kwargs)

    with patch(f"{SELECTOR}.find_pii", side_effect=spy_find_pii):
        stored_transcripts(named)

    assert len(scanned_turns) == 1
    scanned = scanned_turns[0]
    assert len(scanned) <= pre_budget
    assert "boundary" not in scanned
    assert "@" not in scanned


def test_small_transcripts_behave_identically_without_truncation() -> None:
    named = [
        ("chat-1.txt", _parsed("Hi, my email is bob@example.com", "Got it, thanks.")),
        ("chat-2.txt", _parsed("Can you check order 42?", "Sure, looking now.")),
    ]
    scanned_inputs: list[list[str]] = []

    def spy_find_pii(texts: list[str], **kwargs) -> list[list[PiiFinding]]:
        scanned_inputs.append(list(texts))
        return _fake_find_pii(texts, **kwargs)

    with patch(f"{SELECTOR}.find_pii", side_effect=spy_find_pii):
        stored, redaction = stored_transcripts(named)

    assert scanned_inputs == [
        [
            "chat-1.txt",
            "chat-2.txt",
            "Hi, my email is bob@example.com",
            "Got it, thanks.",
            "Can you check order 42?",
            "Sure, looking now.",
        ]
    ]
    assert len(stored) == 2
    assert stored[0].turns[0].text == "Hi, my email is <EMAIL_ADDRESS>"
    assert stored[0].turns[1].text == "Got it, thanks."
    assert stored[0].turns_truncated is False
    assert stored[0].turns_omitted == 0
    assert stored[1].turns[0].text == "Can you check order 42?"
    assert stored[1].turns_truncated is False
    assert redaction.total == 1
