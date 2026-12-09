# OME-29 fold onto F10: proof

- Base arm: F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`.
- Fold commit: `bd96a0ec1c14c5a71a58072628088b70f27d988b`.
- Code tip: `430581a02875a43a012a055d4d5637a288a176f6`. The commit that adds this file changes docs only.
- Commits on the fold:
  - `207e700f`: resolves the 10 conflicted files (see [RESOLUTIONS.md](RESOLUTIONS.md)).
  - `4bb35e9e`: hosted release boundary moved to prism 0108.
  - `430581a0`: e2e flows read the folded copy.

Every arm ran in docker on this VM: node:22.21.1, golang:1.26.10, python:3.12 with the locked `uv.lock` set, postgres:16, clickhouse 25.3 with the `.ci` storage-policy and test configs, and redis:7. No privileged container was used and no host setting was changed.

The tip trees match what was tested:

- Frontend: the tip vitest arm ran on the `207e700f` tree. Later commits do not touch `frontend/`.
- Python: the tip pytest arm ran on the `4bb35e9e` `futureagi/` tree (diff hash checked at launch and at commit).
- Go: the tip Go arm ran on the `bd96a0ec` `agentcc-gateway/` tree. `git diff bd96a0ec 430581a0 -- agentcc-gateway` is empty.

## Per-suite counts

Every suite, with total/passed/failed/skipped at each arm:

- [vitest-per-file.md](vitest-per-file.md)
- [pytest-per-suite.md](pytest-per-suite.md)
- [go-per-package.md](go-per-package.md)

| Stack         | Scope                                                                                                                                                                                                                                                                                                                  | Base 5b5eeb77                                                                  | Tip                                                             |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------- |
| vitest        | every test file in the 14 frontend folders a changed file sits in (`frontend/src/sections/gateway/{components,components/frame,connectors,connectors/__tests__,connectors/components,connectors/components/__tests__,connectors/hooks,mcp,mcp/approvals,mcp/calls,mcp/components,mcp/hooks,mcp/overview,mcp/servers}`) | 174 files, 1682 tests: 1673 passed / 9 failed                                  | 232 files, 2143 tests: 2130 passed / 13 failed                  |
| pytest        | the 27 agentcc test files the range names, plus every agentcc `test_(mcp_approval\|connector_catalog\|mcp_tool_call\|mcp_credential\|schema_mcp\|hosted_migrations)*` file and `tfc/tests/test_migration_bridge_offline.py`                                                                                            | 30 suites, 1207 tests: 1203 passed / 4 failed                                  | 51 suites, 1615 tests: 1611 passed / 4 failed                   |
| go test ./... | agentcc-gateway (the range touches it)                                                                                                                                                                                                                                                                                 | 193 packages, 72575 ids incl. subtests: 72249 passed / 267 failed / 59 skipped | 193 packages, 73453 ids: 73127 passed / 267 failed / 59 skipped |

- Every suite has tests and loads at both arms. The 15 Go packages reported as skip have no `_test.go` file at either arm.
- No suite drops more than 10% below base.
- Suites marked ABSENT at base were added by the range: 21 pytest suites and 58 vitest files.

## NEW failures (tip fails, base does not)

- **vitest: 6.** All 6 are in `IntegrationsSection.r5-accounts.test.jsx`, a modify/delete file absent at F10 and kept as the rules require. Each case pins "Your accounts" behaviour from the snapshot line that neither F10 nor the OME-29 range ships (the fold does not touch `MyConnections.jsx`):

  - "shows the app's name on the row and in its buttons, never the slug"
  - "ends Your accounts at once: no finished row, no slug, no amber line"
  - "while the vendor has not answered yet, leaves no row: nothing is needed"
  - "when the vendor never confirmed, says where to remove access, in words"
  - "a confirmed, finished account leaves no row at all"
  - "says what to do next"

  These are not OME-29's intended change. They are listed as a KNOWN LIMIT and were not skipped or weakened.

- **pytest: 0.**
  - The same 4 ids fail at both arms, all F10 issues that exist before the fold:
    - `test_mcp_credential_placement_vectors::test_the_django_copy_is_read_as_the_gateway_reads_its_catalog`
    - `test_schema_mcp::TestMigrationChain::test_index_migration_runs_concurrently_outside_a_transaction`
    - `test_migration_bridge_offline::test_inner_operations_and_helpers_are_frozen_to_legacy_sources`
    - `test_migration_bridge_offline::test_leaf_project_state_names_equal_the_pinned_base` (the 0056/0104 pins)
  - Before `4bb35e9e`, the fold failed 11 ids in `agentcc/tests/test_hosted_migrations.py`. They pass at the tip (18/18).
- **go: 0.** The same 267 ids fail at both arms in the same 5 packages:

  | Package                    | Failed ids |
  | -------------------------- | ---------- |
  | `cmd/agentcc-catalog`      | 2          |
  | `internal/plugins/budget`  | 28         |
  | `internal/plugins/credits` | 3          |
  | `internal/redisstate`      | 10         |
  | `internal/server`          | 224        |

  No package fails at only one arm, and no id that fails at base passes at tip or the other way round.

- **Load flakes checked:** `MCPManagementSection.siem-off-controls.test.jsx` (8 failed at base, 7 at tip) and `MCPManagementSection.dev.test.jsx` (1 failed at base) time out at vitest's default 30 s under this VM's load. Run alone with `--testTimeout 90000`, both pass in full at both arms (dev 7/7, siem-off-controls 8/8).

## Build checks (step 2)

- ESLint over the 130 frontend files the range changes: exit 0.
- `vite build`: OK.
- `go vet ./...` at tip: exit 0. Go tests compile at both arms, with no build or setup failures.
- `py_compile` over the 44 changed Python files: OK.
- `manage.py makemigrations --check --dry-run`: "No changes detected".
- `scripts/check_update_safety.py --static` and `--django` against `5b5eeb77`: both pass ("Required large-volume rehearsals: 0").
- e2e: `tsc --noEmit` exit 0. `flow-catalog.mjs --check`: "FLOWS.md is current".

## gitleaks

gitleaks 8.30.1, config-free: a bare clone, so no repo config, run with `--ignore-gitleaks-allow` over `5b5eeb77..tip`.

There are 14 `generic-api-key` findings. All 14 are in OME-29's Go test fixtures in the DSX fold commit `bd96a0ec`:

- `internal/connectorcatalog/restmcp/{host_basic,mailgun_send,shopify_graphql,body_schema_gate}_test.go`
- `internal/mcp/probe_verify_tool_test.go`

The values look synthetic: one is spelled `…synthetic…`, and the others are short sequential `pub-`, `sec-` and `key-` test strings. The commits made in this fold have no findings.
