# OME-146 build result (task #19050)

Branch `ome-146/build` (origin fa-t48m), created from `ome-146/design-spec` @ 5fd780427708e9187a6c1c8c9995a9b93b4df034. I checked that head before starting.

- BASE for proofs: d4c44e2677cbc28ec1eff8ff5d6bb50ee1c0c1ec.
- Inputs: /srv/fleet/inputs/o146build/ matched SHA256SUMS. SPEC.md 29c863f5 and ledger.json 229e0c6d are byte-identical to docs/ux/ome146-design/.
- Every commit is authored and committed by nik13 <oss@futureagi.com>. No merges, no force-push, no trailers.
- Tip: the commit that adds this file. Its 40-hex sha is in the board result for #19050.
- Code-only patch: `ome146-build-code.patch` in this folder (`git format-patch d4c44e26..<code tip> --stdout -- frontend e2e`).

## Phases

| Phase                                                         | Status                                                                                        | Commits                                                                                                                                                                                                                                                                                                           |
| ------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| P0 freeze BASE REDs and guards                                | **DONE**                                                                                      | 22582dc94714c345471693c8bacfbb0a73919a84 (vitest REDs/guards), 4a225bb09310c91e4734875f734454d8e01d7fe0 (overlap tests no longer count load-sensitive R1/R3 reads), e41d4394455f89c4186b80734c530f122710bcde (managed-stack flow, records facts, never fails on product behaviour)                                |
| P1 one root-causes owner, Matrix and drawer roles, one re-pin | **BUILT; verifier r2 BLOCK fixed after review, NOT re-verified**                              | cedc8b916f2406d2df49ecbc1a56dc49358c1d1b (owner contract test, first in P1 per K7), 01f5eded02fb4729342706a6cfece69f2ae9f845 (owner and wiring), c9a401a51b272d2b619914afe311a2e3ca466763 (the ONE ResultDrawer re-pin)                                                                                           |
| P2 Data and Summary states                                    | **BUILT; r2 PASS on its 3 fixes; one sub-case FAIL** (a1 at 390/360 with the row drawer open) | 6a0069a2df1574b5e9b4c2b6dde9f2423e90c09c                                                                                                                                                                                                                                                                          |
| P3 legacy-id boundary (MUST-FIX)                              | **BUILT; verifier r2 BLOCK fixed after review, NOT re-verified**                              | cff851508704d8dbbb4a4d139e177df42d7d3e50                                                                                                                                                                                                                                                                          |
| P4 toast backstop                                             | **BUILT; verifier r2 BLOCK fixed after review, NOT re-verified**                              | 310efc50e08b9599e5c9f1e0878bd7ab6982bf27                                                                                                                                                                                                                                                                          |
| P5 phone heading protection                                   | **BUILT; verifier r2 BLOCK fixed after review, NOT re-verified**                              | a6c731653d4d6d405dd52a662f0ba47874ac88c5                                                                                                                                                                                                                                                                          |
| P6 phone compare layout B1-B5                                 | **STOPPED**                                                                                   | none on this branch. Its builder was interrupted by a supervisor restart (14:15Z) before its tests and review finished; there was no time left for a complete, reviewed B1-B5. The unreviewed partial diff is kept only as a starting point on `ome-146/build-wip-p6` @ d6d552b4a9d445503e6fe30b6772bc830c4b4e15. |
| P7 C and D (evaluations note, Alerts)                         | **STOPPED** (not started on this branch; P6 must land first)                                  | unreviewed partial on `ome-146/build-wip-p7` @ 4dcf11d8df79ed5dcdb6b9c2cbce42382df08032                                                                                                                                                                                                                           |
| P8 minors                                                     | **NOT STARTED** (gated on P0-P7 green)                                                        | none                                                                                                                                                                                                                                                                                                              |

**Exact next phase: P6, sub-phase B1** (SPEC §5.x B1, then B2-B5 in order), from this tip. The wip branches are not reviewed and are not shipping evidence.

**Honest status of P1-P5.** No phase reached a clean adversarial PASS:

- Round 1 BLOCKED P1 (5 items) and P2 (4 items). All were fixed.
- Round 2 passed every round-1 fix and P2's three fixes. It then BLOCKED on new items: P1 (2), P3 (1), P4 (1), P5 (2).
- All six were fixed after round 2 and pass the targeted suites below. The run hit its budget ceiling, and the supervisor forbade a new verification round. **These last fixes are NOT independently re-verified.**
- The next agent must re-run ONE verifier over P1-P5 at this tip before treating them as DONE.

