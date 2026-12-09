# FA final: format commit, lint fix and delta proof on F48

| Arm         | Branch             | Commit                                                   |
| ----------- | ------------------ | -------------------------------------------------------- |
| BASE (F33)  | `fa/final33-w1fix` | `54e19b6f5a2c18a881c0d0573724fbe6bd7a8339`               |
| START (F48) | `fa/final48-o34`   | `0ecb42da329ffd0c6932314fa7e23ef3c907cc00`               |
| TIP         | `fa/final-fmt`     | see RESULT (this proof commit sits on top of `448b203b`) |

F19 = `1e0c6be02c38d97188478aa23485e700b9bed7fa`, proof/f33 = `a9c4d6e351e7f228cee2622d0c7c08af6deb89b1`; all five shas were present after `git fetch origin "+refs/heads/fa/*:..." "+refs/heads/proof/*:..."`. origin had no `fa/final-fmt` before this run (nothing resumed).
No bundles. OME-27 / OME-31 branches were not fetched or tested.

Commits on `fa/final-fmt` (all nik13 <oss@futureagi.com> as author and committer, made through the husky pre-commit hook, pushed after each commit):

| Commit     | Subject                                                                                              | Content                                                     |
| ---------- | ---------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| `8b621851` | Format files as the commit hooks would                                                               | formatter output only, 214 files                            |
| `2b2c8076` | Fix the remaining hook lint findings                                                                 | UP031 fix, unused import, plus ruff format of those 2 files |
| `29efb67c` | Rename local height-fitting helpers so the staged safety check no longer reads them as focused tests | 3 files, identifier rename                                  |
| `448b203b` | Regenerate the e2e flow catalog                                                                      | `e2e/FLOWS.md` only (generated)                             |

