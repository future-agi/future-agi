# FA follow-ups 1, fix round 3 (lens 2 changes; OME-953, OME-965)

Branch `fa/followups-1`, fast-forwarded from `f02a1b1ba5a624b2b99df474f4e63d746c475c78` (BASE, the tree lens 2 reviewed in `REVIEW-FA-FU1-FIX2.md` on `fa/followups-1-lens2` @ `eac5a994`). Never forced, no merges. Inputs passed SHA256SUMS. Author and committer on every commit: nik13 <oss@futureagi.com>; no trailers. Each commit was pushed straight after it was made.

## Findings

Severity order, one commit each. RED = the commit's tests run against the BASE product (total/passed/failed); GREEN = at the commit.

| #   | Finding           | sha                                      | Behaviour                                                                                                                                                                                                                                                                               | RED at BASE                                                                                             | GREEN          |
| --- | ----------------- | ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- | -------------- |
| 1   | MAJOR-1 (OME-965) | 348822fc2a9422f4a587254b32641dec70141bb9 | Eval movement waits while the dataset catalog is refetching, even with a cached (stale) catalog; cached chip rows stay visible. Movement reads no longer refetch on their own on focus or reconnect, so they follow the catalog's pin                                                   | `eval-movement-cold-load` 8/5/3                                                                         | 8/8/0          |
| 2   | MAJOR-2 (OME-953) | 3e627c9e779d6e4dda9589b91fa3abc563c6d655 | `useFitHeight({observeAbove})` rebuilds its watched sibling set when nodes are inserted or removed above the grid, so a sibling mounted later and then grown refits the grid                                                                                                            | `use-fit-height-above-pane` 6/5/1                                                                       | 6/6/0          |
| 3   | MINOR-3 (OME-965) | 7a5650d13d2f83198583335d085a4950ee8930a6 | Test only. A refocus right after a successful pin (queued before the observer update, and after the catalog refetch starts) does not read the new pin against itself. Commit 1's catalog sequencing is enough; no optimistic cache write was needed                                     | `eval-movement-pinned-compared` 4/2/2                                                                   | 4/4/0          |
| 4   | MINOR-4           | ea94b901c7080fe5872ec18ac17f159bb758979f | Test only. `ObservePage.pagerWidth` again fails on an inline full-width style on the controls, pager or range item                                                                                                                                                                      | mutation: inline `flexBasis:100%` on controls passes 3/3 with the BASE test, fails 0/3 with the new one | unmodified 3/3 |
| 5   | MINOR-5 + NIT-10  | bc16a73f6931f86974c33b0090c45d64f9f76de5 | Test only. The CSSOM scan keeps media bounds, resolves `var()` against declarations active at the same width (falling back to the nearest ancestor), detects `calc(100%)`, scans the range item, skips selectors jsdom cannot parse (`:has()`), and buckets phone rules by parsed width | see matrix below                                                                                        | unmodified 3/3 |
| 6   | MINOR-6 (OME-965) | ba6fc474fe11a7aedf56a6d38dc16421ba2c2e90 | Copy: "Run B is the pinned dataset baseline". It no longer says the other runs are compared to it                                                                                                                                                                                       | `eval-movement-pinned-compared` copy cases 2/0/2                                                        | 4/4/0          |
| 7   | MINOR-7 (hook)    | 87622fb294fa803eae3f58678239fa861a3d9843 | `useFitHeight` ignores mutations after the pane (and inside it); edits above it still refit                                                                                                                                                                                             | `use-fit-height-above-pane` 7/5/2                                                                       | 7/7/0          |
| 8   | MINOR-7 (pager)   | 0dc137fad56de1bf209671088d97ba21c037ba80 | Pager clearance ignores text/child-list changes after the pager or inside hidden content                                                                                                                                                                                                | `pager-clearance-content-change` 6/4/2 (128 rect reads vs 0)                                            | 6/6/0          |
| 9   | MINOR-8           | 9eb0fedb76650179ad1ff2d9caa7ef89c0442ba5 | Pager clearance re-measures when the style or class of an earlier sibling changes (margin-only shift); its own style writes and unrelated elements schedule nothing                                                                                                                     | 7/4/3 (margin change scheduled 0 frames)                                                                | 7/7/0          |
| 10  | NIT-9             | 0e779d3ac95204d45cfbfb80e2895ab6e08679e8 | The pager's sibling cache survives comment and later-element edits, and is reset when an element is inserted before the pager or the keyed pager itself is reinserted                                                                                                                   | 9/4/5                                                                                                   | 9/9/0          |
| —   | NIT-11            | not changed                              | See known limits                                                                                                                                                                                                                                                                        |                                                                                                         |                |

