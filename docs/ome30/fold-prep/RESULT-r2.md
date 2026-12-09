# OME-30 fold finish (r2): result

Task #19013. Branch `ome-30/fold-prep`, fast-forward from `80e7567da65464cb77ed0e438d6151eeae0eb31c`
(R1 head, verified before the first commit). Base tree `3d4c2846e03f6fe01975a6e65b40e399e5446569`.
Every commit is `nik13 <oss@futureagi.com>` as author and committer and was pushed right after it was made.

**Verdict: FOLD BLOCKED.** Items 1 to 6 are done; item 8 is done except the full-suite run, which reached 246 of 565 files at both trees (P2F empty by id on those, see section 8). Item 7 is done as far
as the brief allows: `check_update_safety` exits 1 on the `PENDING-OWNER` entries, because the gate requires a
real reviewer, a PR review-comment URL and a large-volume rehearsal claim. None was invented. FOLD stays
BLOCKED until the owner reviews and signs those nine entries at the cut (fi-sec C3).

Code head **`218914d7f9280d075a79bb58fd2bed77b5fed93c`**; this file and its evidence are committed on top of it (see the commit that adds `docs/ome30/fold-prep/`).

## Commits (80e7567d..HEAD)

- `46580a88f` fix(update): a lost COMMIT acknowledgement in the 0108 remedy reports stopped-commit-unknown, whose operator line says the foreign key's state is unknown instead of not changed
- `3dedbbd63` fix(update): the 0108 outcome parser ignores Django startup lines but stops unless exactly one line on either stream mentions the outcome, and that line is the exact prefix and a known word on stdout
- `c112b4cf1` feat(update): an automatic update keeps the 0108 remedy's fixed outcome line on success as well as on a stop, records it on the scheduler's apply event and prints it on the run's stderr; the forward run and recovery share one remedy entry
- `b9826713d` fix(update): a manual 0108 remedy stop prints its self-naming line without a duplicate bin/update prefix, matching what an automatic run records; the release note documents the version 1 scheduler event record and its one optional remedy line
- `e44e566f1` docs(release): the Helm example for the 0108 remedy sets SERVICE_TYPE=bootstrap and STARTUP_DB_MUTATION_MODE=operator, as bin/update does
- `4dfa7e09c` fix(update): an automatic update counts as finished only after the 0108 remedy returns a continue word; recovery after a kill past the success decision, or after a stop, completes the records without Docker and then runs the same pinned remedy step exactly once, reporting a stop or unknown result as a failed run that the next tick checks again
- `4b7288ea0` chore(update-safety): register the OME-18 0108 remedy SQL and proof scripts as scanned statement sources, with change-review entries pending the owner's review (reviewer PENDING-OWNER, no review URL, no rehearsal claimed)
- `1148e1312` fix(update): the automatic CLI prints a remedy line only when the tick result carries one, and the success checkpoint after the remedy needs an opened ledger
- `218914d7f` fix(update): an interrupted 0108 remedy, forward or in recovery, is a failed run with the fixed unknown line and is checked again next tick; the parser splits only on LF; earlier stop-only event records stay readable; the release note names the two unknown stops

## Items

| # | Item | State | Where |
|---|------|-------|-------|
| 1 | HIGH: recovery re-checks the remedy | DONE | `4dfa7e09`, hardened in `218914d7` |
| 2 | Lost COMMIT ack says UNKNOWN | DONE | `46580a88` |
| 3 | Automatic success keeps and records the outcome line | DONE | `c112b4cf` (+ `1148e131`) |
| 4 | Helm example sets `SERVICE_TYPE=bootstrap` and `STARTUP_DB_MUTATION_MODE=operator` | DONE | `e44e566f` |
| 5 | Parser takes exactly one outcome line | DONE | `3dedbbd6`, LF-only split in `218914d7` |
| 6 | No duplicated `bin/update: ` prefix; v1 event record shape kept and documented | DONE | `b9826713`, legacy key in `218914d7` |
| 7 | A2 files registered; review entries `PENDING-OWNER` | DONE, gate EXIT=1 (stopped as the brief says) | `4b7288ea` |
| 8 | Full agentcc suite P2F, migrate cycle, ClickHouseRegistryTests | migrate cycle DONE; ClickHouseRegistryTests DONE; full suite NOT DONE (246/565 files at both trees, P2F empty on those) | proofs |
| 9 | This file | DONE | |

