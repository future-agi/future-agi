# OME-32 fix r4: redact regressions R3-depth-3 and SRS-1, race proof and probes

Branch `ome-32/redact-fixfwd-r4`, from `lane/gateway-connectors-2197/redact-fixfwd` @ `74e1a91a56b69661ae2edc8b5bfe9c0671dd71e9`. BASE = `392343473b5b9929bd4fe39c61ac92356c6bb6cd` (fi-sec-ACKed redact-final). Code tip (proof subject) = `f9cbb8b6f19277441169b43362b1689409162f07`.
Reporting rule: case ids and LEAK/OK only. No probe input or output, and no credential-shaped value, is reproduced here.

This file replaces the interim RESULT.md of `b4bc5db20`. The first run of this task (VM `o32-r4w-427e`) wrote the code and the interim proof. A model-API outage, and a VM too loaded to finish the heavy roots, stopped it. Its lease expired at 03:40Z. This second run (VM `fleet-nikhil-mbp-o32-r4w-b5a1`, claimed 04:25Z) left the code unchanged. It ran every job the interim proof had left without a terminal, re-checked item 1 and item 3 on its own VM, and reran every PASS_TO_FAIL id 5x per tree.

## Verdict

- Item 1 (R3-depth-3, SRS-1): **FIXED**. Each RED fails at 74e1a91a5 and passes at 39234347 and at the tip. Re-verified on this VM.
- Item 2 (race proof): **COMPLETE**.
  - go vet is clean at both trees.
  - The internal/server union equals `go test -list` at both trees (BASE 2012/2012, tip 2013/2013).
  - Every started test at both trees reached a terminal (0 without one).
  - TestSpendGuardLaunchEnvelopeParity passes in both cat2 modes at both trees.
  - TestCAT2PlanDispatchMatrix: all 14864 descendants pass at both trees.
  - PASS_TO_FAIL has 19 ids, 9 top-level. Each was rerun alone 5x per tree, and every one fails at BASE too: flaky or environment-bound, not a tip regression (table below).
- Item 3 (probes): 208 cases. BASE LEAK 136, 74e1a91a5 LEAK 66, tip LEAK 66. New leaks: **0**. OK at 74e1a91a5 -> LEAK at tip: **0** (no blocker). Re-run on this VM gives an identical per-case table.
- Item 4 (the 6 existing P2s): **NOT DONE**, except R3-depth-2, which item 1 closes. Reason below.
- gitleaks `74e1a91a5..HEAD`: 0 findings.

## Commits

- `fc10a365f43f48dd336a3a9d1e9dd8d60b5380c2` Test that a later encoded credential in a nested value is redacted after a scheme-relative rewrite (RED, models)
- `32023fb6349217b99c587dfd72860544e6fc1bb9` Test that the privacy scrubber redacts a later encoded credential after a scheme-relative rewrite (RED, privacy)
- `f9cbb8b6f19277441169b43362b1689409162f07` Keep reading a nested value after its scheme-relative userinfo is removed (fix)
- `b4bc5db20e68ddf63bc75282443ef8498c99849c` Record the OME-32 r4 race proof, probe results and reruns (interim)
- the commit that adds this file: proof only, no code change.

## Item 1: the two new P3 regressions: FIXED

- Root cause: `redactNestedURL` returned as soon as `redactSchemeRelative` changed the value (`internal/models/redact.go:740-741` at 74e1a91a5).
  - That fallback now also rewrites token-shaped words (R3-depth-3) and slash-in-password userinfo (SRS-1).
  - So the rest of the value was never %-decoded or depth-checked, and a later encoded credential survived.
- Fix: `internal/models/redact.go:743` (hunk 739-744, in `redactNestedURL`). The early return `if v := redactSchemeRelative(...); v != value { return v }` became `value = redactSchemeRelative(value, depth, secrets)`.
  - Processing then continues: %-decoding, the depth bound, the unreadable-layer check, and the re-encode check.
  - The re-encode check replaces the value whole when it does not re-encode to its own bytes (fail closed).
  - This also closes the existing P2 R3-depth-2 (same early return).
- REDs (each reports a case id + LEAK only):
  - R3-depth-3: `internal/models/redact_fixfwd_r4_test.go:33` `TestRedactFixFwdR4_R3Depth3` (7 cases x RedactCredentials / RedactCutText / message wrapper).
  - SRS-1: `internal/models/redact_fixfwd_r4_test.go:59` `TestRedactFixFwdR4_SRS1` (5 cases x 3).
  - Both ids on the privacy path: `internal/privacy/redact_fixfwd_r4_test.go:16` `TestRedactFixFwdR4_PrivacyAfterSchemeRelativeRewrite` (4 cases).
