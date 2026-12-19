from django.test import SimpleTestCase

from simulate.services.run_results_v3 import _persona_details
from tracer.services.simulation_investigation import (
    _CALLER_TEXT_LIMIT,
    _persona,
    _situation,
)


class ClassicCallerContextTests(SimpleTestCase):
    """Classic runs resolve caller situation and persona from shared row-level columns."""

    def test_classic_situation_and_persona_fallback_from_shared_resolver(self):
        classic = {
            "scenario_details": "Caller wants to cancel an annual renewal.",
            "persona_details": {
                "name": "Maya",
                "voice": "warm female",
                "age": "34",
                "traits": ["direct"],
            },
        }
        self.assertEqual(
            _situation(None, classic),
            "Caller wants to cancel an annual renewal.",
        )
        self.assertEqual(_persona(None, classic), classic["persona_details"])

    def test_name_only_persona_normalized_to_object(self):
        from_helper = _persona_details("Frustrated buyer")
        self.assertEqual(
            _persona(None, {"persona_details": from_helper}),
            {
                "name": "Frustrated buyer",
                "voice": None,
                "age": None,
                "traits": [],
            },
        )
        self.assertEqual(
            _persona(None, {"persona_details": "Frustrated buyer"}),
            {"name": "Frustrated buyer"},
        )

    def test_classic_missing_row_data_returns_none_for_both(self):
        classic = {"scenario_details": None, "persona_details": None}
        self.assertIsNone(_situation(None, classic))
        self.assertIsNone(_persona(None, classic))

    def test_oversized_classic_situation_and_persona_respect_text_limit(self):
        long_text = "x" * (_CALLER_TEXT_LIMIT + 500)
        classic = {
            "scenario_details": long_text,
            "persona_details": {"name": "Maya", "notes": long_text},
        }
        capped_situation = _situation(None, classic)
        capped_persona = _persona(None, classic)
        self.assertIsNotNone(capped_situation)
        self.assertLess(len(capped_situation), len(long_text))
        self.assertIsInstance(capped_persona, dict)
        self.assertEqual(set(capped_persona.keys()), {"name", "notes"})
        self.assertLess(len(capped_persona["notes"]), len(long_text))
