import unittest

from temporal_registration_witness import NAMES, keyword_types, registered_during_migrate


class TemporalRegistrationWitnessTests(unittest.TestCase):
    def test_accepts_only_fresh_migration_evidence(self):
        names = "EvalTaskOrgId, EvalTaskProjectId, EvalTaskRunType, EvalTaskStatus"
        positive = f"Registered Temporal search attributes: {names}"
        applying = "  Applying tracer.0093_register_eval_task_search_attributes..."
        self.assertTrue(registered_during_migrate([applying + positive, " OK"]))
        self.assertTrue(registered_during_migrate([applying, positive, " OK"]))
        already = f"Temporal search attributes already registered: {names}"
        skip_flag = "FI_SKIP_TEMPORAL_SA_MIGRATION=1 — skipping Temporal search-attribute registration."
        unreachable = "WARNING: Temporal unreachable. Skipping search-attribute registration."
        for lines in ([], [applying, " OK"], [already], [skip_flag], [unreachable],
                      [positive, unreachable], [positive, skip_flag], [positive, already],
                      [positive, positive], [positive.replace("EvalTaskStatus", "Other")]):
            with self.subTest(lines=lines):
                self.assertFalse(registered_during_migrate(lines))

    def test_all_four_names_must_have_the_keyword_type(self):
        complete = {name: "Keyword" for name in NAMES} | {"Unrelated": "Text"}
        self.assertTrue(keyword_types(complete, "Keyword"))
        for name in NAMES:
            with self.subTest(name=name):
                missing = complete.copy()
                del missing[name]
                self.assertFalse(keyword_types(missing, "Keyword"))
                self.assertFalse(keyword_types(complete | {name: "Text"}, "Keyword"))