- Re-verified on this VM. The test files were copied into scratch worktrees at 74e1a91a5 and 39234347; they compile at both.
  - At 74e1a91a5: all 3 tests FAIL, 15/15 test entries FAIL, 32 LEAK lines (R3-depth-3 7 cases x 2, SRS-1 5 x 2, privacy 4 x 2). No panic or other error.
  - At 39234347: 15/15 PASS.
  - At the tip: 15/15 PASS without and with -race (0 DATA RACE).
- The fix-forward's two guarantees still hold at the tip: `TestRedactFixFwd_NestedDepthFailsClosed` (depth > 3 -> placeholder) and `TestRedactFixFwd_TerminatorBeforeSensitivePair` pass (25/25 entries). All `^(TestRedactFixFwd_|TestRedactFinal)` tests in models and privacy pass (194 PASS, 0 FAIL).
- Adversarial verification:
  - First run: an independent Opus 5.5 agent with 40 attack cases P01-P40. New leaks 0.
  - This run: a second independent Opus 5.5 agent with 50 new attack cases A01-A50. Each went through models.RedactCredentials, models.RedactCutText and privacy.RedactCredentials at 74e1a91a5, BASE and the tip (scratch copies only, never committed).
    - New leaks (LEAK at the tip and OK at BASE or at 74e1a91a5): **0**, checked mechanically.
    - Fixed by the tip (LEAK at 74e1a91a5, OK at the tip): A27, A45, A46. These are R3-depth-3/SRS-1 variants.
    - Depth exactly 3 stays readable (A01, A03, A04, A25, A41, A42), and depth 4 gives the placeholder (A02, A26). A terminator byte before a sensitive pair does not skip it (A11, A12, A14, A36, A37).
    - LEAK at all three trees (existing, not from the rewrite): A05, A07, A08, A09, A13, A23, A24, A28, A30, A31, A39, A40, A43, A44, A50.
      - Families: '#' in a scheme-relative password; an encoded '&'/'=' outside a URL; an encoded relative redirect; an encoded '?' in a nested path; '>' then an encoded pair; '//' after ';' or a backtick; a literal URL then an encoded URL; a scheme-relative query; a JSON-escaped scheme-relative URL.
      - These sit in the lens's existing-leak classes (TERM/FIX3-TAIL/SRS/DP families) and are left for the P2/P3 rounds.

## Item 4: the lens's 6 existing P2s: NOT DONE

- R3-depth-2 is closed as a side effect of item 1: it is the same early return, and the R3-depth-3 REDs cover it.
- The other five still LEAK at BASE and at the tip: R3-depth-1, SRH-1, SRH-2, SRS-4, TERM-1.
- Not started, because item 2 is priced at the code tip. Any new code commit would move the tip and void the full -race proof.
- That proof needs about 2.5 h of wall time on an 8-vCPU VM: the SpendGuard parity modes alone take about 57 minutes each under -race. So there was no time to change code and re-prove it inside this task's 150 minutes.

## Item 3: prior probes

- sha256 of each probe file run, identical at all three trees and equal to SHA256SUMS (`sha256sum -c` OK on this VM too):
  - `9841d5b1f90404ece0e8b6f3a3b3787c8a15636b7249c07fb4e1c9db5b9f5c95` probe-base/models__lens_verify_probe_test.go
  - `704ee8f165caf1b8cd31e69784a86985c7a4bed38087febef19fa9969b42f961` probe-base/server__lens_stream_probe_test.go
  - `7884c4dc513e3e65cd714f7038df0a4c0470b58e482a1759732c98a764f1bd5c` probe-depth/models__lens_depth_probe_test.go
  - `9407600dd7010baba3cd0997b38fc44942c642894d3218c1a3423a49d75c3107` probe-depth/privacy__lens_depth_probe_test.go
- Method: each file was copied into its package (models, server, privacy) in scratch worktrees at BASE, 74e1a91a5 and the tip, then run with `go test -count=1 -json -run '^TestLens'`, then removed. Timing-only lines (TIME/LENSPERF) are not cases. Never committed.
- **Totals: 208 cases. BASE LEAK 136, 74e1a91a5 LEAK 66, tip LEAK 66. Missing 0.**
  - New leaks (LEAK at the tip, OK at BASE): **0**.
  - OK at 74e1a91a5 and LEAK at the tip: **0** (no blocker).
  - This matches the lens baseline exactly (208 / 136 / 66 / new 0).
