# fe per-file results (F7 158d0600 vs tip)

Cells: STATE total/passed/failed(incl. errors)/skipped. ABSENT = file does not exist at that arm (added in range).

Files in list: 52; files not run on at least one arm (NOT RUN, coverage gap): 0

- f7: {'files': 50, 'total': 482, 'passed': 475, 'failed': 6, 'skipped': 1, 'load_fail': 0, 'timeout': 0}
- tip: {'files': 52, 'total': 495, 'passed': 492, 'failed': 2, 'skipped': 1, 'load_fail': 0, 'timeout': 0}

## P2F by id (passed at F7, failed/error at tip): 1
- frontend/src/sections/task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx :: can hide and restore a lane in sdk compare -> failed

## IDs passed at F7 and missing at tip: 0

## Failures in files added in range (absent at F7): 0

## Per file

| file | F7 | tip | total drift | flags |
|---|---|---|---|---|
| frontend/src/launch/__tests__/classic-experiments-entries.test.jsx | FAIL_TEST 13/10/3/0 | PASS 13/13/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-gates.test.jsx | FAIL_TEST 59/58/1/0 | PASS 59/59/0/0 | +0.0% | dup-ids-numbered |
| frontend/src/sections/gateway/mcp/trust/RevisionReview.lastPinBaseline.test.jsx | ABSENT | PASS 3/3/0/0 |  |  |
| frontend/src/sections/task-compare/__tests__/ome990-partial-label.test.jsx | ABSENT | PASS 10/10/0/0 |  |  |
| frontend/src/sections/task-compare/__tests__/canonicalRunIds.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/fixStepHrefCause.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/itR1G4.test.js | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/itR4G4.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/itR5G4.test.js | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/laneEvidence.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/legacyCompare.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/legacyLanes.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r4Trajectory.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5n-back-without-runs.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5o-header-wrap.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5o-legacy-lanes-state.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5p-legacy-lane-picker.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5p-no-example-row.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5q-exec-analysis-409.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5q-expected-card-fit.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5q-legacy-lanes-line.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx | FAIL_TEST 7/5/2/0 | FAIL_TEST 7/5/2/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5r-ran-not-scored.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/r5r-same-payload-same-label.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/reviewOwnership.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/stepsMatchText.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/traceScope.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/task-compare/__tests__/w5-b-setup-tab.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/__tests__/unit/statusWords.test.js | PASS 5/4/0/1 | PASS 5/4/0/1 | +0.0% |  |
| frontend/src/api/contracts/__tests__/api-surface.test.js | PASS 57/57/0/0 | PASS 57/57/0/0 | +0.0% |  |
| frontend/src/api/contracts/__tests__/served-comparison-builders.test.js | PASS 18/18/0/0 | PASS 18/18/0/0 | +0.0% |  |
| frontend/src/api/develop/__tests__/taskCompareNotServed.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/components/data-table/__tests__/DataTable.bulk-actions.selection.test.jsx | PASS 23/23/0/0 | PASS 23/23/0/0 | +0.0% |  |
| frontend/src/pages/dashboard/Develop/__tests__/taskComparePageNotServed.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/common/RunSources/__tests__/noFakePaths.test.js | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/common/Trajectory/__tests__/runMarkersNotServed.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/common/ux/__tests__/r4Keys.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTab/__tests__/compareWithSideBySideNotServed.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTab/__tests__/fr-empty-state-first-action.test.jsx | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTab/__tests__/sideBySideNotServed.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/__tests__/DevelopDetailView.deepLink.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/__tests__/compare-run-evaluation-entry.test.jsx | PASS 13/13/0/0 | PASS 13/13/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/__tests__/qa5-page-availability.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail-classic/__tests__/l3-compare-hidden.test.jsx | PASS 31/31/0/0 | PASS 31/31/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/classic-list-read-states.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/l3-classic-list-requests.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/l3-tab-switch.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/other-experiment-run-link.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/other-experiments-count-link.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/other-experiments-tab.test.jsx | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/r5m-classic-selection-phone-wrap.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/develop-detail/ExperimentTabClassic/__tests__/rerunAdmission.test.jsx | PASS 66/66/0/0 | PASS 66/66/0/0 | +0.0% |  |
