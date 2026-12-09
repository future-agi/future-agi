# OME-34 fold onto F10: proof (step 4)

- Arms: BASE = F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`. TIP = code tip `0873bb8e0a1b98e0f46a73d87acf9961fb82032d`, which is the step-1 resolution `366841f4`, the build fix `ca06c9da` and the five S2 patches. Later commits change docs only.
- Tree identity: `agentcc-gateway/`, `futureagi/` (including `futureagi/accounts/`) and `api_contracts/` have identical git trees at both arms. The fold changes only the frontend, e2e/FLOWS.md (catalog-identical) and docs.
- Environment: one 8-CPU VM, docker only, no privileged containers. The VM was CPU-saturated throughout, with load 18-43.
  - Frontend: `node:22.18.0-bookworm` with the frozen yarn lock (scripts disabled), vitest from the lock, `CI=1`, `TZ=UTC`. One file per `vitest run`. BASE ran 2 at a time; TIP ran 3, plus 2 more once BASE finished. 600 s cap per file. The runner is resume-safe and records per-file JSON.
  - Go: `golang:1.25` (go 1.25.14, `GOTOOLCHAIN=local`), `-count=1`, redis 7.4 per job.
  - Python: 3.12.16, Django 5.1.8, pytest 8.4.2, PostgreSQL 16.16, Redis 7.4.12, ClickHouse 25.3.14.14 and moto 5.2.6 for S3, all local and isolated. One file per pytest process, 3 slots per arm, 600 s cap.
- New runs stopped at 07:52Z, inside the 200-minute limit.

## 1. Frontend vitest

Scope:

- Every `*.test|spec.(js|jsx|ts|tsx)` directly inside the 46 frontend folders that hold a conflicted file. That gives 610 files, the union of both arms.
- Every test file under `frontend/src/sections/gateway/webhooks/**`, 25 files, which includes the S2 `WebhookCreateNoReply.test.jsx` and `WebhooksReadback.test.jsx`.
- Order: conflicted test files first, then webhooks, then the gateway folders, then the rest.
- ABSENT means the file does not exist at that arm; these are OME-34's new test files. The rows marked `-both` count only files that ran on both arms. Per-file results are in `vitest-perfile.tsv`.

### per-suite counts

| suite            | arm       | files run | absent | not run | total | passed | failed | skipped | load-fail/suite-fail | timeout |
| ---------------- | --------- | --------- | ------ | ------- | ----- | ------ | ------ | ------- | -------------------- | ------- |
| conflict folders | base      | 571       | 39     | 0       | 5820  | 5808   | 12     | 0       | 0                    | 0       |
| conflict folders | tip       | 511       | 0      | 99      | 5295  | 5287   | 8      | 0       | 0                    | 0       |
| conflict folders | base-both | 473       | 38     | 0       | 4982  | 4974   | 8      | 0       | 0                    | 0       |
| conflict folders | tip-both  | 511       | 0      | 0       | 5295  | 5287   | 8      | 0       | 0                    | 0       |
| webhooks/\*\*    | base      | 23        | 2      | 0       | 218   | 218    | 0      | 0       | 0                    | 0       |
| webhooks/\*\*    | tip       | 25        | 0      | 0       | 257   | 257    | 0      | 0       | 0                    | 0       |
| webhooks/\*\*    | base-both | 23        | 2      | 0       | 218   | 218    | 0      | 0       | 0                    | 0       |
| webhooks/\*\*    | tip-both  | 25        | 0      | 0       | 257   | 257    | 0      | 0       | 0                    | 0       |

### NEW failures (fail at tip, not failing at base)

none

### fixed at tip (fail at base, pass at tip)

none

### drift >10% below base (files on both arms)

none

Notes:

- **WebhookCreateNoReply:** all 9 cases pass at TIP. The webhooks suite is 257/257/0 at TIP, the same count #19557 proved on fa-t48k. At BASE it is 218/218/0, because the two S2 files and three OME-34 files do not exist there.
- **The only failing ids at TIP are F->F.** These are the 8 `MCPManagementSection.siem-off-controls.test.jsx` cases "SIEM closure preserves actual 1009 saved controls ... through OFF, degraded and recovery". They fail identically at BASE. The lane verifier ran that file alone, with the VM less loaded, and all its cases passed. These are long-running cases on a saturated host, not a fold effect.
- **BASE-only failures** are in 4 files (`layouts/dashboard/__tests__/nav-omega`, `search-commands-button`, `settings-nav-hosted-sandboxes`, `shortcut-sheet-command-key`, 1 case each). None of the four is in the fold's conflict list, and TIP did not reach them before the stop.
- No file had 0 tests or a load error on either arm. No file timed out.
- **NOT RUN at TIP:** 99 files from the tail of the queue, outside webhooks/\*\* and outside the conflicted test files. Every conflicted test file ran on both arms. The exact names are the `NOT RUN` rows in `vitest-perfile.tsv`.

## 2. agentcc-gateway `go test ./internal/server/...`

| package         | arm  | total (top-level + subtests) | passed | failed | skipped | top-level total/passed/skipped |
| --------------- | ---- | ---------------------------- | ------ | ------ | ------- | ------------------------------ |
| internal/server | base | 46,724                       | 46,717 | 0      | 7       | 2,033 / 2,027 / 6              |
| internal/server | tip  | 46,724                       | 46,717 | 0      | 7       | 2,033 / 2,027 / 6              |

NEW failures: none. The gateway tree is identical at both arms.

## 3. futureagi/accounts pytest

| suite                                    | arm  | files run | total | passed | failed | errors | skipped | incomplete (cut by timeout) | collect fail | timeouts |
| ---------------------------------------- | ---- | --------- | ----- | ------ | ------ | ------ | ------- | --------------------------- | ------------ | -------- |
| accounts pytest (files run on both arms) | base | 83        | 1602  | 1556   | 18     | 0      | 2       | 26                          | 1            | 5        |
| accounts pytest (files run on both arms) | tip  | 83        | 1602  | 1554   | 21     | 0      | 2       | 25                          | 1            | 5        |
| accounts pytest (all files run)          | base | 88        | 1626  | 1580   | 18     | 0      | 2       | 26                          | 1            | 5        |
| accounts pytest (all files run)          | tip  | 83        | 1602  | 1554   | 21     | 0      | 2       | 25                          | 1            | 5        |

- Of 234 files, 83 ran on both arms. 146 BASE files and 151 TIP files were NOT RUN before the cutoff.
- Both conflicted test files passed on both arms: `test_seat_admission_text.py` with 12 cases and `test_seat_level_clamp.py` with 30.
- Per-file results for all 234 files are in `pytest-accounts-perfile.tsv`.
- Shared FAILs on both arms:
  - 1 collect failure: `test_api_key_expiry_boundaries.py`, an MCP `Server.list_tools` attribute error. The test lock pins MCP 2.2.0 while the project declares MCP <2.
  - 5 timeouts: `test_api_secret_migration.py`, `test_api_secret_migration_locks.py`, `test_api_secret_seal_failures.py`, `test_demo_seed_recovery.py` and `test_upgrade_gives_an_organization_its_default_workspace.py`.

NEW failures by id at TIP (4). Each one is environmental, because the `futureagi/` tree is byte-identical at both arms:

- `accounts/tests/test_api_secret_system_keys.py::test_each_tenant_signup_is_keyless_then_personal_issuance_is_hashed`
- `accounts/tests/test_api_secret_system_keys.py::test_legacy_ciphertext_is_preserved_but_keys_stay_retired`
- `accounts/tests/test_api_secrets_command.py::test_a_pepper_rotation_ends_at_zero_with_disabled_keys_counted_apart`
- `accounts/tests/test_api_secrets_command.py::test_status_then_backfill_as_the_runbook_says`

All four are key-count assertions. At TIP, both files ran on the PostgreSQL slot straight after `test_api_secret_migration.py` timed out on that slot, so leftover rows from the killed run are the likely cause. That is not confirmed: no isolated rerun was done before the cutoff (KNOWN LIMIT).

## 4. Static checks

- Conflict-marker gate: empty. eslint: 0 errors over 227 changed frontend files. `vite build`: exit 0. FLOWS catalog `--check`: current. See BUILD.md.
- gitleaks: config-free over 5b5eeb77..tip. See RESULT.md.
