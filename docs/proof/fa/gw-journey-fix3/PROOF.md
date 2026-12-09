# Gateway fix 3 (task #19967): proof

Base `ac1029da3aef595f8465078ea4ec4cb2737f752d` (F41, fa/final41-gwfx1). Branch `fa/gw-journey-fix3`, code tip `88d63501f4`; this PROOF is the next commit. No earlier-run branch existed on origin, so the run started at ac1029da. Every commit is by nik13 as author and committer, was pushed right after it was made, and was never forced.

Scope: wording only (owner's journey step f, graded 2). There are no new endpoints and no state changes, and the mcp-denial-v1 shape and codes are unchanged.

## What a person can really do (step 2, verified in code)

| Path                                                                | Exists? | Evidence (route and UI)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------------------------------------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Resume or unstop a run (button or endpoint)                         | **No**  | `futureagi/agentcc/urls_run_envelope.py` is `urlpatterns = []`. The gateway has no run guard route (163340fc was taken back, see gw-journey-fix1 PROOF). The Runs page is a log view; its only action is "Open run".                                                                                                                                                                                                                                                                                                                      |
| Approve the paused call in MCP tools > Approvals                    | **No**  | `envelopeBreach` returns a plain denial with no approval id. `ToolCallBudgetStore.Reserve` (`internal/redisstate/toolcallbudget.go`) returns at the cap before it writes a hold, so nothing is parked. The Approvals tab (`mcp/approvals/ApprovalsTab.jsx`, `GET/POST /agentcc/mcp/approvals/…`) decides only real approval ids, and says "Approval does not run the tool".                                                                                                                                                               |
| Start a new run in a new run scope                                  | Yes     | `runScopeOf` in `internal/mcp/runguard.go` keys a run by budget scope, else run id. So a new `x-agentcc-budget-scope` is needed when one is sent, else a new `x-agentcc-run-id`. `ApplyRuntimeClaims` in `internal/models/agentctx_validate.go` pins a runtime token's scope, so such an agent needs a new token. At `max_calls = 0` a fresh scope is refused too.                                                                                                                                                                        |
| Owner or Admin raises `routing.agents.envelopes.defaults.max_calls` | Yes     | `POST /agentcc/org-configs/` (`futureagi/agentcc/urls.py:47`, `AgentccOrgConfigViewSet.create`, writes gated by `GatewayAdminActionsMixin` / `IsOrgGatewayAdmin`). `AgentsEnvelopesConfig` in `futureagi/agentcc/contracts/gateway_admin.py` accepts `envelopes`. The Console client has `endpoints.gateway.orgConfig.create`. The gateway's own `PUT /-/orgs/{org_id}/config` needs the gateway admin token. The Console has **no field** for envelopes: Full config is read-only, and the Budgets per-run field is USD (`max_run_usd`). |
| The same run continues after the raise                              | Yes     | `Reserve` compares Redis usage with the limit passed on that call, and no ceiling is stored. A limit above the counted calls admits the run's next call. Tests: `TestRaisedMaxCallsAdmitsTheSameRun` (fake counter) and `TestRaisedMaxCallsAdmitsTheSameRunOnSharedRedis` (the real Lua on Redis 7, `TEST_REDIS_ADDR`).                                                                                                                                                                                                                   |

## Old -> new text per code

### Gateway (MCP in-band refusal, `internal/mcp/runguard.go`, `internal/plugins/agentbudget/errors.go`)

- **agent_run_paused**
  - Old: "This run is paused: it has made the N tool calls its envelope allows. No tool call was sent. A person must let the run continue before it makes more."
  - New: "This run is paused: it has reached its tool-call limit (routing.agents.envelopes.defaults.max_calls = N). No tool call was sent. This refusal did not create an approval, and the Approvals page cannot release the run; the Console and the gateway have no resume action. To go on, start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope). Or ask an Owner or Admin to raise max_calls through the org-config API (the Console has no field for it); once the gateway applies a limit above the calls this run has counted, this run's later calls can be admitted again."
- **agent_envelope_exceeded** (on_breach stop, downgrade or unset)
  - Old: "This run has made the N tool calls its envelope allows. No tool call was sent. Start a new run, or ask an administrator to raise routing.agents.envelopes.defaults.max_calls."
  - New: "This run has reached its tool-call limit (routing.agents.envelopes.defaults.max_calls = N). No tool call was sent. To go on, start a new run in a new run scope: … Or ask an Owner or Admin to raise max_calls through the org-config API (the Console has no field for it); once the gateway applies a limit above the calls this run has counted, this run's later calls can be admitted again."
- **N = 0** (both envelope codes): "A new run is refused too while the limit is 0. To go on, ask an Owner or Admin to raise max_calls through the org-config API …". In this case `agent_envelope_exceeded` leaves out its optional `remedy_hint: start_new_run`.
- **agent_run_stopped** (MCP and model path, `ErrRunStopped`)
  - Old: "This run was stopped (<reason>). Start a new run."
  - New: "This run was stopped (<reason>). There is no resume action in the Console or the gateway. To continue now, start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope)."

### Console (Logs request drawer and MCP tools > Tool calls drawer, `frontend/src/sections/gateway/logs/enforcement.js`)

- **agent_run_stopped**
  - Old: "This agent run was stopped, so the call was refused."
  - New: "This agent run was stopped, so the call was refused. There is no resume action in the Console or the gateway. To continue now, the agent has to start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope)."
- **agent_envelope_exceeded**
  - Old: "This agent run reached its tool-call limit."
  - New: "This agent run reached its tool-call limit, so the call was refused. To go on, the agent can start a new run with a new budget scope (…), as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) through the org-config API; the Console has no field to change it. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again."
- **agent_run_paused**
  - Old: "This agent run is paused until someone approves it."
  - New: "This agent run reached its tool-call limit and is paused, so the call was refused. This refusal didn't create an approval, the Approvals tab can't release the run, and there is no resume action. To go on, …" (the same way forward as agent_envelope_exceeded).
- **Tool calls drawer.** A refused agent_run_paused call no longer shows "Class: approval_required" beside that reason (`mcp/calls/ToolCallDrawer.jsx`). The stored class is unchanged.

### Docs

`docs/gateway/connectors/omega-ee-attach.md` has a new row for `agent_envelope_exceeded`, `agent_run_paused`. It says: do not auto-retry; no approval was created and there is no resume action; `approve_url` on `agent_run_paused` is required by mcp-denial-v1, so do not surface it; then the same ways forward as above. `docs/gateway/mcp.md` documents none of the three codes, so it was left alone.

## Commits (RED first, one layer per pair)

| Round                        | RED        | GREEN      | Layer                                                                     |
| ---------------------------- | ---------- | ---------- | ------------------------------------------------------------------------- |
| 1                            | `810df920` | `2ebc1751` | gateway messages                                                          |
| 1                            | `2ee09899` | `b6dc992e` | Console reasons                                                           |
| 2 (verify BLOCK, 3 lanes)    | `2c4f0cb1` | `af3a71d8` | gateway: limit not count, new run scope, max_calls 0, no approval created |
| 2                            | `5fa92b3c` | `56e23d77` | Console: same, plus Class row                                             |
| 2                            | -          | `311c6759` | docs row                                                                  |
| 3 (re-verify BLOCK, 2 lanes) | `c56c929a` | `003abb29` | gateway: no `start_new_run` hint at max_calls 0                           |
| 3                            | `fc241943` | `c81d5d27` | Console: runtime-token caveat, "Approvals tab"                            |
| 3                            | -          | `88d63501` | docs row text, as given by the verifier                                   |

## Verification

- **Round 1 adversarial verify** (3 independent lanes: gateway, Console copy, paths): BLOCK with 13 findings, all fixed in round 2. One exception: the stored `error_class` mapping in `meter/outcome.go` would be a state change, so the Console hides the class instead.
- **Round 2 re-verify** (2 lanes): BLOCK on 3 medium items in scope and 3 low items, all fixed in round 3 with the verifiers' own text. Round 3 was not verified again because of the 70-minute limit; its changes are the verifiers' exact strings, and its RED/GREEN tests pass.
- **Out of scope, follow-up.** These texts promise no missing path, but they do not mention the new scope:
  - The managed model path has its own agent_run_stopped copy: `futureagi/tfc/utils/error_codes.py` MANAGED_RUN_STOPPED ("Address the stop reason before starting a new run.").
  - The Console managed-refusal row in `frontend/src/sections/gateway/utils/managedRefusalRows.js` has the same gap. Its text is pinned by `managedRefusalContractCases.js` and the r7 parity fixture.
- **approve_url (follow-up).** mcp-denial-v1 requires `approve_url` on agent_run_paused. It still points at `/dashboard/gateway/mcp?tab=approvals`. No Console view renders it for this code; the Tool calls link needs `approval_required` and a real approval id. Making the field optional is a contract change, so it is left for a follow-up.

### Hook checks (by name, on each commit's files)

The fleet's `core.hooksPath` has only a pre-push hook, so the scripts named in `.lintstagedrc.cjs` were run by hand on every commit's changed files. No hook was skipped and hooksPath was not changed. Node 22.21.1 is used, with dependencies from the lockfiles (`yarn install --frozen-lockfile`, yarn 1.22.22).

- **check-staged-safety.mjs:** run on the changed files of all 14 commits, exit 0 each time.
- **lint-staged-frontend.mjs:** run on the 5 Console commits (`2ee09899`, `b6dc992e`, `5fa92b3c`, `56e23d77`, `fc241943`/`c81d5d27`), exit 0, files unchanged.
- **lint-staged-root-format.mjs:** run on the docs commits (`311c6759`, `88d63501`) and on this PROOF, exit 0.
- **Go:** `gofmt -l` is clean on the changed files. `go vet ./internal/mcp/ ./internal/plugins/agentbudget/` exits 0.
- **omega-ee-attach validate.py** (`--repo . --plan none`, reads the edited spec): the same 13 failed checks at both arms. They are all outside the edited table; the output is identical apart from hashes.
- **gitleaks** (v8.30.1, config-free, bare clone, default rules) over `ac1029da..` the tip: no leaks.

### Suites at both arms (base ac1029da, tip 88d63501)

Go runs inside `golang:1.26` with the host go1.26.10 (the VM has no C compiler), using `go test -race -count=1 -json`. vitest runs `node node_modules/.bin/vitest run <file> --reporter=json --maxWorkers=1`, `TZ=UTC`, one file per run. Per-test JSON is in `/srv/fleet/out/proof/` (`go-test-*-{base,tip}.json`, `vitest-{base,tip}/`).

| Go package (`go test -race`)             | base total/passed/failed/skipped | tip total/passed/failed/skipped |
| ---------------------------------------- | -------------------------------- | ------------------------------- |
| `internal/mcp`                           | 4745/4667/62/16                  | 4756/4677/62/17                 |
| `internal/mcp/contentbounds`             | 27/27/0/0                        | 27/27/0/0                       |
| `internal/mcp/contentpolicy`             | no test files                    | no test files                   |
| `internal/mcp/credentials`               | 213/65/0/148                     | 213/65/0/148                    |
| `internal/mcp/credtemplate`              | 134/134/0/0                      | 134/134/0/0                     |
| `internal/mcp/credtemplate/catalogparts` | 9/9/0/0                          | 9/9/0/0                         |
| `internal/mcp/egress`                    | 75/75/0/0                        | 75/75/0/0                       |
| `internal/mcp/meter`                     | 17/17/0/0                        | 17/17/0/0                       |
| `internal/mcp/oauthrs`                   | 15/14/0/1                        | 15/14/0/1                       |
| `internal/mcp/oauthrs/oauthrstest`       | no test files                    | no test files                   |
| `internal/mcp/pin`                       | 14/14/0/0                        | 14/14/0/0                       |
| `internal/mcp/protocol`                  | 26/26/0/0                        | 26/26/0/0                       |
| `internal/mcp/telemetry`                 | 220/220/0/0                      | 220/220/0/0                     |
| `internal/mcp/tenancy`                   | 198/198/0/0                      | 198/198/0/0                     |
| `internal/mcp/upstream`                  | 1/1/0/0                          | 1/1/0/0                         |
| `internal/mcp/upstream/procgroup`        | no test files                    | no test files                   |
| `internal/mcp/upstream/ratelimit`        | 19/19/0/0                        | 19/19/0/0                       |
| `internal/mcp/upstream/wire`             | 18/18/0/0                        | 18/18/0/0                       |
| `internal/mcp/vendors`                   | 496/316/180/0                    | 496/316/180/0                   |
| `internal/mcp/vendors/composio`          | 1/1/0/0                          | 1/1/0/0                         |
| `internal/mcp/vendors/enduser`           | 13/13/0/0                        | 13/13/0/0                       |
| `internal/mcp/vendors/grantclient`       | 5/5/0/0                          | 5/5/0/0                         |
| `internal/mcp/vendors/pipedream`         | 1/1/0/0                          | 1/1/0/0                         |
| `internal/mcp/vserver`                   | 11/11/0/0                        | 11/11/0/0                       |
| `internal/plugins/agentbudget`           | 62/43/0/19                       | 62/43/0/19                      |
| **all 25 packages**                      | **6320/5894/242/184**            | **6331/5904/242/185**           |

The 242 failures at each arm are the same tests by name. They are 62 in `internal/mcp` and 180 in `internal/mcp/vendors` (`TestW4bPlatformContracts/*` and others), and all exist at the base. Three packages have no test files at either arm. The tip adds 6 tests (11 cases): `TestRunPausedMessageNamesOnlyRealRecoveryPaths`, `TestEnvelopeExceededMessageNamesOnlyRealRecoveryPaths` (3 cases), `TestRaisedMaxCallsAdmitsTheSameRun`, `TestRunStoppedMessageNamesOnlyRealRecoveryPaths`, `TestRaisedMaxCallsAdmitsTheSameRunOnSharedRedis` (skipped in this suite run without Redis; passed in the targeted Redis run below) and `TestZeroMaxCallsMessageOffersNoNewRun` (2 cases).

| vitest suite (one file per run)              | base files, total/passed/failed/skipped | tip files, total/passed/failed/skipped |
| -------------------------------------------- | --------------------------------------- | -------------------------------------- |
| `frontend/src/sections/gateway/logs/**`      | 95 files, 666/666/0/0                   | 96 files, 673/673/0/0                  |
| `frontend/src/sections/gateway/mcp/calls/**` | 29 files, 198/198/0/0                   | 30 files, 203/203/0/0                  |

No file had a load error or 0 tests at either arm. The tip adds `logs/enforcement.runGuardRecovery.test.js` (7) and `mcp/calls/ToolCallDrawer.runPaused.test.jsx` (5). No count drifts below the base.

Targeted, tip, with Redis 7 (`TEST_REDIS_ADDR`, `-race`): the run guard recovery tests and both shared-Redis tests, 12/12 passed, none skipped (`go-test-runguard-redis-tip.json`).

Model-path pins of the stop reason in `internal/server` (`cap_refusal_scope_test.go`, `messages_run_budget_test.go`, 9 tests): 6 pass and the same 3 fail at both arms with `strconv.Atoi: parsing ""`, which is environmental and not text-related. NEW 0.

**NEW failures: none** (Go: empty by name across 25 packages; vitest: empty by name across 126 files).
