"""Offline regressions for the Groq model catalog.

Runs directly with Python's standard library, without Django, provider
credentials, or network access.
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_DIR = Path(__file__).resolve().parents[1]
ACTIVE_GROQ_MODELS = (
    "groq/llama-3.3-70b-versatile",
    "groq/llama-3.1-8b-instant",
)
RETIRED_GROQ_MODELS = (
    "groq/llama3-8b-8192",
    "groq/llama3-70b-8192",
    "groq/gemma2-9b-it",
    "groq/distil-whisper-large-v3-en",
    "groq/meta-llama/llama-4-maverick-17b-128e-instruct",
    "groq/compound-beta",
    "groq/compound-beta-mini",
    "groq/playai-tts-arabic",
    "groq/playai-tts",
    "groq/deepseek-r1-distill-llama-70b",
)


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, MODULE_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestGroqCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(sys.modules, {"ee.prompts.additional_models": None}):
            cls.catalog = _load_module("groq_catalog", "available_models.py")
        with patch.dict(
            sys.modules,
            {
                "agentic_eval.core_evals.run_prompt.available_models": cls.catalog,
            },
        ):
            cls.pricing = _load_module("groq_pricing", "model_pricing.py")

    def test_retired_groq_models_are_not_offered(self):
        for catalog in (
            self.catalog.OSS_AVAILABLE_MODELS,
            self.catalog.AVAILABLE_MODELS,
        ):
            names = {
                model["model_name"]
                for model in catalog
                if model["providers"] == "groq"
            }
            for retired in RETIRED_GROQ_MODELS:
                with self.subTest(model=retired):
                    self.assertNotIn(retired, names)
            for active in ACTIVE_GROQ_MODELS:
                with self.subTest(model=active):
                    self.assertIn(active, names)

    def test_retired_groq_models_keep_historical_pricing(self):
        for retired in RETIRED_GROQ_MODELS:
            with self.subTest(model=retired):
                self.assertTrue(self.pricing.get_model_pricing(retired))
