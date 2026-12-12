"""Unit tests for the local Error Feed mail sink."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from django.core.mail import EmailMessage

DRIVERS_DIR = Path(__file__).resolve().parent
if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

import error_feed_mail


class ErrorFeedMailTests(unittest.TestCase):
    def test_same_second_backends_generate_distinct_filenames_and_separate_invites(
        self,
    ):
        env = {"E2E_ERROR_FEED_PROFILE": "th8613", "ENV_TYPE": "local"}
        with (
            patch.dict(os.environ, env, clear=False),
            tempfile.TemporaryDirectory(prefix="th8613-mail-test-") as tmp,
        ):
            filenames = set()
            for _ in range(50):
                backend = error_feed_mail.EmailBackend()
                backend.file_path = tmp
                filenames.add(backend._get_filename())
            self.assertEqual(len(filenames), 50)

            member = "e2e-h1-0-abc-member@futureagi.com"
            viewer = "e2e-h1-0-abc-viewer@futureagi.com"
            member_link = "http://localhost:3113/auth/jwt/invitation/accept/uid1/tok1"
            viewer_link = "http://localhost:3113/auth/jwt/invitation/accept/uid2/tok2"
            for recipient, link in ((member, member_link), (viewer, viewer_link)):
                backend = error_feed_mail.EmailBackend()
                backend.file_path = tmp
                msg = EmailMessage(
                    subject="Invite",
                    body=f"Accept here: {link}",
                    from_email="noreply@futureagi.com",
                    to=[recipient],
                    connection=backend,
                )
                msg.send()

            with patch.object(error_feed_mail, "Path", return_value=Path(tmp)):
                self.assertEqual(error_feed_mail.invitation(member), member_link)
                self.assertEqual(error_feed_mail.invitation(viewer), viewer_link)


if __name__ == "__main__":
    unittest.main()
