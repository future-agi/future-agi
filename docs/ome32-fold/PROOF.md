# OME-32 fold onto F10: proof

Arms: BASE = F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`. TIP = code tip `b1b9a752f7f503654bacfed6160b73ba1da6007d` (fold plus the RED test and fix). The commit that adds this file changes only docs; its `agentcc-gateway` tree is the same as b1b9a752's.
Toolchain: `golang:1.26.10` in docker, plus `redis-server` 8.0.2 from Debian in the image `o32-go-redis`. GOTOOLCHAIN=local, `-count=1`, no privileged container.
Harness (r4-style, `proof.sh` + `plan.py`): one `redis-server` per job (TEST_REDIS_ADDR, TEST_REDIS_DB=0, TEST_CACHE_REDIS_ADDR).
- `internal/server` runs as 8 round-robin shards of top-level tests, plus the heavy roots, which are split by subtest, plus residual selectors.
- Packages are in three lanes: `lane-state` (mcp, redisstate, plugins, video; `-p=1`), `lane-cmd` and `lane-other`.
- Each arm ran with 4 job slots and both arms ran at the same time on one 8-CPU VM.

## Verdict (read this first)

- **Fold:**
  - Patches 0001-0020 were skipped because they are already in F10 (19 have identical patch-ids; 0014 is the same change modulo FINAL's `IsSensitiveQueryParam` block).
  - Patches 0021-0066 were applied (46 commits) with no manual conflicts.
  - `redact.go` keeps both sides.
  - See `RESOLUTIONS.md`.
- **Post-fold fix:** OME-32's query-tail recovery leaked the start of a scheme-relative password that F10 redacts.
  - RED test 25a2d438 and fix b1b9a752 are on top of the fold.
  - Probe matrix of 1890 cases: 0 leaks where F10 is clean (the unfixed fold had 306).
  - **This fix was not part of OME-32's fi-sec fold condition (b06db3da) and has not been reviewed by fi-sec.**
- **gofmt:**
  - All 33 Go files the fold changes are clean.
  - The same 30 pre-existing files are unformatted at both arms.
- **go vet ./...:** exit 0 at both arms, in both the race and the default harness containers.
- **gitleaks** 8.30.1, config-free (bare clone, so no `.gitleaks.toml` or `.gitleaksignore`; also run with `--ignore-gitleaks-allow`) over `5b5eeb77..67115e63`: 47 commits, no leaks.
  - Rerun over the final range at release time: see the RESULT on the board.
- **go test -race:** `-race` was run with Redis on every job except the five heavy-root subtest jobs. The heavy roots (`TestCAT2PlanDispatchMatrix` source=request/org/node and `TestSpendGuardLaunchEnvelopeParity` cat2=false/true) were **stopped at about 50% under the 150-minute deadline** and are **INCOMPLETE**.
  - Partial heavy-root results: 6845 descendant ids reached a terminal at both arms, all pass, 0 fail, P2F 0.
  - Base: CAT2 node 2499 / org 2493 / request 2516, SpendGuard false 430 / true 428.
  - Tip: CAT2 node 2371 / org 2374 / request 2363, SpendGuard false 410 / true 405.
  - Raw data is kept under the scratch output `race-*-heavy-partial`.
- **Default go test:** run over the same jobs. The heavy roots were not run in the default arm (same deadline).
- **P2F:** not empty in the single suite runs. Every P2F id was rerun alone at both arms, and none is a fold regression (see "P2F classification").
- **Superseded run:** a first `-race` run without Redis was superseded. About 1000 Redis-backed tests failed at base, and serial `internal/server` hit the 40m package timeout.

## P2F classification (reruns alone at each arm)

| Run | Test | Suite base / tip | Alone, base | Alone, tip | Class |
|---|---|---|---|---|---|
| default | `internal/providers/video/byteplus` TestFetch_StreamCapDeadlineAndDownloadLimit (+ `/body_deadline`) | pass / fail | 2 FAIL of 25 | 1 FAIL of 25 | flaky at both arms (timing), package untouched by the fold |
| race | `internal/server` TestCatalogRefreshRateLimited | pass / fail | 5/5 PASS | 5/5 PASS | load flake (also flaky in the OME-32 r4 proof) |
| race | `cmd/agentcc` TestR7KeyAllowedIPsEveryPipelineRoute | pass / fail | 3/3 PASS | 3/3 PASS | load flake (the IP-ACL family is environment-bound or flaky in the OME-32 r4 proof) |
| race | `internal/server` TestStreamHold_AnswerOverTheBoundIsRefused (not P2F) | fail / fail | 5/5 FAIL | 5/5 FAIL | fails at both arms under -race |

**Tip race `lane-cmd` was stopped at the 17:15Z cutoff, before 9 cmd packages ran at the tip** (agentcc-mcpmock, agentcc-mockup, agentcc-otlpmock, credit-reconciler, ext, l3conformance, loadtest, mcpmock, mock). They show as NONE / DRIFT below and count as INCOMPLETE, not as passes. The `-race` totals at the tip are therefore partial for those packages. At base they all finished (pass or skip).


## Jobs

| arm | job | start | end | exit |
|---|---|---|---|---|
| race-base | lane-cmd | 16:44:00 | 17:14:59 | 1 |
| race-base | lane-other | 16:38:58 | 17:05:23 | 1 |
| race-base | lane-state | 16:30:41 | 17:05:50 | 1 |
| race-base | server-cat2-residual | 16:54:46 | 16:55:28 | 0 |
| race-base | server-shard01 | 16:30:41 | 16:34:48 | 0 |
| race-base | server-shard02 | 16:30:41 | 16:34:52 | 0 |
| race-base | server-shard03 | 16:30:41 | 16:35:41 | 0 |
| race-base | server-shard04 | 16:30:45 | 16:35:44 | 1 |
| race-base | server-shard05 | 16:34:49 | 16:43:58 | 0 |
| race-base | server-shard06 | 16:34:54 | 16:38:57 | 0 |
| race-base | server-shard07 | 16:35:42 | 16:54:45 | 0 |
| race-base | server-shard08 | 16:35:46 | 17:01:37 | 0 |
| race-base | server-spendguard-residual | 16:55:31 | 16:55:50 | 0 |
| race-tip | lane-cmd | 16:45:24 |  | NOT FINISHED (stopped at cutoff) |
| race-tip | lane-other | 16:38:13 | 17:05:32 | 1 |
| race-tip | lane-state | 16:30:41 | 17:06:31 | 1 |
| race-tip | server-cat2-residual | 16:53:22 | 16:53:56 | 0 |
| race-tip | server-shard01 | 16:30:41 | 16:34:11 | 1 |
| race-tip | server-shard02 | 16:30:41 | 16:33:51 | 0 |
| race-tip | server-shard03 | 16:30:41 | 16:35:22 | 0 |
| race-tip | server-shard04 | 16:30:45 | 16:33:46 | 0 |
| race-tip | server-shard05 | 16:33:49 | 16:45:22 | 1 |
| race-tip | server-shard06 | 16:33:53 | 16:38:12 | 0 |
| race-tip | server-shard07 | 16:34:13 | 16:53:21 | 0 |
| race-tip | server-shard08 | 16:35:24 | 17:02:41 | 0 |
| race-tip | server-spendguard-residual | 16:53:59 | 16:54:20 | 0 |
| default-base | lane-cmd | 16:48:51 | 16:57:03 | 1 |
| default-base | lane-other | 16:45:32 | 16:50:31 | 0 |
| default-base | lane-state | 16:39:28 | 17:05:59 | 1 |
| default-base | server-cat2-residual | 16:50:33 | 16:50:40 | 0 |
| default-base | server-shard01 | 16:39:28 | 16:40:40 | 0 |
| default-base | server-shard02 | 16:39:35 | 16:41:18 | 0 |
| default-base | server-shard03 | 16:40:41 | 16:41:39 | 0 |
| default-base | server-shard04 | 16:41:19 | 16:42:39 | 0 |
| default-base | server-shard05 | 16:41:42 | 16:43:16 | 0 |
| default-base | server-shard06 | 16:42:40 | 16:44:14 | 0 |
| default-base | server-shard07 | 16:43:18 | 16:45:29 | 0 |
| default-base | server-shard08 | 16:44:15 | 16:48:50 | 0 |
| default-base | server-spendguard-residual | 16:50:41 | 16:50:47 | 0 |
| default-tip | lane-cmd | 16:47:06 | 16:56:59 | 1 |
| default-tip | lane-other | 16:46:00 | 16:52:27 | 1 |
| default-tip | lane-state | 16:39:28 | 17:06:13 | 1 |
| default-tip | server-cat2-residual | 16:52:29 | 16:52:36 | 0 |
| default-tip | server-shard01 | 16:39:28 | 16:40:35 | 0 |
| default-tip | server-shard02 | 16:39:34 | 16:40:49 | 0 |
| default-tip | server-shard03 | 16:40:37 | 16:41:57 | 0 |
| default-tip | server-shard04 | 16:40:51 | 16:41:49 | 0 |
| default-tip | server-shard05 | 16:41:52 | 16:43:36 | 0 |
| default-tip | server-shard06 | 16:42:00 | 16:43:15 | 0 |
| default-tip | server-shard07 | 16:43:16 | 16:45:59 | 0 |
| default-tip | server-shard08 | 16:43:37 | 16:47:04 | 0 |
| default-tip | server-spendguard-residual | 16:52:37 | 16:52:42 | 0 |

## go test -race: per package (total/pass/fail/skip, top-level in parentheses)

| package | base result | base total/pass/fail/skip (top-level) | tip result | tip total/pass/fail/skip (top-level) | note |
|---|---|---|---|---|---|
| ./catalog | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./catalog/connectors | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./catalog/connectors/schema | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./catalog/servertools | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./catalog/tools | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./cmd/agentcc | fail | 931/893/33/5 (150) | fail | 931/896/30/5 (150) | pkg not pass |
| ./cmd/agentcc-capmock | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./cmd/agentcc-capmock/capmock | pass | 13/13/0/0 (13) | pass | 13/13/0/0 (13) |  |
| ./cmd/agentcc-cassette | pass | 46/46/0/0 (9) | pass | 46/46/0/0 (9) |  |
| ./cmd/agentcc-cassette/cassette | pass | 133/133/0/0 (33) | pass | 133/133/0/0 (33) |  |
| ./cmd/agentcc-cassette/record | pass | 12/12/0/0 (6) | pass | 12/12/0/0 (6) |  |
| ./cmd/agentcc-cassette/replay | pass | 8/8/0/0 (4) | pass | 8/8/0/0 (4) |  |
| ./cmd/agentcc-catalog | fail | 22/20/2/0 (22) | fail | 22/20/2/0 (22) | pkg not pass |
| ./cmd/agentcc-connectors | pass | 18/18/0/0 (11) | pass | 18/18/0/0 (11) |  |
| ./cmd/agentcc-mcpmock | pass | 8/8/0/0 (8) | NONE | 3/3/0/0 (3) | DRIFT>10% pkg not pass |
| ./cmd/agentcc-mcpmock/mcpmock | pass | 54/54/0/0 (45) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./cmd/agentcc-mockup | pass | 2/2/0/0 (2) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./cmd/agentcc-mockup/ext | pass | 11/11/0/0 (11) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./cmd/agentcc-mockup/mock | pass | 59/59/0/0 (43) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./cmd/agentcc-otlpmock | pass | 4/4/0/0 (4) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./cmd/credit-reconciler | skip | 0/0/0/0 (0) | NONE | 0/0/0/0 (0) | pkg not pass |
| ./cmd/loadtest | pass | 4/4/0/0 (4) | NONE | 0/0/0/0 (0) | DRIFT>10% pkg not pass |
| ./internal/a2a | pass | 87/87/0/0 (62) | pass | 88/88/0/0 (63) |  |
| ./internal/alerting | pass | 24/24/0/0 (19) | pass | 24/24/0/0 (19) |  |
| ./internal/anthropicfmt | pass | 84/84/0/0 (19) | pass | 84/84/0/0 (19) |  |
| ./internal/async | pass | 62/62/0/0 (34) | pass | 63/63/0/0 (35) |  |
| ./internal/audit | pass | 15/15/0/0 (15) | pass | 15/15/0/0 (15) |  |
| ./internal/auth | pass | 2619/2586/0/33 (132) | pass | 2619/2586/0/33 (132) |  |
| ./internal/batch | pass | 45/45/0/0 (31) | pass | 45/45/0/0 (31) |  |
| ./internal/billing | pass | 62/62/0/0 (30) | pass | 62/62/0/0 (30) |  |
| ./internal/billing/admission | pass | 7/7/0/0 (4) | pass | 7/7/0/0 (4) |  |
| ./internal/billing/dimensional | pass | 24/24/0/0 (12) | pass | 24/24/0/0 (12) |  |
| ./internal/billing/inclusive | pass | 117/117/0/0 (17) | pass | 117/117/0/0 (17) |  |
| ./internal/budget | pass | 39/39/0/0 (37) | pass | 39/39/0/0 (37) |  |
| ./internal/cache | pass | 49/49/0/0 (49) | pass | 49/49/0/0 (49) |  |
| ./internal/capabilities | pass | 20/20/0/0 (20) | pass | 20/20/0/0 (20) |  |
| ./internal/capability | pass | 209/209/0/0 (144) | pass | 209/209/0/0 (144) |  |
| ./internal/catalog | pass | 109/109/0/0 (63) | pass | 109/109/0/0 (63) |  |
| ./internal/catalog/pricecards | pass | 12/12/0/0 (1) | pass | 12/12/0/0 (1) |  |
| ./internal/catalog/sources | pass | 27/27/0/0 (15) | pass | 27/27/0/0 (15) |  |
| ./internal/cluster | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/config | pass | 1489/1489/0/0 (161) | pass | 1489/1489/0/0 (161) |  |
| ./internal/connectorcatalog/bundle | pass | 6/5/0/1 (6) | pass | 6/5/0/1 (6) |  |
| ./internal/connectorcatalog/bundle/canonjson | pass | 7/6/0/1 (7) | pass | 7/6/0/1 (7) |  |
| ./internal/connectorcatalog/conformance | pass | 69/69/0/0 (31) | pass | 69/69/0/0 (31) |  |
| ./internal/connectorcatalog/conformance/cmd/l3conformance | skip | 0/0/0/0 (0) | NONE | 0/0/0/0 (0) | pkg not pass |
| ./internal/connectorcatalog/emit | pass | 33/32/0/1 (33) | pass | 33/32/0/1 (33) |  |
| ./internal/connectorcatalog/manifest | pass | 719/719/0/0 (83) | pass | 719/719/0/0 (83) |  |
| ./internal/connectorcatalog/overlay | pass | 4/4/0/0 (4) | pass | 4/4/0/0 (4) |  |
| ./internal/connectorcatalog/restmcp | fail | 203/201/2/0 (49) | fail | 203/201/2/0 (49) | pkg not pass |
| ./internal/connectorcatalog/restmcp/k2drive | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/connectorcatalog/runtimesupport | pass | 43/43/0/0 (15) | pass | 43/43/0/0 (15) |  |
| ./internal/connectorproxy | pass | 254/254/0/0 (11) | pass | 254/254/0/0 (11) |  |
| ./internal/connectortriggers | pass | 123/123/0/0 (51) | pass | 123/123/0/0 (51) |  |
| ./internal/contracts/generated | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./internal/contracts/schematest | pass | 34/34/0/0 (7) | pass | 34/34/0/0 (7) |  |
| ./internal/credentials | pass | 5/5/0/0 (5) | pass | 5/5/0/0 (5) |  |
| ./internal/edge | pass | 18/15/0/3 (18) | pass | 18/15/0/3 (18) |  |
| ./internal/evaltarget | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/files | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/genaifmt | pass | 117/117/0/0 (11) | pass | 117/117/0/0 (11) |  |
| ./internal/guardrails | fail | 1135/1134/1/0 (140) | fail | 1135/1134/1/0 (140) | pkg not pass |
| ./internal/guardrails/blocklist | pass | 19/19/0/0 (19) | pass | 19/19/0/0 (19) |  |
| ./internal/guardrails/contentmod | pass | 25/25/0/0 (25) | pass | 25/25/0/0 (25) |  |
| ./internal/guardrails/expression | pass | 35/35/0/0 (35) | pass | 35/35/0/0 (35) |  |
| ./internal/guardrails/external | pass | 137/137/0/0 (53) | pass | 137/137/0/0 (53) |  |
| ./internal/guardrails/futureagi | pass | 87/87/0/0 (61) | pass | 87/87/0/0 (61) |  |
| ./internal/guardrails/hallucination | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/guardrails/injection | pass | 36/36/0/0 (24) | pass | 36/36/0/0 (24) |  |
| ./internal/guardrails/language | pass | 47/47/0/0 (15) | pass | 47/47/0/0 (15) |  |
| ./internal/guardrails/leakage | pass | 10/10/0/0 (10) | pass | 10/10/0/0 (10) |  |
| ./internal/guardrails/mcpsec | pass | 29/29/0/0 (29) | pass | 29/29/0/0 (29) |  |
| ./internal/guardrails/orgfactory | pass | 16/16/0/0 (11) | pass | 16/16/0/0 (11) |  |
| ./internal/guardrails/pii | pass | 65/65/0/0 (56) | pass | 65/65/0/0 (56) |  |
| ./internal/guardrails/policy | pass | 7/7/0/0 (7) | pass | 7/7/0/0 (7) |  |
| ./internal/guardrails/secrets | pass | 27/27/0/0 (21) | pass | 27/27/0/0 (21) |  |
| ./internal/guardrails/sysprompt | pass | 6/6/0/0 (6) | pass | 6/6/0/0 (6) |  |
| ./internal/guardrails/toolperm | pass | 65/65/0/0 (17) | pass | 65/65/0/0 (17) |  |
| ./internal/guardrails/topic | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/guardrails/validation | pass | 29/29/0/0 (26) | pass | 29/29/0/0 (26) |  |
| ./internal/guardrails/webhook | pass | 22/22/0/0 (20) | pass | 22/22/0/0 (20) |  |
| ./internal/httppath | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./internal/keyscope | pass | 16/16/0/0 (16) | pass | 16/16/0/0 (16) |  |
| ./internal/logredact | pass | 164/164/0/0 (8) | pass | 164/164/0/0 (8) |  |
| ./internal/logspool | pass | 17/17/0/0 (17) | pass | 17/17/0/0 (17) |  |
| ./internal/mcp | fail | 4518/4516/1/1 (588) | fail | 4518/4516/1/1 (588) | pkg not pass |
| ./internal/mcp/contentbounds | pass | 27/27/0/0 (25) | pass | 27/27/0/0 (25) |  |
| ./internal/mcp/contentpolicy | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/credentials | pass | 213/213/0/0 (94) | pass | 213/213/0/0 (94) |  |
| ./internal/mcp/credtemplate | pass | 134/134/0/0 (40) | pass | 134/134/0/0 (40) |  |
| ./internal/mcp/credtemplate/catalogparts | pass | 6/6/0/0 (6) | pass | 6/6/0/0 (6) |  |
| ./internal/mcp/egress | pass | 73/73/0/0 (24) | pass | 73/73/0/0 (24) |  |
| ./internal/mcp/meter | pass | 17/17/0/0 (12) | pass | 17/17/0/0 (12) |  |
| ./internal/mcp/oauthrs | pass | 15/15/0/0 (15) | pass | 15/15/0/0 (15) |  |
| ./internal/mcp/oauthrs/oauthrstest | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/pin | pass | 14/14/0/0 (2) | pass | 14/14/0/0 (2) |  |
| ./internal/mcp/protocol | pass | 26/26/0/0 (18) | pass | 26/26/0/0 (18) |  |
| ./internal/mcp/telemetry | pass | 220/220/0/0 (18) | pass | 220/220/0/0 (18) |  |
| ./internal/mcp/tenancy | pass | 197/197/0/0 (63) | pass | 197/197/0/0 (63) |  |
| ./internal/mcp/upstream | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/upstream/procgroup | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/upstream/ratelimit | pass | 19/19/0/0 (1) | pass | 19/19/0/0 (1) |  |
| ./internal/mcp/upstream/wire | pass | 18/18/0/0 (14) | pass | 18/18/0/0 (14) |  |
| ./internal/mcp/vendors | pass | 483/483/0/0 (44) | pass | 483/483/0/0 (44) |  |
| ./internal/mcp/vendors/composio | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/vendors/enduser | pass | 13/13/0/0 (1) | pass | 13/13/0/0 (1) |  |
| ./internal/mcp/vendors/grantclient | pass | 5/5/0/0 (5) | pass | 5/5/0/0 (5) |  |
| ./internal/mcp/vendors/pipedream | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/vserver | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./internal/metrics | pass | 24/24/0/0 (24) | pass | 24/24/0/0 (24) |  |
| ./internal/middleware | pass | 400/400/0/0 (126) | pass | 400/400/0/0 (126) |  |
| ./internal/modeldb | pass | 116/116/0/0 (86) | pass | 116/116/0/0 (86) |  |
| ./internal/modeldb/orgdb | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/models | pass | 555/555/0/0 (176) | pass | 687/685/0/2 (212) |  |
| ./internal/netguard | pass | 69/69/0/0 (11) | pass | 69/69/0/0 (11) |  |
| ./internal/otel | pass | 49/49/0/0 (42) | pass | 49/49/0/0 (42) |  |
| ./internal/payloads | pass | 10/10/0/0 (10) | pass | 10/10/0/0 (10) |  |
| ./internal/pipeline | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/plugins/agentbudget | pass | 89/89/0/0 (30) | pass | 89/89/0/0 (30) |  |
| ./internal/plugins/alerting | pass | 22/22/0/0 (18) | pass | 22/22/0/0 (18) |  |
| ./internal/plugins/audit | pass | 15/15/0/0 (13) | pass | 15/15/0/0 (13) |  |
| ./internal/plugins/auth | pass | 47/47/0/0 (32) | pass | 47/47/0/0 (32) |  |
| ./internal/plugins/budget | pass | 470/470/0/0 (95) | pass | 470/470/0/0 (95) |  |
| ./internal/plugins/cache | pass | 113/112/0/1 (60) | pass | 113/112/0/1 (60) |  |
| ./internal/plugins/cost | pass | 433/432/0/1 (154) | pass | 433/432/0/1 (154) |  |
| ./internal/plugins/credits | fail | 124/121/3/0 (61) | fail | 124/121/3/0 (61) | pkg not pass |
| ./internal/plugins/ipacl | pass | 33/33/0/0 (25) | pass | 33/33/0/0 (25) |  |
| ./internal/plugins/keyscope | pass | 13/13/0/0 (11) | pass | 13/13/0/0 (11) |  |
| ./internal/plugins/logging | pass | 331/331/0/0 (118) | pass | 338/338/0/0 (121) |  |
| ./internal/plugins/otel | pass | 1064/1064/0/0 (120) | pass | 1064/1064/0/0 (120) |  |
| ./internal/plugins/otel/redaction | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/plugins/outcomes | pass | 23/23/0/0 (13) | pass | 23/23/0/0 (13) |  |
| ./internal/plugins/prometheus | pass | 18/18/0/0 (18) | pass | 18/18/0/0 (18) |  |
| ./internal/plugins/quota | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/plugins/ratelimit | pass | 93/93/0/0 (71) | pass | 93/93/0/0 (71) |  |
| ./internal/plugins/rbac | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/plugins/spendguard | pass | 46/46/0/0 (27) | pass | 46/46/0/0 (27) |  |
| ./internal/plugins/toolpolicy | pass | 353/353/0/0 (35) | pass | 353/353/0/0 (35) |  |
| ./internal/plugins/validation | pass | 34/34/0/0 (24) | pass | 34/34/0/0 (24) |  |
| ./internal/pricesfeed | pass | 28/28/0/0 (4) | pass | 28/28/0/0 (4) |  |
| ./internal/privacy | pass | 74/74/0/0 (28) | pass | 81/81/0/0 (35) |  |
| ./internal/providers | pass | 437/437/0/0 (84) | pass | 437/437/0/0 (84) |  |
| ./internal/providers/admission | pass | 7/7/0/0 (7) | pass | 7/7/0/0 (7) |  |
| ./internal/providers/anthropic | pass | 190/190/0/0 (111) | pass | 190/190/0/0 (111) |  |
| ./internal/providers/azure | pass | 98/98/0/0 (50) | pass | 98/98/0/0 (50) |  |
| ./internal/providers/bedrock | pass | 208/208/0/0 (150) | pass | 208/208/0/0 (150) |  |
| ./internal/providers/cohere | pass | 139/139/0/0 (76) | pass | 139/139/0/0 (76) |  |
| ./internal/providers/common | pass | 22/22/0/0 (5) | pass | 22/22/0/0 (5) |  |
| ./internal/providers/gauth | pass | 6/3/0/3 (6) | pass | 6/3/0/3 (6) |  |
| ./internal/providers/gemini | pass | 292/292/0/0 (196) | pass | 292/292/0/0 (196) |  |
| ./internal/providers/openai | pass | 212/212/0/0 (93) | pass | 212/212/0/0 (93) |  |
| ./internal/providers/speech | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/providers/systemone | pass | 70/70/0/0 (17) | pass | 70/70/0/0 (17) |  |
| ./internal/providers/testhttp | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/providers/video | pass | 3/3/0/0 (1) | pass | 3/3/0/0 (1) |  |
| ./internal/providers/video/byteplus | pass | 85/85/0/0 (21) | pass | 85/85/0/0 (21) |  |
| ./internal/providers/video/openrouter | pass | 25/25/0/0 (13) | pass | 25/25/0/0 (13) |  |
| ./internal/providers/video/videotest | pass | 7/7/0/0 (3) | pass | 7/7/0/0 (3) |  |
| ./internal/rbac | pass | 29/29/0/0 (29) | pass | 29/29/0/0 (29) |  |
| ./internal/realtime | pass | 17/17/0/0 (10) | pass | 17/17/0/0 (10) |  |
| ./internal/redisstate | pass | 770/770/0/0 (219) | pass | 770/770/0/0 (219) |  |
| ./internal/requestview | pass | 200/200/0/0 (58) | pass | 200/200/0/0 (58) |  |
| ./internal/responses | pass | 33/33/0/0 (22) | pass | 33/33/0/0 (22) |  |
| ./internal/rotation | pass | 19/19/0/0 (19) | pass | 19/19/0/0 (19) |  |
| ./internal/routebinding | pass | 25/25/0/0 (15) | pass | 25/25/0/0 (15) |  |
| ./internal/routerbilling | pass | 82/82/0/0 (10) | pass | 82/82/0/0 (10) |  |
| ./internal/routing | pass | 498/498/0/0 (248) | pass | 498/498/0/0 (248) |  |
| ./internal/routing/affinity | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/routing/eligibility | pass | 150/150/0/0 (34) | pass | 150/150/0/0 (34) |  |
| ./internal/routing/outcomes | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/routing/reqopts | pass | 122/122/0/0 (21) | pass | 122/122/0/0 (21) |  |
| ./internal/scheduled | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/secrets | pass | 16/16/0/0 (16) | pass | 16/16/0/0 (16) |  |
| ./internal/server | fail | 29308/29297/4/7 (2033) | fail | 29340/29328/5/7 (2037) | pkg not pass |
| ./internal/servertools | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/sessionlease | pass | 28/28/0/0 (18) | pass | 28/28/0/0 (18) |  |
| ./internal/streaming | pass | 33/33/0/0 (16) | pass | 33/33/0/0 (16) |  |
| ./internal/tenant | pass | 277/277/0/0 (107) | pass | 277/277/0/0 (107) |  |
| ./internal/tokenizer | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/toolcatalog | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/toolview | pass | 424/424/0/0 (31) | pass | 424/424/0/0 (31) |  |
| ./internal/translation | pass | 29/29/0/0 (6) | pass | 29/29/0/0 (6) |  |
| ./internal/translation/anthropic | pass | 96/96/0/0 (43) | pass | 102/102/0/0 (45) |  |
| ./internal/translation/gemini | pass | 34/34/0/0 (34) | pass | 34/34/0/0 (34) |  |
| ./internal/video | pass | 64/64/0/0 (23) | pass | 64/64/0/0 (23) |  |
| ./internal/video/artifacts | pass | 23/23/0/0 (10) | pass | 23/23/0/0 (10) |  |
| ./internal/video/capability | pass | 111/111/0/0 (33) | pass | 111/111/0/0 (33) |  |
| ./internal/video/lifecycle | pass | 75/75/0/0 (54) | pass | 75/75/0/0 (54) |  |
| ./internal/video/media | pass | 35/35/0/0 (17) | pass | 35/35/0/0 (17) |  |
| ./internal/video/storetest | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/video/tariff | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./scripts/movecheck | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./scripts/scenarios/fixtures/M5/stdiochild | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| **TOTAL (193 pkgs)** | | 55168/55065/46/57 (8709) | | 55215/55112/44/59 (8649) | |

```
P2F (pass at base, fail at tip): 2
   ./cmd/agentcc TestR7KeyAllowedIPsEveryPipelineRoute
   ./internal/server TestCatalogRefreshRateLimited
