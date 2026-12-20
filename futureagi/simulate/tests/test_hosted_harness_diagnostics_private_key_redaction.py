"""Private key blocks in diagnostics text are redacted in one linear pass."""

import itertools
import re
import time

import pytest

from simulate.services import hosted_harness_diagnostics as diagnostics

# The single-regex form of the redaction; its spans are the reference. Its lazy branch
# rescans to the end of the text for every BEGIN header without an END, so the inputs
# it sees are small.
_REFERENCE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\n]*PRIVATE KEY-----"
    r"(?:.*?-----END [^-\n]*PRIVATE KEY-----|[A-Za-z0-9+/=\s]*)",
    re.DOTALL,
)
_MASK = "[REDACTED PRIVATE KEY]"
_BEGIN = "-----BEGIN PRIVATE KEY-----"
_END = "-----END PRIVATE KEY-----"
_RSA = "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
_EC = "-----BEGIN EC PRIVATE KEY-----\nk\n-----END EC PRIVATE KEY-----"
_ODD = "-----BEGIN encrypted.v2 PRIVATE KEY-----\nk\n-----END a b PRIVATE KEY-----"
# Not headers: a label cannot hold a dash or a line break.
_DASH_LABEL = "-----BEGIN A-B PRIVATE KEY-----\nk\n"
_SPLIT_LABEL = "-----BEGIN A\nPRIVATE KEY-----\nk\n"
# Each header starts in the closing dashes of the header before it.
_BEGIN_IN_BEGIN = "-----BEGIN A PRIVATE KEY" + _RSA
_END_IN_BEGIN = "-----BEGIN A PRIVATE KEY-----END A PRIVATE KEY-----\nk\n" + _END
_BEGIN_IN_END = "-----BEGIN A PRIVATE KEY-----\nk\n-----END A PRIVATE KEY" + _RSA
# Base64 lines, then text whose first word is base64 characters too.
_UNCLOSED_THEN_TEXT = f"{_BEGIN}\nMIIE\nKq9Z+/==\nbye, see you"
# The log redaction judges unclosed key bodies by line shape, so its cases use a
# full-width base64 line; a short all-caps line such as MIIE reads as a word.
_WIDE_BODY_LINE = "MIIE" + "Kq9Z+/Ab" * 7 + "Kq9Z"
_UNCLOSED_WIDE_THEN_TEXT = f"{_BEGIN}\n{_WIDE_BODY_LINE}\nKq9Z+/==\nbye, see you"
# Joined in every order, these pieces also make headers that share dashes.
_PIECES = (
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----END RSA PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY",
    "-----END ec PRIVATE KEY",
    "-----",
    "\n",
    "x",
)


def _reference(text):
    return _REFERENCE_PRIVATE_KEY.sub(_MASK, text)


def test_many_private_key_headers_without_an_end_are_redacted_in_linear_time():
    # 5,000 BEGIN headers and no END, followed by 1 MB the lazy branch rescans for
    # each header.
    text = f"{_BEGIN}\n" * 5000 + "x" * 1_000_000
    # Each header takes its line break; the last one also takes the run of x's.
    assert _reference(f"{_BEGIN}\n" * 3 + "x" * 10) == _MASK * 3

    started = time.perf_counter()
    redacted = diagnostics.redact_log_text(text)

    assert time.perf_counter() - started < 5
    assert _BEGIN not in redacted
    assert redacted == "\n".join([_MASK] * 5000)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(f"a\n{_RSA}\nb", f"a\n{_MASK}\nb", id="matched-pair"),
        pytest.param(f"a\n{_BEGIN}\nMIIE", f"a\n{_MASK}", id="unclosed"),
        pytest.param(
            f"a\n{_UNCLOSED_WIDE_THEN_TEXT}",
            f"a\n{_MASK}\nbye, see you",
            id="unclosed-then-text",
        ),
        pytest.param(f"a {_BEGIN}, b", f"a {_MASK}, b", id="unclosed-empty-body"),
        pytest.param(
            f"{_BEGIN}, {_BEGIN}\n{_WIDE_BODY_LINE}",
            f"{_MASK}, {_MASK}",
            id="two-unclosed",
        ),
        pytest.param(f"{_BEGIN}\n{_RSA}\n{_END}", f"{_MASK}\n{_MASK}", id="nested"),
        pytest.param(f"{_END}\n{_EC}", f"{_MASK}\n{_MASK}", id="end-before-begin"),
        pytest.param(_BEGIN + _END, _MASK, id="empty-body"),
        pytest.param(_ODD, _MASK, id="any-label"),
        pytest.param(_DASH_LABEL + _END, _DASH_LABEL + _MASK, id="dash-in-label"),
        pytest.param(_END_IN_BEGIN, _MASK, id="end-in-begin-dashes"),
    ],
)
def test_log_text_redacts_its_private_key_spans(text, expected):
    assert diagnostics.redact_log_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param("no key here", id="no-header"),
        pytest.param(_RSA, id="matched-pair"),
        pytest.param(f"log\n{_BEGIN}\nMIIE\nrest", id="begin-without-end"),
        pytest.param(f"log\n{_UNCLOSED_THEN_TEXT}", id="begin-without-end-then-text"),
        pytest.param(f"log {_BEGIN}, rest", id="begin-without-end-or-body"),
        pytest.param(f"{_BEGIN}\n{_RSA}\n{_END}", id="nested-begins"),
        pytest.param(f"{_END}\nMIIE\n{_RSA}", id="end-before-begin"),
        pytest.param(f"{_RSA}\n{_EC}\n{_ODD}\n{_BEGIN}\nk\n{_END}", id="labels"),
        pytest.param(f"a\n{_RSA}\nb\n{_EC}\nc\n{_BEGIN}\nd", id="multiple-blocks"),
        pytest.param(_BEGIN + _END, id="empty-body"),
        pytest.param(_DASH_LABEL + _END, id="dash-in-label"),
        pytest.param(_SPLIT_LABEL + _END, id="line-break-in-label"),
        pytest.param(_BEGIN_IN_BEGIN, id="begin-in-begin-dashes"),
        pytest.param(_END_IN_BEGIN, id="end-in-begin-dashes"),
        pytest.param(_BEGIN_IN_END, id="begin-in-end-dashes"),
    ],
)
def test_private_key_spans_match_the_reference_pattern(text):
    assert diagnostics._redact_private_keys(text) == _reference(text)


def test_every_short_join_of_header_pieces_matches_the_reference_pattern():
    for size in range(1, 6):
        for pieces in itertools.product(_PIECES, repeat=size):
            text = "".join(pieces)
            expected = _reference(text)
            assert diagnostics._redact_private_keys(text) == expected, repr(text)
