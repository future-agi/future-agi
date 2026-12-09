# Gateway fix 1 (task #19884): proof

Base `42ccd7b9ffff497c5e2dfbf30a7a904939681519` (fa/final34-o28). Branch `fa/gw-journey-fix1`, code tip `c0a4ba0587923f941f88fe131d4648b614123ddb`; this PROOF is the next commit. Every commit is by nik13 as author and committer, was pushed right after it was made, and was never forced. No earlier-run branch existed on origin, so the run started at 42ccd7b9.

| Commit     | What it does                                                                                                        |
| ---------- | ------------------------------------------------------------------------------------------------------------------- |
| `163340fc` | item f: run guard stop/resume/read (gateway admin routes, Django product routes, Console control, recovery wording) |
| `db8bd1a2` | item c2: tool_denied names the rule and the way to get access; the Tools table counts denied calls                  |
| `795f6afc` | item d: budget 429 says when it resets and where to raise it; Retry-After until the reset                           |
| `3f8c84f0` | item c2 follow-up after its re-verify: key-list, callback and policy denials point at who can change the rule       |
| `c0a4ba05` | takes item f back (`git revert` of `163340fc`), because its second adversarial verify was BLOCK                     |

## Items

| Item                              | Was | Commit                                             | Verifier verdict                                                                                                                                                                                                                                                                                                 | Score       |
| --------------------------------- | --- | -------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------- |
| f. Run guard recovery             | 2   | `163340fc`, taken back by `c0a4ba05`: **NOT DONE** | verify BLOCK (4) -> fix round -> re-verify BLOCK (6, below) -> reverted per the brief                                                                                                                                                                                                                            | not shipped |
| c2. MCP denial wording and counts | 3   | `db8bd1a2` + `3f8c84f0`                            | verify BLOCK (2) -> fix round -> re-verify BLOCK (3 remediation paths) -> lead fix `3f8c84f0` -> independent verifier **PASS**                                                                                                                                                                                   | tests only  |
| d. Budget block                   | 3   | `795f6afc`                                         | verify BLOCK (3 in-lane) -> fix round -> re-verify BLOCK only on files outside the lane (2 shared contract fixtures and f's route inventory) -> lead regenerated the 2 fixtures' `error_message` lines in `795f6afc` (the inventory went back with f) -> the pinned contract tests pass at the tip under `-race` | tests only  |

### c2: what changed

- **Denial text.** `tool_denied` keeps its status (in-band JSON-RPC, HTTP 200), code, type and metadata (`rule`, plus `virtual_server` when the call has one). Only the human message changed, and mcp-denial-v1 still validates (schema test in `tool_denied_message_test.go`). The message names the refusing rule by its `metadata.rule` id and gives the way to get access:
  - `access.default`: "An Owner or Admin can allow this tool in Gateway > MCP > Virtual servers by setting a virtual server that serves it as the organization default, or change the MCP access default through the org-config API."
  - `access.rules[N]`: "An Owner or Admin can allow this tool in Gateway > MCP > Virtual servers by giving the caller access to a virtual server that serves it. To edit this rule directly, use the org-config API."
  - `key.mcp_allowed_tools` / `key.mcp_denied_tools`: the list is set in the gateway's key configuration, not the Console's key editor, so the message says to ask the gateway operator, or to call with another key.
  - `header`: the request's own `x-agentcc-mcp-allow-tools` header narrowed access, and the caller can widen it within what the key allows.
  - `callback`: changing virtual servers cannot widen this token, so the message says to ask the token issuer for a new token.
  - `policy:<id>`: ask the gateway operator to allow the tool in that policy.
- **No Console tab for three of the rules.** The brief's "Gateway > MCP > <tab>" form is used only where a tab can actually make the change. The Console has no editor for key MCP tool lists, callback claims or tool policies. The first re-verify blocked text that named such tabs, so `3f8c84f0` replaced it with the person who can change the rule.
- **Zero tool-call limit.** A denial for a zero limit names the virtual server rule and Virtual servers > Tool call limits.
- **Django legacy Try-a-tool.** The legacy Try-a-tool path (`services/mcp_admin.py`) uses the same access.default guidance.
- **omega-ee-attach fixtures.** The golden denial fixtures, their SHA256SUMS and the doc were updated to the new text.
- **Counts** (`services/mcp_tool_stats.py`, `mcp/servers/toolStats.js`):
  - "Calls (30 days)" now includes denied calls.
  - A new "Denied" column follows "Errors".
  - "Errors" counts calls that were sent and failed.
  - "Error rate" is errors divided by all calls.
  - Average latency stays over sent calls only.
  - "Last called" includes denied attempts.
  - A read without `denied_count` (an older backend) shows a dash.
  - The header tooltip now reads: "Last 30 days, from this organization's stored tool calls. Calls include denied calls; Denied counts calls the gateway refused; Errors counts calls that were sent and failed."
  - The journey's case is a test: 2 denials + 1 success of echo shows Calls 3, Denied 2, Errors 0 (pytest and vitest).

### d: what changed

- **Unchanged parts.** Status 429, `rate_limit_error` and `org_budget_exceeded`, metadata, refusal stamps, log categorisation and throttle behaviour are unchanged. #19797 owns categorisation, and nothing in the logging plugin was touched.
- **Message.** It keeps the existing detail and adds when the budget resets (RFC 3339 UTC period end) and "An Owner or Admin can raise it in Gateway > Budgets." Example: `org budget exceeded: spent $1.00 of $0.000001 monthly limit. The budget is exhausted until it resets at 2026-11-01T00:00:00Z or is raised. An Owner or Admin can raise it in Gateway > Budgets.`
- **Retry-After.** It is the whole seconds (rounded up, at least 1) until the period end, on the hierarchy, hop and daily-cap paths. An unrecognised period name is counted monthly by the counters, so its reset is reported as monthly. A lifetime budget says it never resets and has no Retry-After, and neither does a reset that is genuinely unknown.
- **Daily caps.** The reset uses the ledger's UTC admission day. The cap message also covers a request larger than the cap ("reduce the request or raise the cap"). Past midnight it says the period has reset and to retry against the new one.
- **Fixtures.** The two shared contract fixtures (`api_contracts/gateway/fixtures/log-entry-v2-agent-cap-refusal.json`, `log-entry-v2-budget-org-block.json`) were regenerated with the tests' own writer (`RF_LOGERR_WRITE_FIXTURES=1`). Only their `error_message` line changed. #19797 inserts `error_category` two lines above that line, so the two branches merge cleanly.

### f: NOT DONE (reverted), and why

`163340fc` added the following:

- Gateway admin routes `GET /-/orgs/{org_id}/runs/{run_id}/guard` and `POST .../stop` and `.../resume`.
- Django Owner/Admin routes `GET /agentcc/mcp/runs/<run_id>/guard/` and `POST .../stop/` and `.../resume/`. A Member gets 403, another org's run gets 404 without calling the gateway, and writes are audited.
- The Console run control in MCP > Tool calls.
- Recovery wording in agent_run_paused and agent_run_stopped.

Its own tests passed (pytest 27/27; the Go targeted cases under `-race`; vitest across the 29 new cases). The second adversarial verify still found six problems, so it was taken back per the brief ("revert on BLOCK"):

1. **Wrong run when a budget scope is set.** When a run's budget scope differs from its run id, the Django view passed the run id to the gateway, while admission keys the run by the budget scope. Stop and resume then report success without changing the run, and the refusal's resume path 404s.
2. **Rolling upgrade.** Resume can corrupt the fresh allowance during a rolling gateway upgrade: a pre-resume finalizer on an old replica decrements the new count. The verifier reproduced this against Redis.
3. **Write failures reported as non-events.** The Console reports a 502, or Django's `audit_unavailable`, as "not stopped/resumed", although the gateway may have applied the change.
4. **Stale state in the Console.** Refresh does not re-read a mounted run guard, and a slow pre-Stop GET can overwrite a confirmed Stopped state.
5. **Unencoded resume path.** The refusals put the raw scope into the resume path, so `.`, `..` or `a/../b` resolve in a browser to a different run.
6. **Generated clients.** The generated TypeScript and Zod clients reject `max_calls: null` (a run with no limit).

Resume: `git cherry-pick 163340fc` on this branch, then fix 1-6 with RED tests, then run an adversarial verify again.

## Hook checks (.lintstagedrc.cjs, run by the pre-commit hook on each commit)

| Commit                  | check-staged-safety.mjs                            | lint-staged-python.sh | lint-staged-frontend.mjs | lint-staged-root-format.mjs |
| ----------------------- | -------------------------------------------------- | --------------------- | ------------------------ | --------------------------- |
| `163340fc` f            | 29 checked / 29 passed / 0 failed                  | 4/4/0                 | 11/11/0                  | 7/7/0                       |
| `db8bd1a2` c2           | 17/17/0                                            | 4/4/0                 | 4/4/0                    | 5/5/0 (4 root + 1 docs)     |
| `795f6afc` d            | 10/10/0                                            | n/a (no Python)       | n/a (no frontend)        | 2/2/0                       |
| `3f8c84f0` c2 follow-up | 2/2/0                                              | n/a                   | n/a                      | n/a                         |
| `c0a4ba05` f revert     | 18/18/0 (11 deleted files are not staged for lint) | 2/2/0                 | 7/7/0                    | 6/6/0                       |

No hook was skipped (no `--no-verify`, no hooksPath change). Node dependencies came from the lockfiles (`yarn install --frozen-lockfile`, yarn 1.22.22). Node is 22.21.1, because the frontend's engines field needs >= 22.18 and the VM's 22.11 was refused.

Go, on the 13 Go files changed in 42ccd7b9..tip:

- `gofmt -l`: empty.
- `go vet` on `./internal/mcp/`, `./internal/plugins/budget/` and `./internal/server/`: clean.

gitleaks 8.21.2, config-free (bare clone, default rules), over 42ccd7b9..c0a4ba05: no leaks.

## Suites, both arms

How the suites were run:

- **Go:** `go test -race -count=1 -timeout=50m -json <pkg>` per package. `-race` needs cgo; this VM has no C compiler, so a user-space gcc-13 (Ubuntu debs unpacked under the home directory, no host change) was used. Redis-backed tests used the pytest stack's Redis (`TEST_REDIS_ADDR=localhost:16379`, a separate DB per run). The first base runs of `internal/mcp` and `internal/server` hit Go's default 10-minute timeout under `-race`, so both arms were rerun with `-timeout=50m`. The figures below come from those reruns.
- **pytest:** `bin/test --no-services <file>` against `bin/test up` (Postgres, Redis, ClickHouse, MinIO), one file per run, with JUnit.
- **vitest:** `node node_modules/.bin/vitest run <file> --reporter=json --maxWorkers=1` with `TZ=UTC`, one file per run. It covers every test file in each changed frontend folder: `src/sections/gateway/mcp` (top level), `mcp/calls` and `mcp/servers`. `mcp/calls` and `mcp/api.js` changed only in item f, which was taken back, but they are kept in scope.
- **Arms:** base is a worktree at 42ccd7b9, and tip is the branch at `c0a4ba05`.
- **Counts:** totals are top-level tests plus subtests (Go `-json` events), as total/passed/failed/skipped.

| Suite                                                                | Base 42ccd7b9 (total/passed/failed/skipped) | Tip           | Suite errors base/tip |
| -------------------------------------------------------------------- | ------------------------------------------- | ------------- | --------------------- |
| go ./internal/mcp/                                                   | 3564/3564/0/0                               | 4736/4734/1/1 | 1/0                   |
| go ./internal/plugins/agentbudget/                                   | 89/89/0/0                                   | 89/89/0/0     | 0/0                   |
| go ./internal/plugins/budget/                                        | 473/473/0/0                                 | 488/488/0/0   | 0/0                   |
| go ./internal/redisstate/                                            | 770/769/0/1                                 | 770/769/0/1   | 0/0                   |
| go ./internal/server/                                                | 16912/16908/0/4                             | 0/0/0/0       | 1/0                   |
| pytest agentcc/tests/test_mcp_tool_stats.py                          | 4/4/0/0                                     | 5/5/0/0       | 0/0                   |
| pytest agentcc/tests/test_mcp_try_tool_deny_reason.py                | 10/10/0/0                                   | 10/10/0/0     | 0/0                   |
| vitest src/sections/gateway/mcp (38 files, one run per file)         | 506/506/0/0                                 | 506/498/8/0   | 0/0                   |
| vitest src/sections/gateway/mcp/calls (27 files, one run per file)   | 191/191/0/0                                 | 191/191/0/0   | 0/0                   |
| vitest src/sections/gateway/mcp/servers (30 files, one run per file) | 231/231/0/0                                 | 239/239/0/0   | 0/0                   |

NEW failures:

- go ./internal/mcp/ :: TestStdioStdinWriteDeadline
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Owner level=15 canEdit=true clients=false through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Owner level=15 canEdit=true clients=true through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Admin level=8 canEdit=true clients=false through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Admin level=8 canEdit=true clients=true through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Member level=3 canEdit=false clients=false through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Member level=3 canEdit=false clients=true through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Reader level=1 canEdit=false clients=false through OFF, degraded and recovery
- vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx :: SIEM closure preserves actual 1009 saved controls Reader level=1 canEdit=false clients=true through OFF, degraded and recovery

## Known limits

### F3 walk: KNOWN LIMIT

The Standalone stack walk at 1440 and 390 was not run. Less than 30 minutes remained once the suites and the item f revert were done, and the stack builds every app image from source. The scores are therefore "tests only". To resume from a checkout of this branch:

```
export E2E_STACK=standalone E2E_GATEWAY_PROFILE=mcp DOCKER_CONTEXT=default
bin/e2e up
# walk c2: MCP > Servers > Tools table after 2 denials and 1 success of echo (expect Calls 3, Errors 0, Denied 2),
#   and the /mcp tools/call denial text for an access rule and for access.default
# walk d: a 429 org_budget_exceeded on /v1/chat/completions (message names the reset and Gateway > Budgets; Retry-After header)
# shots at 1440 and 390 into docs/ux/fa/gw-journey-fix1/
bin/e2e down -v
```

### Item f

Item f is not shipped. See "f: NOT DONE" above for the six blockers and how to resume.

### Merge with #19797 (fa/gw-enforcement-visible)

This branch does not edit any file #19797 owns, except the two shared budget fixtures. In those, only the `error_message` line changed, and it does not touch #19797's added `error_category` line.

Trial merge (in memory) of this tip with origin/fa/gw-enforcement-visible `bc025e9b`, using `git merge-tree --write-tree`:

- Both shared fixtures and every shared Go/Python file auto-merge.
- Two files conflict: `frontend/src/sections/gateway/mcp/calls/ToolCallCards.jsx` and `ToolCallDrawer.jsx`. This branch leaves both identical to 42ccd7b9. They conflict because #19797 is based on `e34d4e78`, not on 42ccd7b9, so they would conflict for any branch cut from 42ccd7b9.

### Go suites under `-race`

Each run uses its own Redis database on the shared test Redis.

- **`internal/server` (both arms): KNOWN LIMIT.** It did not finish under `-race` before the hard stop. Base and tip were both still running, so no counts are claimed for it.
- **`internal/mcp` at base: partial.** The `-timeout=50m` rerun ended with "ok … 862.179s" (the package passed). Its per-test counts are written only when the base `server` run ends, and that run had not ended. The base row above comes from the earlier run, which hit the 10-minute timeout: 3564 passed and 0 failed when it stopped. The tip row is the full `-timeout=50m` run.
- To resume both: `CC=<gcc> CGO_ENABLED=1 TEST_REDIS_ADDR=localhost:16379 TEST_REDIS_DB=9 go test -race -count=1 -timeout=50m -json ./internal/server/ ./internal/mcp/` from `agentcc-gateway/` at 42ccd7b9 and at the tip.

## NEW failures, explained

- **`go ./internal/mcp/ :: TestStdioStdinWriteDeadline`: not new.** Run alone with `-race`, it fails at base 42ccd7b9 as well (`FAIL … internal/mcp 2.016s`). It is a pre-existing environment failure (the stdio transport's write deadline on this VM), and this branch does not touch the stdio transport.
- **`vitest src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx` (8 cases): failed at the tip run, which ran at load ~18 on 8 CPUs.**
  - The test file, `MCPManagementSection.jsx` and `mcp/api.js` are byte-identical to 42ccd7b9 at the tip.
  - At the tip, no file in `src/sections/gateway/mcp/` (top level) differs from base. Item f's `api.js` change was reverted.
  - The confirming solo rerun did not complete before the hard stop.
  - It is listed here as unresolved rather than claimed as flaky. Resume: `cd frontend && TZ=UTC node node_modules/.bin/vitest run src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx --maxWorkers=1` at both arms.
