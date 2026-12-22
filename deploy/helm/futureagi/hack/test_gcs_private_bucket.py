"""Helm template policy checks for external GCS installs without privateBucket."""

import unittest
from pathlib import Path

CHART = Path(__file__).resolve().parent.parent


class ExternalGcsPrivateBucketTemplateTests(unittest.TestCase):
    def test_validate_allows_empty_private_bucket_but_rejects_same_bucket(self):
        validate_tpl = (CHART / "templates/validate.yaml").read_text(encoding="utf-8")
        self.assertIn(
            "objectStorage.privateBucket must differ from objectStorage.bucket",
            validate_tpl,
        )
        self.assertNotIn(
            "objectStorage.privateBucket is required with objectStorage.backend=gcs",
            validate_tpl,
        )

    def test_notes_warns_when_external_gcs_omits_private_bucket(self):
        notes_tpl = (CHART / "templates/NOTES.txt").read_text(encoding="utf-8")
        self.assertIn('eq $v.objectStorage.backend "gcs"', notes_tpl)
        self.assertIn("objectStorage.privateBucket", notes_tpl)
        self.assertIn("UPGRADING.md", notes_tpl)


if __name__ == "__main__":
    unittest.main()
