"""Verify key_at_rest supports INTEGRATION_ENCRYPTION_KEYS and comma-separated keys."""

import os
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import override_settings

from model_hub.services import key_at_rest


class KeyAtRestMultiKeyTests(unittest.TestCase):
    def test_key_problem_accepts_single_key(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertIsNone(key_at_rest.key_problem())
            self.assertTrue(key_at_rest.stable_key())

    def test_key_problem_accepts_comma_separated_keys_and_roundtrips(self):
        k1 = Fernet.generate_key().decode()
        k2 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=f"{k1},{k2}",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertIsNone(key_at_rest.key_problem())
            token = key_at_rest.encrypt("provider-secret-value")
            self.assertTrue(token.startswith(key_at_rest.ENCRYPTED_PREFIX))
            self.assertEqual(
                key_at_rest.read(token), ("ciphertext", "provider-secret-value")
            )

    def test_key_problem_accepts_plural_keys_only(self):
        k1 = Fernet.generate_key().decode()
        k2 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS=[k1, k2],
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertIsNone(key_at_rest.key_problem())
            token = key_at_rest.encrypt("plural-secret-value")
            self.assertTrue(token.startswith(key_at_rest.ENCRYPTED_PREFIX))
            self.assertEqual(
                key_at_rest.read(token), ("ciphertext", "plural-secret-value")
            )

    def test_key_problem_rejects_malformed_entry_in_key_list(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=f"{k1},not-a-fernet-key",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertEqual(key_at_rest.key_problem(), key_at_rest.MALFORMED_KEY)

    def test_key_problem_reports_ephemeral_and_missing(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertEqual(key_at_rest.key_problem(), key_at_rest.EPHEMERAL_KEY)

        with (
            patch.dict(os.environ, {}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            self.assertEqual(key_at_rest.key_problem(), key_at_rest.NO_KEY)
