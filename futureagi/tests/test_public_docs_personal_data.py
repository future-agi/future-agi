"""Public docs (the Bruno collection and futureagi/docs) must not publish
personal data: personal home-directory paths, real people's email addresses or
hard-coded passwords. Use fixtures (example.com, ./fixtures/..., {{pwd}} or
<YOUR_PASSWORD>)."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

SCANNED = [
    (ROOT / "futureagi" / "api_docs", "*.bru"),
    (ROOT / "futureagi" / "docs", "*.md"),
]

HOME_PATH_RE = re.compile(
    r"(?:/Users|/home)/(?!runner/|user/|app/|node/|ubuntu/)[A-Za-z0-9._-]+/"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
FIXTURE_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}
LITERAL_PASSWORD_RE = re.compile(
    r'"(?:password|new_password|repeat_password)"\s*:\s*"(?!\{\{|<[^"<>]+>")[^"]+"'
)


def scanned_files():
    for base, pattern in SCANNED:
        yield from sorted(base.rglob(pattern))


def personal_data_hits(text: str) -> list[str]:
    hits = [m.group(0) for m in HOME_PATH_RE.finditer(text)]
    for m in EMAIL_RE.finditer(text):
        if m.group(1).lower() not in FIXTURE_EMAIL_DOMAINS:
            hits.append(m.group(0))
    hits.extend(m.group(0) for m in LITERAL_PASSWORD_RE.finditer(text))
    return hits


@pytest.mark.parametrize("base, pattern", SCANNED)
def test_scanned_trees_exist(base, pattern):
    assert any(True for _ in base.rglob(pattern))


@pytest.mark.parametrize(
    "text",
    [
        "file: @file(/home/alice/Downloads/SAML Metadata.xml)",
        "file: @file(/Users/bob/Downloads/test.csv)",
        '"notification_emails": ["jane.doe@gmail.com"]',
        "**Owner**: jane.doe@futureagi.com",
        '"password": "hunter2"',
    ],
)
def test_detector_flags_personal_data(text):
    assert personal_data_hits(text)


@pytest.mark.parametrize(
    "text",
    [
        "file: @file(./fixtures/SAML Metadata.xml)",
        '"email": "user@example.com"',
        '"password": "{{pwd}}"',
        '"password":"<YOUR_PASSWORD>"',
    ],
)
def test_detector_allows_fixtures(text):
    assert personal_data_hits(text) == []


def test_public_docs_carry_no_personal_data():
    offenders = {}
    for path in scanned_files():
        hits = personal_data_hits(path.read_text(errors="replace"))
        if hits:
            offenders[str(path.relative_to(ROOT))] = hits
    assert offenders == {}
