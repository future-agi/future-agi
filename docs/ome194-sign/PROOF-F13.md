# OME-194 signing on F13: proof

Branch `fa/f13-fold-o194sign`. Base arm F13 `abe4cfdc0d09f2b0d3bf3b53fc743c30cf27d1bc` (`fa/final13-1057`). Tip arm `aedbe1c8eef619653cd961280cd660762346fc49`; the only commit after it adds this file and the two per-file tables.

| commit                                     | change                                                                                                                                                                        |
| ------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `93a9a152bc4d9dd8df8f40f3ec992fe173bbbcfd` | DSX three-way fold of the 11 signing commits of `fa/final8-sign` (`0a222c10`, after F7 `158d0600`) onto F13; `deploy/helm/futureagi/UPGRADING.md` left with conflict markers. |
| `9b76a3214c7e9195907ddc8b4c36f1f69c58474e` | Step 1: UPGRADING.md resolved.                                                                                                                                                |
| `aedbe1c8eef619653cd961280cd660762346fc49` | Step 3b: edit-review rows for agentcc 0075 and simulate 0103 (RL-SIGNOFF-1128-FA-CUT-S1-S4 `42d20c30` and its ADDENDUM-1 `9f0bbd0e`).                                         |

Inputs: `/srv/fleet/inputs/o194fin/`, `SHA256SUMS` verified (all OK). The five bundles were fetched in the order given; `fa/f13-fold-o194sign` = `93a9a152`, its parent = `abe4cfdc`.

Runner: `futureagi/future-agi-base:v1.0.6` plus the F13 `uv.lock` (all extras and the `dev` group; `pyproject.toml`, `uv.lock` and both requirements files are identical at both arms), Python 3.11.17, pytest 9.0.2, pytest-django 4.11.1, pytest-split 0.11.0. Each arm had its own PostgreSQL 16, Redis 7 and ClickHouse 25.3 (with `futureagi/.ci/clickhouse-test-config.xml` and `clickhouse-storage-policy.xml`), sharing one network namespace per arm on the `bin/test` ports. No container was privileged; no host setting was changed. S3/MinIO was not provided.

## 1. UPGRADING.md (step 1)

The conflict was between two versions of item 6 of "Before approving a release". Resolution, in upgrade order:

- **6.** F13's code sandbox item (OME-594): with `codeExecutor.enabled`, install the `futureagi/fa-code-executor.json` seccomp and `localhost/fa-code-executor` AppArmor profiles on every node the sandbox can run on, or set `codeExecutor.confinement: relaxed`. Text identical to F13.
- **7.** The signing side's item (OME-194), renumbered from 6: an upgrade from 1.59 or earlier requires the writer stop, then the whole `### Stop the old writers before upgrading` subsection (its six steps, "If migration fails" and the restore paragraph). Text identical to `0a222c10`.

Checks: the section between `## Before approving a release` and `## Prepare a signed release` equals F13's plus the inserted item 7 and subsection; it equals `0a222c10`'s plus the inserted item 6 and the renumbering. The rest of the file equals `0a222c10` and keeps the three writer-stop notes the signing added under Direct Helm, Argo CD and Flux. The `#stop-the-old-writers-before-upgrading` anchor used by `CHANGELOG.md`, `INSTALLATION.md` and the chart `README.md` still resolves. `git grep -n '^<<<<<<< \|^>>>>>>> '` with the release-lead pathspecs is empty. A verifier agent compared all three versions and confirmed this.

## 2. Re-check of the #19267 proofs at the tip (step 2)

- `python -m compileall` on the six signed migrations (agentcc 0056, 0075, 0076, 0077; simulate 0103, 0104): exit 0. They are the only `.py` files changed in `abe4cfdc..aedbe1c8`.
- AST outside the module-level `UPDATE_SAFETY` assignment (`ast.dump`, attributes excluded), F13 vs tip: EQUAL for all six; each file's bytes changed (declaration only).
- `deploy/tests/test_update_safety_gate.py` (stdlib unittest):