MINOR-5 mutation matrix (`ObservePage.pagerWidth`, tests passed of 3; BASE test → new test): unmodified 3→3; sm+ literal `flex-basis:100%` 0→0; inline controls `flexBasis:100%` 3→**0**; sm+ same-rule `var(--x)`=100% 3→**0**; sm+ `calc(100%)` 3→**0**; sm+ range `flex-basis:100%` 3→**0**; harmless sm+ `:has()` `color` rule 0 (SyntaxError)→**3**; `max-width: 575px` phone basis 0→**3**; sm+ `var(--x)` overridden to auto at md 3→0; range inheriting `--x:100%` from the pager 3→0; disjoint variable and basis bounds 3→3; range overriding inherited `--x` to auto 3→3.

## Method

- One GPT writer per file set in its own worktree (eval chips; `use-fit-height`; the `pagerWidth` test; `CursorGridPagination`), then one independent adversarial GPT verifier per lane that re-ran RED at BASE and GREEN at each commit and probed edge cases. Verifier rejections were fixed in one repair pass per lane:
  - MAJOR-1 and MINOR-3: the first version gated only on render, so a refocus on an already-mounted view still refetched movement in the same focus callback (4 reads). The repair stops movement from refetching on focus or reconnect and adds focus/reconnect REDs.
  - MINOR-5: `var()` lookup flattened rules across breakpoints. The repair keeps media bounds.
  - NIT-9: a keyed reorder of the pager left the cache stale. The repair resets it on reinsertion.
  - The repaired MINOR-4, MINOR-7 (pager) and MINOR-8 commits are byte-identical to the verified ones. MINOR-5 and NIT-9 after repair were checked by the repair agents' RED/GREEN runs, the census and the browser run below, not by a second verifier.
- Browser: Playwright 1.48.2, Chromium 130.0.6723.31, in the `mcr.microsoft.com/playwright:v1.48.2-jammy` container with `--network none` (not privileged), read-only tree mounts. Vite-bundled harness mounting the real DashboardLayout, FalconAIFab, ObservePage → LLMTracingView → PrimaryGraph + TraceGrid (AG Grid) + CursorGridPagination, and the routed ExperimentDataView → RunResultsView → EvalBaselineChips with the app QueryCache error handler and notistack. All HTTP mocked, synthetic data only.
- Hits: `elementFromPoint` at 9 points of Next. Click: `page.mouse.click` at Next's centre, then `pager-range` must move 1–25 → 26–50 with the route unchanged and the assistant not opened.

## Browser check (BASE f02a1b1b → tip 0e779d3a)

Observe pager. "late sibling" = after the graph reply, a 0 px element is inserted right before the Observe scroll pane, then only its CSS height changes to 48 px (lens 2 MAJOR-2 repro).

| Viewport | State                    | BASE Next y / hits / click              | Tip Next y / hits / click           |
| -------- | ------------------------ | --------------------------------------- | ----------------------------------- |
| 1440×900 | initial                  | 844–876, 9/9, pages                     | 844–876, 9/9, pages                 |
| 1440×900 | graph reply (header +40) | 844–876, 9/9, pages (grid 484→444)      | same                                |
| 1440×900 | late sibling +48         | **892–924, 3/9, click stays on 1–25**   | 844–876, 9/9, pages (grid 444→396)  |
| 768×1024 | initial / graph reply    | 968–1000, 9/9, pages                    | same                                |
| 768×1024 | late sibling +48         | **1016–1048, 3/9, click stays on 1–25** | 968–1000, 9/9, pages (grid 486→438) |
| 390×844  | initial / graph reply    | 788–820, 9/9, pages                     | same                                |
| 390×844  | late sibling +48         | **836–868, 3/9, click stays on 1–25**   | 788–820, 9/9, pages (grid 414→366)  |

Overlap of Next with the assistant button was 0×0 in every sample, and no click opened the assistant.

Experiment Data ci-summary (lens 2 MAJOR-1 repro: catalog cached with pin A and 10 s old; view baseline A, compared B and C; the refetch returns pin D after 3 s; B returns 500):

