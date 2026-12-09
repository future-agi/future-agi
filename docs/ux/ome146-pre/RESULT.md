# OME-146 pre-walk result (task #19722)

This is an internal walk run before walk-lead's one grade. It is not the grade.

## Branch and base

- **Branch:** `ome-146/prewalk-r1` on origin (fa-t48m / ol-fat48m).
  - It sits on `ome-146/finish-ab` @ `22a33cf24c77dc9fc2e00041316992432cccd08a`, which came from the bundle in /srv/fleet/inputs/o146pre (sha256 verified).
  - Before starting I checked origin: `ome-146/finish-a` was 17139121 and `ome-146/finish-b` was 905043c9. finish-b is in finish-ab as a rebase, not as an ancestor.
  - `ome-146/finish-ab` was pushed at 22a33cf2 and holds only the first pre-walk commit, `a3ab009e`. All later work is on `ome-146/prewalk-r1`, as the owner asked.
- **Tip:** the 40-hex sha is in the board result for #19722 and in `/srv/fleet/out/RESULT-19722.md`. This file is committed in that tip.
- **Commits:**
  - Every commit is authored and committed by nik13 <oss@futureagi.com>.
  - No merges, no force pushes and no trailers.
  - Each commit was pushed right after it was made, except the five fix commits 08bf3b87..d9bd22fb, which were pushed together.
- **Format-patch of the code commits:** `ome146-pre-code.patch` in this folder, made with `git format-patch 22a33cf2..<code tip> --stdout -- frontend e2e`.

## Walk

See `WALK.md`. It holds the stack, the seeding, the per-step scores at 22a33cf2 for all eight areas and three viewports, and the adversarial verdict on every score below 4. The shots and `facts.json` for each area are in the area folders here.

## Fixes (one commit per step, RED first)

For each fix, a focused vitest failed on 22a33cf2 code before the change and passes after it. Each fix lane had an independent adversarial verifier.

| step (area, viewport)                                        | score at 22a33cf2 | commit                             | change                                                                                                                                                                                                           |
| ------------------------------------------------------------ | ----------------- | ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Recorded Call desktop status (compare/L-16, 1440 light/dark) | 3                 | 640d3569                           | The Ended line under a desktop lane name wraps instead of ellipsizing.                                                                                                                                           |
| Recorded Call tool chips (compare, 1440)                     | 3                 | da64873f                           | The tool-call chip trigger can shrink, so the chip stays inside its lane.                                                                                                                                        |
| Matrix cell card (matrix 04, 1440 light/dark)                | 2                 | d36ae02e                           | The failed check is named by its evaluation name, and a raw id is never shown.                                                                                                                                   |
| Workspace/account menu (keys-shell 04, 390 + 1440)           | 3                 | f3dd94d8                           | Phone rows are 44 px, theme choices are left-aligned, and the full workspace name and email show on hover. The 240 px desktop width pinned by G-4b is kept.                                                      |
| API keys list (keys-shell 06, 1440 + 390)                    | 3                 | 9bdaf776                           | The masked key keeps its last four characters, and the phone card action is 44 px.                                                                                                                               |
| Not-found recovery (keys-shell 10, all)                      | 2                 | 8b253567                           | Back to home takes a signed-in user to their post-login page instead of /setup. Signed-out users still go to `/`.                                                                                                |
| Phone cell edit version review (dataset-edit 03, 390)        | 2                 | 08bf3b87                           | The phone sheet passes oldValue, so Save version shows the real old value.                                                                                                                                       |
| Phone Add rows drawer (dataset-edit 04, 390)                 | 2                 | 55e4e823                           | Drawer content is capped to 100vw on phones. Desktop stays 500 px.                                                                                                                                               |
| Phone Add column dialog (dataset-edit 05, 390)               | 2                 | c3c8d196                           | Name and Role stack on phones.                                                                                                                                                                                   |
| Run prompt Run-before-draft (run-prompt 03, 1440)            | 2                 | d9bd22fb, **reverted by 39056a6e** | The verifier returned BLOCK. With a draft slower than 4 s, `SingleResult.jsx:73-79` calls `saveAndRun()` directly when the header button is disabled. The fix was reverted before the cut-off. See Known limits. |

The walk harness commits change no product behaviour:

- a3ab009e: the kit and the Matrix walk.
- 03346751: the Matrix walk repair.
- 230f680f: the Observe, dataset, run-prompt and keys/shell walks.

## Proof (fixes only)

- **vitest:** one file per run, in every touched folder, at 22a33cf2 (base worktree) and at the tip. See `PROOF.md` and `PROOF.tsv`. **P2F: EMPTY.** No file had 0 tests or a load error, and no count drifted. 95 files reached both arms. 14 files (7 Matrix, 7 Add column) were reached at the tip only, all green; they are listed with the resume command.
- **eslint:** 0 errors on every changed frontend file. There are warnings of existing kinds: react-refresh, plus one in MatrixHoverCard.
- **prettier --check:** clean on every changed file.
- **Banned test-title words** (`charge|billing|credit|money|cost|double|paid`) in added test titles: 0 of 35 added test titles.
- **gitleaks** 8.21.2, run in a container as `gitleaks git --log-opts=22a33cf2..HEAD`: 14 commits scanned, no leaks.
- No excluded path was opened, no privileged container was run, and no host setting was changed.

## Known limits

A tip re-walk was not done. The tip image build was started but stopped at 05:55Z so that the per-file proof could finish before the 06:18Z hard stop. The fixes are proven by vitest only, not yet in the browser at the tip.