| arm          | total | passed | failed | errors |
| ------------ | ----: | -----: | -----: | -----: |
| F13 abe4cfdc |   138 |    136 |      2 |      0 |
| tip aedbe1c8 |   138 |    137 |      1 |      0 |

NEW failures: none. `MigrationEditReviewFileTests::test_every_reviewed_edit_matches_the_tree_and_names_a_reason` fails at F13 (agentcc 0056) and passes at the tip. `InspectedNonClickHousePinsTests::test_each_exact_pin_is_scoped_to_its_inspected_blob_and_path` fails at both arms on the same path (`futureagi/tfc/utils/error_codes.py`), as at F7.

## 3. Edit-review rows for agentcc 0075 and simulate 0103 (step 3b)

Two rows added to `deploy/update/migration-edit-reviews.json`, in path order, in the four-key form of the S1 rows of `920e16e1`:

| path                                                                     | before_sha256 (FINAL 745fb5f2 = F7 = F13)                          | after_sha256 (tip)                                                 |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------ | ------------------------------------------------------------------ |
| `futureagi/agentcc/migrations/0075_webhook_credential_columns.py`        | `81a50754a99e3d3be753249c765222afcfdc4169fe91abd3829881e604dd6bff` | `57138cfec38206aa412e46598887d6f53deca367bcd9f817450657fa30fa483c` |
| `futureagi/simulate/migrations/0103_encrypt_agent_definition_api_key.py` | `a82cebe12ed8b74149cefd48abf3c65de3529628ae1539ae89441344937d1ece` | `424970b7e011706234ca31ceb56e72f3bc30cba1eca90ac660453fc3ec9ff40f` |

Each reason starts "OME-194 edit reviewed by release-lead under owner delegation 87db1166 (RL-SIGNOFF-1128-FA-CUT-S1-S4 42d20c30 and its ADDENDUM-1 9f0bbd0e). S1:" followed by the S1 sentence verbatim, then what changed: only the UPDATE_SAFETY declaration, operations, tables and columns the same. `large_volume_rehearsal` stays `False` in both migrations (ADDENDUM-1 ruling 1). The JSON round-trips byte for byte with `indent=2`; no other row changed.

