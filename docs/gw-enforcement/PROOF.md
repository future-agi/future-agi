# Gateway shows enforcement: proof

Branch `fa/gw-enforcement-visible`, base arm `e34d4e78cf57aac98e5185d2be1a2ded7678375f` (fa/final20-runguard), tip arm (code) `b9391c8cc12c6a43302c5e11ab2ad14e2ba6feb7`. Commits after the base, each pushed, nik13 as author and committer:

| Commit   | What                                                                                  |
| -------- | ------------------------------------------------------------------------------------- |
| 725d48d9 | RED: a refused MCP tool call is one denied row naming the refusing layer              |
| f4b0286f | GREEN: record denied_by, project one Denied request-log row, show it in the Console   |
| 37bbfc55 | RED: the gateway's own budget / rate-limit 429s get their own category                |
| bc025e9b | GREEN: error_category budget / rate_limit / provider end to end                       |
| 6a677326 | Standalone flow GW-E2E-044 and screenshots                                            |
| 42880a4e | RED: review findings (refusing layers, stream failure category, no free-form message) |
| b9391c8c | GREEN: review findings                                                                |
| fe7b2374 | Screenshots retaken on a Standalone build of b9391c8c                                 |

## What a denial looks like

A refused MCP tool call is recorded once by the gateway (`mcp-tool-call-v1`: `outcome` denied, `error_code` from mcp-denial-v1, `denied_by`) and Django adds ONE request-log row for it. Request-log row fields (no values):

- `request_id` (`mcp_<event id>`), `provider` (`mcp`), `started_at`, `latency_ms`
- `is_error` true, `error_category` `denied`, `error_source` `gateway`, `error_code` (the typed mcp-denial-v1 code)
- `api_key_id`, `user_id`, `session_id`, `agent_id`, `agent_run_id`, `agent_parent_run_id`, `agent_root_run_id`
- `metadata`: `mcp_tool_call_id`, `mcp_tool`, `mcp_server_id`, `denied_by` (one of `run_guard`, `policy`, `registry`, `budget`, `rate_limit`), `request_kind` `mcp_tool_call`
- no message, no request or response body, no arguments, no usage. A replay adds nothing; a denial older than the org's log retention adds no row.

The Console shows it as **Denied** with a reason built only from the code, then the layer (for example "A gateway policy doesn't allow this tool.", "Refused by: Gateway policy"), in the Logs table, request drawer, run timeline, session drawer and MCP tool call drawer (no Message row for a denied call). The **Denied** quick filter returns those rows.