### 1. Recovery re-checks the remedy (HIGH; fi-sec C1, C2)

Before: an automatic update killed after its durable success decision recovered by replaying metadata only,
and the ledger was already `succeeded` before the remedy ran, so a kill during the remedy left nothing for
recovery to do. Zero remedy runs, reported as success.

Now:

- The recovery ledger's `succeeded` checkpoint waits for the remedy's continue word (`applied`,
  `already-cascades`, `not-applicable`). The forward run writes it after the remedy
  (`Updater.apply`); `_finalize_automatic_success_locked` stops at `success_metadata_committed`.
- While the ledger is short of `succeeded`, every scheduler tick goes to recovery first (existing
  `HostRunner._pending_success`). Recovery replays the receipt/head/journal metadata without Docker, as before,
  and then calls `Updater.recheck_update_safety_0108_locked` once. That resolves the live registered
  installation and runs `remedy_0108.run`, the same entry the forward run uses: sha256 pin check before
  anything reaches Compose (no database contact on a mismatch), one `compose exec` of
  `manage.py update_safety_0108 --sql -`, one parsed outcome line.
- A continue word marks the ledger `succeeded` and the tick is `applied` with the fixed line. A stop, an
  unknown result (`stopped-runner-failed`, `stopped-commit-unknown`), no live installation, or an interrupt
  during the re-check gives a **failed** tick (exit 2, or 130 when interrupted), forward result `succeeded`
  (the accepted release is never restored), the fixed stop line on stderr and in the event record, and the
  ledger stays pending so the next tick checks once more. No loop within a tick (C2).
- The same holds for the forward run: a remedy interrupted after the accepted rollout is a failed run with the
  unknown line, never `applied` (review finding, fixed in `218914d7`).

RED (new and updated tests run against `b9826713`, the code before item 1): `Ran 5, FAILED (failures=16)`;
the pin-before-contact test failed too. GREEN after: all pass. Tests
(`deploy/tests/test_update_automatic_integration.py`, real engine in subprocess workers, real cosign v3.1.6):

- `test_recovery_after_a_kill_past_the_success_decision_rechecks_the_remedy_once`: kills at
  `decision_without_receipt`, `receipt_before_head`, `terminal_before_head` (after the decision, before the
  remedy) and `kill_mid_remedy` (during it). Recovery runs the remedy exactly once more, reports
  `applied` with the fixed line, ledger `succeeded`; the following tick runs nothing.
- `test_a_stopped_or_unknown_recovery_remedy_fails_the_run_and_is_checked_again` (C1, C2): recovery remedy
  `stopped-key-action`, then `stopped-commit-unknown` (lost COMMIT ack during the recovery remedy): each a
  failed run, exactly one remedy run each, stop line on stderr and in the event record, ledger pending,
  public status `failed`/`inspect_host`; the next clean tick applies.
- `test_recovery_checks_the_remedy_pin_before_any_database_contact` (C1): changed SQL file during recovery:
  `stopped-sql-changed`, no remedy exec at all.
- `test_an_interrupted_forward_remedy_is_never_reported_as_success`,
  `test_an_interrupted_recovery_remedy_is_failed_and_checked_again`,
  `test_a_forward_remedy_stop_is_checked_again_by_the_next_tick`.
- Unit (`deploy/tests/test_update_remedy_0108.py::RecoveryRecheckTests`): the re-check calls
  `remedy_0108.run` exactly once with the live installation; only `applied` checkpoints `succeeded`; a forged
  second outcome line gives one run and an unknown stop; a changed pin reaches Compose zero times; a failing
  installation factory gives the unknown line with no retry; a non-pending ledger is refused.