- **Next step:** from this branch, run `docker build -t futureagi/frontend:e2esa frontend`, then `docker build --build-arg BASE_TAG=e2esa -t futureagi/frontend:e2esa -f e2e/stack/frontend/Dockerfile .`, then `bin/e2e build standalone-app`.
- Then run `E2E_STACK=standalone bin/e2e compose up -d --no-build --wait app postgres clickhouse mock-llm webhook-sink smtp-sink`.
- Then run `E2E_ARM=tip npx playwright test --project=experiments-serial` on `flows/ome146-pre/*.spec.ts` and the two ome146 managed flows.

The steps below are still under 4 at 22a33cf2 and unfixed. Each was confirmed by the adversarial verifier; the exact next step follows each one.

1. **Classic Side by side (compare, 2).** It shows a raw UUID as the title and a blank body. A fix exists in the working tree but was **not committed**: `TaskCompareWorkspace.jsx` shows the task name or "Task", a plain empty state, and no match counts with fewer than 2 lanes. The full task-compare folder proof was still running at the hard stop. **Next step:** run `src/sections/task-compare/__tests__/*` one file per run at both arms with the patch in `classic-mixed-workspace.patch` in this folder. Commit it if there is no new failure. It also covers the MIXED one-lane counts (compare, 3).
2. **Run prompt 03 (2).** Run fires before the new draft has a version, and the user sees "version is required". **Next step:** make `saveAndRun` in `WorkbenchProvider.jsx` await the pending `draftCreation` promise before `runPromptTemplate`, instead of disabling the button. Add a slow-draft regression for the `SingleResult.jsx` rerun caller.
3. **Run prompt 01 (3, 390).** The Playground keeps the desktop split. A tested patch exists (stack below md). It is blocked by a failing existing test, `WorkbenchProvider.model-filter.test.jsx:210`, which expects a `run_template/` request after editing a committed prompt. **Next step:** first check whether that failure also happens at 22a33cf2. If it does, update that test to assert the model in the `add-new-draft/` payload, then apply the Playground patch.
4. **Run prompt 02 (3).** After Fill it, the summary still says "1 without a value". **Next step:** have `VariableValuesInline.jsx` compute missing from the row drafts as well as `variableData`.
5. **Compare Summary, SDK and exec (3, 1440).** Run names are ellipsized to the same text, and exec says "failed evaluations" for 0 failures. **Next step:** in `ExperimentAnalysisView.jsx`, use `WrappedRunName` on desktop and list only groups with `failed_trials > 0`.
6. **Side by side exec (3, 1440/390).** It shows "No trace · No trace was recorded" and "same number of steps" when no steps were recorded. **Next step:** in `LaneHeader.jsx`, show the reason once; in `storyGrid.js`, drop the step-count claim when no lane took a step.
7. **Side by side SDK phone (3, 390).** There is an empty spacer block on the one-lane view. **Next step:** in `StepsView.jsx` and `LanesGrid.jsx`, let only the active lane set row height on phones.
8. **All evaluations phone (step 38, 3, 390).** The evaluator name can't be read. **Next step:** in `SavedEvalsList.jsx`, wrap the row on xs.
9. **Incomplete evidence.**
   - (a) The Data grid and drawer say "Row 0". The drawer half is in the pinned `ResultDrawer.jsx`, so this needs a SPEC decision.
   - (b) Summary shows "Error 409" with a futile Retry. **Next step:** hide the status code and Retry for `incompleteEvidence` in `ExperimentAnalysisView.jsx`, after checking SPEC L-40.
10. **Matrix.**
    - 02 (3): rows have no task title, and cells say "0 steps" against 1 in Side by side.
    - 03 (3): Paths controls stay live around "Not available in this release".
    - 05 (3): the drawer says "Row 0", "no reference column" and Escape does not close it. `ResultDrawer.jsx` is pinned.
    - **Next step:** these are `MatrixRowHeader.jsx` and `traceChipModel.js`, plus `PathsView.jsx` (disable its controls). Item 05 needs a SPEC ruling.
11. **Alerts (step 35, 3).**
    - The phone list cuts off the name.
    - The wizard chart axis is wrong.
    - Dark chart contrast is poor.
    - The phone strip has unlabeled icons.
    - **Next step:** `AlertsListView.jsx` (wrap the name, keep L-61), `common.js` (theme `foreColor`), `AlertConfiguration.jsx` (x-axis range) and `AlertsChart.jsx` (label the strip controls).
12. **Observe (step 32, 3).**
    - The phone header is clipped.
    - The trace drawer shows red latency on an OK trace.
    - The Session Id is ellipsized.
    - **Next step:** `ProjectWrapperView.jsx` (wrap the toolbar), `SpanTreeTimeline.jsx` (neutral root latency) and `SessionsView/common.js` (wider `session_id`).
13. **Dataset edit (3).**
    - The phone no-match CTA is clipped.
    - The phone grid gives no sideways cue.
    - The undo toast covers the drawer, and the dark "New" chip has low contrast.
    - **Next step:** `EmptyState.jsx` (wrap actions), `AddColumnHeader.jsx` (no right pin on xs) and `SystemCells.jsx` (solid chip text colour in dark).
14. **Not reached (harness gaps, not product):**
    - keys-shell 07/08 create and delete: the locator was fixed in 230f680f but not re-run.
    - run-prompt 04/05: the dataset Run Prompt drawer.
    - The alerts submit and row detail.
    - compare exec recorded span: the seed has no trace.
    - The unrelated 409 at 1440.