Gate verdict per signed migration (the gate's own `changed_paths`, `declaration_only_addition` and `reviewed_migration_edit`, called per path so that one refusal does not hide the next):

| base     | path               | before the rows (9b76a321) | after the rows (aedbe1c8)   |
| -------- | ------------------ | -------------------------- | --------------------------- |
| 745fb5f2 | agentcc 0056       | accepted                   | accepted                    |
| 745fb5f2 | **agentcc 0075**   | **REFUSED**                | **accepted**                |
| 745fb5f2 | agentcc 0076, 0077 | accepted                   | accepted                    |
| 745fb5f2 | **simulate 0103**  | **REFUSED**                | **accepted**                |
| 745fb5f2 | simulate 0104      | accepted                   | accepted                    |
| 158d0600 | agentcc 0056       | REFUSED                    | REFUSED (see KNOWN LIMIT 1) |
| 158d0600 | **agentcc 0075**   | **REFUSED**                | **accepted**                |
| 158d0600 | agentcc 0076, 0077 | accepted                   | accepted                    |
| 158d0600 | **simulate 0103**  | **REFUSED**                | **accepted**                |
| 158d0600 | simulate 0104      | REFUSED                    | REFUSED (see KNOWN LIMIT 1) |

The full CLI, `scripts/check_update_safety.py --base <b>` (without `--django` it also runs the static checks; exit code and the class of its first refusal only, values dropped). Its history refusal does not name the path; the path given is the first refused one in the gate's order, from the per-path run above:

| base     | before the rows                                                       | after the rows                                                                                   |
| -------- | --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| 745fb5f2 | EXIT 1, existing migration changed (deployed histories are immutable) | EXIT 1, declaration fields mandatory on model_hub 0184 (OME-260 C, known); the edit check passes |
| 158d0600 | EXIT 1, existing migration changed                                    | EXIT 1, existing migration changed (agentcc 0056)                                                |
| abe4cfdc | EXIT 1, existing migration changed                                    | EXIT 1, existing migration changed (agentcc 0056)                                                |

A verifier agent recomputed every sha from `git show` and confirmed the rows, the commit identity and message, and both verdicts (no problems).

## 4. The three cut proofs, F13 vs tip (step 3)

Method: from `futureagi/`, `pytest <suite>/` with `pytest.ini`'s marker filter and `--reuse-db`. The migrated test database was built once per arm (992 migrations), then copied with `CREATE DATABASE … TEMPLATE` to one database per process. Each suite ran as 4 pytest-split groups per arm (contiguous chunks of the collected order), one process each. pytest-xdist was not used: it refuses this collection because some parametrize ids contain a random UUID, which differs between workers. Ids are compared with UUIDs normalised to `<uuid>`.

agentcc: group 3 (3532 tests) is bound by tests that call `MigrationExecutor.migrate` back and forward on one serial process. At both arms it was stopped after 1906 (F13) and 1773 (tip) of its ids had a result. The group-3 files that had not finished were run again as whole files: 105 (F13) and 118 (tip) files over 4 processes, then the last 15 (F13) and 17 (tip) of them over 3 more, each process with its own copy of the template database. pytest-django runs transactional tests after the others, so stopping a process can leave tests of a file it already started unrun. The per-id comparison found 41 ids of `test_api_key_errors.py` (tip) and 7 of `test_api_key_content_mode.py` (F13) not run for that reason; both files were then run whole at both arms (91 passed each). An id run more than once keeps a failure if any run failed; no id run twice had two different outcomes in these runs. After that, every one of the 14128 collected agentcc ids has a result at both arms.

Counts are tests (setup/teardown errors count as failed). "files" counts files that collected at least one test.

| suite                | F13 total / passed / failed / skipped | tip total / passed / failed / skipped | files F13 / tip | collect errors | drift > 10 % | NEW failures (P2F)       |
| -------------------- | ------------------------------------- | ------------------------------------- | --------------- | -------------- | ------------ | ------------------------ |
| `futureagi/simulate` | 9905 / 9880 / 15 / 10                 | 9905 / 9878 / 17 / 10                 | 277 / 277       | 0 / 0          | none         | 2, both INTENDED (below) |
| `futureagi/agentcc`  | 14128 / 14029 / 33 / 66               | 14128 / 14029 / 33 / 66               | 560 / 560       | 0 / 0          | none         | 0                        |

Per-file tables: [F13-perfile-simulate.md](F13-perfile-simulate.md), [F13-perfile-agentcc.md](F13-perfile-agentcc.md).

### NEW failures by id

simulate, INTENDED (release-lead rules on it; test and records not edited):

- `simulate/tests/test_migration_update_safety.py::test_the_update_probe_reads_the_declared_tables[0103_encrypt_agent_definition_api_key]`
- `simulate/tests/test_migration_update_safety.py::test_the_update_probe_reads_the_declared_tables[0104_remove_agent_definition_api_key]`

Both fail on `assert declaration["large_volume_rehearsal"] is True` (`assert False is True`): the signed records say False until the OME-533 staging-shaped rehearsal. This is the release gate ADDENDUM-1 ruling 1 keeps red.

agentcc: none. No id fails at the tip that passed at F13, no id is missing at either arm, and no file's count drifts.

### Failures at both arms (not caused by the signing)

simulate, 15 ids, the same at F13 and the tip:

- `simulate/tests/test_agent_api_key_at_rest_offline.py::AgentApiKeyAtRestTests::test_metadata_only_patch_no_version_uses_established_mask`
- `simulate/tests/test_ended_reason_source.py::test_an_annotation_queue_item_sends_no_source_or_secret`
- `simulate/tests/test_github_app_containment_matrix.py::test_pull_request_push_through_a_stored_installation[agent-fix-push-B-app-single-as-before]`
- `simulate/tests/test_github_app_containment_matrix.py::test_pull_request_push_through_a_stored_installation[agent-fix-push-C-noapp-multi-as-before]`
- `simulate/tests/test_github_app_containment_matrix.py::test_pull_request_push_through_a_stored_installation[agent-fix-push-D-noapp-single-as-before]`
- `simulate/tests/test_harness_github_app_containment.py::test_single_org_self_hosted_still_pushes_through_the_stored_installation[]`
- `simulate/tests/test_harness_github_app_containment.py::test_single_org_self_hosted_still_pushes_through_the_stored_installation[false]`
- `simulate/tests/test_harness_github_app_containment.py::test_single_org_self_hosted_still_pushes_through_the_stored_installation[onprem]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_denial_blocks_baseline_and_candidate_generation[all-denied-BUDGET_PAUSED]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_denial_blocks_baseline_and_candidate_generation[all-denied-rate_limited]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_denial_blocks_baseline_and_candidate_generation[mixed-success-denied-BUDGET_PAUSED]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_denial_blocks_baseline_and_candidate_generation[mixed-success-denied-rate_limited]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_simulation_optimizer_activity_denial_is_terminal[BUDGET_PAUSED]`
- `simulate/tests/test_optimizer_temporal_denials.py::test_simulation_optimizer_activity_denial_is_terminal[rate_limited]`
- `simulate/tests/test_prompt_chat_sdk_send_usage.py::test_sdk_send_leaves_pending_receipt_when_publishing_fails`

agentcc, 33 ids, the same at F13 and the tip: `test_hosted_gateway_url.py` 21, `test_gateway_key_transition.py` 6, `test_managed_credit_entries.py` 2, and one each in `test_hosted_seed_install.py`, `test_mcp_credential_placement_vectors.py`, `test_schema_mcp.py` and `test_schema_v2.py`. All of them are in pytest-split group 4, which ran once per arm without interruption.

- `agentcc/tests/test_gateway_key_transition.py::test_transition_inventory_matches_every_encrypted_model_field`
- `agentcc/tests/test_gateway_key_transition.py::test_transition_new_stores_round_trip_without_source_residue[AgentccMCPConnectState-fields4]`
- `agentcc/tests/test_gateway_key_transition.py::test_transition_new_stores_round_trip_without_source_residue[AgentccMCPVendorBinding-fields0]`
- `agentcc/tests/test_gateway_key_transition.py::test_transition_new_stores_round_trip_without_source_residue[AgentccMCPVendorCleanup-fields2]`
- `agentcc/tests/test_gateway_key_transition.py::test_transition_new_stores_round_trip_without_source_residue[AgentccMCPVendorConnection-fields1]`
- `agentcc/tests/test_gateway_key_transition.py::test_transition_new_stores_round_trip_without_source_residue[AgentccSIEMDestination-fields3]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_readiness_rechecks_url_without_cached_success[both-signals]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_readiness_rechecks_url_without_cached_success[profile-cloud-false]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_readiness_rechecks_url_without_cached_success[profile-only]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_configured_url_is_healthy[both-signals]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_configured_url_is_healthy[profile-cloud-false]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_configured_url_is_healthy[profile-only]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[both-signals-http://gateway.example.com]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[both-signals-https://127.1]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[profile-cloud-false-http://gateway.example.com]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[profile-cloud-false-https://127.1]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[profile-only-http://gateway.example.com]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_invalid_url_refuses[profile-only-https://127.1]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[both-signals-blank]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[both-signals-empty]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[both-signals-unset]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-cloud-false-blank]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-cloud-false-empty]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-cloud-false-unset]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-only-blank]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-only-empty]`
- `agentcc/tests/test_hosted_gateway_url.py::test_hosted_signals_missing_url_boots_and_fails_readiness[profile-only-unset]`
- `agentcc/tests/test_hosted_seed_install.py::test_hosted_empty_install_seeds_signup_and_rerun`
- `agentcc/tests/test_managed_credit_entries.py::test_entries_deny_member_even_when_staff[member_client]`
- `agentcc/tests/test_managed_credit_entries.py::test_entries_deny_member_even_when_staff[staff_client]`
- `agentcc/tests/test_mcp_credential_placement_vectors.py::test_the_django_copy_is_read_as_the_gateway_reads_its_catalog`
- `agentcc/tests/test_schema_mcp.py::TestMigrationChain::test_index_migration_runs_concurrently_outside_a_transaction`
- `agentcc/tests/test_schema_v2.py::TestSchedulePlaceholders::test_managed_list_holds_the_settlement_drain`

simulate `test_*.py` files that collect no test at either arm (application modules whose names start with `test_`, plus one e2e-marked file): `models/test_execution.py`, `serializers/requests/test_execution.py`, `serializers/response/test_execution.py`, `serializers/test_execution.py`, `services/test_executor.py`, `temporal/activities/test_execution.py`, `temporal/types/test_execution.py`, `temporal/workflows/test_execution_workflow.py`, `tests/test_scenarios_e2e.py`, `utils/test_execution.py`, `utils/test_execution_utils.py`.

agentcc: `tests/test_webhook_encrypted_fixtures.py` collects no test at either arm.

### `manage.py migrate --plan` on a fresh PostgreSQL

Run with `tfc.settings.test` and `NO_STARTUP_DB_MUTATIONS=false` (the documented local migrate mode; without it the mutation-free startup guard refuses `migrate`). The test settings connect to the database `test_tfc`, which the PostgreSQL container created empty and nothing had migrated: 0 tables and no `django_migrations` before and after, at both arms.

| arm          | exit | migrations planned | apps | leaves          | conflicts |
| ------------ | ---: | -----------------: | ---: | --------------- | --------- |
| F13 abe4cfdc |    0 |                992 |   22 | 22, one per app | `{}`      |
| tip aedbe1c8 |    0 |                992 |   22 | 22, one per app | `{}`      |

The planned order is byte-identical between the arms, and the leaf map is equal (MigrationLoader). Leaves include accounts `0051_orgapikey_scope_evaluations_run`, prism (the agentcc app) `0107_mcp_registration_host`, model_hub `0184_import_image_slot_claim_tenant`, simulate `0114_chat_message_sdk_prompt_receipt` and tracer `0160_dataset_import_request`. F7 had 985 migrations and 22 apps (#19267); F13 adds 7.

## 5. The update-safety checker (step 4)

`python scripts/check_update_safety.py --static` exactly as written, at the tip: **EXIT 1**, "PR comparison needs an explicit --base commit/ref". The checker requires `--base`, so it was also run with each base. The checker reads `docker-compose.yml` inside its own process; that file was not opened, printed or quoted here. Only PASS/FAIL, check names and exit codes are kept.

`--static --base <b>` exit code at the tip: 745fb5f2 EXIT 1; 158d0600 EXIT 1; abe4cfdc EXIT 1; 1cca6b23 (v1.59.1) EXIT 1. The CLI stops at its first refusal, so each check was also run on its own with the checker's functions:

| check                                  | base 1cca6b23 (v1.59.1)                                                                                    | base 745fb5f2 (FINAL)                                                                                                                     | base 158d0600 (F7)                     | same result at F13                                                                                                                             |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| history (edits of deployed migrations) | PASS (the six are new there)                                                                               | PASS                                                                                                                                      | FAIL: agentcc 0056, simulate 0104      | F13: PASS at v1.59.1 and F7; FAIL at FINAL on agentcc 0056, simulate 0104 (F13 carries the 885675df versions, which have no row against FINAL) |
| declarations                           | 281 validated: 221 PASS, 60 FAIL only on reviewer/review/large_volume_rehearsal, 0 FAIL on any other field | 7 validated: 5 PASS, 2 FAIL only on those fields (model_hub 0184: reviewer/review/large_volume_rehearsal; simulate 0113: reviewer/review) | 7 validated: 5 PASS, 2 FAIL (same two) | same counts                                                                                                                                    |
| check_layout                           | PASS                                                                                                       | PASS                                                                                                                                      | PASS                                   | PASS                                                                                                                                           |
| check_generators                       | PASS                                                                                                       | PASS                                                                                                                                      | PASS                                   | PASS                                                                                                                                           |
| check_env                              | PASS                                                                                                       | PASS                                                                                                                                      | PASS                                   | PASS                                                                                                                                           |
| check_source_coverage                  | PASS                                                                                                       | PASS                                                                                                                                      | PASS                                   | PASS                                                                                                                                           |
| check_clickhouse_changes               | FAIL                                                                                                       | FAIL                                                                                                                                      | FAIL                                   | FAIL at F13 too at these three bases: not from the signing                                                                                     |

At the tip with base abe4cfdc (F13): history FAIL on agentcc 0056 and simulate 0104 (KNOWN LIMIT 1), no declaration to validate, and check_layout, check_generators, check_env, check_source_coverage and check_clickhouse_changes all PASS.

The six signed migrations at base v1.59.1, where the gate validates their declarations: agentcc 0056, 0075, 0076, 0077 and simulate 0103, 0104 each FAIL only on reviewer / review / large_volume_rehearsal. With valid values substituted for those three fields alone, each passes. This is the expected red: reviewer and review are filled on the release PR, and large_volume_rehearsal stays False until OME-533.

## 6. gitleaks

gitleaks 8.30.1, release checksum verified (archive `551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb`, binary `88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509`, the binary #19267 used). Config-free: a bare clone, so no `.gitleaks.toml` is read; an empty `--gitleaks-ignore-path`; `--ignore-gitleaks-allow`; `env -i`.

- `abe4cfdc..aedbe1c8`: 3 commits scanned (the fold `93a9a152`, `9b76a321`, `aedbe1c8`), no leaks found.
- This file and the two per-file tables, scanned with `gitleaks dir` before commit: no leaks found.
- The range up to the commit that adds this file is scanned again after it is pushed; that result is in the task RESULT.

## KNOWN LIMITS

1. **The gate with `--base 158d0600` (F7) or `--base abe4cfdc` (F13) refuses agentcc 0056 and simulate 0104 at the tip.** Their F7 and F13 bytes are the `fix/ome-194-0104` `885675df` versions: 0056 `67f9086253dcdff93cc7c2bf73778fb06ae49164e8753591e521e93266d634e0`, 0104 `2100e63d52f5076aa2c52722ead0aea7db869087910367f44e537c89020f815e`. The S1 rows of `920e16e1` list only the FINAL 745fb5f2 bytes as before. `fa/final8-sign` has the same refusal, so the fold did not cause it. F13 itself is not refused (it has no edit to these files against F7). This matters for a PR of this branch onto F13 or F7: the gate's history check fails there. **Next step:** if release-lead approves, add each F7 sha to its row's `before_sha256` (a data-only change). A verifier agent read the gate code and confirmed that this alone makes both paths pass at F7 and F13. This run did not change S1 rows that RL had not named.
2. `check_clickhouse_changes` fails at bases v1.59.1, FINAL and F7, at F13 and at the tip alike, and passes at the tip with base F13 (the signing changes no ClickHouse source). It is outside this signing.
3. The simulate test that asserts `large_volume_rehearsal is True` stays red for 0103/0104 until the OME-533 staging-shaped rehearsal (ADDENDUM-1 ruling 1).