NEW failing tests absent at base: 0
Fail at base: 46  Fail at tip: 44
Failing at base: 46
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyKeyGatedRoutes
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyPassesInside
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyRefusesOutsideBeforeAuth
   ./cmd/agentcc TestGWC2197OrgIPACLTrustedHopsUsesForwardedClient
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider/example_as_shipped
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider/example_with_openrouter-managed_on
   ./cmd/agentcc TestOrgIPACLAppliesWithGlobalIPACLDisabled
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_control_plane_sync
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_control_plane_sync
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_control_plane_sync
   ./cmd/agentcc TestR7A2ATaskModelCallIPRules
   ./cmd/agentcc TestR7A2ATaskModelCallNodeIPACL
   ./cmd/agentcc TestR7NodeIPACLEveryPipelineRoute
   ./cmd/agentcc TestR7OrgIPACLAsyncJob
   ./cmd/agentcc TestR7OrgIPACLEveryKeyGatedRouteWithTheNodeSwitch
   ./cmd/agentcc TestR7OrgIPACLEveryPipelineRoute
   ./cmd/agentcc TestR7OrgIPACLKeyGatedRoutesWithTheNodeSwitch
   ./cmd/agentcc TestR7OrgIPACLReadsTheTrustedClientIP
   ./cmd/agentcc TestR7OrgPluginsInstalled
   ./cmd/agentcc TestR7OrgSectionsEnforcedFollowsTheNode
   ./cmd/agentcc TestR7fBatchItemsAreJudgedByTheSubmittingAddress
   ./cmd/agentcc TestR7fBatchItemsAreJudgedByTheSubmittingAddress/org_ip_acl,_node_switch_off,_trusted_proxy_set
   ./cmd/agentcc TestSavedOrgCacheAppliesAfterNodeEnableWithTTL
   ./cmd/agentcc TestSavedOrgCacheAppliesAfterNodeEnableWithTTL/save_while_node_has_no_cache
   ./cmd/agentcc TestShutdown_DeliversBufferedRequestLogs
   ./cmd/agentcc TestShutdown_DeliversRequestLogsWhenTheDrainTimesOut
   ./cmd/agentcc TestShutdown_SecondSignalStopsTheGatewayAtOnce
   ./cmd/agentcc TestStartup_DevFlagAllowsAnInsecureAdminToken
   ./cmd/agentcc-catalog TestStagingMockBuildWritesCatalogDirAndDjangoBundle
   ./cmd/agentcc-catalog TestStagingMockSampleFixtureIsWhatTheScriptRenders
   ./internal/connectorcatalog/restmcp TestUpstreamRateLimitREST
   ./internal/connectorcatalog/restmcp TestUpstreamRateLimitREST/date
   ./internal/guardrails TestWQ2ParallelPIIRemediation
   ./internal/mcp TestStdioStdinWriteDeadline
   ./internal/plugins/credits TestWorstCaseCatalogueExport
   ./internal/plugins/credits TestWorstCaseDuplicateEndpointParity
   ./internal/plugins/credits TestWorstCaseReportedRequestsAdmitted
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/chat
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/messages,_pass-through
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/responses,_pass-through
Failing at tip: 44
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyKeyGatedRoutes
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyPassesInside
   ./cmd/agentcc TestGWC2197OrgIPACLNoProxyRefusesOutsideBeforeAuth
   ./cmd/agentcc TestGWC2197OrgIPACLTrustedHopsUsesForwardedClient
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider/example_as_shipped
   ./cmd/agentcc TestNewOrgDefaultNeedsAManagedProvider/example_with_openrouter-managed_on
   ./cmd/agentcc TestOrgIPACLAppliesWithGlobalIPACLDisabled
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/budgets_only_via_control_plane_sync
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/defaults_via_control_plane_sync
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_admin_API
   ./cmd/agentcc TestOrgIPACLUpdateAppliesToNextRequest/guardrails_via_control_plane_sync
   ./cmd/agentcc TestR7A2ATaskModelCallIPRules
   ./cmd/agentcc TestR7A2ATaskModelCallNodeIPACL
   ./cmd/agentcc TestR7KeyAllowedIPsEveryPipelineRoute
   ./cmd/agentcc TestR7NodeIPACLEveryPipelineRoute
   ./cmd/agentcc TestR7OrgIPACLAsyncJob
   ./cmd/agentcc TestR7OrgIPACLEveryPipelineRoute
   ./cmd/agentcc TestR7OrgIPACLKeyGatedRoutesWithTheNodeSwitch
   ./cmd/agentcc TestR7OrgIPACLReadsTheTrustedClientIP
   ./cmd/agentcc TestR7OrgPluginsInstalled
   ./cmd/agentcc TestSavedOrgCacheAppliesAfterNodeEnableWithTTL
   ./cmd/agentcc TestSavedOrgCacheAppliesAfterNodeEnableWithTTL/save_while_node_has_no_cache
   ./cmd/agentcc TestShutdown_DeliversBufferedRequestLogs
   ./cmd/agentcc TestShutdown_DeliversRequestLogsWhenTheDrainTimesOut
   ./cmd/agentcc TestShutdown_SecondSignalStopsTheGatewayAtOnce
   ./cmd/agentcc TestStartup_DevFlagAllowsAnInsecureAdminToken
   ./cmd/agentcc-catalog TestStagingMockBuildWritesCatalogDirAndDjangoBundle
   ./cmd/agentcc-catalog TestStagingMockSampleFixtureIsWhatTheScriptRenders
   ./internal/connectorcatalog/restmcp TestUpstreamRateLimitREST
   ./internal/connectorcatalog/restmcp TestUpstreamRateLimitREST/date
   ./internal/guardrails TestWQ2ParallelPIIRemediation
   ./internal/mcp TestStdioStdinWriteDeadline
   ./internal/plugins/credits TestWorstCaseCatalogueExport
   ./internal/plugins/credits TestWorstCaseDuplicateEndpointParity
   ./internal/plugins/credits TestWorstCaseReportedRequestsAdmitted
   ./internal/server TestCatalogRefreshRateLimited
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/chat
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/messages,_pass-through
   ./internal/server TestStreamHold_AnswerOverTheBoundIsRefused/responses,_pass-through
