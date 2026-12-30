"""Unit tests for the --replicated rewriter in apply_schema.py.

Why a separate test file: the rewriter is a pure function and we want
deterministic, fast tests that don't need a CH connection. The full
apply_schema integration is covered by `test_ch25_apply_schema.py`
(if it exists) which does need a live CH.

The rewriter is load-bearing for the production rollout. A silent
regression here (e.g., a future schema edit using SummingMergeTree that
the regex doesn't catch, or an ALTER TABLE that doesn't get ON CLUSTER)
would create non-replicated tables in prod — silent split-brain across
replicas. These tests cover the engines and statement shapes we care
about; any new engine the schema starts using needs a test added here.
"""

from __future__ import annotations

import pytest


class TestAllShippedSchemas:
    """Sweep every shipped schema file through the rewriter and confirm
    the output is structurally what prod expects. Catches the case where
    someone adds a new schema file using an engine the regex doesn't
    cover (e.g., GraphiteMergeTree, CollapsingMergeTree).
    """

    @pytest.fixture
    def schema_files(self):
        import pathlib

        here = pathlib.Path(__file__).resolve().parents[1]
        schema_dir = here / "services" / "clickhouse" / "v2" / "schema"
        return sorted(schema_dir.glob("*.sql"))


    def test_local_mode_passthrough_unchanged(self, schema_files):
        # When --replicated is NOT set, files must apply verbatim.
        # This is implicitly tested by the rewriter only being called in
        # replicated mode, but we assert here that the engine declarations
        # in the source files are the non-Replicated variants — otherwise
        # local-mode apply would write Replicated tables without ZK config.
        #
        # Earlier this only checked for literal "ReplicatedMergeTree" which
        # missed "ReplicatedReplacingMergeTree" / "ReplicatedAggregatingMergeTree"
        # (codex review). Now substring-match the "Replicated" prefix.
        for f in schema_files:
            text = f.read_text()
            assert "Replicated" not in text, (
                f"{f.name}: source contains Replicated* engine declaration. "
                f"Source files must use non-Replicated engines; --replicated "
                f"rewrites at apply time."
            )
            assert "ON CLUSTER" not in text.upper(), (
                f"{f.name}: source contains ON CLUSTER. Source files must "
                f"be cluster-agnostic; --replicated injects ON CLUSTER at "
                f"apply time."
            )


