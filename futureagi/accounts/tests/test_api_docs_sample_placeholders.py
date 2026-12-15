from __future__ import annotations

import re
from pathlib import Path
from unittest import TestCase

API_DOCS_ROOT = Path(__file__).resolve().parents[2] / "api_docs"
ALLOWED_PLACEHOLDER_DOMAINS = frozenset({"example.com", "example.org", "example.net"})
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
PASSWORD_FIELD_PATTERN = re.compile(r'"password"\s*:\s*"([^"]*)"')


def _is_placeholder_password(value: str) -> bool:
    if value == "":
        return True
    if value.startswith("<") and value.endswith(">"):
        return True
    return "{{" in value and "}}" in value


class ApiDocsSamplePlaceholdersTests(TestCase):
    def test_access_token_and_signup_requests_use_placeholders(self) -> None:
        token_doc = (
            API_DOCS_ROOT / "accounts" / "access" / "Get access Token.bru"
        ).read_text(encoding="utf-8")
        signup_doc = (API_DOCS_ROOT / "accounts" / "access" / "signup.bru").read_text(
            encoding="utf-8"
        )

        self.assertIn('"email": "user@example.com"', token_doc)
        self.assertIn('"password": "<YOUR_PASSWORD>"', token_doc)
        self.assertIn('"email": "user@example.com"', signup_doc)
        self.assertIn('"password":"<YOUR_PASSWORD>"', signup_doc)

    def test_all_bruno_requests_use_placeholder_emails_and_passwords(self) -> None:
        bru_files = sorted(API_DOCS_ROOT.rglob("*.bru"))
        self.assertGreater(len(bru_files), 0)

        non_placeholder_locations: list[str] = []
        for path in bru_files:
            rel = path.relative_to(API_DOCS_ROOT).as_posix()
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                for match in EMAIL_PATTERN.finditer(line):
                    domain = match.group(1).lower()
                    if domain not in ALLOWED_PLACEHOLDER_DOMAINS:
                        non_placeholder_locations.append(f"{rel}:{lineno}:email_domain")
                for match in PASSWORD_FIELD_PATTERN.finditer(line):
                    if not _is_placeholder_password(match.group(1)):
                        non_placeholder_locations.append(f"{rel}:{lineno}:password")

        self.assertEqual(non_placeholder_locations, [])
