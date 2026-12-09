# OME-29 fix 5: a runtime REST connector's tools are pinned and judged on the same definition

Branch `ome-29/rest-fix5`, from `ome-29/rest-fix34` @ `4ac93aa93953d7f5deec48b656ce4fbb2b5bd253` (BASE).
Product head (before this proof commit): `e0a4a4c603b573fca2e946a16ca6814ee8d5136c`.
Author and committer on every commit: nik13 <oss@futureagi.com>. No merges, nothing force-pushed, each commit pushed straight after it was made.

## Commits (BASE..head)

1. `a66196097e623f7318f2d3afc4ddb639130f5076` tests (RED, items 1, K1, K2, K3): Go `TestOME29Fix5_*` and the Django add-pins test.
2. `931e87970a041005fb694b61c34966eda02b7043` fix (item 2): the offline inventory of a runtime REST connector is the runtime's own `listEntry` output.
3. `6648742bb84a9fd8a203ed0489142ccbf902bce1` tests (RED, item 3): ConnectForm key refusal on edit, and the Replace key copy.
4. `e0a4a4c603b573fca2e946a16ca6814ee8d5136c` fix (item 3): ConnectForm.jsx.
5. The proof commit (this file and its artifacts).

## The divergence

One line: `agentcc-gateway/internal/mcp/vendors/client_admission.go:99` (at BASE), `inventory(p)` built each offline tool by `json.Marshal(manifest.Tool)` — the generated manifest definition (generator `x-*` keywords kept, no `annotations.title`) — while the add-time probe pins the runtime's `restmcp/app.go:313 listEntry` bytes.

How it reaches the judge:

- BASE `client_admission.go:129` `out.Tools = inventory(p)` when `request.Inventory` (set by `internal/mcp/tenancy/admission.go:53`).
- `internal/mcp/tenancy/pool.go:89` `sp.inventory = verdict.Tools`; `internal/mcp/tenancy/entry.go:88` `newEntry` seeds `e.tools` from it. These are the tools the virtual server serves (and `RegisteredTool.Upstream`) until a live discovery replaces them; for a per-user server they stay the inventory outside the current request.
- Serve time: `internal/mcp/hook_list_pin.go:33` and `internal/mcp/hook_pin.go:50` `toolRevision(rt.Upstream)` hash that manifest form.
- Add time: `internal/mcp/probe.go:967` `ToolRevision(tools[i])` hashes the runtime's `tools/list` entry, which `futureagi/agentcc/services/connector_catalog.py:2382` `mcp_revisions.pin_listing` pins.
- So every freshly added runtime REST tool was "held for review: its definition changed since an admin accepted it" (walk r6 steps 5, 6, 9, 10, 11), with no upstream change. At BASE all 19 tools of the test app differ (`red-base.txt`).

## The fix

