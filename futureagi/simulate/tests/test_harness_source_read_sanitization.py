"""Regression tests for harness job read sanitization."""


class TestHarnessSourceForRead:
    def test_omits_inline_environment_values_while_preserving_other_fields(self):
        from simulate.services.harness_provider import _source_for_read

        raw_source = {
            "kind": "repository",
            "repo": "acme/agent",
            "ref": "main",
            "environment_values": {
                "OPENAI_API_KEY": "sk-secret-value",
                "DB_URL": "postgres://secret",
            },
        }
        sanitized = _source_for_read(raw_source)

        assert "environment_values" not in sanitized
        assert sanitized == {
            "kind": "repository",
            "repo": "acme/agent",
            "ref": "main",
        }
        # Original payload dict is not mutated.
        assert "environment_values" in raw_source