- Updated existing expectations: the decided-success recoveries without Docker
  (`test_decided_success_default_factory_recovers_without_live_Docker`,
  `test_missing_accepted_success_fails_closed_without_live_Docker_or_restore`) still complete all metadata
  without Docker, but the remedy re-check is now reported as a failed run until Docker is back.

### 2. Lost COMMIT acknowledgement (MEDIUM)

`futureagi/agentcc/update_safety_0108.py`: an exception from the pinned `COMMIT` returns
`stopped-commit-unknown`. The host treats it like `stopped-runner-failed`: "the result for foreign key
agentcc_mcp_upstream_client.app_organization_id is unknown". Real-PG test
`test_lost_commit_acknowledgement_reports_unknown[committed|not-committed]` wraps a real session and loses the
reply to `COMMIT` after and before the server committed; both report UNKNOWN, the marker is not printed.
RED on real PG: the new test against the `80e7567d` runner gives `stopped-database-error` for both cases (`2 failed`); GREEN at the tip.

### 3. Automatic success keeps and records the line (MEDIUM; C4)

The updater keeps `post_apply_remedy`, the fixed operator line for the word. The automatic run prints it on
stderr and records it on the scheduler's `apply` event, on success as well as on a stop. Only that fixed line
(the word and fixed names) is recorded: `EventRecord` accepts only values from `remedy_0108.operator_lines()`,
on `apply` events, continue lines only on `succeeded`, stop lines only on `failed`/`recovery_required`.
Tests: `test_automatic_success_keeps_and_records_the_remedy_line` (the success fixture's stdout carries Django
noise and its stderr a synthetic DSN marker; neither reaches stdout, stderr or the event files),
`test_only_a_fixed_remedy_line_may_be_added_to_an_apply_event`.

### 4. Helm example

`docs/release/UPDATE-SAFETY-0108.md`:
`kubectl exec -i <backend pod> -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py update_safety_0108 --sql - < docs/release/sql/0108_app_organization_fk_cascade.sql`.

### 5. Exactly one outcome line (MEDIUM; C4)

`remedy_0108.parse`: lines that never mention `UPDATE-SAFETY-0108` (Django startup noise) are ignored; every
line on either stream that does is a candidate; there must be exactly one, on stdout, exactly the prefix plus a
known word, with the matching exit code. Lines split on LF only. RED: the new tests failed 6 times against the
old parser (`46580a88`); GREEN after. `OutcomeParserTests` covers startup lines tolerated, none, two valid,
a forged-looking second line inside noise, a malformed second prefix line, a `stopped-<DSN>` second line, an
outcome on stderr, and U+2028-embedded markers; `test_noisy_output_with_a_forged_second_outcome_line_stops...`
drives it through `Updater.apply`.

### 6. Prefix and record shape (LOW)

