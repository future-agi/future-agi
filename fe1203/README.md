# fe1203: frontend bench, perf/auth-first-paint-v2 (AUTH) vs dev (VM only)

This directory is committed as the top-level `fe1203/` of ONE scratch commit made directly on BASE (dev
`d9221c4cb35745cd1309cc4493fbc3938ccacb3f`, the merge of PR #5355) on public GitHub. It runs only on a disposable GCP VM
(no external IP, egress through NAT, IAP SSH, no service account, Ubuntu, e2-standard-8, 100 GB). Nothing here runs on
a workstation.

It measures one frontend change against its dev base with real production builds of each tree (built from its own SHA
as committed; no patch is applied at runtime) and a stubbed backend with fixed delays. It is the fe1202 harness reduced
to two trees and five cells; there is no TRACE tree.

| tree | sha | change |
|---|---|---|
| BASE | `d9221c4cb35745cd1309cc4493fbc3938ccacb3f` | dev (merge of PR #5355) |
| AUTH | `062c950bfffb1e5be907f7b8b612d2e30727b1f4` | `perf/auth-first-paint-v2`: exactly 1 commit on BASE |

Cells: `auth-login-mobile`, `auth-login-desktop`, `auth-register-mobile`, `auth-register-desktop` (A1, A2) and
`inapp-first-d400` (A3), each on BASE and AUTH, N=5 reps. Verdict rules A1-A3 and the report-only lines are in
`rule.txt` (copied to `results/RULE.txt` before the first walk).

PostHog: the builds set no `VITE_POSTHOG_KEY`, so `initPostHog()` skips initialization and `trackPostHogEvent()` returns
before `capture`. AUTH's new `auth_page_timing` event (sent through `trackEvent`) is therefore built in the page and
never sent; no PostHog request exists, and the stub (which only listens on 127.0.0.1:8000) never sees analytics traffic.
Its LCP observer and settle timer do run and are part of what is measured. Any request to a `*.posthog.com` host makes
the walk INVALID (`parse_walk.py`, same third-party rule as fe1202).

## SHA contract

- `bootstrap.sh` takes `<scratch_sha> <base_sha> <auth_sha>` (full 40-character SHAs; anything else STOPs) and fetches
  each SHA in its own call at depth 10 (`git fetch --depth 10 origin <sha>`; BASE is the direct parent of both AUTH and
  SCRATCH, so depth 2 would do). It logs `chain <n>` for AUTH and SCRATCH and STOPs unless BASE and AUTH resolve to
  exactly the SHAs in the table above (hard-coded `EXP_BASE` / `EXP_AUTH` in `bootstrap.sh` and `run_all.sh`, so a
  swapped or wrong argument STOPs), BASE is an ancestor of each (`merge-base --is-ancestor`), the chain counts are
  exactly 1 / 1, `$SCRATCH^` equals the full BASE sha (direct parent), and only `fe1203/` differs between BASE and
  SCRATCH (`git diff --no-renames --name-only`, so a rename into `fe1203/` still lists its old path).
- `results/states.txt` holds `base`, `auth`, `scratch` (full SHAs). Each tree is a `git worktree` at its SHA
  (`build_tree.sh` checks HEAD and a clean status). Every walk records the worktree HEAD and the sha256 of the served
  `index.html`; `summarize.py` marks a walk invalid unless both match `states.txt` / `builds.txt`.

## How it starts

The VM boot fetch places the reviewed `bootstrap.sh` and `run_all.sh` blobs in `/srv/c/lane-boot/` and runs:

```
nohup bash /srv/c/lane-boot/run_all.sh <scratch_sha> <base_sha> <auth_sha> &
```

Where `lane-boot/` comes from: the operator's one IAP SSH command fetches exactly `<scratch_sha>` from public GitHub at
depth 1 (`git fetch ... <scratch_sha>`, then checks `rev-parse FETCH_HEAD` equals it), extracts `fe1203/bootstrap.sh` and
`fe1203/run_all.sh` with `git archive`, and **checks the sha256 of BOTH `lane-boot/bootstrap.sh` and
`lane-boot/run_all.sh` against the reviewed values before it starts anything**. That pins the two files that start
the run; `bootstrap.sh` cannot pin itself, and `run_all.sh` is also pinned inside `bootstrap.sh`'s list.

Review-time fill order (the operator, before the scratch commit): (1) compute the sha256 of the 15 lane files other
than `bootstrap.sh` and replace the one `EXPECTED_LANE_SHA256='...'` assignment line in `bootstrap.sh` with those 15
`sha256sum` lines (`<64 hex>  <file name>`, sorted by name, inside the single quotes); (2) only then compute the
sha256 of the final `bootstrap.sh` and of `run_all.sh` for the boot command. This README is one of the 15 pinned files,
so it does not embed those two hashes.

`bootstrap.sh` then pins everything else:
- it hard-codes the expected sha256 of the other 15 lane files (`EXPECTED_LANE_SHA256`, written at review time; the
  guard STOPs unless it is exactly 15 lines of `<64 hex>  <file>`, so an unfilled list cannot pass), STOPs if any
  extracted lane file differs, is missing, or if the lane holds any file not in the list;
- it byte-compares (`cmp`) both boot files with the copies inside the scratch commit's `fe1203/` and STOPs if they
  differ;
- it records sha256 and git blob ids of every lane file (`results/lane-sha256.txt`).

So a scratch commit that changes a threshold, a cell or the summarizer fails a STOP before any build.

Markers: `/srv/c/BOOTSTRAP_DONE`, `/srv/c/BUILDS_DONE`, `/srv/c/WALKS_DONE`; `/srv/c/ALL_DONE` only if every step
returned 0 and the evidence `tar` returned 0, otherwise `/srv/c/FAILED`. Both cases attempt `/srv/c/evidence.tgz`
+ `/srv/c/evidence.sha256` over `results/`, `logs/`, `run_all.log`.

## Run order (`run_all.sh`; each line is one `step`: `rc`, `elapsed`, run time in `results/STATUS`)

Every step before the measured walks ends the run on failure (`|| finish`). Measured walks record a failure and the
lane continues (no retries: a cell with fewer than 5 valid reps makes its verdict INVALID).

0. `args_check`: BASE and AUTH arguments equal the hard-coded `EXP_BASE` / `EXP_AUTH`; SCRATCH is a full SHA.
1. `bootstrap` (timeout 2700 s): disk >= 40 GiB, apt (`git curl xz-utils python3 jq time nginx build-essential`; the
   packaged nginx service is disabled), SHA contract, lane extraction + cmp, Node pin (each tree's `.nvmrc` must be
   `22.18`, `engines.node` `>=22.18.0`, `packageManager` `yarn@1.22.22`; `node-v22.18.0-linux-x64.tar.xz` checked
   against sha256 `c1bfeecf...fcfca7`, pinned at review time from nodejs.org's `SHASUMS256.txt`), `yarn@1.22.22`,
   `lighthouse@12.6.1` + `playwright@1.48.2` (`--save-exact`, transitive resolution cut off with
   `npm --before=2026-12-02T00:00:00Z`, the same instant as fe1202; the resulting lockfile is copied to
   `results/tools-package-lock.json`) in `/srv/c/tools`, Playwright Chromium + OS deps, `results/versions.txt`, egress
   preflight (fonts.googleapis.com css, one fonts.gstatic.com font, api.iconify.design; STOP if any fails).
2. `states_read`: the full SHAs from `states.txt` are 40 chars.
3. `stub_selfcheck` (180 s): every stub route class once (status, body, delay, CORS, WebSocket handshake, log classes),
   on cell `inapp-first-d400`.
4. `rule`: `rule.txt` -> `results/RULE.txt` (+ `bench_run`), `cells.json` -> `results/CELLS.json`, before any walk.
5. `build_BASE` (4200 s cap; `build_tree.sh`): disk >= 12 GiB, worktree, `yarn install --frozen-lockfile` (1500 s),
   `yarn build` (2400 s, clean env: `VITE_ENVIRONMENT=production VITE_HOST_API=http://127.0.0.1:8000
   VITE_SKILL_TRACES=off`), the Dockerfile's `.map` deletion + `PRUNE_PUBLIC_ASSETS` (read from that tree's Dockerfile)
   + its reference check, `config.js` from the tree's own `docker-entrypoint.sh` (`FRONTEND_CONFIG_ONLY=true`),
   `speedapp-blank.html`, manifest. One line in `results/builds.txt`.
6. `serve_BASE` (`serve.sh`): harness nginx with the tree's own `nginx.conf` + `security-headers.conf`; checks SPA route
   200 + `no-cache` header, largest JS gzip + `public, immutable`, `config.js`.
7. `smoke`: `auth-login-desktop` and `inapp-first-d400` on BASE (both passes). STOP unless each walk is valid or invalid
   ONLY for stub UNKNOWN paths (those are enumerated by the dry run).
8. `build_AUTH` (as 5), 9. `serve_all` (BASE :8101, AUTH :8103). `BUILDS_DONE`.
10. `budget_guard`: STOP if builds finished later than 4,140 s (each build's timeout is already capped at
    min(4200 s, budget left)).
11. `dry_run` (after a 5 GiB disk check): every cell on both trees once (5 x 2 = 10 walks), all run even after a
    failure (a dry walk starts only while `SECONDS + 360 <= 4590`); each dry walk's elapsed time is recorded;
    `dry_report.py` writes ONE list of every UNKNOWN stub path (method, path, cell, tree, pass), every declined path and
    third-party host (`results/dry_report.txt`), then STOP unless all 10 are valid.
12. `measured_fit` (after a 4 GiB disk check): projects the measured phase as mean dry-walk time x 50 + 10 % and STOPs
    before measuring unless `SECONDS + projection <= 7200 - 360`, so a phase that would be cut in its last rep
    (INVALID verdicts) is never started.
13. Measured walks: N=5 reps, rep-major; inside rep i, cell k runs its two trees in order (first, second) when (i + k)
    is odd, else (second, first) (`cells.py measured i`). 5 x 10 = 50 walks. A walk starts only while
    `SECONDS + 360 <= 7200`; a cut leaves cells with fewer than 5 valid reps -> INVALID verdicts. `WALKS_DONE`.
14. `summarize` (`summarize.py`, 240 s), then `finish` (terminates leftover nested `timeout` processes and their
    children, the stub and Chromium before the evidence tar).

## Time budget (recomputed for 5 cells x 2 trees; `run_all.sh` prints it at start)

| quantity | value |
|---|---|
| dry walks | 10 (BASE 5 + AUTH 5) |
| measured walks | 50 (5 reps x 10) |
| static walk estimate | 45 s per walk (fe1202 measured about 21 s per auth walk, 37 s for the in-app cell) |
| walk deadline | 7,200 s (2 h); a walk starts only if `SECONDS + 360 <= 7200` |
| last measured start | 7,200 - 360 = 6,840 s |
| dry deadline | 6,840 - 50 x 45 = 4,590 s |
| builds must end by | 4,590 - 10 x 45 = 4,140 s (`budget_guard`) |
| run ends by | about 7,500 s (7,200 + 300 s for summarize and the tar) = 2 h 05 min |

Expected, not bounded: bootstrap 2-15 min, builds 4-20 min each (fe1202: 233 s and 176 s with a warm yarn cache,
README estimate 12-20 min for the first), smoke 1 min, dry run 10 walks = about 4 min, measured 50 walks = about 21 min
(per rep 8 auth walks x about 21.5 s + 2 in-app walks x about 37 s = about 246 s). Expected total about 35-60 min.

## Walk (`run_walk.sh <phase> <cell> <tree>`)

Fresh stub per pass (cell delays, own JSONL log), byte-offset slice of the tree's nginx access log per pass.

- LH pass (`lh_pass.mjs`, 150 s): fresh Chromium profile (puppeteer-core launch of the Playwright-pinned Chromium),
  storage seeded on `/speedapp-blank.html`, Lighthouse 12.6.1 performance-only (`mobile` default config, `desktop`
  desktop-config; simulated throttling; `disableStorageReset` as in kit2; screenshot audits skipped).
- PW pass (`pw_pass.mjs`, 120 s): new Playwright context with the same seed via an init script; request timeline,
  FCP/LCP observers, 25 ms text poll (trace rows), localStorage `setItem` log, final storage, Resource Timing of the
  detail GET. Window: `inapp-first-d400` ends 3 s after the first list response (and >= 2.5 s after rows show with no
  list in flight); auth cells end 3 s after load + 1 s network quiet.
- `parse_walk.py`: validity (rule.txt) and metrics -> `results/walks/<walk>/walk.json`. Exit 0 valid, 4 UNKNOWN-only,
  3 other invalid, 1 harness failure. `inapp-first-d400` also needs the LH pass's observed LCP and its list answered
  200 to a connected browser in the LH-pass stub log. JS bytes count only nginx lines finished by the PW window end +
  250 ms; a counted JS file >= 1 KiB without gzip invalidates the walk. The protocol of every tree-origin request in
  the LH pass is recorded (served over cleartext HTTP/1.1: a declared limitation).
- Report-only extraction in `parse_walk.py` (guarded, never a validity reason): request start of
  `/assets/img_observe_auth.svg` and of the cell's own chunk (`/assets/login-<hash>.js` / `/assets/register-<hash>.js`;
  `sso-login-*` does not match) from the PW pass's request timeline, plus every tree-origin `.js` request start
  (`js_request_starts`, first 80) for hand identification.
- Verdict LCP: `inapp-first-d400` (A3) uses the LH pass's observed LCP (keeps the stub delays); auth cells (A1) the
  simulated LCP.

Seeds: `inapp-first-d400` sets `accessToken = speedapp-fake-token` (the stub's user-info accepts exactly this bearer
token). Auth cells: nothing (signed out).

## Stub (`stub_api.py`, 127.0.0.1:8000, stdlib; unchanged from fe1202)

| class | routes |
|---|---|
| known | `GET /api/deployment-info/` (150 ms, `mode: cloud`), `GET /accounts/user-info/` (100 ms; 200 with the stub bearer token, else 401), `GET /tracer/project/{id}/` (cell detail delay), `POST /tracer/trace/list_traces_of_session/` (2600 ms, 30 rows), `POST /tracer/trace/list_voice_calls/`, `/api/capabilities/` (150), `/tracer/saved-views/` (380), `/tracer/project/list_project_ids/` (300), `/tracer/trace/get_graph_methods/` and `/tracer/observation-span/get_graph_methods/` (450), `/accounts/organizations/` (200), `/accounts/config/` (150; hosted-US body from `RegionSelect.test.jsx`: cloud, two regions, so the auth forms render the Data Region select) |
| declined | known calls of the measured pages whose response does not gate measured content: 404 `{"detail":"Not found."}` (the list is in `stub_api.py`) |
| ws | `GET /ws/connect/` upgrade: 101 with `fi.auth.v1`, held open, no frames |
| preflight | any `OPTIONS`: 204 with CORS headers |
| unknown | anything else: 404, logged UNKNOWN; the walk is INVALID; the dry run STOPs on any |

Every auth route fe1202 served is kept. The stub is not changed for `auth_page_timing`: the event would go to a
PostHog host, not to 127.0.0.1:8000, and in these builds (no key) it is not sent at all, so the stub cannot see it as an
UNKNOWN path. If AUTH adds a backend call the stub does not know, the dry run lists it as UNKNOWN and STOPs.

## Files (16)

| file | role | change vs fe1202 |
|---|---|---|
| `README.md` | this file | rewritten |
| `bootstrap.sh` | Step 1 | two trees, hard-coded EXP SHAs, per-SHA fetch, placeholder list |
| `run_all.sh` | the whole lane under nohup | two trees, 10 dry / 50 measured, new budget, args_check |
| `cells.json` | trees, ports, fixture ids, seed keys, the 5 cells | TRACE and trace cells removed |
| `cells.py` | shell-facing reader of cells.json | none |
| `rule.txt` | pre-declared metrics, validity, A1-A3, report-only lines | TRACE rules removed, report-only added |
| `stub_api.py` | stub backend | none |
| `stub_selfcheck.py` | Step 3 | runs on `inapp-first-d400` (cell `trace-first-d400` no longer exists) |
| `build_tree.sh` | one tree's production build | none |
| `serve.sh` | harness nginx for the given trees | none |
| `run_walk.sh` | one walk (two passes + parse) | none |
| `lh_pass.mjs` | Lighthouse pass | none |
| `pw_pass.mjs` | timing/bytes/storage pass | none |
| `parse_walk.py` | walk validity + metrics | hero image / chunk request starts; PostHog host reason |
| `dry_report.py` | consolidated smoke/dry list | none |
| `summarize.py` | rule.txt verdicts, tables, FLAG lines | trace verdict removed; report-only lines added |

## Pitfalls (memory: vm-bench-harness-pitfalls) and how each is handled

- Fetch depth: one fetch per SHA at depth 10 (chain is 1 / 1), two ancestry checks, the direct-parent check, `chain`
  counts logged. The scratch is ONE commit on BASE.
- Disk preflight sized per step: 40 GiB at bootstrap (the run needs about 20), 12 GiB before each build, 5 GiB before
  the dry run, 4 GiB before measured walks, 2 GiB before every walk.
- Collect several rcs: `run_all.sh` and `run_walk.sh` never set `-e`; the smoke, dry and measured loops record every
  rc; each pass rc goes to `rcs.txt`; `bootstrap.sh` keeps `-e` but every guard prints a STOP line.
- Dry run before the measured phase: the 2-walk smoke after the first build, then all 10 dry walks with a single
  consolidated STOP list. The stub self-check exercises every stub route before any build.
- Blob ids, not only sha256: `results/lane-sha256.txt` has both.
- Unbounded pre-walk steps: bootstrap, every build, every pass and the stub self-check have timeouts; `budget_guard`
  stops the run if builds end after 4,140 s, and `measured_fit` if the measured phase projected from the dry walks
  cannot start its last walk by 6,840 s.

## Disk estimate

Apt about 1 GiB; repo objects at depth 10 for three tips about 1 GiB; Node + tools + Chromium about 1 GiB; yarn cache
about 2 GiB; two `node_modules` about 2-3 GiB each; two dists about 70-150 MiB each (after pruning); walks: 60
Lighthouse reports at 0.3-1 MiB plus small JSON/logs, under 100 MiB. Total about 12-16 GiB.
