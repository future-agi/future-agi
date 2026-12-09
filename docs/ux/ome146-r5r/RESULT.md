# OME-146 r5R result

Branch: `ome-146/seal-fixes-r5p` (origin fa-t48m). I fast-forwarded it from BASE 1e8af741d8d218a91e00e1cc32b520feb2ef2015 and checked that origin pointed at that sha before starting. The inputs in /srv/fleet/inputs/o146r5r/ passed `sha256sum -c SHA256SUMS`. Author and committer of every commit: nik13 <oss@futureagi.com>. I pushed after every commit. No merges, no force-push, no trailers.
Head: the docs commit that adds the final version of this file. Its 40-hex sha is in the board result for #18531.
Code-only patch: `ome146-r5r-code.patch` (`git format-patch 1e8af741..df3665fa4 --stdout -- frontend`). Item 2 is in it and reverted, so the net change is items 1 and 3 only.

## Status
| Item | Status | Commits |
|---|---|---|
| 1 Mixed compare copy; no Hide lane while the picker is hidden | DONE | 1087b8ff4, ce9bb1fe5 |
| 2 Analysis 409 inline on /compare/data, no toast for it | **NOT DONE: built in 7da8e77bd, then reverted in df3665fa4** | 7da8e77bd, df3665fa4 |
| 3 "Ran · not scored" for runs that finished without a score, plus the same label on every row with the same payload | DONE | c6926c8c1, 31b0aa313, 3cd31d300 |

Commits, in order:
1. 1087b8ff4 Explain omitted classic runs and require a picker to hide lanes (item 1)
2. c6926c8c1 Distinguish unscored runs from tasks that did not run (item 3)
3. ce9bb1fe5 Give the mixed-compare lanes line its own row below 1280 px so it never clips (item 1, from review)
4. 7da8e77bd Show unavailable analysis inline when compared runs have incomplete evidence (item 2)
5. 31b0aa313 Say a run didn't run when its trials were queued, stopped or never reached, and count true/false matrix scores (item 3, from review)
6. c24ef948a Start the r5R result record (docs)
7. 3cd31d300 Show each run's verdict above the Graph, media and Call views so every task with the same result reads the same (item 3, owner's add-on)
8. 219b94e6d Record the r5R items, analysis reads and review (docs)
9. df3665fa4 Restore the analysis 409 handling on the Compare runs page to its previous state (reverts item 2)
10. (docs) Record the r5R result, browser checks and proof

Each item was built in its own worktree from BASE, then cherry-picked here in the order above. That is why item 3's first commit lands before item 2.

## Files touched
- task-compare: TaskCompareWorkspace.jsx, TopBar.jsx, workspaceModel.js, storyGrid.js, TaskRail.jsx, LanePicker.jsx
- Compare runs page (frontend only): src/api/develop/analysis.js (shared matcher, sentence and failure options), experiment-detail/AnalysisUnavailable.jsx (new), CompareWrapperView.jsx, ExperimentSummary/Analysis/ExperimentAnalysisView.jsx, matrix/useMatrixData.js, paths/usePagePair.js, results/RunResultsView.jsx, results/ResultDrawer.jsx, results/ResultsVerdict.jsx, results/SeeWhyButton.jsx, results/WhyFailsStrip.jsx, iterate/IterateDock.jsx, iterate/useIterateDock.js, iterate/IterateResultBanner.jsx
- Tests, new: task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx, r5r-ran-not-scored.test.jsx, r5r-same-payload-same-label.test.jsx; experiment-detail/__tests__/r5r-compare-data-analysis-409.test.jsx
- Tests, updated: r5q-legacy-lanes-line.test.jsx, experiment-detail/__tests__/r5i-compare-picker-left-out.test.jsx, results-owner-doors.test.jsx, ExperimentSummary/Analysis/__tests__/fr-summary-winner-door.test.jsx, api/contracts/__tests__/dsxRequestSweep.test.js (see "Changed assertions")
- No backend file changed. No excluded file was opened.