The stop line is printed once, without `bin/update: `, by both the manual CLI and the automatic run, and is
byte-identical to the event record's value. The scheduler event record stays `schema_version` 1:
`schema_version`, `sequence`, `event`, `target`, plus one optional key `post_apply_remedy` (omitted when no
remedy ran, so such records are byte-for-byte the previous v1 records; readers default it to none; a record
written with R1's earlier key `post_apply_stop` is still read). Documented in UPDATE-SAFETY-0108.md
("What is recorded") and at `EventRecord`.

### 7. check_update_safety (fi-sec C3)

The gate has no separate non-ClickHouse category that keeps scanning: its registry has `sources` (scanned)
and `exclusions` (exempt, blob-pinned). The nine A2 files were added as exact `sources` entries, not
exclusions, so they stay scanned, and nine `clickhouse-change-reviews.json` rows were added pinned to their
exact before/after sha256, with `"reviewer": "PENDING-OWNER"`, `"review": null`, `"large_volume_rehearsal": false`
and the reason (OME-18 0108 remedy SQL / proof script). Exactly as printed:

```
$ python3 scripts/check_update_safety.py --static --base 3d4c2846e03f6fe01975a6e65b40e399e5446569
update-safety: deploy/update/clickhouse-change-reviews.json: mitigation, reviewer, review-comment URL and large-volume rehearsal are mandatory; safe patterns: add a nullable column, backfill in batches, add the index in its own migration; update deploy/update/clickhouse-change-reviews.json UPDATE_SAFETY (see deploy/update/UPDATE_SAFETY.md)
EXIT=1
```

**The gate does not pass.** It rejects the placeholders (no review URL, no rehearsal). Per the brief this item
stops here; DSX gets the owner's review at the cut. FOLD stays BLOCKED until the owner signs them. The
category does not exempt the files: with the edited registry the gate's own `check_source_coverage` and
`clickhouse_review_candidates` still list all nine sources and 29 statements:

```
$ list A2 statements via the gate functions
covered A2 sources: 9
docs/release/sql/0108_app_organization_fk_cascade.sql statements: 2
    {"line": 108, "keyword": "ALTER TABLE"}
    {"line": 110, "keyword": "ALTER TABLE"}
proof/ome18-0108/adversarial/common.sh statements: 2
    {"line": 22, "keyword": "CREATE DATABASE"}
    {"line": 23, "keyword": "DROP DATABASE"}
proof/ome18-0108/adversarial/drift.sh statements: 9
    {"line": 20, "keyword": "DELETE FROM"}
    {"line": 49, "keyword": "CREATE TABLE"}
    {"line": 49, "keyword": "CREATE TABLE"}
    {"line": 58, "keyword": "ALTER TABLE"}
    {"line": 70, "keyword": "ALTER TABLE"}
    {"line": 80, "keyword": "ALTER TABLE"}
    {"line": 89, "keyword": "ALTER TABLE"}
    {"line": 89, "keyword": "ALTER TABLE"}
    {"line": 102, "keyword": "ALTER TABLE"}
proof/ome18-0108/adversarial/order.sh statements: 1
    {"line": 32, "keyword": "DELETE FROM"}
proof/ome18-0108/adversarial/reverse.sh statements: 1
    {"line": 23, "keyword": "DELETE FROM"}
proof/ome18-0108/adversarial/workload.sh statements: 1
    {"line": 25, "keyword": "DELETE FROM"}
proof/ome18-0108/final/remedy-final.sh statements: 7
    {"line": 11, "keyword": "CREATE DATABASE"}
    {"line": 11, "keyword": "CREATE DATABASE"}
    {"line": 52, "keyword": "ALTER TABLE"}
    {"line": 52, "keyword": "ALTER TABLE"}
    {"line": 56, "keyword": "ALTER TABLE"}
    {"line": 56, "keyword": "ALTER TABLE"}
    {"line": 62, "keyword": "DROP DATABASE"}
proof/ome18-0108/schema/run.sh statements: 4
    {"line": 37, "keyword": "CREATE DATABASE"}
    {"line": 43, "keyword": "DROP DATABASE"}
    {"line": 162, "keyword": "DELETE FROM"}
    {"line": 299, "keyword": "DELETE FROM"}
proof/ome18-0108/tests/run.sh statements: 2
    {"line": 32, "keyword": "DROP DATABASE"}
    {"line": 65, "keyword": "CREATE DATABASE"}
```

`ClickHouseRegistryTests` (the R1 NEW error
`test_repository_inventory_covers_literal_statements_not_readonly_client_sources`): base 27/27 OK; R1 head
27 run, 1 error (the same unregistered-sources message); with item 7: 27/27 OK. It came from the unregistered
A2 sources and resolves with item 7's registry.

## 8. Proofs

### Full futureagi/agentcc/tests, one file per run, 300 s per file

**NOT DONE as a full suite; P2F empty by id on everything that ran at both trees.** The full run is CPU-bound on
this 8-CPU VM (each file is a fresh Django process; many migration-heavy files need 150-300 s): about 1.5 to 4
files per minute per tree. In the time box both trees completed **246 files in common** (base 256 files,
248 of 563 under `agentcc/tests`; tip 248 files, 240 of 565). **NOT REACHED: 315 agentcc files at base, 325 at
the tip** (alphabetically from `test_guardrail*`/`test_h*` onward; lists reproducible from
`agentcc-p2f-first-pass.txt`). The first 0108-relevant set ran first at both trees (the five 0108/allowlist/FK
files under `agentcc/tests` plus `accounts` hard-erase and demo-seeding, `tfc` migration-bridge and bootstrap,
`model_hub` key-encryption and `tracer` backfill operator-command tests).

| Arm (246 files run at both) | tests | passed | failed | error | skipped | 300 s timeouts |
|---|---:|---:|---:|---:|---:|---:|
| base `3d4c2846` | 6430 | 6357 | 29 | 13 | 31 | 13 files |
| tip (futureagi tree `86eb2e6a`, identical at HEAD) | 6418 | 6337 | 36 | 14 | 31 | 14 files |

First pass P2F by id: 20, from two files only. `test_auto_reload_trigger_money_r1.py` (13 ids) timed out at
300 s at the tip while an extra long run of the 0108 file shared the CPU; `test_gateway_membership_733.py`
(7 ids) saw rows left in its reused worker database by an earlier file. Rechecked once, each in a fresh worker
database cloned from its tree's seed, 300 s cap: **both files pass at both trees** (162 s / 157 s and 31 s /
25 s). **P2F by id after the recheck: EMPTY.** Base-only failures (fail at base, pass at tip): **none**.
Failing at both trees (42 ids, the same at base): `<COLLECT-OR-TIMEOUT>` (300 s) for
`accounts/tests/test_hard_erase_sql_source.py`, `model_hub/tests/test_encrypt_model_hub_keys_migration.py`,
`agentcc/tests/test_auto_reload_{disabled_credit,events,intent_exclusion,intent_migration,trigger}.py`,
`test_cua_authority_primary_db.py`, `test_dispatch_claims.py`, `test_empty_landing_key_creation.py`,
`test_gateway_push_refusal_{atomic,sweep}.py`, `test_guardrail_write_paths.py`; plus
`test_conftest_union_offline.py::ConftestUnionTests::test_root_client_identity_survives_scoped_conftest_collection`,
6 ids of `test_gateway_key_transition.py`, 22 ids of `test_hosted_gateway_url.py` and
`test_hosted_seed_install.py::test_hosted_empty_install_seeds_signup_and_rerun`. Full id lists:
`r2-evidence/agentcc-p2f-first-pass.txt` and `r2-evidence/agentcc-p2f-recheck.txt`.