Tests at base missing at tip: 139
   ./cmd/agentcc-mcpmock TestDockerfileTLSHostIsABuildArg
   ./cmd/agentcc-mcpmock TestHTTPModeSigtermRightAfterReady
   ./cmd/agentcc-mcpmock TestOAuthClientSecretFromTheEnvironmentOnly
   ./cmd/agentcc-mcpmock TestParseFlagsRefusesBadCombinations
   ./cmd/agentcc-mcpmock TestStaticClientCLIRequiresRegisteredMetadataBeforeServing
   ./cmd/agentcc-mcpmock/mcpmock TestARedirectOriginWithAPathOrNoSchemeIsRefused
   ./cmd/agentcc-mcpmock/mcpmock TestBearerModeAndReceivedHidesCredential
   ./cmd/agentcc-mcpmock/mcpmock TestChargesAtReceiptEvenWhenClientLeaves
   ./cmd/agentcc-mcpmock/mcpmock TestConsentPageActionIsRootWithoutAPublicPath
   ./cmd/agentcc-mcpmock/mcpmock TestControlRefusesBadInput
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/2024-11-05
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/2025-03-26
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/2025-06-18
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/2025-11-25
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/2026
   ./cmd/agentcc-mcpmock/mcpmock TestEveryEraAnswersHandshake/dual
   ./cmd/agentcc-mcpmock/mcpmock TestFailNextAndUnknownTool
   ./cmd/agentcc-mcpmock/mcpmock TestInputRequiredRoundTrip
   ./cmd/agentcc-mcpmock/mcpmock TestLastEventIDReplaysMissedEvents
   ./cmd/agentcc-mcpmock/mcpmock TestLegacyElicitationRoundTrip
   ./cmd/agentcc-mcpmock/mcpmock TestLoadFixturesMissingFilesAreEmpty
   ./cmd/agentcc-mcpmock/mcpmock TestMissingMetaGetsMinus32021
   ./cmd/agentcc-mcpmock/mcpmock TestNewStagingRefusesAPublicBaseWithoutAPath
   ./cmd/agentcc-mcpmock/mcpmock TestOAuthCodeFlowAndRefreshRotation
   ./cmd/agentcc-mcpmock/mcpmock TestOAuthConfidentialClientMustProveItsSecret
   ./cmd/agentcc-mcpmock/mcpmock TestOAuthRefusesForeignAudienceAndPlainPKCE
   ./cmd/agentcc-mcpmock/mcpmock TestPaginationReturnsNextCursor
   ./cmd/agentcc-mcpmock/mcpmock TestParseToolsShapesAndRefusals
   ./cmd/agentcc-mcpmock/mcpmock TestPreRegisteredClientMethodIsolation
   ./cmd/agentcc-mcpmock/mcpmock TestPreRegisteredConfidentialMethodsEachCheckTheSecretWithoutConsumingCode
   ./cmd/agentcc-mcpmock/mcpmock TestPreRegisteredFixturesNeverAdmitUnregisteredPublicClient
   ./cmd/agentcc-mcpmock/mcpmock TestPreRegisteredMetadataIsExplicitAndCopied
   ./cmd/agentcc-mcpmock/mcpmock TestPreRegisteredPublicClientStillRequiresPKCEAndExactRedirect
   ./cmd/agentcc-mcpmock/mcpmock TestReceivedHashesAnyCredentialHeader
   ./cmd/agentcc-mcpmock/mcpmock TestRefreshOnlyClientRefusesCodeGrant
   ./cmd/agentcc-mcpmock/mcpmock TestRegisteredGrantTypes
   ./cmd/agentcc-mcpmock/mcpmock TestRegisteredGrantTypes/code_and_refresh
   ./cmd/agentcc-mcpmock/mcpmock TestRegisteredGrantTypes/default_code_only
   ./cmd/agentcc-mcpmock/mcpmock TestRegisteredGrantTypes/explicit_code_only