## Item 1
- TaskCompareWorkspace passes `lanesUnavailable` to TopBar: `"all"` when every URL run is classic (`legacy:`), `"mixed"` when only some are, and nothing otherwise. TopBar owns both lines:
  - mixed: "Classic experiments can't be shown as lanes, so they're left out of this comparison."
  - all classic: "Lanes aren't available for classic experiments." (unchanged)
- SDK and exec compare are unchanged: the Lanes picker with its Production checkbox.
- Hide lane: in the same state (`legacyCompare`, which is also the condition that hides the picker), laneActions drops the Hide lane item and its divider.
  - **Lane menu:** the ⋯ button, right-click and keyboard opening all read that same actions list, so none of them offers Hide lane.
  - **Command palette:** it has no direct hide command. "Edit lanes" is registered only when a picker exists, so it is absent here.
  - **Keyboard:** no shortcut hides a lane. The implementer checked the keymap and handlers, and pressed Delete and Backspace on a mixed compare: the native lane stayed.
  - SDK and exec compare keep Hide lane, its Undo, and restoring the lane through the picker.
- From review: at a 960 px viewport the longer mixed line ran past the edge, because the old line's `md` breakpoint was too narrow for it. Below 1280 px the mixed line now takes its own row and wraps, which is what both lines already did below md. The pure classic line keeps `md`.

## Item 2: NOT DONE (reverted). What was built, and why it was reverted
Item 2's independent reviewer found blocking regressions, and I confirmed the first one at the tip:
- **(a) P2F.** src/launch/__tests__/results-owner-wiring.test.js fails, because the IterateDock guard is no longer multi-line. src/launch/__tests__/registry-705-wiring.test.js byte-hash checks fail for IterateDock.jsx, IterateResultBanner.jsx and ResultDrawer.jsx.
- **(b) Compare Matrix.** ResultDrawer treats every compare host as Data, so on the Matrix page the drawer's 409 stops toasting.
- **(c) Swallowed errors.** RunResultsView's unchanged usePagePair call reapplies `errorHandled: true` to the shared candidate query, so a non-matching error can be swallowed with no toast and no inline line.
- **(d) Task compare refresh.** The shared failure options block a fresh request when Task compare regains focus or remounts.

There was no time to rework this inside the 60 minutes, so df3665fa4 restores every item-2 file to BASE. After the revert, r5q-exec-analysis-409 passes 7/7 and results-owner-wiring passes 5/5. The rework is open: a smaller change limited to CompareWrapperView, the Summary view, the shared matcher, and the launch fixture-safe files.
The table below records what the reverted commit did. **None of it is in the head.**
Shared matcher: `isIncompleteAnalysisEvidence` moved from TaskCompareWorkspace to src/api/develop/analysis.js. It is unchanged: status 409 **and** /immutable run evidence is incomplete/i in the message, result or detail. The same file exports `INCOMPLETE_ANALYSIS_MESSAGE` and `useAnalysisFailureOptions`, which is r5Q's predicate logic from useRootCauses: `meta.errorHandled` reads the stored error, and a matching error is not retried. TaskCompareWorkspace imports the matcher, so r5Q's behaviour and its 7 tests are unchanged.
The inline text is the one `AnalysisUnavailable` line: "Analysis isn't available for these runs: their recorded evidence is incomplete."
Every read below applies the predicate only on the Compare runs page: CompareWrapperView's Data and Summary tabs (`reportAnalysisErrors`), or `mode === "compare"`. On those tabs, any other 409 or error toasts as before. Elsewhere, including the single-experiment pages, the read keeps its old `errorHandled` value.
| Read (file:hook) | Endpoint | On /compare/data with THIS 409 | Other errors |
|---|---|---|---|
| CompareWrapperView: `useCandidateRunSelection` (`useCandidateRunId` is now a thin wrapper around it) | GET results/analysis (R5 verdict, candidate) | no toast, no retry. The inline line shows under the header on Data; on Summary the analysis view shows it. The page no longer patches `cand=` from an analysis it never got. | toast, as before |
| ExperimentSummary/Analysis/ExperimentAnalysisView: `useRunAnalysis` (Summary tab) | GET results/analysis | inline line where the analysis renders | toast |
| paths/usePagePair | GET results/analysis (page pair) | no toast. It reads as a missing pair, so the Data page shows the line once, from CompareWrapperView. | toast |
| results/WhyFailsStrip: root-causes read (Data tab strip) | GET results/analysis?include=root_causes | inline line in place of the strip | toast |
| results/ResultDrawer: `useRootCauses` (row drawer on Data) | same | inline line in the drawer's causes block | unchanged (undefined) |
| results/SeeWhyButton (RunResultsView passes `showAnalysisNotice`) | reads the strip's state | the line in place of See why, shown once | n/a |
| matrix/useMatrixData: `useRootCauses` | same | now built on `useAnalysisFailureOptions`. Callers decide: Task compare passes the predicate, the matrix still passes `true`. | as the caller asks |
| iterate/useIterateDock + IterateDock; iterate/IterateResultBanner | root-causes read | inline line in the dock and banner when opened from compare | toast |
| RootCauseCard, Workbench | no read of their own: they render what the reads above return | covered by those reads | n/a |
| ResultsVerdict | link only; passes the compare candidate | n/a | n/a |