The pre-push hook rejects branch names outside `<type>/<name>`, so the local branch is `chore/final-fmt` and it is pushed as `chore/final-fmt:fa/final-fmt`. Hooks were never skipped.
Tools: node v22.23.5 and go 1.26.10 (official tarballs, SHA-256 checked), yarn 1.22.22 `--frozen-lockfile` (root, frontend, e2e at both arms), uv 0.9.18 `uv sync --frozen` per arm, ruff 0.17.3 (the hook's pinned version), gitleaks 8.30.1. go `-race` ran in `golang:1.26.10` (the VM has no C compiler), default bridge network, repo mounted read-only; no privileged container, no host namespace, no kernel setting.

## Summary

| Step                                   | Result                                                                                                                                                                                                                                                    |
| -------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1. Format commit `8b621851`            | **behaviour-neutral: PROVEN**. 214 files of formatter output only: Python AST equal (2 equal modulo import order), JS AST / JSON / YAML values equal for 117/117, Markdown layout only. 14 byte- or render-sensitive files were listed and kept as at F48 |
| 2. Lint fix `2b2c8076` (+ `29efb67c`)  | UP031 fixed (identical bytes), unused import dropped, and 3 staged-safety false positives fixed by renaming local helpers. B905 unchanged. Adversarial verifiers: not refuted. pytest at both arms: **NOT PROVEN** (4c)                                   |
| 3. Hook checks by name at TIP          | **PASS**: 0 failed except the known B905                                                                                                                                                                                                                  |
| 4a. One leaf per app                   | **PASS** (22 apps, prism `0108 -> 0109 -> 0110`, makemigrations clean). migrate from empty at TIP not completed (job limit at 584/995)                                                                                                                    |
| 4b. vitest                             | NEW: none. ALWAYS set TIP 1474+241 tests, 0 failed. r5-accounts TIP 7/7/0. siem-off-controls 8/8/0 alone at both arms. Coverage partial (KNOWN LIMITS)                                                                                                    |
| 4c. pytest                             | **NOT PROVEN / FAIL** (no results at either arm: test-DB migration under load; `--nomigrations` errors identically at both arms)                                                                                                                          |
| 4d. go -race                           | NEW: none (F33 1762/1757/1/4, TIP 1792/1787/1/4; the same pre-existing failure, `internal/server` timeout at both arms)                                                                                                                                   |
| 4e. build / e2e                        | build rc 0; e2e typecheck rc 0; catalog regenerated in `448b203b`, then clean                                                                                                                                                                             |
| gitleaks (config-free) `54e19b6f..tip` | 3 `generic-api-key` false positives (wording IDs `KEYS-ROTATE-8, KEYS-ROTATE-13`), none in this run's commits                                                                                                                                             |

## 1. Format commit `8b621851`: behaviour-neutral: PROVEN

F = `git diff --name-only --diff-filter=ACMR 1e0c6be0 0ecb42da` = 4939 files; none is under an excluded path. The exact `.lintstagedrc.cjs` commands ran in write mode on their subsets of F:
`scripts/lint-staged-python.sh` steps (ruff 0.17.3) on 82 `futureagi/**/*.py` (migrations skipped by the script), `scripts/lint-staged-frontend.mjs` (eslint --fix, prettier --write) on 826 frontend files, and `scripts/lint-staged-root-format.mjs` (prettier --write) on 636 root-pattern files (lint-staged `matchBase`).
`ruff check --fix` was limited to `--select I001` (import order). Ruff's other safe fixes here are F401 removals; those can change behaviour and went to step 2.
The frontend and root runs were repeated after a clean reinstall of node_modules, and once more to show they are idempotent.

Result: 214 files (110 docs, 40 frontend, 29 services/omega-gateway, 22 futureagi, 9 agentcc-gateway catalog, 2 proof, 1 api_contracts, INSTALLATION.md): 77 md, 45 json, 28 mjs, 22 jsx, 20 py, 18 js, 4 yaml.
`git diff --stat`: 16676+/18477-. `git diff -w --stat`: 209 files, 6045+/7846-. The hooks re-ran at commit time and changed nothing: the staged diff and the committed diff have the same sha256.

**Equality proofs (the committed commit, `0ecb42da` vs `8b621851`):**

- Python (20 files): `ast.dump` is equal for 18. The other 2 are equal after sorting the import statements within each contiguous import run: `agentcc/services/connector_catalog.py` (I001 moves `from django.db import transaction` into the third-party block and splits an aliased `from agentcc.services import (...)` in two) and `agentcc/tests/test_mcp_approvals_graphql.py` (stdlib `json`/`datetime` order). See `ast-equality-format-commit.json`.
- JS/JSX/MJS (68): the Babel AST is equal with positions, raw/extra and comment positions removed, and JSX text normalised by React's whitespace rule. Comment texts are equal.
  JSON (45): the parsed values are equal. YAML (4): the parsed documents are equal. See `semantic-equality-format-commit.jsonl`, 117/117 equal.
- Markdown (77): 76 are equal after removing whitespace, table-dash runs, escapes and emphasis-marker style. `docs/ux/ome28-design/SPEC.md` also changes list spacing and fenced-block layout; its content is unchanged (independent verifier).
- `git diff -w` therefore holds only quote style, trailing commas, line wrapping, import order and Markdown/JSON/YAML layout.

**Hunks listed and kept out of the format commit.** Each was found by the 5-group review workflow (classifier and an adversarial verifier per group, both with model gpt-6.2-sol), or by the AST check:

| File                                                                                                                                                                                        | Why it stays as committed at F48                                                                                                                                                                                          |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `frontend/src/sections/gateway/models/detail/ModelTryIt.jsx`                                                                                                                                | prettier changes a JSX text node, `billed. {" "}` -> `billed.{" "}`: the DOM text loses one space. This is a behaviour change, so the whole file is left unformatted (the hook would re-apply the hunk at commit)         |
| `futureagi/model_hub/tests/fixtures/your_code_runner_harness.py`                                                                                                                            | byte-compared with the generator output by `frontend/src/sections/common/RunSources/__tests__/harnessE2eFixture.test.js` (`toBe(readFileSync(...))`). ruff format, and the hook's F401 fix of `import re`, would break it |
| `services/omega-gateway/test/fixtures/console-route-manifest.fixture.json`                                                                                                                  | raw bytes are hashed and served as the mock body/ETag (`test/child.mjs`, `test/runtime-manifest.test.mjs`, `test/hidden.test.mjs`)                                                                                        |
| `frontend/src/sections/gateway/logs/RequestTable.jsx`, `.../logs/columns/GatewayCell.jsx`                                                                                                   | path-keyed sha256 pins in the e2e walk gate (`e2e/walks/vm/gate.sh`); formatting would move the received hash                                                                                                             |
| `futureagi/accounts/tests/test_omega_gateway_bridge.py`                                                                                                                                     | carries the known B905 (not to be changed). The pre-commit python hook fails on it, so its formatting cannot be committed through the hook                                                                                |
| `docs/gateway/release-notes.md`, `docs/ux/ome146-design/SPEC.md`, `docs/ux/ome146-r6/RESULT.md`, `docs/ux/sbx-design-spec/SPEC.md`, `docs/ux/sbx-r10/RESULT.md`, `docs/ux/sbx-r11/STEPS.md` | live line-number citations would move (release notes are also read by a Go test as normalised text)                                                                                                                       |
| `docs/ux/ome34-s2/RESULT.md`, `docs/ux/ome597-fix4/RESULT.md`, `proof/ome29-fix4/RESULT.md`                                                                                                 | prettier changes the rendering (a table row becomes a paragraph; emphasis eats `_` in `FAIL_TO_*` identifiers)                                                                                                            |

Not reverted: 10 frontend test files where line-wrapping an assertion triggers the advisory `ASSERTION_CHANGED` warning of `scripts/check_test_integrity.py`. That script says warnings never fail the check, and these ASTs are equal.
The two Python test files that step 2 fixes are formatted in step 2, because the pre-commit hook fails on UP031 and would apply the F401 fix inside the format commit.

## 2. Lint fix `2b2c8076` (and `29efb67c`)

- `futureagi/agentcc/tests/test_mcp_approvals_number_spelling.py:57` UP031: `('{"logs":[{"arguments":%s}]}' % arguments).encode()` becomes `f'{{"logs":[{{"arguments":{arguments}}}]}}'.encode()`. An f-string, not `.format()`, because `UP` also selects UP032. All 20 `arguments` values in `api_contracts/gateway/mcp-approval-number-cases.json` are `str`, so the bytes are identical, and no assertion changed.
- `futureagi/agentcc/tests/test_mcp_approvals_option_b.py`: removes the unused `from agentcc.services.gateway_client import GatewayClient` (F401). The hook's own `ruff check --fix` makes this change on any commit of the file.
- The ruff format of these two files (held out of step 1) is included.
- Not changed: the pre-existing B905 in `futureagi/accounts/tests/test_omega_gateway_bridge.py`.
- After step 1, one more hook FAILED on files changed since F19: `check-staged-safety.mjs` reported "focused test" for `frontend/src/components/traceDetail/leftPanelSplit.js`, `frontend/src/hooks/use-fit-height.js` and `frontend/src/hooks/__tests__/use-fit-height-above-pane.test.jsx`.
  Cause: a local helper named `fit(` matches the focused-test regex (`f(it)\s*\(`). The fix renames the locals: `fitTo`, `fitHeight`, and `callback` in the test's mocks.
  It is a separate commit, `29efb67c`, because `2b2c8076` was already pushed and history is never rewritten. Its 4 covering vitest files pass: leftPanelSplit 9/9, use-fit-height-above-pane 7/7, CallLogsGrid.fitToWindow 2/2, CallLogsGrid.pagerRange 4/4.
- Both commits were checked by independent adversarial verifiers (see "Verification of fixes").

## 3. Hook checks by name at the tip (`29efb67c`; `448b203b` adds only the generated FLOWS.md): PASS

F at tip = `git diff --name-only --diff-filter=ACMR 1e0c6be0 HEAD` = 4939 files. Each command ran in a clean worktree at the tip (`~/arms/hooks`), once on its whole subset as lint-staged does. The python hook also ran once per file, because its `set -e` stops a batch at the first failing tool.
"Rewritten" means a formatter would change the committed bytes. Every rewritten file is one of the files deliberately left unformatted in step 1, for the reasons given there.

| Hook (pattern -> command)                                                                                                 | Files checked                                                                                 | Passed clean | Rewritten                                                       | Failed                                                      | Batch exit |
| ------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | ------------ | --------------------------------------------------------------- | ----------------------------------------------------------- | ---------- |
| `**/*` -> `node scripts/check-staged-safety.mjs`                                                                          | 4939                                                                                          | 4939         | 0                                                               | 0                                                           | 0          |
| `futureagi/**/*.py` -> `scripts/lint-staged-python.sh` (ruff 0.17.3)                                                      | 90                                                                                            | 88           | 1 (`model_hub/tests/fixtures/your_code_runner_harness.py`)      | 1: known B905 `accounts/tests/test_omega_gateway_bridge.py` | 1 (B905)   |
| `frontend/**/*.{js,...,mdx}` -> `node scripts/lint-staged-frontend.mjs`                                                   | 826                                                                                           | 823          | 3 (`ModelTryIt.jsx`, `RequestTable.jsx`, `GatewayCell.jsx`)     | 0                                                           | 0          |
| `*.{js,cjs,mjs,json,yaml,yml,md,mdx}` (matchBase) + `docs/**`, `scripts/**` -> `node scripts/lint-staged-root-format.mjs` | 836 given (the script drops frontend/, api_contracts/openapi and the pinned console manifest) | rest         | 10 (9 docs/proof files + `console-route-manifest.fixture.json`) | 0                                                           | 0          |
| `api_contracts/filter_contract.json` -> `yarn --cwd frontend contracts:check`                                             | not run: not in F                                                                             | -            | -                                                               | -                                                           | -          |

**HOOK CHECKS: PASS**: 0 failed apart from the known B905. Logs: `/srv/fleet/out/proof/hooks/`.

## 4. Delta proof, BASE F33 `54e19b6f` vs TIP

proof/f33 recorded F33 as its TIP arm. Its hook and migration results are cited where they still apply (prism at F33 ends `0109`, 994 nodes). No proof/f33 test result was reused: its F33 vitest and go arms were partial (hung chunks, gateway-only container mount), and the subsets here differ.
VM: 8 vCPU / 31 GB, shared by both arms at once. The load average stayed between 20 and 45 for most of the run, which drives the timeouts below.

### 4a. Migrations at TIP

| Check                                               | Result                                                                                                                                                                           |
| --------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `manage.py migrate --plan` (empty `test_tfc`)       | exit 0, 4021 plan lines, ends `prism.0108_mcp_upstream_client_per_app`, `prism.0109_mcp_approval_principal`, `prism.0110_enforcement_visibility`                                 |
| `MigrationLoader.graph.leaf_nodes()` grouped by app | 22 apps, **exactly one leaf each**, `detect_conflicts()` empty, 995 graph nodes (F33: 994)                                                                                       |
| prism tail                                          | `0107_mcp_registration_host -> 0108_mcp_upstream_client_per_app -> 0109_mcp_approval_principal -> 0110_enforcement_visibility`                                                   |
| `manage.py makemigrations --check --dry-run`        | `No changes detected`, exit 0                                                                                                                                                    |
| `manage.py migrate --noinput` from empty            | **NOT COMPLETED**: stopped by the 30-minute job limit at 584/995 migrations applied, all OK up to the cut (`accounts.0051`). The load-limited VM, not an error. See KNOWN LIMITS |
| `futureagi/tests/test_migration_single_leaf.py`     | **NOT RUN**: pytest could not get a test database in time (see 4c). The file is new since F33. Its claim (one leaf per app) holds by the MigrationLoader check above             |

**One-leaf: PASS** (graph). migrate-from-empty rc 0: not proven at TIP in this run.

| App                   | Leaf                                                     |
| --------------------- | -------------------------------------------------------- |
| accounts              | `0051_orgapikey_scope_evaluations_run`                   |
| admin                 | `0003_logentry_add_action_flag_choices`                  |
| agent_playground      | `0011_alter_prompttemplatenode_prompt_template_and_more` |
| auth                  | `0012_alter_user_first_name_max_length`                  |
| contenttypes          | `0002_remove_content_type_name`                          |
| deployment_telemetry  | `0002_boot_event`                                        |
| django_celery_beat    | `0019_alter_periodictasks_options`                       |
| django_celery_results | `0014_alter_taskresult_status`                           |
| falcon_ai             | `0011_mcpconnector_credential_generation`                |
| integrations          | `0005_slack_integration`                                 |
| mcp_server            | `0007_reconnect_required_db_default`                     |
| model_hub             | `0184_import_image_slot_claim_tenant`                    |
| omega_hub             | `0006_checker_presence`                                  |
| omega_rollout         | `0001_initial`                                           |
| prism                 | `0110_enforcement_visibility`                            |
| saml2_auth            | `0003_login_state`                                       |
| sessions              | `0001_initial`                                           |
| simulate              | `0114_chat_message_sdk_prompt_receipt`                   |
| sites                 | `0002_alter_domain_unique`                               |
| tracer                | `0160_dataset_import_request`                            |
| usage                 | `0037_managed_credit_entry_org_kind_created_idx`         |
| webhooks              | `0004_delivery_endpoint_created`                         |

### 4b. Frontend vitest (one file per run; per-test JSON under `/srv/fleet/out/proof/vitest/<arm>/`)

Selection (2107 files at TIP): 361 changed test files in `54e19b6f..tip`, 155 from the ALWAYS set (`gateway/mcp/calls/**`, `IntegrationsSection.r5-accounts`, `LLMTracing/__tests__/*`, `omega/sandboxes/__tests__/*`, and siem-off-controls), and 1591 tests in folders holding a changed non-test file.
Runs were ordered ALWAYS first, then changed tests. Each run was `vitest run <file> --reporter=json` with a 240 s cap.
On this VM a single file took 20-45 s (the vite transform dominates), so the run stopped at the deadline:

| Group         | Arm  | Files eligible           | Files with a result | total | passed | failed | Timeouts                                                                         |
| ------------- | ---- | ------------------------ | ------------------- | ----- | ------ | ------ | -------------------------------------------------------------------------------- |
| ALWAYS        | F33  | 155                      | 38                  | 329   | 317    | 12     | 0                                                                                |
| ALWAYS        | TIP  | 155                      | 154                 | 1474  | 1474   | 0      | 1 (`TraceFilterPanel.test.jsx`, 241/241/0 alone)                                 |
| changed tests | F33  | 139 (222 are new at TIP) | 36                  | 473   | 473    | 0      | 0                                                                                |
| changed tests | TIP  | 361                      | 57                  | 469   | 467    | 2      | 0                                                                                |
| folder tests  | both | 1591                     | 0                   | -     | -      | -      | batched 30-file runs hung at the 900 s cap at F33 and were stopped (KNOWN LIMIT) |

F33-only failures, fixed at TIP: `IntegrationsSection.r5-accounts.test.jsx` F33 7/1/6 -> TIP **7/7/0**; `gateway/mcp/calls/ToolCallsTab{,.g24d,.held,.fullArguments,.layout1024}.test.jsx` and `ToolCallsExplorer.test.jsx`, 1 failure each at F33 -> 0 at TIP.

**TIP failures re-run alone at both arms (load was lower; 420 s cap):**

| File                                                                            | TIP in bulk                     | TIP alone     | F33 alone |
| ------------------------------------------------------------------------------- | ------------------------------- | ------------- | --------- |
| `src/layouts/dashboard/__tests__/settings-nav-api-keys.test.jsx`                | 16/15/1                         | **16/16/0**   | 14/14/0   |
| `src/routes/gateway-routes.test.jsx`                                            | 103/102/1                       | **103/103/0** | 103/103/0 |
| `src/sections/projects/LLMTracing/__tests__/TraceFilterPanel.test.jsx`          | timeout                         | **241/241/0** | 241/241/0 |
| `src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx` (4f) | timeout at both arms under load | **8/8/0**     | **8/8/0** |

The brief's path `gateway/settings/**siem-off-controls*` matches no file. The only siem-off-controls file is `frontend/src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx`, and that file was run.
No count drifts more than 10 % below base (54 files with results at both arms: F33 541 tests, TIP 601).
**vitest NEW failures: none** among the files run. Per-file table: `docs/proof/final/vitest-perfile.md`.

### 4c. Backend pytest: NOT PROVEN (FAIL by the proof-count rule)

Per-file list: 12 files (10 changed test files, the 2 step-2 files, and `tests/test_migration_single_leaf.py`; 4 are new at TIP).

- Attempt 1, with migrations as pytest.ini sets: building the test database ran all migrations under load. It reached 905/994 in about 50 minutes, and every per-file run hit its 1500 s cap (rc 124) before collection finished.
- Attempt 2, `--nomigrations`: the schema from models makes every test error at both arms with `accounts.services.hard_erase.HardEraseRefused: raw SQL cannot mutate protected application tables`. This is an environment effect, identical at both arms (21 errors / 21 errors for number_spelling), not a code effect.

The step-2 pytest counts are therefore **not proven**. Step 2's safety rests on the code reasoning and the adversarial verifier: identical bytes for every case, assertions unchanged. The app-folder suites (agentcc, model_hub, tracer, accounts, agentic_eval) were not run. Logs: `/srv/fleet/out/proof/pytest-*-attempt/`.

### 4d. Gateway go `-race` (changed packages; `-skip W1_strategy_inputs`, KNOWN LIMIT OME-1129)

Packages changed in `54e19b6f..tip`: `internal/mcp`, `internal/plugins/{agentbudget,budget,logging,ratelimit}`, `internal/server` (run with `/...`).
Both arms ran at the same time in `golang:1.26.10` with the whole repo mounted read-only and `TEST_REDIS_ADDR` pointing at the bin/test Redis (DB 9 / 10); `-timeout 30m`.
Per-test JSON: `/srv/fleet/out/proof/go-race-{f33,tip}.json`. A first F33 run that mounted only `agentcc-gateway/` is kept as `go-race-f33-gwonly-mount.json` and was not used: tests reading `../api_contracts` failed there.

| Package                                  | F33 pkg total/passed/failed/skipped | TIP pkg total/passed/failed/skipped | NEW failures |
| ---------------------------------------- | ----------------------------------- | ----------------------------------- | ------------ |
| `internal/mcp`                           | fail 640/638/1/1                    | fail 662/660/1/1                    | -            |
| `internal/mcp/contentbounds`             | pass 25/25/0/0                      | pass 25/25/0/0                      | -            |
| `internal/mcp/contentpolicy`             | skip 0/0/0/0                        | skip 0/0/0/0                        | -            |
| `internal/mcp/credentials`               | pass 94/94/0/0                      | pass 94/94/0/0                      | -            |
| `internal/mcp/credtemplate`              | pass 40/40/0/0                      | pass 40/40/0/0                      | -            |
| `internal/mcp/credtemplate/catalogparts` | pass 9/9/0/0                        | pass 9/9/0/0                        | -            |
| `internal/mcp/egress`                    | pass 26/26/0/0                      | pass 26/26/0/0                      | -            |
| `internal/mcp/meter`                     | pass 12/12/0/0                      | pass 12/12/0/0                      | -            |
| `internal/mcp/oauthrs`                   | pass 15/15/0/0                      | pass 15/15/0/0                      | -            |
| `internal/mcp/oauthrs/oauthrstest`       | skip 0/0/0/0                        | skip 0/0/0/0                        | -            |
| `internal/mcp/pin`                       | pass 2/2/0/0                        | pass 2/2/0/0                        | -            |
| `internal/mcp/protocol`                  | pass 18/18/0/0                      | pass 18/18/0/0                      | -            |
| `internal/mcp/telemetry`                 | pass 18/18/0/0                      | pass 18/18/0/0                      | -            |
| `internal/mcp/tenancy`                   | pass 64/64/0/0                      | pass 64/64/0/0                      | -            |
| `internal/mcp/upstream`                  | pass 1/1/0/0                        | pass 1/1/0/0                        | -            |
| `internal/mcp/upstream/procgroup`        | skip 0/0/0/0                        | skip 0/0/0/0                        | -            |
| `internal/mcp/upstream/ratelimit`        | pass 1/1/0/0                        | pass 1/1/0/0                        | -            |
| `internal/mcp/upstream/wire`             | pass 14/14/0/0                      | pass 14/14/0/0                      | -            |
| `internal/mcp/vendors`                   | pass 51/51/0/0                      | pass 51/51/0/0                      | -            |
| `internal/mcp/vendors/composio`          | pass 1/1/0/0                        | pass 1/1/0/0                        | -            |
| `internal/mcp/vendors/enduser`           | pass 1/1/0/0                        | pass 1/1/0/0                        | -            |
| `internal/mcp/vendors/grantclient`       | pass 5/5/0/0                        | pass 5/5/0/0                        | -            |
| `internal/mcp/vendors/pipedream`         | pass 1/1/0/0                        | pass 1/1/0/0                        | -            |
| `internal/mcp/vserver`                   | pass 11/11/0/0                      | pass 11/11/0/0                      | -            |
| `internal/plugins/agentbudget`           | pass 30/30/0/0                      | pass 30/30/0/0                      | -            |
| `internal/plugins/budget`                | pass 96/96/0/0                      | pass 101/101/0/0                    | -            |
| `internal/plugins/logging`               | pass 121/121/0/0                    | pass 123/123/0/0                    | -            |
| `internal/plugins/ratelimit`             | pass 73/73/0/0                      | pass 74/74/0/0                      | -            |
| `internal/server`                        | fail 393/390/0/3                    | fail 393/390/0/3                    | -            |

Totals (top-level tests): F33 1762/1757/1/4, TIP 1792/1787/1/4. The one failure, `internal/mcp TestStdioStdinWriteDeadline`, fails at both arms (pre-existing).
`internal/server` hits the 30-minute `-race` package timeout at both arms (`TestCAT2PlanDispatchMatrix` running), so its counts are partial at both arms: package FAIL, pre-existing and as in proof/f33. No `DATA RACE` at either arm. **go NEW failures: none.**

### 4e. Build and e2e

| Check                              | Result                                                                                                                                                                                                                |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `yarn --cwd frontend build` at TIP | rc 0 (vite build 2m44s; a first attempt under load was stopped by its 30-min cap, log kept as `frontend-build-attempt1-timeout.log`)                                                                                  |
| `cd e2e && yarn typecheck`         | rc 0 (tsc --noEmit, 198 s)                                                                                                                                                                                            |
| `cd e2e && yarn catalog`           | rc 0. It rewrote `e2e/FLOWS.md` (+133 lines, the staleness already present at F41), committed alone as `448b203b` "Regenerate the e2e flow catalog". A re-run on the tip leaves FLOWS.md unchanged: **catalog clean** |

### NEW failures

**None**, across every suite run: vitest (all TIP failures pass alone), go (the single failure is pre-existing) and the hook checks (0 failed apart from the known B905). pytest produced no results at either arm, so it is a FAIL by the proof-count rule and not counted as "NEW 0".

## gitleaks 8.30.1, config-free

The upstream default `config/gitleaks.toml` at v8.30.1 was passed with `--config`, and `--gitleaks-ignore-path` pointed at an empty directory, so the repo's `.gitleaks.toml` and `.gitleaksignore` were not used.
Over `54e19b6f..tip`: 3 `generic-api-key` findings, all the same false positive: the wording-binding IDs `KEYS-ROTATE-8, KEYS-ROTATE-13` in `frontend/src/sections/gateway/keys/rotate.js:15` (`5bff2d81`), quoted in `docs/fold-ome34/RESULT.md:38` (`5bff2d81`) and `docs/proof/f42-o34/PROOF.md:158` (`37ca1647`). None is in this run's commits.

## Verification of fixes

- Step 1: 5-group review workflow (10 agents, gpt-6.2-sol). Each group had a classifier and an adversarial verifier, looking for byte consumers (sha256 pins, exact-bytes `--check`, readFileSync equality, line-number and source-regex tests, walk gates) and for non-formatting hunks.
  Every REVERT verdict was applied; the walk-gate files came from the verifier. The 10 ASSERTION_CHANGED advisories were kept, for the reasons in section 1. `ome146-r6/RESULT.md` stays reverted (conservative) although its verifier later judged it KEEP.
  Raw output: `/srv/fleet/out/proof/format-review-workflow.json`.
- `2b2c8076` and `29efb67c`: one independent adversarial verifier each (gpt-6.2-sol). Both: refuted=false. Output: `/srv/fleet/out/proof/lint-fix-verifiers.json`.

## KNOWN LIMITS (each with the next step)

1. **pytest (4c) not proven at either arm**, including the step-2 file counts and the five app folders. Next: on a quiet VM, `bin/test up`, then for each arm `.venv/bin/python -m pytest <file> --create-db` once to build the migrated test DB, then per-file `--reuse-db` with `--junitxml`. Allow about 10 min for the first DB build on an idle VM.
2. **migrate from empty at TIP** stopped at 584/995 (the job limit, not an error). Next: drop `test_tfc` and re-run `manage.py migrate --noinput` with no other load.
3. **vitest coverage partial**: 154/155 ALWAYS files plus 1 alone, and 57/361 changed tests at TIP; 38 + 36 files at F33; 0/1591 folder-neighbour files at either arm. Next: on a quiet VM, run `~/proofwork/vt-run.sh <arm-root> <arm> <list> 4` with `vt1-tip-ordered.list`, then the folder lists. Re-run any failure alone at both arms.
4. **go `internal/server`** times out at 30 min under `-race` at both arms. Next: `-timeout 60m` on a quiet host.
5. **Shared services**: both arms used the single bin/test Postgres/Redis/ClickHouse (go used separate Redis DBs, 9 and 10).