Tests added at tip: 186 ['./internal/a2a', './internal/async', './internal/models', './internal/plugins/logging', './internal/privacy', './internal/server', './internal/translation/anthropic']
Build failures base: []  tip: []
Packages not pass/skip base: [('./cmd/agentcc', 'fail'), ('./cmd/agentcc-catalog', 'fail'), ('./internal/connectorcatalog/restmcp', 'fail'), ('./internal/guardrails', 'fail'), ('./internal/mcp', 'fail'), ('./internal/plugins/credits', 'fail'), ('./internal/server', 'fail')]
Packages not pass/skip tip: [('./cmd/agentcc', 'fail'), ('./cmd/agentcc-catalog', 'fail'), ('./cmd/agentcc-mcpmock', 'NONE'), ('./internal/connectorcatalog/restmcp', 'fail'), ('./internal/guardrails', 'fail'), ('./internal/mcp', 'fail'), ('./internal/plugins/credits', 'fail'), ('./internal/server', 'fail')]
Count drift >10% below base: ['./cmd/agentcc-mcpmock', './cmd/agentcc-mcpmock/mcpmock', './cmd/agentcc-mockup', './cmd/agentcc-mockup/ext', './cmd/agentcc-mockup/mock', './cmd/agentcc-otlpmock', './cmd/loadtest']
DATA RACE / panic lines base: 0  tip: 0
```

## go test (default, no -race): per package

| package | base result | base total/pass/fail/skip (top-level) | tip result | tip total/pass/fail/skip (top-level) | note |
|---|---|---|---|---|---|
| ./catalog | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./catalog/connectors | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./catalog/connectors/schema | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./catalog/servertools | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./catalog/tools | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./cmd/agentcc | pass | 938/933/0/5 (150) | pass | 938/933/0/5 (150) |  |
| ./cmd/agentcc-capmock | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./cmd/agentcc-capmock/capmock | pass | 13/13/0/0 (13) | pass | 13/13/0/0 (13) |  |
| ./cmd/agentcc-cassette | pass | 46/46/0/0 (9) | pass | 46/46/0/0 (9) |  |
| ./cmd/agentcc-cassette/cassette | pass | 133/133/0/0 (33) | pass | 133/133/0/0 (33) |  |
| ./cmd/agentcc-cassette/record | pass | 12/12/0/0 (6) | pass | 12/12/0/0 (6) |  |
| ./cmd/agentcc-cassette/replay | pass | 8/8/0/0 (4) | pass | 8/8/0/0 (4) |  |
| ./cmd/agentcc-catalog | fail | 22/20/2/0 (22) | fail | 22/20/2/0 (22) | pkg not pass |
| ./cmd/agentcc-connectors | pass | 18/18/0/0 (11) | pass | 18/18/0/0 (11) |  |
| ./cmd/agentcc-mcpmock | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./cmd/agentcc-mcpmock/mcpmock | pass | 54/54/0/0 (45) | pass | 54/54/0/0 (45) |  |
| ./cmd/agentcc-mockup | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./cmd/agentcc-mockup/ext | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./cmd/agentcc-mockup/mock | pass | 59/59/0/0 (43) | pass | 59/59/0/0 (43) |  |
| ./cmd/agentcc-otlpmock | pass | 4/4/0/0 (4) | pass | 4/4/0/0 (4) |  |
| ./cmd/credit-reconciler | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./cmd/loadtest | pass | 4/4/0/0 (4) | pass | 4/4/0/0 (4) |  |
| ./internal/a2a | pass | 87/87/0/0 (62) | pass | 88/88/0/0 (63) |  |
| ./internal/alerting | pass | 24/24/0/0 (19) | pass | 24/24/0/0 (19) |  |
| ./internal/anthropicfmt | pass | 84/84/0/0 (19) | pass | 84/84/0/0 (19) |  |
| ./internal/async | pass | 62/62/0/0 (34) | pass | 63/63/0/0 (35) |  |
| ./internal/audit | pass | 15/15/0/0 (15) | pass | 15/15/0/0 (15) |  |
| ./internal/auth | pass | 2619/2586/0/33 (132) | pass | 2619/2586/0/33 (132) |  |
| ./internal/batch | pass | 45/45/0/0 (31) | pass | 45/45/0/0 (31) |  |
| ./internal/billing | pass | 62/62/0/0 (30) | pass | 62/62/0/0 (30) |  |
| ./internal/billing/admission | pass | 7/7/0/0 (4) | pass | 7/7/0/0 (4) |  |
| ./internal/billing/dimensional | pass | 24/24/0/0 (12) | pass | 24/24/0/0 (12) |  |
| ./internal/billing/inclusive | pass | 117/117/0/0 (17) | pass | 117/117/0/0 (17) |  |
| ./internal/budget | pass | 39/39/0/0 (37) | pass | 39/39/0/0 (37) |  |
| ./internal/cache | pass | 49/49/0/0 (49) | pass | 49/49/0/0 (49) |  |
| ./internal/capabilities | pass | 20/20/0/0 (20) | pass | 20/20/0/0 (20) |  |
| ./internal/capability | pass | 209/209/0/0 (144) | pass | 209/209/0/0 (144) |  |
| ./internal/catalog | pass | 109/109/0/0 (63) | pass | 109/109/0/0 (63) |  |
| ./internal/catalog/pricecards | pass | 12/12/0/0 (1) | pass | 12/12/0/0 (1) |  |
| ./internal/catalog/sources | pass | 27/27/0/0 (15) | pass | 27/27/0/0 (15) |  |
| ./internal/cluster | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/config | pass | 1489/1489/0/0 (161) | pass | 1489/1489/0/0 (161) |  |
| ./internal/connectorcatalog/bundle | pass | 6/5/0/1 (6) | pass | 6/5/0/1 (6) |  |
| ./internal/connectorcatalog/bundle/canonjson | pass | 7/6/0/1 (7) | pass | 7/6/0/1 (7) |  |
| ./internal/connectorcatalog/conformance | pass | 69/69/0/0 (31) | pass | 69/69/0/0 (31) |  |
| ./internal/connectorcatalog/conformance/cmd/l3conformance | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/connectorcatalog/emit | pass | 33/32/0/1 (33) | pass | 33/32/0/1 (33) |  |
| ./internal/connectorcatalog/manifest | pass | 719/719/0/0 (83) | pass | 719/719/0/0 (83) |  |
| ./internal/connectorcatalog/overlay | pass | 4/4/0/0 (4) | pass | 4/4/0/0 (4) |  |
| ./internal/connectorcatalog/restmcp | pass | 203/203/0/0 (49) | pass | 203/203/0/0 (49) |  |
| ./internal/connectorcatalog/restmcp/k2drive | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/connectorcatalog/runtimesupport | pass | 43/43/0/0 (15) | pass | 43/43/0/0 (15) |  |
| ./internal/connectorproxy | pass | 254/254/0/0 (11) | pass | 254/254/0/0 (11) |  |
| ./internal/connectortriggers | pass | 123/123/0/0 (51) | pass | 123/123/0/0 (51) |  |
| ./internal/contracts/generated | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./internal/contracts/schematest | pass | 34/34/0/0 (7) | pass | 34/34/0/0 (7) |  |
| ./internal/credentials | pass | 5/5/0/0 (5) | pass | 5/5/0/0 (5) |  |
| ./internal/edge | pass | 18/15/0/3 (18) | pass | 18/15/0/3 (18) |  |
| ./internal/evaltarget | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/files | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/genaifmt | pass | 117/117/0/0 (11) | pass | 117/117/0/0 (11) |  |
| ./internal/guardrails | pass | 1135/1135/0/0 (140) | pass | 1135/1135/0/0 (140) |  |
| ./internal/guardrails/blocklist | pass | 19/19/0/0 (19) | pass | 19/19/0/0 (19) |  |
| ./internal/guardrails/contentmod | pass | 25/25/0/0 (25) | pass | 25/25/0/0 (25) |  |
| ./internal/guardrails/expression | pass | 35/35/0/0 (35) | pass | 35/35/0/0 (35) |  |
| ./internal/guardrails/external | pass | 137/137/0/0 (53) | pass | 137/137/0/0 (53) |  |
| ./internal/guardrails/futureagi | pass | 87/87/0/0 (61) | pass | 87/87/0/0 (61) |  |
| ./internal/guardrails/hallucination | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/guardrails/injection | pass | 36/36/0/0 (24) | pass | 36/36/0/0 (24) |  |
| ./internal/guardrails/language | pass | 47/47/0/0 (15) | pass | 47/47/0/0 (15) |  |
| ./internal/guardrails/leakage | pass | 10/10/0/0 (10) | pass | 10/10/0/0 (10) |  |
| ./internal/guardrails/mcpsec | pass | 29/29/0/0 (29) | pass | 29/29/0/0 (29) |  |
| ./internal/guardrails/orgfactory | pass | 16/16/0/0 (11) | pass | 16/16/0/0 (11) |  |
| ./internal/guardrails/pii | pass | 65/65/0/0 (56) | pass | 65/65/0/0 (56) |  |
| ./internal/guardrails/policy | pass | 7/7/0/0 (7) | pass | 7/7/0/0 (7) |  |
| ./internal/guardrails/secrets | pass | 27/27/0/0 (21) | pass | 27/27/0/0 (21) |  |
| ./internal/guardrails/sysprompt | pass | 6/6/0/0 (6) | pass | 6/6/0/0 (6) |  |
| ./internal/guardrails/toolperm | pass | 65/65/0/0 (17) | pass | 65/65/0/0 (17) |  |
| ./internal/guardrails/topic | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/guardrails/validation | pass | 29/29/0/0 (26) | pass | 29/29/0/0 (26) |  |
| ./internal/guardrails/webhook | pass | 22/22/0/0 (20) | pass | 22/22/0/0 (20) |  |
| ./internal/httppath | pass | 2/2/0/0 (2) | pass | 2/2/0/0 (2) |  |
| ./internal/keyscope | pass | 16/16/0/0 (16) | pass | 16/16/0/0 (16) |  |
| ./internal/logredact | pass | 164/164/0/0 (8) | pass | 164/164/0/0 (8) |  |
| ./internal/logspool | pass | 17/17/0/0 (17) | pass | 17/17/0/0 (17) |  |
| ./internal/mcp | pass | 4518/4517/0/1 (588) | pass | 4518/4517/0/1 (588) |  |
| ./internal/mcp/contentbounds | pass | 27/27/0/0 (25) | pass | 27/27/0/0 (25) |  |
| ./internal/mcp/contentpolicy | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/credentials | pass | 213/213/0/0 (94) | pass | 213/213/0/0 (94) |  |
| ./internal/mcp/credtemplate | pass | 134/134/0/0 (40) | pass | 134/134/0/0 (40) |  |
| ./internal/mcp/credtemplate/catalogparts | pass | 6/6/0/0 (6) | pass | 6/6/0/0 (6) |  |
| ./internal/mcp/egress | pass | 73/73/0/0 (24) | pass | 73/73/0/0 (24) |  |
| ./internal/mcp/meter | pass | 17/17/0/0 (12) | pass | 17/17/0/0 (12) |  |
| ./internal/mcp/oauthrs | pass | 15/15/0/0 (15) | pass | 15/15/0/0 (15) |  |
| ./internal/mcp/oauthrs/oauthrstest | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/pin | pass | 14/14/0/0 (2) | pass | 14/14/0/0 (2) |  |
| ./internal/mcp/protocol | pass | 26/26/0/0 (18) | pass | 26/26/0/0 (18) |  |
| ./internal/mcp/telemetry | pass | 220/220/0/0 (18) | pass | 220/220/0/0 (18) |  |
| ./internal/mcp/tenancy | pass | 197/197/0/0 (63) | pass | 197/197/0/0 (63) |  |
| ./internal/mcp/upstream | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/upstream/procgroup | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/mcp/upstream/ratelimit | pass | 19/19/0/0 (1) | pass | 19/19/0/0 (1) |  |
| ./internal/mcp/upstream/wire | pass | 18/18/0/0 (14) | pass | 18/18/0/0 (14) |  |
| ./internal/mcp/vendors | pass | 483/483/0/0 (44) | pass | 483/483/0/0 (44) |  |
| ./internal/mcp/vendors/composio | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/vendors/enduser | pass | 13/13/0/0 (1) | pass | 13/13/0/0 (1) |  |
| ./internal/mcp/vendors/grantclient | pass | 5/5/0/0 (5) | pass | 5/5/0/0 (5) |  |
| ./internal/mcp/vendors/pipedream | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/mcp/vserver | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./internal/metrics | pass | 24/24/0/0 (24) | pass | 24/24/0/0 (24) |  |
| ./internal/middleware | pass | 400/400/0/0 (126) | pass | 400/400/0/0 (126) |  |
| ./internal/modeldb | pass | 116/116/0/0 (86) | pass | 116/116/0/0 (86) |  |
| ./internal/modeldb/orgdb | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/models | pass | 555/555/0/0 (176) | pass | 687/686/0/1 (212) |  |
| ./internal/netguard | pass | 69/69/0/0 (11) | pass | 69/69/0/0 (11) |  |
| ./internal/otel | pass | 49/49/0/0 (42) | pass | 49/49/0/0 (42) |  |
| ./internal/payloads | pass | 10/10/0/0 (10) | pass | 10/10/0/0 (10) |  |
| ./internal/pipeline | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/plugins/agentbudget | pass | 89/89/0/0 (30) | pass | 89/89/0/0 (30) |  |
| ./internal/plugins/alerting | pass | 22/22/0/0 (18) | pass | 22/22/0/0 (18) |  |
| ./internal/plugins/audit | pass | 15/15/0/0 (13) | pass | 15/15/0/0 (13) |  |
| ./internal/plugins/auth | pass | 48/48/0/0 (33) | pass | 48/48/0/0 (33) |  |
| ./internal/plugins/budget | pass | 470/470/0/0 (95) | pass | 470/470/0/0 (95) |  |
| ./internal/plugins/cache | pass | 113/112/0/1 (60) | pass | 113/112/0/1 (60) |  |
| ./internal/plugins/cost | pass | 433/432/0/1 (154) | pass | 433/432/0/1 (154) |  |
| ./internal/plugins/credits | fail | 124/121/3/0 (61) | fail | 124/121/3/0 (61) | pkg not pass |
| ./internal/plugins/ipacl | pass | 33/33/0/0 (25) | pass | 33/33/0/0 (25) |  |
| ./internal/plugins/keyscope | pass | 13/13/0/0 (11) | pass | 13/13/0/0 (11) |  |
| ./internal/plugins/logging | pass | 331/331/0/0 (118) | pass | 338/338/0/0 (121) |  |
| ./internal/plugins/otel | pass | 1064/1064/0/0 (120) | pass | 1064/1064/0/0 (120) |  |
| ./internal/plugins/otel/redaction | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/plugins/outcomes | pass | 23/23/0/0 (13) | pass | 23/23/0/0 (13) |  |
| ./internal/plugins/prometheus | pass | 18/18/0/0 (18) | pass | 18/18/0/0 (18) |  |
| ./internal/plugins/quota | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/plugins/ratelimit | pass | 93/93/0/0 (71) | pass | 93/93/0/0 (71) |  |
| ./internal/plugins/rbac | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/plugins/spendguard | pass | 46/46/0/0 (27) | pass | 46/46/0/0 (27) |  |
| ./internal/plugins/toolpolicy | pass | 353/353/0/0 (35) | pass | 353/353/0/0 (35) |  |
| ./internal/plugins/validation | pass | 34/34/0/0 (24) | pass | 34/34/0/0 (24) |  |
| ./internal/pricesfeed | pass | 28/28/0/0 (4) | pass | 28/28/0/0 (4) |  |
| ./internal/privacy | pass | 74/74/0/0 (28) | pass | 81/81/0/0 (35) |  |
| ./internal/providers | pass | 437/437/0/0 (84) | pass | 437/437/0/0 (84) |  |
| ./internal/providers/admission | pass | 7/7/0/0 (7) | pass | 7/7/0/0 (7) |  |
| ./internal/providers/anthropic | pass | 190/190/0/0 (111) | pass | 190/190/0/0 (111) |  |
| ./internal/providers/azure | pass | 98/98/0/0 (50) | pass | 98/98/0/0 (50) |  |
| ./internal/providers/bedrock | pass | 208/208/0/0 (150) | pass | 208/208/0/0 (150) |  |
| ./internal/providers/cohere | pass | 139/139/0/0 (76) | pass | 139/139/0/0 (76) |  |
| ./internal/providers/common | pass | 22/22/0/0 (5) | pass | 22/22/0/0 (5) |  |
| ./internal/providers/gauth | pass | 6/3/0/3 (6) | pass | 6/3/0/3 (6) |  |
| ./internal/providers/gemini | pass | 292/292/0/0 (196) | pass | 292/292/0/0 (196) |  |
| ./internal/providers/openai | pass | 212/212/0/0 (93) | pass | 212/212/0/0 (93) |  |
| ./internal/providers/speech | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/providers/systemone | pass | 70/70/0/0 (17) | pass | 70/70/0/0 (17) |  |
| ./internal/providers/testhttp | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/providers/video | pass | 3/3/0/0 (1) | pass | 3/3/0/0 (1) |  |
| ./internal/providers/video/byteplus | pass | 85/85/0/0 (21) | fail | 85/83/2/0 (21) | pkg not pass |
| ./internal/providers/video/openrouter | pass | 25/25/0/0 (13) | pass | 25/25/0/0 (13) |  |
| ./internal/providers/video/videotest | pass | 7/7/0/0 (3) | pass | 7/7/0/0 (3) |  |
| ./internal/rbac | pass | 29/29/0/0 (29) | pass | 29/29/0/0 (29) |  |
| ./internal/realtime | pass | 17/17/0/0 (10) | pass | 17/17/0/0 (10) |  |
| ./internal/redisstate | pass | 770/770/0/0 (219) | pass | 770/770/0/0 (219) |  |
| ./internal/requestview | pass | 200/200/0/0 (58) | pass | 200/200/0/0 (58) |  |
| ./internal/responses | pass | 33/33/0/0 (22) | pass | 33/33/0/0 (22) |  |
| ./internal/rotation | pass | 19/19/0/0 (19) | pass | 19/19/0/0 (19) |  |
| ./internal/routebinding | pass | 25/25/0/0 (15) | pass | 25/25/0/0 (15) |  |
| ./internal/routerbilling | pass | 82/82/0/0 (10) | pass | 82/82/0/0 (10) |  |
| ./internal/routing | pass | 498/498/0/0 (248) | pass | 498/498/0/0 (248) |  |
| ./internal/routing/affinity | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/routing/eligibility | pass | 150/150/0/0 (34) | pass | 150/150/0/0 (34) |  |
| ./internal/routing/outcomes | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/routing/reqopts | pass | 122/122/0/0 (21) | pass | 122/122/0/0 (21) |  |
| ./internal/scheduled | pass | 1/1/0/0 (1) | pass | 1/1/0/0 (1) |  |
| ./internal/secrets | pass | 16/16/0/0 (16) | pass | 16/16/0/0 (16) |  |
| ./internal/server | pass | 29308/29301/0/7 (2033) | pass | 29340/29333/0/7 (2037) |  |
| ./internal/servertools | pass | 9/9/0/0 (9) | pass | 9/9/0/0 (9) |  |
| ./internal/sessionlease | pass | 28/28/0/0 (18) | pass | 28/28/0/0 (18) |  |
| ./internal/streaming | pass | 33/33/0/0 (16) | pass | 33/33/0/0 (16) |  |
| ./internal/tenant | pass | 277/277/0/0 (107) | pass | 277/277/0/0 (107) |  |
| ./internal/tokenizer | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./internal/toolcatalog | pass | 14/14/0/0 (14) | pass | 14/14/0/0 (14) |  |
| ./internal/toolview | pass | 424/424/0/0 (31) | pass | 424/424/0/0 (31) |  |
| ./internal/translation | pass | 29/29/0/0 (6) | pass | 29/29/0/0 (6) |  |
| ./internal/translation/anthropic | pass | 96/96/0/0 (43) | pass | 102/102/0/0 (45) |  |
| ./internal/translation/gemini | pass | 34/34/0/0 (34) | pass | 34/34/0/0 (34) |  |
| ./internal/video | pass | 64/64/0/0 (23) | pass | 64/64/0/0 (23) |  |
| ./internal/video/artifacts | pass | 23/23/0/0 (10) | pass | 23/23/0/0 (10) |  |
| ./internal/video/capability | pass | 111/111/0/0 (33) | pass | 111/111/0/0 (33) |  |
| ./internal/video/lifecycle | pass | 75/75/0/0 (54) | pass | 75/75/0/0 (54) |  |
| ./internal/video/media | pass | 35/35/0/0 (17) | pass | 35/35/0/0 (17) |  |
| ./internal/video/storetest | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| ./internal/video/tariff | pass | 11/11/0/0 (11) | pass | 11/11/0/0 (11) |  |
| ./scripts/movecheck | pass | 8/8/0/0 (8) | pass | 8/8/0/0 (8) |  |
| ./scripts/scenarios/fixtures/M5/stdiochild | skip | 0/0/0/0 (0) | skip | 0/0/0/0 (0) |  |
| **TOTAL (193 pkgs)** | | 55176/55114/5/57 (8710) | | 55362/55297/7/58 (8764) | |

```
P2F (pass at base, fail at tip): 2
   ./internal/providers/video/byteplus TestFetch_StreamCapDeadlineAndDownloadLimit
   ./internal/providers/video/byteplus TestFetch_StreamCapDeadlineAndDownloadLimit/body_deadline