`agentcc/tests/test_update_safety_0108.py` (new in R1, 19 tests) **timed out at the 300 s cap** at the tip
(14 of 19 had passed). Run once more alone with a 1200 s cap: **19 passed in 686 s**. Under the brief's 300 s
rule it counts as a timeout. `test_upstream_client_fk_remedy_0108.py` passed (81 s);
`test_operator_commands_allowlist.py`, `test_hosted_migrations.py`, `test_upstream_client_org_fk.py`,
`tfc/tests/test_migration_bridge_offline.py`, `accounts/tests/test_hard_erase_migrations_flow.py` passed at both.

### Host deploy/update suites (every deploy/tests/test_update_*.py module, one process each)

Base `3d4c2846` ran every `deploy/tests/test_update_*.py` module (79 modules, one process each, real cosign
v3.1.6). At the code head `218914d7` the modules the change touches were rerun one process each:
`remedy_0108` (new, 21 OK), `runner_state` (40 OK), `runner` (70 OK; base 17 failures), `backfill_after_apply`,
`enrollment`, `apply`, `public_status_recovery`, `integration_repairs`, `public_contract` (all OK),
`automatic_integration` (36 run; the one failure was an expectation this change makes stale,
`test_missing_accepted_success_fails_closed_without_live_Docker_or_restore`, updated and rerun OK),
`automation_boundaries` (OK), `automation_cli` and `install_cli` (the same failures as base),
`safety_gate`, `backup_clock`. Per-id comparison of the 13 verbose modules:
`docs/ome30/fold-prep/r2-evidence/host-suites-p2f.txt`.