- `internal/connectorcatalog/restmcp/app.go:138` `ListedTools(app, provider)`: compiles the provider through the same `compileApp` → `listEntry` the runtime serves `tools/list` from, and returns `app.listed`. A provider the runtime does not serve has no entries; a compile refusal returns none (never a partial list). **K1: one producer** — there is no second implementation of the `x-` strip or the title copy; `Compile` and `ListedTools` share `servedProvider`.
- `internal/mcp/vendors/client_admission.go:129` `runtimeInventory` decodes those bytes into `mcp.Tool` (keeping `Raw`), and `:192-193` uses it as the offline inventory only when
  - `runtimeEndpoint(p, request.URL, connectorsRuntimeAddr)`: the provider is the catalog's own (`publisher futureagi`, kind REST, id `futureagi-rest`, from the gateway's embedded catalog) and the URL is exactly `http://<mcp.egress.connectors_runtime>/<app>/mcp`; or
  - the K2 admission reason is empty for that same catalog provider (an admitted runtime binding at the K2 runtime's exact endpoint).
    Every other server keeps the manifest inventory exactly as before.
- `cmd/agentcc/wiring_mcp_upstream.go:56` hands the address `egress.NewRuntimeGuard` validated to the admission policy (`WithConnectorsRuntime`), next to fix4's `factory.SetRuntime`. Unset `mcp.egress.connectors_runtime`: nothing changes.
- Not changed: `canonicalTool`, `probeToolFields`, `ToolRevision`, `toolRevision`, the pin store and both pin hooks, auto-accept/baseline rules, the probe, egress. Pinning is not relaxed, skipped, auto-accepted or widened.

**K3 (scope):** the decision reads only the gateway's embedded catalog record, the server's configured URL and catalog_ref, and operator configuration. Nothing in an upstream listing (`_meta`, `x-` keys, titles) is consulted; a remote server's tools are never replaced. Verified by `TestOME29Fix5_RemoteListingCannotOptIntoRuntimeInventory` and the reviewer's V8/V9 checks.

**K2 (remote unchanged):** `TestOME29Fix5_RemoteRevisionVectorsUnchanged` pins the BASE revision hex of 3 remote-shaped tools (with `x-*` keys inside and outside the schema, `_meta` incl. `io.futureagi/revision`, `annotations.title`, icons, a `1.00` number literal) and asserts them at the tip: `628ce4fe…37d2`, `d3b14d45…48de`, `37863e48…6898`.

**fix4 guarantees A/B/C:** every `TestOME29Fix4_*` passes at the tip (full run below). The admission/egress decisions are untouched; `RuntimeEndpoint` keeps the same predicate, now shared with the inventory choice.

### Item 3: ConnectForm.jsx (only product file changed for it)

- The key field's `onChange` clears the field's refusal (`problems.key`) as soon as the key is edited, so a good key is never shown red with the earlier refusal.
- With `replace`, the refusal reads "…did not accept this API key. Try another key, or switch Region if your account is in the other one." (no chooser: "Try another key."); the secret-parts refusal reads "…Check them and try the replacement again." The connect copy is unchanged.
- eslint on ConnectForm.jsx and the new test: 0 errors (`eslint-connectform.txt`).

## RED tests and outcomes

Go (`red-base.txt`: the tip's test files copied into a clean worktree at BASE; `red-tip.txt`):

| id                                                                                                                                                      | BASE                            | tip                          |
| ------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------- | ---------------------------- |
| cmd/agentcc TestOME29Fix5_RuntimeAddPinsListAndCall (real add through the probe, pins as Django writes them; tools/list and tools/call right after add) | FAIL: 0 of 19 LISTED, call HELD | PASS: 19 LISTED, call runs   |
| cmd/agentcc TestOME29Fix5_RuntimeProbeRevisionEqualsServeJudge (K1, byte for byte, every tool)                                                          | FAIL: 19 of 19 differ           | PASS: 19 equal               |
| cmd/agentcc TestOME29Fix5_RuntimeDefinitionChangeStaysHeld (changed + new tool after add)                                                               | PASS (HELD)                     | PASS (HELD; the rest LISTED) |
| cmd/agentcc TestOME29Fix5_RemoteRevisionVectorsUnchanged (K2)                                                                                           | PASS                            | PASS                         |
| cmd/agentcc TestOME29Fix5_RemoteListingCannotOptIntoRuntimeInventory (K3)                                                                               | PASS                            | PASS                         |

The BASE failures are failed assertions, not compile errors.

Django: `futureagi/agentcc/tests/test_connector_catalog_rest_verify.py::TestAPairOfPartsIsChecked::test_runtime_add_pins_each_probe_revision` adds Mailjet through the real catalog add view with a mocked gateway probe and asserts the active config's and the pushed payload's `pinning.pins` equal the probe's per-tool revisions. Django's writer was already correct, so this test passes at the tip (see Django below; it is new, so it has no BASE run of its own).

Frontend (`vitest-red-base.txt`, `vitest-red-tip.txt`), `ConnectForm.fix5.test.jsx`:

| id                                                                                             | BASE                           | tip  |
| ---------------------------------------------------------------------------------------------- | ------------------------------ | ---- |
| replacing a Mailgun key > clears the field refusal when the key is edited, before resubmission | FAIL (aria-invalid stays true) | PASS |
| replacing a Mailgun key > asks the user to retry the replacement and keeps the region hint     | FAIL (ends "connect again")    | PASS |

## Proof (BASE vs tip)

- **Toolchain:** `go version go1.26.10 linux/amd64`; `CC=/home/fleet/tc/bin/gcc`, a wrapper for gcc-13 (Ubuntu noble packages unpacked into the user's home, `--sysroot`). Node v22.21.1; Python 3.12 venv. `toolchain.txt`.
- **go vet ./...:** exit 0 at both trees (`vet-base.txt`, `vet-tip.txt`).
- **go test -race -count=1 -timeout 45m -json ./internal/mcp/... ./cmd/agentcc/...**, `TEST_REDIS_ADDR` unset at both trees (`go-base.ids`, `go-tip.ids`):
  - BASE: 6199 pass, 180 skip, 262 fail. tip: 6210 pass, 180 skip, 256 fail.
  - New at tip: 5 (all `TestOME29Fix5_*`, all pass). Missing at tip: 0.
  - First run: P2F 8 ids, F2P 14 ids (`go-p2f.txt`). All 8 P2F are cmd/agentcc subprocess-gateway IP-ACL tests that failed with "gateway did not start" (TestOrgIPACLAppliesWithGlobalIPACLDisabled, TestOrgIPACLUpdateAppliesToNextRequest/{defaults,guardrails}_via_{admin_API,control_plane_sync}, TestR7KeyAllowedIPsEveryPipelineRoute, TestR7OrgIPACLEveryKeyGatedRouteWithTheNodeSwitch, TestR7OrgIPACLReadsTheTrustedClientIP); the 14 F2P are the same kind (R7i/Readiness), so both directions are load timing on a VM also running the writers.
  - Rerun of the 8, `-race -count=5` at both trees (`p2f-rerun-x5-base.txt`, `p2f-rerun-x5-tip.txt`): **tip 5/5 PASS for every id** (exit 0); BASE failed TestOrgIPACLUpdateAppliesToNextRequest once (3 subtests). **PASS_TO_FAIL after rerun: 0 (EMPTY).**
  - The remaining failures are environmental and the same kind at both trees: internal/mcp W5b/CallCounts and internal/mcp/vendors W4b/K2Hosted/Held need Redis; cmd/agentcc subprocess-gateway tests (Readiness, Shutdown, R7/R7i/OrgIPACL) fail with "gateway did not start" under load.
- **Django pytest** (Postgres/Redis/ClickHouse via `futureagi/docker-compose.test.yml`), files covering pin_listing or touched: `agentcc/tests/test_mcp_revisions.py`, `test_push_sync_policy_inventory.py`, `test_schema_mcp.py`, `test_connector_catalog_rest_verify.py`, `test_connector_catalog.py` (`django-base.txt`, `django-tip.txt`):
  - BASE: 337 pass, 1 fail in 43 min (the run had to build the test database). The failure is `test_schema_mcp.py::TestMigrationChain::test_index_migration_runs_concurrently_outside_a_transaction` (`AttributeError: 'SeparateDatabaseAndState' object has no attribute 'index'`), a migration-chain check unrelated to this change; no futureagi product file changes on this branch.
  - tip: 338 pass, 1 fail in 31 min. The one failure is the same migration-chain id as at BASE. New at tip: `test_connector_catalog_rest_verify.py::TestAPairOfPartsIsChecked::test_runtime_add_pins_each_probe_revision`, PASS. Missing at tip: 0. **PASS_TO_FAIL by id: 0 (EMPTY).**
- **vitest**, every test file under `frontend/src/sections/gateway/connectors`, one file per run, 300 s each (`vitest-base.ids`, `vitest-tip.ids`): BASE 71 files, 751 pass / 0 fail; tip 72 files, 753 pass / 0 fail. P2F by id: 0 (EMPTY). New at tip: the 2 ConnectForm.fix5 tests.
- **gitleaks** 8.30.1 `git --log-opts=4ac93aa9..HEAD`: no leaks found (`gitleaks-pre-result.txt`, the 4 product commits; the final scan including this proof commit is in the task result).

## Independent pinning review (verifier)

One reviewer (workflow model) wrote its own negative tests (`verifier-tests.go.txt`) through the real add/probe/pin path and ran them at `931e8797` (`verifier-at-tip.txt`) and at BASE (`verifier-at-base.txt`). (A first verifier run failed on an API content flag before doing anything; it was re-run.)

At the fix (ids, expected → got):

- V1 description changed: HELD → HELD. V2-type, V2-required: HELD → HELD. V3-readOnly, V3-destructive: HELD → HELD. V4 title (and annotations.title): HELD → HELD. V6 new tool: HELD → HELD. V10 runtime serves a changed definition live: HELD → HELD. A1-outputType: HELD → HELD. A2-liveNew: HELD → HELD.
- **K4** V5-input, V5-output (change confined to stripped `x-` keywords): LISTED → LISTED (expected: the served form does not change). At BASE both were HELD (the bug).
- V7-strict (second server, same tool name, `auto_baseline=false`): HELD → HELD.
- V8-baseline, V8-topLevelX, V8-meta: LISTED → LISTED (remote, revision as at BASE); V8-schemaX, V8-annotationTitle: HELD → HELD.
- V9-exactEgress, V9-exactK2, V9-exactEgressWithK2: LISTED → LISTED (at BASE: HELD, the bug). V9-host, -port, -path, -https, -trailingSlash, -query, -fragment, -escapedPath, -otherProvider, -otherMajor, -missingRef, -unconfiguredK2, -k2TrailingSlash, -k2Query, -k2WrongMajor: HELD → HELD.
- **V7-default: expected HELD, got LISTED — at BASE and at the fix alike.** A second server the org adds with no pins, while `auto_baseline` is left at its default (`internal/tenant/config_mcp.go:558`), lists its tools, because a server with no pins is pinned at its first listing (`internal/mcp/pin/pin.go:89`). It never uses the first server's pin; with `auto_baseline=false` it is HELD. This is the existing baseline rule, not changed by and not a regression of this fix; reported, not changed (out of this task's scope).

Verdict: 36 of 37 as expected; the one difference is the pre-existing `auto_baseline` behaviour above. No changed, new or foreign tool became LISTED because of this fix.