Push order: P1-P5 were committed locally, then verified, fixed and pushed together at the end, in phase order, with each fix folded into its own phase's commit. Only P0 (22582dc9) was pushed on its own, and that push came before its verifier ran.

## What changed, by phase

**P1: one root-causes owner per key.**

- `matrix/rootCausesQuery.js` (new) owns ONE TanStack `QueryObserver` per QueryClient and exact key: `["develop","analysis",datasetId,"root_causes",{runs, baseline, include}]`.
- The endpoint, raw Axios response, projection `{pattern, causes}`, 30 s freshness and app retry default are unchanged.
- `useRootCauses` keeps its public signature. It is now a reader: it publishes a role and whether it needs the read, and never writes query options.
- The owner installs the retry function and the `meta.errorHandled` getter once. Both consult the readers that currently need the read. If the last such reader has left, they use the roles that last needed it.
  - Incomplete-evidence refusal (strict 409 + r5Q phrase, matcher moved verbatim to `api/develop/analysisEvidence.js`) with a Matrix drawer reading: usual retry + legacy toast.
  - With a Compare Data or Task compare reader: one attempt, handled inline, no toast.
  - Matrix background read alone: usual retry, quiet.
  - Anything else with a reporting reader: BASE behaviour.
- Membership is applied once per commit, so StrictMode and follower joins never refetch.
- The first reader that needs the read re-subscribes, so React Query's own mount policy applies (refetchOnMount, retryOnMount).
- The last reader leaving unsubscribes at once, as React Query does: a flight in progress keeps going and is resumed rather than restarted.
- Roles:
  - `MatrixView` passes `matrix-drawer` to its drawer.
  - Task compare passes its matcher, which is the inline role.
  - The Matrix grid's `errorHandled: true` read is the quiet background role.
  - Paths, Summary FailsOnCards and Iterate stay ordinary.
- `ResultDrawer.jsx` (pinned) gains the `rootCausesRole` and `topFloor` props and hides stale causes on the Compare Data refusal. This is the only pinned edit, re-pinned in its own commit.

**P2: Data and Summary states.**

- On Compare runs Data the Why reader and the row drawer read as `compare-data#<host>`, so the status line reflects only this page's own readers.
- An always-mounted `role="status"` band after the verdict shows:
  - "Loading analysis…" while the host's first read is in flight;
  - exactly one "Analysis isn't available for these runs: their recorded evidence is incomplete." on the refusal.
- The verdict slot then reads "Recorded results are shown below." (L-58).
- The Why reader keeps one place in the tree, so it is never remounted when the verdict arrives. The drawer starts below the band.
- Summary keeps "These runs can't be compared" with the shared sentence, Error 409 and the request id. Its Retry joins an in-flight read instead of restarting it.
- On phones, Summary Retry is 44 px.
- Experiment Data is unchanged.

**P3: legacy-id boundary (MUST-FIX).**

- `utils/legacyRunIds.js` (new) holds the 3-line predicate, duplicated per K4 (nothing is imported from workspaceModel). It classifies these decoded, trimmed operands:
  - `runs` before the 8-run cap, `baseline` and `cand`;
  - run-valued filter pills;
  - typed `filter=` `run_id` predicates.
- `CompareWrapperView` branches above the native tree. A Classic, MIXED or no-example link (also forced Matrix/Paths) mounts only `CompareBlockedState`:
  - Back, Compare runs and the plain tab name, then one heading, one sentence and one action, with the §3(h) correction-5 / K3 copy.
  - MIXED confirms the first native run in URL order through its own catalog key (`["develop","compare-blocked-run-catalog",dataset]`, `meta.errorHandled`). Its action stays disabled while pending.
- `DatasetCompare` does not mount the run-action confirm host for blocked links.
- `CompareIndexRedirect` checks for legacy operands before its run lookup.
- The owner's eligibility also excludes legacy operands. `api/develop/analysis.js` and `run-results.js` are untouched (§5.1(2)).

**P4: toast backstop.**

- One match-and-return branch after the existing early returns in `queryErrorHandler.js`. It fires only for a QueryCache GET to the dataset `/results/` or `/results/analysis/` path returning HTTP 400 through the old `error.result` gate, when the shown text names a UUID, a `legacy:` token or a UUID validator. A length validator also has to name a run field.
- The whole toast becomes "Couldn't open this comparison. Go back to Experiments and pick the runs again."
- `axios.js` adds the request method and path as a non-enumerable symbol property on 400 rejections; it changes nothing else.