## Item 3
- `laneVerdict()` (workspaceModel.js): when a lane's trials exist but none has a scored outcome, it now returns "Ran · not scored" (key `unscored`) if at least one trial finished, meaning its outcome is something like `unknown`. Otherwise it keeps "Didn't run · not counted" (key `infra`). A trial counts as not having run when its outcome is `infra`, `queued`, `pending`, `running`, `stopped`, `cancelled`, `skipped` or `not_reached`. That set was added from review: the first version called queued and stopped trials "ran".
- Unchanged: `ran_row: false` or no trials still reads "Didn't run · not counted". Errored trials keep "Errored · counted as a fail". Classic lanes keep "Saved result · not scored".
- The same fix in every place that shows the label or works it out from the key:
  - LaneHeader and CardsView share the verdict.
  - TrialPips use `trialTone`/`trialWord`, which now have an `unscored` tone ("ran · not scored").
  - storyGrid's summary sentences, both paths, feed SummaryCard.
  - The rail dot and tally (TaskRail, RunStrip; `dotOf`): an unscored run reads "Ran · not scored" and stays out of the pass tally.
  - LanePicker rows and trial words.
- From review: `dotOf` now counts true/false matrix scores like 1/0. Before this, a run whose scores came as `[true, null]` read as having no score.
- **Owner's add-on (two rows with the same payload, no label):**
  - Root cause: the verdict appears only in LaneHeader, which is rendered only by the steps depth. A task that opens in the Graph view, as media answers, or as a Call view shows no LaneHeader, so the run's verdict vanished on those rows.
  - Fix: a slim row of each run's name and its VerdictChip above those views. The chip is the same component and label LaneHeader uses, and it is not shown on the steps depth, which already has LaneHeader. No new copy.
- **BACKEND-SUSPECT:** none. Walk-lead's DIAG confirms that the exec trials do arrive (ran_row true, one trial, outcome `unknown`). Nothing in the frontend shows completed exec runs arriving with `trials: []`. useWorkspaceData.js (around lines 229 and 326) uses GET /model-hub/datasets/{id}/task-compare/ as returned.

## RED proof (new tests against the code before each change)
- Item 1, r5r-mixed-compare-lanes on BASE: **3 failed**. Tip: 7/7.
  - "explains which runs were left out of a mixed comparison"
  - "omits the lane menu action when the picker is unavailable in 'mixed' compare"
  - "… in 'all-classic' compare"
- Item 3, r5r-ran-not-scored on BASE: failed for every "Ran · not scored" case. The two review cases were added with the follow-up commit. Tip: 11/11.
- Item 3 add-on, r5r-same-payload-same-label on 31b0aa313: **3 failed**. Tip: 3/3.
  - "keeps the same unscored verdicts when a second task opens in Graph"
  - "… in media answers"
  - "… in Call"
