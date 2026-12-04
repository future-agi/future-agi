import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "release_seed_steps", Path(__file__).with_name("release-seed-steps.py")
)
seeds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seeds)

DIGEST = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "b" * 64
OPERATOR = {
    "id": "grandfather-autoreload-10000",
    "kind": "operator",
    "completion_scope": "environment",
}
# deployment's deploy/release-steps.json as shipped before the first seed bump.
SHIPPED = '{\n  "steps": [\n    {\n      "id": "grandfather-autoreload-10000",\n      "kind": "operator",\n      "completion_scope": "environment"\n    }\n  ]\n}\n'


def seed(command, suffix, digest):
    return {
        "id": command.replace("_", "-") + "-" + suffix,
        "kind": "auto",
        "command": ["python", "manage.py", command],
        "backend_digest": digest,
    }


class RewriteTests(unittest.TestCase):
    def run_main(self, text, version="v1.64.0", digest=DIGEST):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-steps.json"
            if text is not None:
                path.write_text(text)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = seeds.main(["release-seed-steps.py", str(path), version, digest])
            return code, path.read_text() if path.exists() else None, stderr.getvalue()

    def test_first_bump_appends_both_seeds_after_existing_entries(self):
        code, output, _ = self.run_main(SHIPPED)
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(output)["steps"],
            [
                OPERATOR,
                seed("seed_system_evals", "v1-64-0", DIGEST),
                seed("seed_ready_environments", "v1-64-0", DIGEST),
            ],
        )
        self.assertTrue(output.endswith("}\n"))
        self.assertEqual(output, json.dumps(json.loads(output), indent=2) + "\n")
        # The untouched part keeps its exact spelling.
        self.assertTrue(output.startswith(SHIPPED[: SHIPPED.index("    }")]))

    def test_next_bump_replaces_old_seeds_and_keeps_other_entries_in_order(self):
        other = {"id": "other-auto", "kind": "auto", "command": ["python", "manage.py", "x"], "backend_digest": OLD_DIGEST}
        text = json.dumps(
            {
                "steps": [
                    OPERATOR,
                    seed("seed_system_evals", "v1-63-0", OLD_DIGEST),
                    other,
                    seed("seed_ready_environments", "v1-63-0", OLD_DIGEST),
                    seed("seed_ready_environments", "v1-62-0", OLD_DIGEST),
                ]
            },
            indent=2,
        )
        code, output, _ = self.run_main(text)
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(output)["steps"],
            [
                OPERATOR,
                other,
                seed("seed_system_evals", "v1-64-0", DIGEST),
                seed("seed_ready_environments", "v1-64-0", DIGEST),
            ],
        )

    def test_rerun_for_the_same_release_is_byte_identical(self):
        _, first, _ = self.run_main(SHIPPED)
        _, second, _ = self.run_main(first)
        self.assertEqual(first, second)

    def test_prerelease_version_becomes_a_valid_step_id(self):
        code, output, _ = self.run_main(SHIPPED, version="v1.64.0-rc.2")
        self.assertEqual(code, 0)
        ids = [step["id"] for step in json.loads(output)["steps"][1:]]
        self.assertEqual(ids, ["seed-system-evals-v1-64-0-rc-2", "seed-ready-environments-v1-64-0-rc-2"])

    def test_missing_file_fails_without_creating_one(self):
        code, output, stderr = self.run_main(None)
        self.assertEqual(code, 1)
        self.assertIsNone(output)
        self.assertIn("::error::", stderr)

    def test_bad_input_fails_and_leaves_the_file_unchanged(self):
        cases = [
            ("{", "v1.64.0", DIGEST),
            ("[]", "v1.64.0", DIGEST),
            ('{"steps": {}}', "v1.64.0", DIGEST),
            ('{"steps": [], "extra": 1}', "v1.64.0", DIGEST),
            ('{"steps": [], "steps": []}', "v1.64.0", DIGEST),
            ('{"steps": [{"kind": "auto"}]}', "v1.64.0", DIGEST),
            ('{"steps": [null]}', "v1.64.0", DIGEST),
            (SHIPPED, "1.64.0", DIGEST),
            (SHIPPED, "latest", DIGEST),
            (SHIPPED, "v1.64.0", "sha256:abc"),
            (SHIPPED, "v1.64.0", ""),
        ]
        for text, version, digest in cases:
            with self.subTest(text=text, version=version, digest=digest):
                code, output, stderr = self.run_main(text, version, digest)
                self.assertEqual(code, 1)
                self.assertEqual(output, text)
                self.assertIn("::error::", stderr)


if __name__ == "__main__":
    unittest.main()