| Viewport | BASE GETs / QueryCache errors / visible error toasts | Tip           |
| -------- | ---------------------------------------------------- | ------------- |
| 1440×900 | 4 / 2 / 2                                            | **2 / 1 / 1** |
| 768×1024 | 4 / 2 / 2                                            | **2 / 1 / 1** |
| 390×844  | 4 / 2 / 2                                            | **2 / 1 / 1** |

Pinned compared run (B pinned, view baseline A): 1 GET (C only), 0 errors, 0 toasts on both trees at every width. The sentence changes from "Run B is the pinned baseline; the other runs are compared to it" to "Run B is the pinned dataset baseline". The legend still says "Diff vs baseline Run A".

Files here: `<scenario>-<WxH>-<base|tip>.png` (15 per arm), `base-metrics.json`, `tip-metrics.json`.

## Tests

Census: every `*.test|spec.*` file under the touched folders plus the one other file that imports `CursorGridPagination` (`agents/CallLogs/__tests__/CallLogsGrid.pagerRange.test.jsx`). One file per vitest run (`--maxWorkers=1`, JSON reporter), at BASE `f02a1b1b` and at the tip `0e779d3a` (the last product commit; the evidence commits change no code). Tests are compared by id (file + full name). The hooks, results and `api/develop` arm ran on a tree that matches the tip for those folders byte for byte (`git diff 3994e13c 0e779d3a` on them is empty).

| Suite (folder)                                | BASE files / total / passed / failed | Tip files / total / passed / failed |
| --------------------------------------------- | ------------------------------------ | ----------------------------------- |
| `src/hooks`                                   | 14 / 168 / 168 / 0                   | 14 / 170 / 170 / 0                  |
| `src/sections/experiment-detail/results`      | 102 / 776 / 776 / 0                  | 102 / 781 / 781 / 0                 |
| `src/api/develop`                             | 35 / 329 / 329 / 0                   | 35 / 329 / 329 / 0                  |
| `src/sections/projects/__tests__`             | 26 / 256 / 256 / 0                   | 26 / 256 / 256 / 0                  |
| `src/sections/projects/LLMTracing`            | 171 / 2216 / 2216 / 0                | 171 / 2222 / 2222 / 0               |
| `agents/CallLogs/.../CallLogsGrid.pagerRange` | 1 / 4 / 4 / 0                        | 1 / 4 / 4 / 0                       |
| **All**                                       | **349 / 3749 / 3749 / 0**            | **349 / 3762 / 3762 / 0**           |

- **PASS_TO_FAIL by id: EMPTY.** NEW failures: none. No file has 0 tests or a load/collect error at either tree, every run exited 0, and no count drifts below BASE.
- 13 new ids, all passing: 3 in `eval-movement-cold-load`, 2 in `use-fit-height-above-pane`, 2 in `eval-movement-pinned-compared`, and 6 in `pager-clearance-content-change`. The `ObservePage.pagerWidth` ids are unchanged (3/3).

## Static checks and secrets

- eslint on the 9 touched JS/JSX files at the tip: 0 errors, 0 warnings. `prettier --check`: clean.
- gitleaks v8.21.2 (`zricethezav/gitleaks:v8.21.2`, `--network none`): `gitleaks git --log-opts=f02a1b1b..HEAD`. 11 commits scanned (the 10 fix commits and the first evidence commit): no leaks found. All commits: author and committer nik13 <oss@futureagi.com>, no trailers (`git interpret-trailers --parse` is empty), 0 merges.
- Touched paths: `frontend/src/api/develop/eval-movement.js`, `frontend/src/hooks/use-fit-height.js`, `frontend/src/sections/experiment-detail/results/EvalBaselineChips.jsx`, `frontend/src/sections/projects/LLMTracing/CursorGridPagination.jsx`, 5 test files, and this folder. No backend or excluded paths.

## Known limits

- **NIT-11 (pre-existing), not changed.** At 360×780, more than about +70 px above the pane hits the `min = 320` floor in `use-fit-height.js`, so Next can still fall below the fold. Next step: decide with design whether the floor should give way on short phones (for example `min: Math.min(320, innerHeight * 0.4)`), and add a 360×780 +70 px browser case.
- MINOR-5 and NIT-9 were rebuilt in the repair pass and had no second independent verifier. They are covered by the repair agents' RED/GREEN runs, the census and the tip browser run.
