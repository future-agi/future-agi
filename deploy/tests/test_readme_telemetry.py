"""The README's telemetry paragraph matches the deployment telemetry code.

Static: reads README.md and futureagi/tfc/deployment_telemetry; nothing runs.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
TELEMETRY = ROOT / "futureagi" / "tfc" / "deployment_telemetry"


def telemetry_paragraph() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index("### Telemetry\n")
    body = text[start + len("### Telemetry\n") :].lstrip("\n")
    return body.split("\n\n", 1)[0]


class ReadmeTelemetryTest(unittest.TestCase):
    def test_code_still_sends_nothing_when_off(self) -> None:
        # The claims below rest on these two code facts; fail loudly if they move.
        sender = (TELEMETRY / "sender.py").read_text(encoding="utf-8")
        self.assertIn("Off means nothing is sent, not even a minimal registration.", sender)
        config = (TELEMETRY / "config.py").read_text(encoding="utf-8")
        self.assertIn("Off by default when unset.", config)

    def test_off_means_nothing_is_sent(self) -> None:
        paragraph = telemetry_paragraph()
        self.assertNotRegex(paragraph, r"(?i)opted.out install still sends")
        self.assertIn("nothing is sent, not even a registration", paragraph)

    def test_compose_default_is_off(self) -> None:
        paragraph = telemetry_paragraph()
        self.assertNotRegex(paragraph, r"(?i)\bon by default\b")
        self.assertRegex(paragraph, r"FUTURE_AGI_ANALYTICS=true")

    def test_registration_contents_are_stated_once(self) -> None:
        paragraph = telemetry_paragraph()
        self.assertEqual(len(re.findall(r"one registration", paragraph)), 1)
        self.assertIn("No traces, prompts, completions, datasets or API keys, ever.", paragraph)


if __name__ == "__main__":
    unittest.main()
