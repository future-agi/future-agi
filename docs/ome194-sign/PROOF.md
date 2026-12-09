# OME-194 signing: proof (partial, the run hit its time limit)

Branch `fa/final8-sign`. Base arm F7 `158d0600c1c86b5d432725fad7c3a31c8637274a`. Tip arm: signing commit `920e16e1e41819cc70307dd116deae6da9f3d8d3`. This file is the only change after the tip arm.
Runner: `futureagi/future-agi-base:v1.0.6` plus the backend requirements, with PostgreSQL 16, Redis 7 and ClickHouse 25.3 in Docker, none of them privileged.

## Checks that ran

- `python -m compileall` on the six changed migrations: exit 0.
- AST outside `UPDATE_SAFETY` (`ast.dump`, attributes excluded) equals F7's for agentcc 0056, 0075, 0076, 0077 and simulate 0103, 0104.
- `scripts/check_update_safety.py` `validate_declaration`, run on each file's declaration. Every file gives the same refusal: "`<path>`: mitigation, reviewer, review-comment URL and large-volume rehearsal are mandatory". With only `reviewer`, `review` and `large_volume_rehearsal` substituted, each file passes. Values in the tree: reviewer `<actual-github-login>`, review `<actual-PR-review-discussion-permalink>`, large_volume_rehearsal `False`. Mitigation lengths: 0075 1571, 0076 1985, 0077 1963, 0103 1998, 0104 1997, 0056 1997 (the gate's limit is 2000).
- Gate history check: with `--base 745fb5f2` or `--base 158d0600`, agentcc 0075 and simulate 0103 are refused as edits to an existing migration ("deployed histories are immutable"). Neither has a row in `migration-edit-reviews.json`, and S1 does not list one. At v1.59.1 `1cca6b23` and dev `a57edc34`, none of the six files exists, so the gate treats them as new migrations and validates their declarations, as above.
- `deploy/tests/test_update_safety_gate.py`:

| arm          | total | passed | failed | errors |
| ------------ | ----: | -----: | -----: | -----: |
| F7 158d0600  |   138 |    136 |      2 |      0 |
| tip 920e16e1 |   138 |    137 |      1 |      0 |

NEW failures: none. `MigrationEditReviewFileTests::test_every_reviewed_edit_matches_the_tree_and_names_a_reason` fails at F7 and passes at the tip. `InspectedNonClickHousePinsTests::test_each_exact_pin_is_scoped_to_its_inspected_blob_and_path` fails in both arms on the same `error_codes.py` digest.

- Banned-word scan over the added lines of `158d0600..920e16e1`, case-insensitive, whole words: 0 hits. Three hits are identifiers or file names (`self-hosted`, `hosted_gateway_migrate`, `hosted-migration-job.yaml`, `handoff-phase4-hosted-runs.md`), not the bare word.
- gitleaks 8.30.1 (binary sha256 `88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509`), config-free: a bare clone, so no `.gitleaks.toml` is read; an empty `--gitleaks-ignore-path`; `--ignore-gitleaks-allow`; `env -i`. Range `158d0600..920e16e1`: 10 commits scanned, no leaks found.

## F7 arm only (the tip arm did not finish in time)

| suite                              |                           F7 total | passed | failed | tip                         |
| ---------------------------------- | ---------------------------------: | -----: | -----: | --------------------------- |
| simulate migration tests (6 files) |                                 91 |     91 |      0 | NOT RUN TO COMPLETION: FAIL |
| agentcc migration tests (11 files) |                                140 |    140 |      0 | NOT RUN: FAIL               |
| `migrate --plan`, one leaf per app | 985 migrations, 22 apps, 22 leaves |        |        | NOT RUN: FAIL               |

Expected at the tip: `simulate/tests/test_migration_update_safety.py::test_the_update_probe_reads_the_declared_tables` asserts `large_volume_rehearsal is True`. S1 sets `False`, so its `0103_encrypt_agent_definition_api_key` and `0104_remove_agent_definition_api_key` cases are expected to go red. The tip has no migration operation change (the AST check above), so `migrate --plan` is expected to match F7. Neither expectation was run.
