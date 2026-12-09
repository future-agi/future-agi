# OME-28 spec r2: changes against review r1

- Review: `/srv/fleet/inputs/o28spec2/REVIEW-R1.md` (QA lane review r1 of SPEC 84927654 at 90558aa6, READY-WITH-FIXES).
- Base: `ome-28/design-spec` @ `90558aa644aeb44490af224de688495f343c3c98`. Docs only; no product code. Code reads at a439f7fd (the build under design; this branch adds only docs on top).
- "Before" = line numbers in SPEC.md at 90558aa6 (the review's numbering). "After" = line numbers in SPEC.md at this branch head.
- Measurements are code reads (file:line at a439f7fd) and font-file metrics; nothing was run in a browser and no stack was started on the spec VM (no Docker, no node_modules).

| item                                                                     | verdict                                                                                | SPEC before                          | SPEC after                                                                                                                     | commit                                               |
| ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------- |
| P1-A OBS-E2E-037 proof                                                   | RESOLVED                                                                               | 77, 143, 206, 214, 221, 230          | 77 (b9de7fad cause), 182-199 (helper), 282 (L-00-01), 329-333 (B2-0/B2a/B2b), 393-408 (stack, command, STOP cause), 429 (risk) | b317091e5, 746890ab8                                 |
| P1-B Step 06 at 1440                                                     | RESOLVED (measured width, no label rewrite at 1440)                                    | 138, 194-195                         | 168-175, 270-271                                                                                                               | 87b77c7a5                                            |
| P1-C Step 01 graph fit                                                   | RESOLVED (one rule: 176 px sibling cap; one floor F = 0.8)                             | 80, 95-99, 104, 156, 219, 232        | 81, 96-107, 111-113, 231, 341, 431                                                                                             | c62c3a5ea, 746890ab8                                 |
| P1-D Scrollers                                                           | RESOLVED (phone: drawer detail wrapper only; 1440: unchanged, L-02-11 deferred)        | 36, 88, 121, 125, 171, 175, 218, 231 | 37, 89, 139-151, 247, 251, 337-338, 430                                                                                        | f99a58566                                            |
| P2-a B1 exact algorithm + test table + graph-root GUARD                  | RESOLVED                                                                               | 10, 25, 104, 146, 164, 213           | 10, 26 (ledger row), 289-328 (algorithm, maxChars table, RED table), 202 (NameCell 390), 240 (GUARD acceptance)                | a083b0da9                                            |
| P2-b jsdom layout rows: P bounding boxes binding                         | RESOLVED                                                                               | 152, 165-170, 196, 200, 204          | 227, rows 241, 243-244, 253, 257, 272, 276, 280                                                                                | a083b0da9                                            |
| P2-c "atency" scroll state + scrolled acceptance                         | RESOLVED (verified: tiles shot is byte-identical to the scrolled shot)                 | 139, 198                             | 176-178, 274                                                                                                                   | a083b0da9                                            |
| P2-d one commit home for "fail"→"Fail"                                   | RESOLVED (B6c, with e2e :736; locator text, no product selector; tiles stay lowercase) | 130, 203, 214, 216, 218, 234         | 156-159, 268, 279, 335, 340, 433                                                                                               | a083b0da9 (B2 line-736 mention removed in b317091e5) |
| P2-e formatUtcWindow exact output                                        | RESOLVED                                                                               | 107, 178, 215                        | 116-120, 334                                                                                                                   | a083b0da9                                            |
| P2-f e2e text locator audit                                              | RESOLVED (no unplanned locator hits; stale :766-767 toggle found and owned by B2a)     | 131, 143                             | 374-391, 160                                                                                                                   | a083b0da9                                            |
| P2-g OME-146 matrix owner files + shared helpers                         | RESOLVED                                                                               | 223                                  | 410-420, 422                                                                                                                   | a083b0da9                                            |
| P2-h proof commands, a439f7fd baseline, B8 test file, P-only guard shots | RESOLVED                                                                               | 220, 221                             | 342, 343, 351-372                                                                                                              | a083b0da9                                            |
| P2-i split B6                                                            | RESOLVED (B6a / B6b / B6c)                                                             | 218                                  | 337-340                                                                                                                        | a083b0da9                                            |
| P2-j aria-label on the announced element + keyboard focus                | RESOLVED (new §3.4)                                                                    | 104, 146                             | 206-221                                                                                                                        | a083b0da9                                            |

Commit `746890ab8` applies one self-review pass of r2: 4 lenses on gpt-6.2-sol covering P1, P2, code citations and adversarial checks. Its fixes are listed under "Self-review fixes" below. The last column names the commit that first resolved each item.

## Decisions and measurements

### P1-A: OBS-E2E-037 proof (stack decision and stated risk)

- **Stack and command.** The builder's Standalone stack, built from the build head:
  - `export E2E_STACK=standalone DOCKER_CONTEXT=default`
  - `bin/e2e build standalone`
  - `bin/e2e up`
  - `bin/e2e test flows/observe/eval-count-tiles.spec.ts --project=parallel`
  - Sources: `e2e/README.md:248-262`, `bin/e2e:378-381`, `e2e/playwright.config.ts:41-53`.
- **Why walk r4 STOPped (code read of `e2e/` without editing it).**
  - First stop: `DOCKER_CONTEXT` was unset (`e2e/lib/managed-mock.ts:492-493`).
  - Second stop: `inspectManagedMock` always adds the four walk mocks to the required services (`managed-mock.ts:450-461`; `walk-mock-contract.ts:5,25-33`). `siem-sink` is a public-network member (`public-network.ts:24-26`), so `managed-mock.ts:538-553` requires it on exactly {project default network, `e2e-public`}, with the alias `siem-sink` on default.
  - The walk VM's `siem-sink` was on `e2e-public` only (walk r4 record, line 53).
- **What makes it run.**
  - The prerequisites are an explicit `DOCKER_CONTEXT`, `DOCKER_HOST` unset, and the walk mocks attached to both networks.
  - Known conflict: the Standalone `up` list always includes `link-canary` and `link-worker-canary` (`bin/e2e:102-107`). These clash with `otlp-sink`/`siem-sink` on ports 28084/28085.
  - The only recorded green OBS-E2E-037 run (port r4 at a4f2e807, `docs/ux/ome28-port4/RESULT.md:43`) removed those canaries in an uncommitted local edit.
- **Stated risk (for the release lead's risk-accept).** No unedited launch recipe is known to pass the inspector at a439f7fd, and this docs-only pass ran no stack: the spec VM has no Docker.
  - The spec gives one rule. If the inspector STOPs or a B2 gate fails, B2b (the desktop pin) does not land, and step 06 is graded on the phone-only pin.
  - The builder may repeat port r4's local canary removal from the `up` list. It is a launch selection only, shown verbatim in the receipt and reverted afterwards.
- **Row-id helper.**
  - Pin-agnostic. Both lookups are scoped to one `.clean-data-table:visible` grid, which is asserted to be a single element.
  - `row-id` is opaque and identity-based: `traceGridRowId.js:8-19`, `spanPhysicalIdentity.js:7-34`.
  - Order: B2-0 baseline, then B2a (helper, plus the stale toggle matchers in OBS-E2E-037 `:766-767` and AGENT-E2E-001 `:312`) green on a439f7fd with the pin unchanged, then B2b (pin), green again.

### P1-B: desktop pinned name width (measured)

- Text room in a pinned name cell of width W is W − 76 px:
  - `.ag-cell-value` padding 12 + 12 (`frontend/src/styles/clean-data-table.css:119-122`);
  - NameCell `pl: 1.5` = 12 and `pr` = 40 px funnel reserve (`Renderers/NameCell.jsx:9`, `28-56`).
- Font: Inter 12 px/400 (`theme/ag-theme.js:12`, `22-24`; `NameCell.jsx:31-32`; `assets/fonts/fonts.css:68-77`).
- Seed advances, from the bundled Inter WOFF2 with kerning: answer **193.15 px**, review **189.67 px**, root **181.89 px**.
  - At the r1 rule of 200 px: 124 px of text, which shows `walk4-child-llm-ans…` / `walk4-child-llm-rev…`. They differ by one letter and neither is whole.
  - Whole names need W ≥ 270 / 266 / 258 px.
- **Decision:** desktop pin `initialWidth`/`minWidth` **280**, `maxWidth` 360. Saved widths are clamped to [280, 360] after the saved state is applied.
  - `labelKeepingDifference` is **not** applied at 1440, so desktop DOM text stays the full name, as OBS-E2E-037's exact-text lookups need.
  - Phone is 160 px fixed.

### P1-C: graph fit (measured; one rule, one floor)

- `fitBox` width is `min(248, max(96, ceil(44 + max(7.5 × chars, measure + 2))))` (`AgentGraph.jsx:828-835`, `870-881`). The **minimum card width is 96 px** and the maximum 248 px. Each seed card measures 247 px today.
- The floor **F = 0.8** is the existing `fitWholeMinZoom: 0.8` (`TraceLeftPanel.jsx:125`, checked at `AgentGraph.jsx:1591`). It is not lowered. The 0.92 at `:1567` is only height advice, which corrects r1's §2 claim.
- **Rule:** in the `fitLabels` path, a card with siblings is capped at **176 px**, with label `labelKeepingDifference(name, siblings, 17)` and a measured retry down to maxChars 5.
- Geometry: layout TB, `nodesep` 25, `ranksep` 50; sentinels 72 × 32, cards 45 px tall, so the bounds are 304 px tall. The canvas at 1440 × 900 is 344.2 px wide (`TraceDetailDrawerV2.jsx:348-351`, `1298-1311`; `TraceLeftPanel.jsx:322-326`), with padding 0.1.
- Fit zoom: today 344.2 / (1.1 × 519) = **0.60**. At the cap: 344.2 / (1.1 × 377) = **0.83**. Seed: 344.2 / (1.1 × 353) = **0.886**.
- **Root + 2 children never falls back** on a settled canvas of at least **332 × 306 px**. The default pane is about 344 × 543.
- The 390 graph uses an explicit `siblingLabels` opt-in from `TraceLeftPanel` only: maxChars 13, giving `…answer…57otr` / `…review…57otr`.
- The acceptance row L-01-01 asserts viewport zoom ≥ F = 0.8.

### P1-D: scrollers

- Phone Evals had three nested scrollers:
  - the drawer detail wrapper (`TraceDetailDrawerV2.jsx:1852-1854`);
  - the SpanDetailPane tab body (`SpanDetailPane.jsx:2489-2499`; r1's `:2649-2667` is the Evals branch inside it);
  - `evals-table-scroller` (`EvalsTabView.jsx:1176-1180`, both axes `auto`, no `maxHeight`).
- **Decision:** at < 600 px with Evals open, the drawer detail wrapper is the single scroller.
  - The shell `:2286`, the tab body `:2489-2499`, the content column `:990-999` and the scroller `:1176-1180` get responsive `xs` values. The scroller is `visible` on both axes.
  - `SpanDetailPane.jsx` is added to B6a.
- **1440: no change, stated once.** The scroller and the sticky header stay, and L-02-11 is deferred (ledger updated).

### P2 notes

- (a) Most-similar-peer prefix, segment delimiters `- _ . / :` and space, no leading token kept, maxChars ≥ 5, and maxChars per call site (17 / 13 / 32 / 46). Peers per call site, and a 14-row RED table computed from a reference implementation. New GUARD L-01-13 (graph root label), recorded in the ledger as W4-01k. Counts are now 59 entries with GUARD 12.
- (c) md5 `837a803ac7ac238e176e2f68c87d7ce0` for both `06-tiles-trace-1440-light.png` and `06-pinned-trace-1440-light-scrolled.png` at 448311e5. Walk r4 measured scrollLeft 0 → 1218 px. The acceptance now checks the first actual centre data header at scrollLeft 0 (Latency is not first in the trace order, `defaultColumns.js:14-20`) and the pinned seam in the scrolled state.
- (d) One home: B6c. That commit changes `eval-count-tiles.spec.ts:736` and `call-log-eval-columns.spec.ts:319` to "Fail" with the product change. No product selector is added, "Fail" is unique in the breakdown scope, and the tiles stay "1 pass"/"1 fail".
- (e) `formatUtcWindow(start, end)` returns exactly `Nov 28, 2026 07:18 – Nov 28, 2026 09:18` (U+2013), with "Not set" for a missing bound.
  - The header adds " (UTC)" and is unchanged.
  - Details adds " UTC" inside its own parenthesis. It shows the parenthesis only for valid bounds with end ≥ start.
- (g) The matrix owner files are `experiment-detail/matrix/useMatrixData.js` (it holds the root-causes query; no `rootCausesQuery.js` exists), `experiment-detail/matrix/MatrixView.jsx`, `experiment-detail/results/ResultDrawer.jsx` and `task-compare/**`. None imports `defaultColumns.js`, `LLMTracing/common.js`, `NameCell`, `EvalTargetGlyph`, `AgentGraph`, `DrawerHeader`, `EvalsTabView` or `sampling_selection_summary`. The transitive drawer exposure is stated in §5.
- (h) B8 test files: `sections/common/EvalsTasks/__tests__/TaskLogsView.test.jsx` (+2) and `TaskUsageTab.completedRuns.test.jsx` (+1). P checks belong to B9, `e2e/flows/observe/ome28-layout.spec.ts`. Per-folder vitest commands are given, and the B0 baseline runs at a439f7fd.

## Self-review fixes (commit 746890ab8)

- One STOP rule: an inspector STOP blocks B2b. The risk-accept covers grading the phone-only pin and cannot waive the proof.
- The canary/walk-mock port conflict and port r4's uncommitted launch edit are now stated.
- B2-0 no longer predicts the baseline result. AGENT-E2E-001 was added (stale toggle `:312` and lowercase `fail` `:319`).
- B2b owns the 160 px and 280/360 width-test rewrites, and B5 owns only renderer behaviour.
- Phone autoHeight: the outer cell padding is zeroed so the text room stays 112 px per line.
- L-06-05 acceptance: the first actual centre header at scrollLeft 0, the pinned-seam check in the scrolled state, and right-edge clipping allowed.
- The P1-C guarantee now needs both width and height (332 × 306 px). The 1.1× padding model is labelled conservative.
- The measured label retry restarts from the original name. The 390 graph change is gated by a `siblingLabels` opt-in, so the Paths graphs are unchanged.
- B1: maxChars ≥ 5 is enforced, and peers are defined per call site (Evals uses the unfiltered list).
- B3: a reversed range shows a bare "Time window".
- B6a/B6b update the existing tests they supersede: `viewSpanInView.test.jsx:69-78`, `phoneStack.test.jsx:122-126` and `layout.test.jsx:61-80`.
- B9: the fixture is spelled out, plus `@flow` catalog tagging and a keyboard pass.
- L-06-14 and L-02-11 get P checks. The EVAL overflow threshold is ≤ 1 px.
- The ledger no longer lists W4-03h in L-03-09 (W4-03h is provenance-only).

## Not done in this pass

- Nothing was run: no vitest (no `node_modules` on the spec VM), no e2e stack (no Docker), no browser. All numbers are code reads or font-file metrics.
- Review r1's P3 items that the task did not list are left for the build lane: the L-02-06 REGRESSED and L-01-05 FIXED labels, the `lockPinned` column-menu behaviour, and the Details picker format (L-03-08).