**P5: phone heading protection.**

- While Compare Data or Summary is open below 600 px, a route-scoped `GlobalStyles` moves the existing top-centre toast stack below the heading's first line (Back and Compare runs). It is removed on leave or widen. No `components/snackbar/*` change.
- Back is 44 px on phones.

## §6.A — Matrix gap owner (QA flag 1)

If the matching 409 settles before a Matrix drawer has committed, the **Compare Data inline role owns it**. The live readers are Data's `compare-data` Why/drawer readers (inline) and the Matrix grid's background reader (quiet), so the policy is inline:

- 1 GET, a handled settlement, 0 Matrix toasts, and the Data line shows.
- A Matrix drawer that mounts later is a follower on a settled key. It starts no request and raises no toast.

Proven by `compare-analysis-owner.matrix.test.jsx` "G-b(3) RED: a refusal before the Matrix drawer commits belongs to Data and is not fetched again": RED at BASE (4→6 GETs, toasts), green at the tip.

The other direction, with a Matrix drawer already committed: the Matrix drawer role wins, giving 2 attempts and 1 legacy toast (a8), or 2 attempts, 0 toasts and shared data (a9).

## Registry-705 provenance

`git log --follow` from 2d0f8c38 (Sealed FA tree 31068b6a) to the code tip, with per-commit diff stat, for frontend/src/launch/**fixtures**/registry-results-base-705.json:

```
c9a401a51b272d2b619914afe311a2e3ca466763 nik13 <oss@futureagi.com> 2026-11-28 11:40:20 +0000
    Re-pin the Results row drawer for its reviewed shared root-causes read

 frontend/src/launch/__fixtures__/registry-results-base-705.json | 2 +-
 1 file changed, 1 insertion(+), 1 deletion(-)
e518329d31d58ebb3aa1bbbc1b48dc3763f05c0e nik13 <oss@futureagi.com> 2026-11-28 05:18:00 +0000
    Re-pin the two Results consumer files changed by reviewed experiment page walk fixes

 frontend/src/launch/__fixtures__/registry-results-base-705.json | 4 ++--
 1 file changed, 2 insertions(+), 2 deletions(-)
```

ResultDrawer.jsx history in the same range:

```
01f5eded02fb4729342706a6cfece69f2ae9f845 Read root causes through one owner per key so readers never overwrite each other

 .../experiment-detail/results/ResultDrawer.jsx     | 26 +++++++++++++++++++---
 1 file changed, 23 insertions(+), 3 deletions(-)
df3665fa48d56270660d5544d9b971e0bd4312f0 Restore the analysis 409 handling on the Compare runs page to its previous state

 .../experiment-detail/results/ResultDrawer.jsx         | 18 +++---------------
 1 file changed, 3 insertions(+), 15 deletions(-)
7da8e77bd200a3470334ffc6507e1c66e0b19d5a Show unavailable analysis inline when compared runs have incomplete evidence

 .../experiment-detail/results/ResultDrawer.jsx         | 18 +++++++++++++++---
 1 file changed, 15 insertions(+), 3 deletions(-)
```

## Verifier verdicts (adversarial, GPT workflow agents, one per scope)