NEW failing tests absent at base: 0
Fail at base: 5  Fail at tip: 7
Failing at base: 5
   ./cmd/agentcc-catalog TestStagingMockBuildWritesCatalogDirAndDjangoBundle
   ./cmd/agentcc-catalog TestStagingMockSampleFixtureIsWhatTheScriptRenders
   ./internal/plugins/credits TestWorstCaseCatalogueExport
   ./internal/plugins/credits TestWorstCaseDuplicateEndpointParity
   ./internal/plugins/credits TestWorstCaseReportedRequestsAdmitted
Failing at tip: 7
   ./cmd/agentcc-catalog TestStagingMockBuildWritesCatalogDirAndDjangoBundle
   ./cmd/agentcc-catalog TestStagingMockSampleFixtureIsWhatTheScriptRenders
   ./internal/plugins/credits TestWorstCaseCatalogueExport
   ./internal/plugins/credits TestWorstCaseDuplicateEndpointParity
   ./internal/plugins/credits TestWorstCaseReportedRequestsAdmitted
   ./internal/providers/video/byteplus TestFetch_StreamCapDeadlineAndDownloadLimit
   ./internal/providers/video/byteplus TestFetch_StreamCapDeadlineAndDownloadLimit/body_deadline
Tests at base missing at tip: 0
Tests added at tip: 186 ['./internal/a2a', './internal/async', './internal/models', './internal/plugins/logging', './internal/privacy', './internal/server', './internal/translation/anthropic']
Build failures base: []  tip: []
Packages not pass/skip base: [('./cmd/agentcc-catalog', 'fail'), ('./internal/plugins/credits', 'fail')]
Packages not pass/skip tip: [('./cmd/agentcc-catalog', 'fail'), ('./internal/plugins/credits', 'fail'), ('./internal/providers/video/byteplus', 'fail')]
Count drift >10% below base: []
DATA RACE / panic lines base: 0  tip: 0
```