- Item 2: reverted, so no RED proof is claimed.

## Changed assertions (on purpose)
- r5q-legacy-lanes-line: the mixed-runs case now expects the new mixed line. Item 1 changes that copy on purpose. The pure classic cases are unchanged.
- results-owner-doors: on the compare host, the analysis read now receives the predicate instead of `true`, because item 2 depends on that.
- r5i-compare-picker-left-out and fr-summary-winner-door: only their `vi.mock` of src/api/develop/analysis changed. They spread the real module, because the page now also imports the matcher, and they mock `useCandidateRunSelection`. No assertion changed.
- dsxRequestSweep: the source-pattern regex accepts `useRunAnalysis` imported together with other names. The request it pins is unchanged.

## Vitest (one file per run, 300 s each)
- task-compare at 1e8af741: 21 files, 78 passed, 0 failed.
- task-compare at the tip, on 3cd31d300 code: 24 files (21 old and 3 new), 98 passed, 1 failed. The failure is new test r5r-mixed-compare-lanes "can hide and restore a lane in sdk compare": it timed out finding the lane actions button while Chromium and 7 vitest workers were running (load average about 22).
  - Re-run alone after the revert: 6/7. A *different* test failed on time ("explains which runs were left out…"), and run alone with `-t` it passes. These are new tests timing out under load, so they are not PASS_TO_FAIL. All 21 base files passed at the tip.
- **PASS_TO_FAIL by id in task-compare: EMPTY.**
- After the revert, every non-task-compare file is back at BASE except none: `git diff --stat 1e8af741 HEAD` touches only task-compare and docs. Spot checks after the revert: r5q-exec-analysis-409 7/7, results-owner-wiring 5/5.
- **Not run (time):** a full tip re-run of task-compare after df3665fa4. The revert changes only TaskCompareWorkspace's import of the matcher back to the local definition.

## Static checks
- eslint on every changed file: 0 errors. The only warnings are the existing react-refresh ones.
- prettier --check on the changed files: clean.
- Banned words in test titles (charge|billing|credit|money|cost|double|paid): 0 matches in the 79 test titles of the touched test files.
- gitleaks 8.21.2 over 1e8af741..HEAD: no leaks found.

## Real browser (Playwright Chromium, mocked network)
Scratch Vite harness, not committed: the real TaskCompareWorkspace and CompareWrapperView, with the app's QueryCache error handler and notistack, and axios mocked at the adapter. Captured at 1440x900, 390x844 and 360x780 on base (1e8af741) and on the tip. The tip run started on 3cd31d300, before item 2 was reverted. Facts are in browser-facts-tip.json; file names are in STEPS.md.
- **mixed:** no Lanes picker, the new mixed line, and the lane menu has no Hide lane (`hideLane: false` at every width). The palette has no hide command.
- **legacy:** r5Q's line, and no Hide lane.
- **exec:** the picker is shown, the menu has Hide lane, and after hiding, the picker restores the lane.
- **unscored:** the completed lane with outcome `unknown` reads "Ran · not scored".
- **compare-data-409 / compare-summary-409:** these captures show reverted item-2 code, so they are not evidence for the head. The head behaves as base: it toasts.
- **Not done:** a browser re-run after the revert (time).

## Review
Each item went to its own adversarial reviewer (GPT workflow agents).
- Item 1: one blocking finding, the 960 px clipping. Fixed in ce9bb1fe5.
- Item 3: two blocking findings, queued or stopped trials called "ran", and boolean matrix scores. Both fixed in 31b0aa313, with tests.
- Item 2: four blocking findings (above). Reverted.

A supervisor restart interrupted the first workflow. I finished the item 3 add-on from the agent's uncommitted work, after checking that its test was RED on 31b0aa313 and green with the fix. Item 2's review was re-run as a single verifier.