Layers: run guard (every EnvelopeRunGuard refusal), policy (policy deny, approval, guardrail input/output scans incl. the response writer's final scan, connector admission), registry (unknown tool, quarantined, missing virtual server, describe_tool of a missing tool), budget (tool budget), rate_limit (tool rate limit, legacy per-tool rate limit recorded as `tool_rate_limited`; the client still gets `tool_call_blocked`).

## 429 categories

`error_category` on a failed request: `budget` (the gateway's own budget: budget_exceeded, org_budget_exceeded, budget_throttled, usage_paused, managed_spend_velocity) shown as **Blocked by your budget**; `rate_limit` (the gateway's own limiter: rate_limit_exceeded, token_rate_limit_exceeded) shown as **Rate limited by your gateway**; `provider` (any error the upstream answered, even with a budget-looking code; also a Responses stream that ends in response.failed) shown as **Provider error**. Django stores only these three from a request entry; the request logs filter on one or more categories; the error breakdown can group by category (default grouping unchanged); gateway refusals are left out of provider health; no budget alert for a provider's 429. Rows without a category read as recorded (no backfill); in the Analytics category grouping they read "No category".

## Suites (total / passed / failed / skipped)

| Suite                                                                                | Base e34d4e78                 | Tip b9391c8c                 | NEW failures              |
| ------------------------------------------------------------------------------------ | ----------------------------- | ---------------------------- | ------------------------- |
| go test -race ./internal/... (159 packages, Redis sidecar, golang:1.26.10 container) | 6739 / 6676 / 45 / 18         | 6727 / 6662 / 47 / 18        | 0 after rerun (see below) |
| vitest, one file per run, the 9 changed frontend folders (148 files)                 | 136 files: 813 / 812 / 1 / 0  | 148 files: 897 / 897 / 0 / 0 | 0                         |
| pytest futureagi/agentcc, changed modules                                            | not completed (KNOWN LIMIT 1) | not completed                | n/a                       |

Go detail (per package: perfile/go-race-\*.tsv):

- Changed packages: internal/plugins/logging 121 -> 123 passed, 0 failed; internal/plugins/ratelimit 73 -> 74, 0 failed; internal/plugins/budget 88/8 failed -> 89/8 failed (the same 8 TestCap*/TestStrictCaps* fail at base); internal/mcp 602 tests 600 passed/1 failed -> 613 tests 610 passed/2 failed (TestStdioShutdownLadder fails at base; the second is TestStdioStdinWriteDeadline, below); internal/server 25 failed at base, 26 at the tip (the extra one is TestCatalogRefreshRateLimited, below); internal/contracts/... all pass.
- P2F on the full run: `internal/mcp TestStdioStdinWriteDeadline` and `internal/server TestCatalogRefreshRateLimited`. Rerun alone at the tip with -race -count=3: 3/3 pass each (load timing on an 8-CPU VM running two pytest arms, vitest and a Docker build at once). P2F after rerun: EMPTY.
- `internal/connectorcatalog/manifest` hit the 10-minute go test timeout under that load at the tip (and in a base rerun); unchanged by this branch; alone with -timeout 40m: 83/83 at both arms.
- Every package's count is within 10% of base except that timed-out package.

Vitest (per file: perfile/vitest-\*.tsv): 12 of the 148 files are new on this branch (absent at base). No file failed to load or had 0 tests at either arm. The one base failure (mcp/calls/ToolCallsTab.g24d.test.jsx "shows no key uuid or run id in the table") passes at the tip.

## Static

- eslint on the 32 changed frontend files: 0 errors (1 existing react-refresh warning in RequestTable.jsx). prettier --check clean on them. The e2e flow follows the e2e workspace, which has no prettier (existing flows are not prettier-formatted either); it typechecks (tsc --noEmit) and catalog:check passes.
- ruff 0.17.3 check and format --check clean on the changed Python; gofmt clean on the changed Go.
- Banned test-title words (charge|billing|credit|money|cost|double|paid) in added test titles: 0.
- gitleaks 8.28.0 config-free (bare clone, so the repo's .gitleaks.toml and .gitleaksignore are not read) over e34d4e78..tip: no leaks.

## Standalone run

`E2E_STACK=standalone E2E_GATEWAY_PROFILE=mcp bin/e2e test flows/gateway/enforcement-visible.spec.ts` (GW-E2E-044) on images built from b9391c8c: 1 passed. A virtual-server policy refuses the mock's delete_file tool (tool_denied, denied by policy) and an org budget (Block) refuses a gpt-4o-mini call past its limit (429 org_budget_exceeded, a successful primer call first). Shots, each at 1440 and 390:

- `denied-logs-*.png`: Logs, the Denied row next to the 429 and the primer
- `denied-drawer-*.png`: request drawer, "Tool call denied", plain reason, tool, Refused by
- `denied-filter-*.png`: the Denied quick filter keeps only the denied row
- `denied-trace-*.png`: run detail, the denied call in the timeline (no model listed for it)
- `budget-drawer-*.png`: request drawer, "Blocked by your budget"
- `budget-logs-*.png`: Category filter "Blocked by your budget" keeps only the 429

## Known limits

1. pytest at both arms was not completed: the per-file run over the 65 agentcc test files that reach the changed modules was cut by the time limit, and the last attempt ran both arms against one test Postgres at once and gave setup errors at both arms, so no counts are claimed. Evidence that did complete: after GREEN, 434 passed / 0 failed over test_contract_v2, test_contract_mcp, test_log_ingestion, test_log_evidence_ingestion, test_request_log_v2, test_rf_logerr_budget_entry, test_enforcement_error_categories, test_enforcement_denied_rows, test_r7_webhook_events; the Django verifier ran 680 targeted tests green; after the review fixes 84 passed / 0 failed over test_enforcement_review_fixes, test_enforcement_denied_rows, test_enforcement_error_categories, test_mcp_tool_call_ingestion, test_log_ingestion. Next step: `bin/test up`, then run `/tmp/proof/py-files.txt`'s 65 files at e34d4e78 and at the tip one arm at a time (`pytest -n 6 --create-db --junitxml=...`), about 30 minutes per arm on an idle VM.
2. In content mode `full`, a denied call's tool arguments are still stored on the tool-call record and shown in the MCP tool call detail (existing content-mode behaviour, not the Denied row, which carries none). Next step: drop `arguments` for outcome denied in internal/mcp hook_meter.go buildRecord and in Django `_row`, with a test at each.
3. The Standalone code-executor container stays unhealthy on this VM (its sandbox needs unprivileged user namespaces the host does not allow); the flow does not use it and no host setting was changed.
4. A 429 row in the Logs table still reads "429" in the Status column; its category shows in the drawer, the Category filter chip and Analytics.