Host P2F by id is **not empty**, for two reasons:

- `test_update_safety_gate.StaticEntryPointTests`, 8 ids
  (`test_declaration_addition_reaches_the_same_django_risk_gate`, `test_declaration_only_addition_passes_static_gate`,
  `test_new_migration_helper_module_is_not_a_migration`, `test_registered_source_without_statements_does_not_need_a_declaration`,
  `test_reviewed_edit_accepts_any_listed_base_version`, `test_reviewed_edit_of_an_existing_migration_passes_on_an_exact_match`,
  `test_truncate_modifiers_and_bash_sources_reach_static_review_gate`, `test_verified_test_directory_is_not_a_product_schema_change`).
  These run the gate over the repository's own `clickhouse-change-reviews.json`, which now holds the nine
  `PENDING-OWNER` rows the gate rejects (item 7). They pass again once the owner replaces the placeholders with
  the real review; at R1's head they passed only because the A2 files were not registered at all
  (and `ClickHouseRegistryTests` failed instead). This is the same block as item 7.
- `test_update_backup_clock.BackupClockTests.test_fractional_reservation_waits_before_any_backup_mutation`
  (`cold=False`): timing-dependent. It also fails at base `3d4c2846` when rerun on this loaded VM
  (`FAILED (errors=1)`, same `BackupError: recovery_required`); it does not touch the changed code.

### Migrate forward / backward / forward around 0108 (real PG 16)

Database `o30f2_migrate_cycle`, futureagi tree `86eb2e6a` (identical at HEAD). Constraint
`agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_`; remedy = `python manage.py
update_safety_0108 --sql -` with the shipped SQL on stdin, `SERVICE_TYPE=bootstrap
STARTUP_DB_MUTATION_MODE=operator`.

| Step | Command | Exit | Remedy line | pg_constraint row after |
|---|---|---:|---|---|
| Forward, shipped body | `manage.py migrate --run-syncdb` | 0 | | ON DELETE CASCADE |
| Remedy | remedy | 0 | `UPDATE-SAFETY-0108 outcome=already-cascades` | ON DELETE CASCADE |
| Backward | `manage.py migrate prism 0107_mcp_registration_host` | 0 | | no row |
| Remedy | remedy | 0 | `UPDATE-SAFETY-0108 outcome=not-applicable` | no row |
| Forward, 0108 FIRST body | first-body apply (as the R4 test does) | 0 | | **ON DELETE NO ACTION** (before remedy) |
| Remedy | remedy | 0 | `UPDATE-SAFETY-0108 outcome=applied` | **ON DELETE CASCADE** (after remedy, same name) |
| Remedy again | remedy | 0 | `UPDATE-SAFETY-0108 outcome=already-cascades` | ON DELETE CASCADE |
| Backward | `manage.py migrate prism 0107_mcp_registration_host` | 0 | | no row |
| Forward, shipped body | `manage.py migrate prism 0108_mcp_upstream_client_per_app` | 0 | | ON DELETE CASCADE |
| Remedy | remedy | 0 | `UPDATE-SAFETY-0108 outcome=already-cascades` | ON DELETE CASCADE |

Two full-migrate attempts first exited 1 with `out of shared memory` (the shared test PostgreSQL has
`max_locks_per_transaction=64` and other suites were flushing); the migrate succeeded unchanged once the
pressure fell. Full log: `docs/ome30/fold-prep/r2-evidence/migrate-cycle.txt`.

## fi-sec's 7 result items