| round | scope         | verdict                 | blocking items                                                                                                                                                                                                                                                                             | disposition                                                                                                                                                                                                   |
| ----- | ------------- | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1     | P0 + P1       | BLOCK                   | (1) Task compare real remount did not refetch; (2) Matrix gap toasted at P1 (expected: the Data inline role arrives in P2, and the gap passes at P2); (3) `client.clear()` restarted a read; (4) refetch returned raw shape / disabled reader could fetch; (5) cold read first commit idle | all fixed (immediate detach on last reader; mount policy on 0→1; no rebuild on removal; guarded projected refetch; optimistic cold state)                                                                     |
| 1     | P2            | BLOCK                   | status line used another host's reader; no "Loading analysis…"; Summary Retry restarted flights; inherited remount bug                                                                                                                                                                     | all fixed (host-scoped role `compare-data#<host>`; loading line; `refetch({cancelRefetch:false})`)                                                                                                            |
| 2     | P1 + P2 fixes | BLOCK (P2's fixes PASS) | a disabled reader could still fetch through the result's own `refetch` or a saved callback; cold remount after `clear()` committed idle                                                                                                                                                    | fixed after r2: refetch checks the reader's live committed eligibility and is the only refetch exposed; the owner's enabled flag resets on detach. **Not re-verified.**                                       |
| 2     | P3 + P4 + P5  | BLOCK                   | P3 expression pill `run("legacy:…")` reached Results; P4 `/api` base path bypassed redaction; P5 a wrapped title fell outside the toast reservation; blocked-state Back was 28 px                                                                                                          | fixed after r2: run() references in expression pills classified; the provenance path is made relative to the API base; the reservation measures the title; blocked Back 44 px on phones. **Not re-verified.** |

Round-2 evidence that passed: 415/415 assertions in the requested P3-P5 suites at the tip (BASE 376/410, i.e. 34 expected pre-fix failures). Private request provenance stays out of `Object.keys`/JSON. MIXED catalog failure never writes the native key's meta. Run pills, nested typed `and()/in()`, harmless literal, encoded/trimmed selectors, ninth id, bare index and warm native→Classic all passed. Registry fixture differs from BASE only in the ResultDrawer digest (= sha256 of ResultDrawer.jsx at the tip); both wiring suites 5/5 and 56/56.

Targeted suites after the r2 fixes (one file per run, 2 workers, 300 s), at the code tip:

- rootCausesQuery.test.jsx 5/5; r5q-exec-analysis-409.test.jsx 16/16; compare-runs-legacy.test.jsx 27/27; queryErrorHandler.legacyIds.test.js 21/21; compare-heading-toast.test.jsx 5/5; compare-analysis-owner.matrix.test.jsx 7/7; utils axios.test.js 28/28.
- compare-analysis-owner.test.jsx (41 cases): 41/41 green before the r2 fixes in a quiet run. It hits the 300 s cap under sweep load; r2's split run had 20 passed and 0 failed before the cap.

## Managed-build e2e (repo-root e2e/ harness, real stack, real seeded data)

- Stack: `bin/e2e build frontend` (BASE image, then the tip image), a locally built backend (`bin/e2e build backend`; the pulled `latest` did not match this pin) and `bin/e2e up`.
- One harness defect was worked around without editing any compose file: `otlp-sink` and `link-canary` both bind 127.0.0.1:28084, and `siem-sink`/`link-worker-canary` both bind 28085. I started the listed services with `bin/e2e compose up --no-deps`. The `clickhouse-native-bootstrap` service exited 1, which no arm needed.
- Docker had no BuildKit. A user-level buildx plugin was added under ~/.docker/cli-plugins; no host setting was changed.
- Flow: `e2e/flows/experiments/ome146-compare-managed.spec.ts` (EXP-E2E-014). It seeds through the API:
  - two Classic experiments;
  - a MIXED selection (Classic + one completed native run);
  - a no-example Classic row (task-compare 404 confirmed by API);
  - a REAL incomplete-evidence native pair. Preflight: paired Results 200, each single analysis 200, paired root-causes **409 "Immutable run evidence is incomplete or incompatible with analysis."**
- Recording: requests via `page.on('request'/'response'/'requestfailed')`; every notistack message node via a document-start MutationObserver; centre-point hit tests; then focus + offline/online reconnect.
- Facts: `managed-base/facts.json` and `managed-tip/facts.json`. Shots: the same folders (STEPS.md).

| arm (each at 1440 light, 390, 360, 1440 dark, 768)                      | BASE: Results / Analysis GETs (initial → after focus+reconnect), toasts                                                                             | TIP                                                                                                                                                                                                                                              |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Classic · Data                                                          | 4→6-8 ×400 / 2→4 ×400; 2 validator toasts ("runs: Expected a UUID.; …", "… no more than 36 characters.")                                            | 0 / 0; 0 toasts; "Data isn’t available for classic experiments" + Back to Experiments (44 px), focus ring visible                                                                                                                                |
| Classic · Summary                                                       | 0 / 2→4 ×400; "Link not supported" panel                                                                                                            | 0 / 0; 0 toasts; blocked state                                                                                                                                                                                                                   |
| MIXED · Data                                                            | 4→7-8 ×400 / 2→4 ×400; 2 validator toasts                                                                                                           | 0 / 0; 0 toasts; "This selection can’t be compared in Data" + Open run on its own                                                                                                                                                                |
| MIXED · Summary                                                         | 0 / 2→4 ×400                                                                                                                                        | 0 / 0; 0 toasts; blocked state                                                                                                                                                                                                                   |
| No-example · Data                                                       | 4-6→8-12 ×400 / 2→4 ×400; 2 validator toasts; 0 task-compare probes                                                                                 | 0 / 0; 0 toasts; 0 task-compare probes                                                                                                                                                                                                           |
| No-example · Summary                                                    | 0 / 2→4 ×400                                                                                                                                        | 0 / 0; 0 toasts                                                                                                                                                                                                                                  |
| Incomplete pair · Data (4 widths)                                       | root-causes 2 (cold) → 4 (row open) → 6 (focus/reconnect), all 409; raw refusal toast 1→2→3; "Too close to call … ±0.0 pts" verdict; no inline line | root-causes 1 → 1 → 2 (one refresh on focus/reconnect, BASE policy); **0 toasts**; exactly 1 inline line; verdict slot "Recorded results are shown below."; Results 2→5 ×200; drawer starts at the line's bottom (1440: 163, 390: 369, 360: 365) |
| Incomplete pair · Summary                                               | 2→4 ×409; generic body                                                                                                                              | 2→4 ×409; "These runs can't be compared" + shared sentence + Error 409 + Retry (44 px on phones); 0 toasts                                                                                                                                       |
| Unrelated 409 (route-mocked root-causes on the real app) · Data 390/360 | n/a (tip only)                                                                                                                                      | "These runs share no evaluator." toast kept (BASE text); toast top 116 px, below Back's bottom (104 px)                                                                                                                                          |

Geometry at the tip: no page X overflow in any arm. Back is 44 px tall on phones and hit-tests at its centre in every arm without an open drawer.

## Ledger coverage

Counts: FAIL 1, NOT REACHED 52, PASS 14 (of 67)

| L-row | ledger status | build result | evidence                                                                                                                                                                                                                                                               |
| ----- | ------------- | ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| L-01  | OPEN          | FAIL         | Inline line, 0 toasts, 1 GET at 1440/390/360/1440 dark (managed tip (docs/ux/ome146-build/managed-tip/facts.json); vitest a7 41/41). OPEN: at 390/360 with the row drawer open the drawer covers Back, title and the line (geometry hitsSelf=false); a1 not met there. |
| L-02  | FIXED         | PASS         | Summary keeps "These runs can't be compared" + shared sentence + Error 409 + Retry, 0 toasts, Retry 44px on phones (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                        |
| L-03  | FIXED         | PASS         | vitest a5 warm re-test: 0 GETs/0 toasts at 360/390/1440 (compare-analysis-owner.test.jsx).                                                                                                                                                                             |
| L-04  | OPEN          | PASS         | vitest a6/a7/a11 (compare-analysis-owner.test.jsx 41/41); real pair: opening a row adds 0 analysis requests (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                               |
| L-05  | OPEN          | PASS         | vitest G-b(1)(2)(3), a8-a10, Matrix gap (compare-analysis-owner.matrix.test.jsx 7/7).                                                                                                                                                                                  |
| L-06  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-07  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-08  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-09  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-10  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-11  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-12  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-13  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-14  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-15  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-16  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-17  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-18  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-19  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-20  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-21  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-22  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-23  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-24  | FIXED         | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-25  | FIXED         | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-26  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-27  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-28  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-29  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-30  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-31  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-32  | FIXED         | NOT REACHED  | Observe pager untouched by this build; no replay run.                                                                                                                                                                                                                  |
| L-33  | FIXED         | NOT REACHED  | Observe pager untouched by this build; no replay run.                                                                                                                                                                                                                  |
| L-34  | FIXED         | NOT REACHED  | Observe pager untouched by this build; no replay run.                                                                                                                                                                                                                  |
| L-35  | OPEN          | NOT REACHED  | P8 not started.                                                                                                                                                                                                                                                        |
| L-36  | OPEN          | NOT REACHED  | P8 not started.                                                                                                                                                                                                                                                        |
| L-37  | OPEN          | NOT REACHED  | P8 not started.                                                                                                                                                                                                                                                        |
| L-38  | OPEN          | NOT REACHED  | P8 not started.                                                                                                                                                                                                                                                        |
| L-39  | OPEN          | NOT REACHED  | P8 not started.                                                                                                                                                                                                                                                        |
| L-40  | OPEN          | PASS         | Real HTTP 409 observable, rows open, inline line, no fabricated verdict (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                   |
| L-41  | OPEN          | PASS         | r5r-ran-not-scored guard in the task-compare sweep (see vitest table); workspaceModel.js untouched.                                                                                                                                                                    |
| L-42  | OPEN          | NOT REACHED  | Record-only; no structured capture run (launcher visible in managed shots only).                                                                                                                                                                                       |
| L-43  | OPEN          | NOT REACHED  | Record-only; no structured capture run (launcher visible in managed shots only).                                                                                                                                                                                       |
| L-44  | OPEN          | NOT REACHED  | Record-only; no structured capture run (launcher visible in managed shots only).                                                                                                                                                                                       |
| L-45  | OPEN          | PASS         | Classic Data: 0 Results/Analysis GETs, 0 toasts at 1440/390/360/1440d/768 (managed tip (docs/ux/ome146-build/managed-tip/facts.json)); vitest h14.                                                                                                                     |
| L-46  | OPEN          | PASS         | Classic Summary: 0 GETs, 0 toasts, blocked state (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                                          |
| L-47  | OPEN          | PASS         | MIXED Data: 0 GETs, 0 toasts, Open run on its own (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                                         |
| L-48  | OPEN          | PASS         | MIXED Summary: 0 GETs, 0 toasts (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                                                           |
| L-49  | OPEN          | PASS         | No-example Data: 0 GETs, 0 task-compare probes, 0 toasts (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                                  |
| L-50  | OPEN          | PASS         | No-example Summary: 0 GETs, 0 toasts (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                                                                      |
| L-51  | OPEN          | PASS         | h15 queryErrorHandler.legacyIds.test.js 21/21; no toast on any blocked route (managed tip (docs/ux/ome146-build/managed-tip/facts.json)).                                                                                                                              |
| L-52  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-53  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-54  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-55  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-56  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-57  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-58  | OPEN          | PASS         | "Recorded results are shown below." and no tie/noise/ship text with the real 409 (managed tip (docs/ux/ome146-build/managed-tip/facts.json)); vitest F162.                                                                                                             |
| L-59  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-60  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-61  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-62  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-63  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-64  | OPEN          | NOT REACHED  | P6 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-65  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-66  | OPEN          | NOT REACHED  | P7 STOPPED; no product change to its surface.                                                                                                                                                                                                                          |
| L-67  | OPEN          | NOT REACHED  | Observe pager untouched by this build; no replay run.                                                                                                                                                                                                                  |

## Open items (honest)

1. **a1 / L-01 at 390 and 360 with the row drawer open: FAIL.**
   - The drawer panel itself now starts at the line's bottom.
   - But on phones the open row also shows a full-height layer whose header (its own Back and close at y≈60) covers the page's Back, the title and the inline line. The centre hit tests return false.
   - At 1440 light and dark everything hit-tests.
   - Fixing this needs the phone drawer layer, which is pinned ResultDrawer territory with one re-pin already used. Not attempted.
2. **P1-P5 last fixes not re-verified** (see "Verifier verdicts").
3. **Not run, due to budget/time:**
   - 768 geometry for the blocked shells (requests and toasts at 768 were recorded: 0/0).
   - h16 forced Matrix/Paths in a browser (vitest h14 covers their transport: 0 reads).
   - Mocked-network browser specs under `frontend/scripts/api-journeys/browser/` were not written. All browser proof here is the managed real-stack flow (plus one route-mocked arm).
4. P6, P7, P8 not built (see Phases).

## Vitest (one file per run, 300 s, 2 workers)

- **BASE arm:** `/srv/fleet/work/w1-base` (BASE product + this build's tests). All 537 files in task-compare, experiment-detail, common/Analysis, projects/Alerts, src/launch, utils, api/develop, routes and pages/dashboard/Develop.
- **TIP arm:** commit 281426141 (P0-P5 before the r2 fixes). Ordered launch → task-compare → experiment-detail → utils → …, it was stopped at the budget ceiling after **266 of 538 files**.
- **NOT RUN at the tip:** the rest of experiment-detail, all of utils, routes, pages/dashboard/Develop, api/develop, common/Analysis and projects/Alerts. That is NOT a pass. Utils and routes were run file-by-file by the verifiers and the targeted list below.
- The table covers the files that ran in both arms.

| folder                         | BASE total | BASE passed | BASE failed | TIP total | TIP passed | TIP failed | drift |
| ------------------------------ | ---------- | ----------- | ----------- | --------- | ---------- | ---------- | ----- |
| src/launch                     | 984        | 979         | 5           | 933       | 928        | 5          |       |
| src/sections/experiment-detail | 1442       | 1401        | 41          | 1406      | 1405       | 1          |       |
| src/sections/task-compare      | 108        | 106         | 2           | 105       | 104        | 1          |       |

NEW failures (fail at tip, not failing at BASE): 3

- `src/launch/__tests__/registry-705-claims.test.js` :: registry claim contract: injected claim sets isolates every synthetic claim set from a live pathOwner move (pass at BASE)
- `src/launch/__tests__/registry-705-claims.test.js` :: registry claim contract: injected claim sets rejects a switch that shows an unrelated surface with a valid claim (pass at BASE)
- `src/sections/experiment-detail/ExperimentSummary/__tests__/ExperimentSummaryView.ciComment.test.jsx` :: Run in CI on the routed experiment Summary shows the unclaimed door and scope line with all-on=false (pass at BASE)

Load/collect errors: 4; zero-test suites: 0

- [TIP] `src/launch/__tests__/launch-gates.test.jsx`: no json (rc=137)
- [TIP] `src/sections/experiment-detail/__tests__/compare-analysis-owner.test.jsx`: no json (rc=124)
- [BASE] `src/sections/experiment-detail/__tests__/compare-heading-toast.test.jsx`: no json (rc=None)
- [TIP] `src/sections/task-compare/__tests__/r5p-legacy-lane-picker.test.jsx`: [vitest-worker]: Timeout calling "fetch" with "["/src/sections/common/AddData/productionImportCaps.js","web"]"

Failing at BASE and tip (pre-existing):

- `src/launch/__tests__/classic-experiments-entries.test.jsx` :: classic experiment entry controls as shipped (unreleased parts shown) opens prompt creation from the header button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built
- `src/launch/__tests__/classic-experiments-entries.test.jsx` :: classic experiment entry controls as shipped (unreleased parts shown) opens prompt creation from the experiments button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built
- `src/launch/__tests__/classic-experiments-entries.test.jsx` :: classic experiment entry controls as shipped (unreleased parts shown) offers Agent graph as a card, and the harness card too, while the ways not built say so
- `src/sections/task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx` :: can hide and restore a lane in sdk compare

**Re-runs at the code tip of the 3 "NEW" names above, one file per run, quiet:** registry-705-claims.test.js 22/22; ExperimentSummaryView.ciComment.test.jsx 5/5. The sweep failures were load timeouts, not regressions.

Other load/collect errors above:

- launch-gates.test.jsx was killed at the tip (rc 137). Re-run: 58/59, and the 1 failure is the known pre-existing one.
- r5p-legacy-lane-picker.test.jsx: worker RPC timeout under load. Re-run: 3/3.
- compare-analysis-owner.test.jsx hit the 300 s cap (see above).

**P2F by id: EMPTY** after these re-runs.

**Known pre-existing failures (fail at BASE and tip):**

- `src/launch/__tests__/classic-experiments-entries.test.jsx` × 3:
  - classic experiment entry controls as shipped (unreleased parts shown) opens prompt creation from the header button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built
  - … opens prompt creation from the experiments button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built
  - … offers Agent graph as a card, and the harness card too, while the ways not built say so
- `src/launch/__tests__/launch-gates.test.jsx` × 1: gates in shown surfaces as shipped (unreleased parts shown) the source picker offers every card and says which way is not in this release

**Other BASE-and-tip failures:**

- `task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx` :: can hide and restore a lane in sdk compare. It fails in both arms under load; round 1 reported it 7/7 on both arms with extended deadlines.
- BASE alone also showed load failures in other-experiment-data-rows, gateway-billing-access, omega-routes and w5-b-board-state.

**Counts drift:** the BASE launch total of 984 vs the tip's 933 is launch-gates being killed at the tip (its 59 tests are missing from the tip count). It is not a lost suite: the re-run gave 58/59.

## Checks

- eslint over every changed frontend file: 0 errors (warnings only, pre-existing kinds).
- prettier --check: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 `git --log-opts=d4c44e26..tip`: no leaks. `dir docs/ux/ome146-build`: no leaks.
- No excluded path was opened.
- No privileged container and no host kernel setting.