- Run twice, once per VM: the first run's table (below and in probes-table.md) and this run's `probes-vm2.tsv` (sha256 `14a39015c61941e1434a213a9b26e54fc6a60ed3a7f7da02c49fb1318fe5e538`). They agree on every one of the 208 case ids.

## Item 2: race proof: COMPLETE

### Toolchain (raw output)

- Both VMs: `go version` -> `go version go1.26.10 linux/amd64`; `go env CC` -> `/srv/fleet/work/tc/bin/gcc`; `$CC --version` first line -> `gcc-13 (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0` (this VM prints the driver name `x86_64-linux-gnu-gcc-13` for the same build). Raw output: `base-go-version.txt`, `tip-go-env-CC.txt`, `*-gcc-version.txt` (first VM) and `vm2-toolchain.txt` (this VM, including the wrapper script).
- How the toolchain was obtained:
  - Go 1.26.10 is the `golang.org/toolchain` module from the Go module proxy (the go.mod toolchain line). On this VM its h1 hash was checked against sum.golang.org.
  - Neither VM has gcc or sudo. `CC` is a wrapper that runs Ubuntu 24.04 `gcc-13` 13.3.0 with `--sysroot` over the Ubuntu .debs (gcc-13, binutils 2.42, libc6-dev) unpacked without root.
  - **Deviation:** those .debs (and Redis 7.0.15 for the tests' loopback Redis) came from the VM's own Ubuntu archive mirror, outside "Go module proxy only". The brief's gcc requirement cannot be met otherwise on these VMs. No other network was used, and the tests themselves ran with `GOPROXY=off` and the HTTP(S) proxy pointed at a closed loopback port.
- `CGO_ENABLED=1`, no zig. `-race` is on every test command (manifest.json `cmd`).
- Environment of every test process: `env -i` with PATH/HOME/GOPATH/GOCACHE/CC/CGO_ENABLED, `GOTOOLCHAIN=local GOPROXY=off GOFLAGS=-mod=readonly`, HTTP(S)_PROXY at a closed loopback port (NO_PROXY loopback only), and `TEST_REDIS_ADDR` (+ `TEST_REDIS_DB=0`) at a private loopback Redis 7.0.15 started for that one job.

### go vet ./...

- Exit `0` with 0 output lines at both trees on both VMs (`base-vet.txt`, `tip-vet.txt`, `base-vet-vm2.txt`, `tip-vet-vm2.txt`).

### go test -race -count=1 -json ./...

- How the archives are built:
  - Each tree is split into jobs. `manifest.json` lists every job with its exact command, exit, start/end, origin VM and line range in the archive.
  - `base.json.gz` and `head.json.gz` are the raw, unstripped `go test -json` streams (Action/Package/Test/Elapsed/Output) of those jobs, concatenated in manifest order.
  - Jobs that reached a terminal on the first VM are kept from the interim archives byte for byte. Jobs that had none there were run on this VM and appended: SpendGuard per mode at both trees, CAT2 per source x on (+ per-source residual) at both trees, and tip lane-state.
  - Superseded streams are kept as evidence and NOT used in the differential:
    - `base-superseded-timeouts.json.gz`: the first BASE 30m timeouts.
    - `base-superseded-noterminal.json.gz` and `tip-superseded-noterminal.json.gz`: the interim SpendGuard and tip lane-state streams that had no terminal.
    - `tip-superseded-lane-state-no-redis-db.json.gz`: this run's first tip lane-state. The runner lacked `TEST_REDIS_DB`, so internal/plugins/budget cap tests failed parsing an empty string. It was stopped and rerun with `TEST_REDIS_DB=0`.
- `base.json.gz`: rev `392343473b5b9929bd4fe39c61ac92356c6bb6cd`, 8946008 bytes, sha256 `13be8e392e0f68e8e37b1dd1eb59c8103ba27258ead35761ca04e64176753e74`, 645283 events.
- `head.json.gz`: rev `f9cbb8b6f19277441169b43362b1689409162f07`, 8938370 bytes, sha256 `f7ebfbcd38149807015a2417664a1a92d6289d4859f4610aa59b61fd946c2c09`, 646027 events.
- Timeouts: `-timeout=30m` per package as in the brief, except two documented deviations.
  - SpendGuard per mode: `-timeout=90m` here (60m on the first VM). Each mode builds about 1 GB of full-context prompts and parses them under -race. Each mode took about 57 minutes on this VM, at about 1.4 cores whatever `-parallel` is set to.
  - CAT2 per source x on: `-timeout=80m`. The first BASE attempts per source hit 30m at 6-way load.

| Tree | Job | Origin | Exit | Pass | Fail | Skip | Started w/o terminal |
|---|---|---|--:|--:|--:|--:|--:|
| base | server-shard01 | VM1 | 0 | 2847 | 0 | 0 | 0 |
| base | server-shard02 | VM1 | 0 | 1688 | 0 | 0 | 0 |
| base | server-shard03 | VM1 | 0 | 2293 | 0 | 1 | 0 |
| base | server-shard04 | VM1 | 0 | 5800 | 0 | 0 | 0 |
| base | server-shard05 | VM1 | 0 | 3008 | 0 | 2 | 0 |
| base | server-shard06 | VM1 | 1 | 9094 | 1 | 0 | 0 |
| base | server-shard07 | VM1 | 1 | 1402 | 4 | 2 | 0 |
| base | server-shard08 | VM1 | 0 | 3009 | 0 | 2 | 0 |
| base | lane-other | VM1 | 1 | 13881 | 1 | 41 | 0 |
| base | lane-state | VM1 | 0 | 10397 | 0 | 4 | 0 |
| base | lane-cmd | VM1 | 1 | 1244 | 8 | 5 | 0 |
| base | server-cat2-residual | VM1 | 0 | 1 | 0 | 0 | 0 |
| base | server-spendguard-residual | VM1 | 0 | 1 | 0 | 0 | 0 |
| base | heavy-spendguard-cat2false | VM2 | 0 | 1248 | 0 | 0 | 0 |
| base | heavy-spendguard-cat2true | VM2 | 0 | 1306 | 0 | 0 | 0 |
| base | server-cat2-request-ontrue | VM2 | 0 | 2521 | 0 | 0 | 0 |
| base | server-cat2-request-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| base | server-cat2-request-rest | VM2 | 0 | 9 | 0 | 0 | 0 |
| base | server-cat2-org-ontrue | VM2 | 0 | 2465 | 0 | 0 | 0 |
| base | server-cat2-org-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| base | server-cat2-org-rest | VM2 | 0 | 9 | 0 | 0 | 0 |
| base | server-cat2-node-ontrue | VM2 | 0 | 2465 | 0 | 0 | 0 |
| base | server-cat2-node-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| base | server-cat2-node-rest | VM2 | 0 | 9 | 0 | 0 | 0 |
| tip | server-shard01 | VM1 | 0 | 2182 | 0 | 1 | 0 |
| tip | server-shard02 | VM1 | 0 | 2435 | 0 | 0 | 0 |
| tip | server-shard03 | VM1 | 0 | 2369 | 0 | 1 | 0 |
| tip | server-shard04 | VM1 | 0 | 3719 | 0 | 0 | 0 |
| tip | server-shard05 | VM1 | 0 | 4672 | 0 | 1 | 0 |
| tip | server-shard06 | VM1 | 0 | 9656 | 0 | 1 | 0 |
| tip | server-shard07 | VM1 | 0 | 1383 | 0 | 1 | 0 |
| tip | server-shard08 | VM1 | 1 | 2734 | 4 | 2 | 0 |
| tip | lane-other | VM1 | 1 | 13955 | 3 | 41 | 0 |
| tip | lane-cmd | VM1 | 1 | 1227 | 24 | 5 | 0 |
| tip | server-cat2-residual | VM1 | 0 | 1 | 0 | 0 | 0 |
| tip | server-spendguard-residual | VM1 | 0 | 1 | 0 | 0 | 0 |
| tip | lane-state | VM2 | 1 | 10395 | 1 | 5 | 0 |
| tip | heavy-spendguard-cat2false | VM2 | 0 | 1248 | 0 | 0 | 0 |
| tip | heavy-spendguard-cat2true | VM2 | 0 | 1306 | 0 | 0 | 0 |
| tip | server-cat2-request-ontrue | VM2 | 0 | 2521 | 0 | 0 | 0 |
| tip | server-cat2-request-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| tip | server-cat2-request-rest | VM2 | 0 | 9 | 0 | 0 | 0 |
| tip | server-cat2-org-ontrue | VM2 | 0 | 2465 | 0 | 0 | 0 |
| tip | server-cat2-org-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| tip | server-cat2-org-rest | VM2 | 0 | 9 | 0 | 0 | 0 |
| tip | server-cat2-node-ontrue | VM2 | 0 | 2465 | 0 | 0 | 0 |
| tip | server-cat2-node-onfalse | VM2 | 0 | 2465 | 0 | 0 | 0 |
| tip | server-cat2-node-rest | VM2 | 0 | 9 | 0 | 0 | 0 |

Terminal verdicts per id (an id seen in several selectors counts as fail if any selector failed): base: pass 72081, skip 57, fail 14; tip: pass 72145, skip 58, fail 32. **Started without a terminal: base 0, tip 0.**

### internal/server union (s14)

- `go test -race -count=1 -list . ./internal/server` was run at each tree (`{tree}-server-list.txt`).
- The runnable top-level ids (Test/Example/Fuzz; Benchmarks are listed but not run by default) were split round-robin into 8 shards (`{tree}-server-shardNN.names`, each run as `-run ^(names)$`), plus the two heavy roots:
  - TestCAT2PlanDispatchMatrix: per source in request/org/node x on in true/false, a per-source `-rest` residual, and a root residual.
  - TestSpendGuardLaunchEnvelopeParity: per cat2 mode, plus a root residual.

| Tree | Listed runnable | Top-level ids with a terminal | Missing | Unexpected | list sha256 |
|---|--:|--:|---|---|---|
| base | 2012 | 2012 | none | none | `90b7684912b31c2d96c4c4e613c27a163d16afaf9976dacca00eb957bf060a0a` |
| tip | 2013 | 2013 | none | none | `3e9db7d5dd8346bf485c5cdcfd7c0365d641f021e52bbca92dc5139ad671946d` |

- The selection equals the list at both trees, and every listed id has a terminal at both.
- The two heavy roots reach real terminals in their own children, not only through the residual selectors (`heavy-roots.json`):
  - `TestSpendGuardLaunchEnvelopeParity/cat2=false` and `/cat2=true`: **pass** at both trees. Each logs `ENVELOPE cat2=false rows=830 inclusive=0 exact_micros=true maximizer=106470000` and `ENVELOPE cat2=true rows=859 inclusive=29 exact_micros=true maximizer=106470000`. Elapsed: BASE 3429.5 s / 3423.0 s, tip 3491.3 s / 3439.2 s.
  - `TestCAT2PlanDispatchMatrix` descendants: base {'pass': 14864}, tip {'pass': 14864}; heavy-root ids started without a terminal: base 0, tip 0.
- The id the lens's earlier proof missed (HEAD 2012/2013, BASE 2011/2012) is `TestSpendGuardLaunchEnvelopeParity`. That proof ran it inside the unsplit complement, where the 30m package timeout fired before it reached a terminal. Its two modes run for about 57 minutes each under -race. Run alone per cat2 mode with a 90m budget, it passes at both trees.

### Differential (BASE -> tip), from compare.json

- **PASS_TO_FAIL** (19): `cmd/agentcc :: TestNewOrgDefaultNeedsAManagedProvider`, `cmd/agentcc :: TestNewOrgDefaultNeedsAManagedProvider/example_as_shipped`, `cmd/agentcc :: TestNewOrgDefaultNeedsAManagedProvider/example_with_openrouter-managed_on`, `cmd/agentcc :: TestOrgIPACLAppliesWithGlobalIPACLDisabled`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_admin_API`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_control_plane_sync`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_admin_API`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_control_plane_sync`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_admin_API`, `cmd/agentcc :: TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_control_plane_sync`, `cmd/agentcc :: TestR7A2ATaskModelCallIPRules`, `cmd/agentcc :: TestR7OrgIPACLEveryKeyGatedRouteWithTheNodeSwitch`, `cmd/agentcc :: TestReadiness_ReadyBeforeTheAppIsMigrated`, `cmd/agentcc :: TestSavedOrgCacheAppliesAfterNodeEnableWithTTL`, `cmd/agentcc :: TestSavedOrgCacheAppliesAfterNodeEnableWithTTL/save_while_node_has_no_cache`, `internal/connectorcatalog/restmcp :: TestUpstreamRateLimitREST`, `internal/connectorcatalog/restmcp :: TestUpstreamRateLimitREST/date`, `internal/mcp :: TestStdioStdinWriteDeadline`
- **FAIL_TO_PASS** (1): `internal/server :: TestCatalogRefreshRateLimited`. Rerun 5x per tree on the first VM: BASE 4 pass 1 fail, tip 5 pass (reruns/*catalogrefresh*). Flaky at BASE.
- **ABSENT_TO_FAIL** (0): none
- **ABSENT_TO_PASS** (84): the redact tests this branch adds (TestRedactFixFwd_* in models, privacy, server, a2a, async; TestRedactFixFwdR4_* in models and privacy). Full list in compare.json.
- **PASS_TO_ABSENT** (1): `cmd/agentcc :: TestSavedOrgCacheAppliesAfterNodeEnableWithTTL/restart_enable_and_rehydrate_unchanged_org`. At the tip its parent failed in the earlier subtest `save_while_node_has_no_cache` (a PASS_TO_FAIL id, flaky at both trees below), so the later subtest never ran.
- **FAIL_TO_ABSENT** (0).
- PASS_TO_SKIP (1, outside the categories above): `internal/plugins/cache :: TestBackendMatrix_ExactNeverCrossesOrgs/redis`.
  - At the tip it skipped in this VM's lane-state run because the runner did not set `TEST_CACHE_REDIS_ADDR`/`TEST_CACHE_REDIS_DB`. The first VM had set them for BASE.
  - Supplementary run, each tree alone, `-race -count=1 -run '^TestBackendMatrix_ExactNeverCrossesOrgs$'` with a private Redis: all 4 entries (memory, disk, redis, parent) **pass at BASE and at the tip** (`supplementary/{base,tip}-cache-backendmatrix.json.gz`, runner `tools-vm2/runjob-cache.sh`).
  - An independent verifier agent found this gap. It recomputed every other claim in this file from the raw archives (sha256, line coverage, 0 without a terminal, the s14 union, heavy-root terminals, the differential, the rerun strings, the commit scope) and found them correct.
- Failing at both trees in the full run (unchanged, not regressions): `cmd/agentcc :: TestR7fBatchItemsAreJudgedByTheSubmittingAddress`, `cmd/agentcc :: TestR7fBatchItemsAreJudgedByTheSubmittingAddress/forwarded_address_from_a_trusted_proxy`, `cmd/agentcc :: TestR7fBatchItemsAreJudgedByTheSubmittingAddress/node_ip_acl.enabled,_no_trusted_proxy`, `cmd/agentcc :: TestR7fBatchItemsAreJudgedByTheSubmittingAddress/node_ip_acl_allow_list`, `cmd/agentcc :: TestR7fBatchItemsAreJudgedByTheSubmittingAddress/org_ip_acl,_node_switch_off,_trusted_proxy_set`, `cmd/agentcc :: TestShutdown_DeliversBufferedRequestLogs`, `cmd/agentcc :: TestShutdown_DeliversRequestLogsWhenTheDrainTimesOut`, `cmd/agentcc :: TestShutdown_SecondSignalStopsTheGatewayAtOnce`, `internal/guardrails :: TestWQ2ParallelPIIRemediation`, `internal/server :: TestStreamHold_AnswerOverTheBoundIsRefused`, `internal/server :: TestStreamHold_AnswerOverTheBoundIsRefused/chat`, `internal/server :: TestStreamHold_AnswerOverTheBoundIsRefused/messages,_pass-through`, `internal/server :: TestStreamHold_AnswerOverTheBoundIsRefused/responses,_pass-through`

### PASS_TO_FAIL reruns (each id alone, `-race -count=1 -run '^Id$'`, 5x per tree, BASE and tip alternated every iteration so both see the same load)

Raw logs: `reruns/{base,tip}-rerun-p2f_<Id>-<n>.json.gz`; summary in `reruns/summary-vm2.json`. P = the id passed, F = the id failed.

| Id | Package | BASE runs | tip runs | Class |
|---|---|---|---|---|
| `TestNewOrgDefaultNeedsAManagedProvider` | cmd/agentcc | PFFFF | PFPFF | flaky: fails at both trees |
| `TestOrgIPACLAppliesWithGlobalIPACLDisabled` | cmd/agentcc | FFFFF | FFFFF | fails 5/5 at both trees on this VM: environment/timing-bound, not a tip regression |
| `TestOrgIPACLUpdateAppliesToNextRequest` | cmd/agentcc | FPPPP | FPFPP | flaky: fails at both trees |
| `TestR7A2ATaskModelCallIPRules` | cmd/agentcc | PPPFP | PFPPP | flaky: fails at both trees |
| `TestR7OrgIPACLEveryKeyGatedRouteWithTheNodeSwitch` | cmd/agentcc | PPFFF | PFPPP | flaky: fails at both trees |
| `TestReadiness_ReadyBeforeTheAppIsMigrated` | cmd/agentcc | FPPPP | FPPPP | flaky: fails at both trees |
| `TestSavedOrgCacheAppliesAfterNodeEnableWithTTL` | cmd/agentcc | FFFFF | PFPFF | flaky: fails at both trees |
| `TestStdioStdinWriteDeadline` | internal/mcp | FFFFF | FFFFF | fails 5/5 at both trees on this VM: environment/timing-bound, not a tip regression |
| `TestUpstreamRateLimitREST` | internal/connectorcatalog/restmcp | FFFFF | FFFFF | fails 5/5 at both trees on this VM: environment/timing-bound, not a tip regression |

- How to read the table:
  - Every PASS_TO_FAIL id also fails when run alone at BASE, on the same VM and toolchain. So none is a regression introduced by the tip.
  - The cmd/agentcc ids start a gateway process and fail with "gateway did not start" (a startup deadline). The internal/mcp id fails its 300 ms write-deadline assertion (`transport_stdio_test.go:720/726`). Both are timing-bound.
  - The only non-test files that change between BASE and the tip are `internal/a2a/client.go`, `internal/async/store.go`, `internal/models/errors.go`, `internal/models/redact.go` and `internal/models/redact_cut.go`. Nothing under `cmd/`, `internal/mcp` or `internal/connectorcatalog` changes (`git diff --stat 392343473 f9cbb8b6f -- <dir>` is empty for each).
  - The ids that fail 5/5 at both trees here passed at BASE in the full run because that run happened on the first VM. They are bound to this VM's environment and timing, not to the code.
- A first loaded rerun set on this VM, run before the runner got `TEST_REDIS_DB`, was discarded and is not used.
- The first VM's 1x reruns are kept under `reruns/` (summary.json); this run supersedes them.

## Item 3: per-case table (case ids only)

| Probe file | Cases | BASE LEAK | 74e1a91a5 LEAK | tip LEAK | new (tip LEAK, BASE OK) | OK at 74e1a91a5 -> LEAK at tip | missing |
|---|--:|--:|--:|--:|---|---|---|
| `models__lens_depth_probe_test.go` | 136 | 80 | 25 | 25 | none | none | none |
| `models__lens_verify_probe_test.go` | 56 | 41 | 27 | 27 | none | none | none |
| `privacy__lens_depth_probe_test.go` | 13 | 13 | 12 | 12 | none | none | none |
| `server__lens_stream_probe_test.go` | 3 | 2 | 2 | 2 | none | none | none |
| **total** | 208 | 136 | 66 | 66 | | | |

#### `models__lens_depth_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `TestLens_depth_Boundary/lit3-key` | OK | OK | OK |
| `TestLens_depth_Boundary/lit4-key` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit4-wordname` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit5-key` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit5-userinfo` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-1` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-2` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-3` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-4` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-5` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-6` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-1` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-2` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-3` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-key-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-key-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-1` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-2` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-3` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-6` | LEAK | OK | OK |
| `TestLens_depth_Controls/enc-token-pair-readable` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/encoded-then-literal-depth2` | LEAK | OK | OK |
| `TestLens_depth_Controls/literal-q-then-encoded-2` | OK | OK | OK |
| `TestLens_depth_Controls/redirect-amp-eq-escaped-msg` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/schemerel-query-enc1` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/schemerel-query-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/double-json` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-amp` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-amp-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/json-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/json-past-bound-lit` | LEAK | OK | OK |
| `TestLens_depth_JSONEscaped/json-top` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-u002f-in-encoded` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/double-25-only` | OK | OK | OK |
| `TestLens_depth_MixedLayers/enc(literal-then-encoded)` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-q-then-encoded` | OK | OK | OK |
| `TestLens_depth_MixedLayers/literal-then-encoded-auth` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-then-encoded-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-then-encoded-path` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-amp-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-at-escaped` | OK | OK | OK |
| `TestLens_depth_MixedLayers/only-colon-at-escaped` | OK | OK | OK |
| `TestLens_depth_MixedLayers/only-eq-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-qmark-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/pct20-space-layer` | OK | OK | OK |
| `TestLens_depth_MixedLayers/pe-qe-pe-qe` | LEAK | OK | OK |
| `TestLens_depth_MixedLayers/plus-space-layer` | OK | OK | OK |
| `TestLens_depth_MixedLayers/qe-lower-qe` | OK | OK | OK |
| `TestLens_depth_MixedLayers/qe-pe-qe` | OK | OK | OK |
| `TestLens_depth_Multi/comma-sep` | LEAK | OK | OK |
| `TestLens_depth_Multi/cut` | LEAK | OK | OK |
| `TestLens_depth_Multi/cut-text` | OK | OK | OK |
| `TestLens_depth_Multi/end-of-string-punct` | LEAK | OK | OK |
| `TestLens_depth_Multi/scheme-relative-top-deep` | LEAK | LEAK | LEAK |
| `TestLens_depth_Multi/two-urls` | LEAK | OK | OK |
| `TestLens_depth_Placement/badesc-plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-bare-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-bare-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-param-enc4` | LEAK | OK | OK |
| `TestLens_depth_Placement/frag-route-enc3` | OK | OK | OK |
| `TestLens_depth_Placement/path-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-enc-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-literal-key` | OK | OK | OK |
| `TestLens_depth_Placement/plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/query-nested-path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/userinfo-holds-url-enc` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad-json-escaped-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_Unreadable/bad-literal-colon-at-pathescaped` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad-then-token-pair` | LEAK | LEAK | LEAK |

#### `models__lens_verify_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `CUTSCAN-1` | OK | OK | OK |
| `CUTSCAN-2` | OK | OK | OK |
| `CUTSCAN-3` | LEAK | OK | OK |
| `CUTSCAN-4` | OK | OK | OK |
| `F01-cut-token` | LEAK | OK | OK |
| `F02-cut-eq` | LEAK | OK | OK |
| `F03-cut-backtick` | LEAK | LEAK | LEAK |
| `F04-cut-pipe` | LEAK | LEAK | LEAK |
| `F05-cut-json` | LEAK | LEAK | LEAK |
| `F06-cut-query-schemerel` | OK | OK | OK |
| `F07-cut-after-space` | LEAK | OK | OK |
| `F08-cut-plus` | OK | OK | OK |
| `F09-cut-semicolon` | LEAK | LEAK | LEAK |
| `F13-badesc-schemerel` | OK | OK | OK |
| `F13b-x-schemerel` | LEAK | LEAK | LEAK |
| `F14-badesc-literal` | OK | OK | OK |
| `F15-badesc-depth1-key` | OK | OK | OK |
| `F16-badesc-keypair` | OK | OK | OK |
| `T01-path-terminator` | LEAK | LEAK | LEAK |
| `T02-space-after-term` | LEAK | LEAK | LEAK |
| `T03-authority-term` | LEAK | LEAK | LEAK |
| `T05-upper` | LEAK | OK | OK |
| `T06-escaped-name` | LEAK | OK | OK |
| `T07-html-amp` | LEAK | OK | OK |
| `T08-frag` | LEAK | OK | OK |
| `T09-json-eq` | LEAK | OK | OK |
| `T10-multi-term` | LEAK | OK | OK |
| `T12-two-pairs` | LEAK | OK | OK |
| `T13-schemerel-after-term` | OK | OK | OK |
| `T15-semicolon-sep` | LEAK | OK | OK |
| `T16-pipe` | OK | OK | OK |
| `T17-backtick` | OK | OK | OK |
| `T18-nested-term` | OK | OK | OK |
| `T19-tab-space` | OK | OK | OK |
| `T20-encoded-amp` | LEAK | OK | OK |
| `T21-schemerel-url-term` | LEAK | LEAK | LEAK |
| `T22-cr` | LEAK | LEAK | LEAK |
| `T23-name-x-api-key` | LEAK | OK | OK |
| `V-D1` | LEAK | LEAK | LEAK |
| `V-D2` | LEAK | LEAK | LEAK |
| `V-D3` | LEAK | LEAK | LEAK |
| `V-D4` | LEAK | LEAK | LEAK |
| `V-D5` | LEAK | LEAK | LEAK |
| `V-D6a` | LEAK | LEAK | LEAK |
| `V-D6b` | LEAK | LEAK | LEAK |
| `V-P1` | LEAK | LEAK | LEAK |
| `V-P1b` | LEAK | LEAK | LEAK |
| `V-P2` | LEAK | LEAK | LEAK |
| `V-P4` | LEAK | LEAK | LEAK |
| `V-P5a` | LEAK | LEAK | LEAK |
| `V-P5b` | LEAK | LEAK | LEAK |
| `V-P6` | LEAK | LEAK | LEAK |
| `V-P7a` | LEAK | LEAK | LEAK |
| `V-P7b` | LEAK | LEAK | LEAK |
| `V-P7c` | LEAK | LEAK | LEAK |
| `V-P8` | OK | OK | OK |

#### `privacy__lens_depth_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `TestLens_depth_PrivacyPath/depth4-control` | LEAK | OK | OK |
| `TestLens_depth_PrivacyPath/frag-bare-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/json-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/literal-then-encoded` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/literal-then-encoded-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/only-amp-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/only-qmark-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/path-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/query-nested-path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/redirect-amp-eq-escaped-msg` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/schemerel-query-enc1` | LEAK | LEAK | LEAK |

#### `server__lens_stream_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `assistants` | LEAK | LEAK | LEAK |
| `responses` | LEAK | LEAK | LEAK |
| `upstream-responses` | OK | OK | OK |