1. **Forced-error marker absent from stdout, stderr and the update log.** Real PG:
   `test_stopped_errors_never_expose_a_synthetic_dsn` (role with password `synthetic-PW-MARKER-0108`; forced
   `stopped-tables-not-found` and `stopped-connection-failed`; marker, DSN, host and search_path marker absent
   from the outcome, the command's stdout/stderr and every log record) and
   `test_lost_commit_acknowledgement_reports_unknown` (the exception text carries the marker; not printed).
   Host: `assert_private` (operator output, receipts and journal) in every stop test,
   `test_remedy_stop_fails_run_but_preserves_accepted_rollout`, the recovery stop/unknown test and the success
   test (stdout, stderr and the scheduler event files, with the marker in the runner's stderr).
2. **Stopped line with no DSN or row data.** The only line is `remedy_0108.operator_line(word)`: fixed text,
   the word, and the constraint's fixed name; `EventRecord` refuses any other value. Example:
   `UPDATE-SAFETY-0108 remedy stopped: stopped-key-action; foreign key agentcc_mcp_upstream_client.app_organization_id was not changed. See docs/release/UPDATE-SAFETY-0108.md`.
3. **stopped-sql-changed test.** Real PG `test_untrusted_or_malformed_sql_does_not_connect[stopped-sql-changed]`
   (no connection attempted); host `test_changed_or_missing_sql_stops_before_exec`,
   `RecoveryRecheckTests.test_the_pin_is_checked_before_anything_reaches_compose`, and the recovery
   integration test `test_recovery_checks_the_remedy_pin_before_any_database_contact`.
4. **check_update_safety output exactly as printed.** Above (item 7): EXIT=1, gate fails on the placeholders.
5. **P2F empty by id at both trees.** On the 246 files run at both trees, after one recheck of two files: empty. 315/325 agentcc files NOT REACHED. Host suites: 8 `StaticEntryPointTests` ids fail because of the item 7 placeholders, and one timing test fails at base too (section 8).
6. **gitleaks over 3d4c2846..HEAD.** gitleaks 8.30.0 `git` mode over `3d4c2846..218914d7`: 17 commits scanned, no leaks found (repository `.gitleaks.toml`/`.gitleaksignore` auto-loaded). Config-free: `git format-patch 3d4c2846..218914d7` (17 patches) scanned with `gitleaks dir` in an empty directory (built-in rules only): no leaks found.
7. **Diff-stat with no frontend, template or page file.** `git diff --stat 3d4c2846 HEAD`: 241 files, of which 27 outside `proof/` (deploy/update, deploy/tests, docs/release, futureagi/agentcc runner and tests, `futureagi/model_hub/apps.py` allowlist, `futureagi/accounts/tests/hard_erase_source_sites.py`), plus this result folder. `git diff --name-only 3d4c2846 HEAD | grep -E '^frontend/|templates?/|\.html$|/pages?/'` is empty: no frontend, template or page file.

## Review

One review workflow (three lenses: recovery state machine, secrecy/parsing, test adequacy; each finding
adversarially verified). Fixed: interrupted forward remedy reported as success (HIGH), interrupted recovery
remedy without the unknown line, U+2028 in the parser, R1's `post_apply_stop` event key unreadable, the
runbook's blanket "changes nothing", plus the test gaps (shared entry, pin-before-exec, no retry on an unknown
result, success-path secrecy, check-event continue line). Not changed, recorded here:

- A ledger written `succeeded` by R1's code (`80e7567d`) before its remedy ran is treated as complete. That
  code never shipped; the released predecessor has no remedy step at all, and the forward run of this code
  runs it.
- A manual `bin/update rollback` of an accepted automatic update whose remedy is still pending: the next tick
  re-checks against the rolled-back release; if that release lacks the command, every tick reports a failed
  remedy (never success) and further automatic updates wait for the operator.
- If the final `succeeded` checkpoint write fails after a continue word, the tick is `recovery_required`
  without the line; the next tick re-checks if the phase was not persisted.
- After an earlier `recovery_required` report, a later failed remedy may keep the older recovery banner in
  public status; the tick itself is reported failed with the stop line.

## Environment

Docker on this VM with compose networking and port maps only; no `--network host`, no privileged container,
no host kernel change. Shared test services from `futureagi/bin/test up`; the full agentcc runs used two
additional `postgres:16-alpine` containers on loopback port maps with `max_locks_per_transaction=2048`
(container setting), one per tree, because the shared test PostgreSQL ran out of lock memory under parallel
TRUNCATE flushes. cosign v3.1.6 (release checksum verified) for the signed host integration tests.
