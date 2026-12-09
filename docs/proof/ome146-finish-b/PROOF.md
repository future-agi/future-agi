# OME-146 finish B vitest proof (P6-P8 folders)

Arms: BASE 18ee4db1414c903c1b55c3728169969c5067a077 (/srv/fleet/work/w1-base), TIP fc453a511 code (= this branch). Folder rule: every directory that holds a changed product file, its own test files and its **tests** child; changed and new test files first.

Tip arm reached 218 of 555 files (one file per run, 2 at a time, 300 s cap) before the 19:35Z stop. BASE arm: all 308 files of the P6/P7 folders at 18ee4db1; the P8 folders and the new test files were not run as whole files at BASE (their REDs were proven at BASE per file by the lanes and verifiers; see RESULT.md).

| folder                                                   | BASE files | BASE total | BASE passed | BASE failed | TIP files | TIP total | TIP passed | TIP failed |
| -------------------------------------------------------- | ---------- | ---------- | ----------- | ----------- | --------- | --------- | ---------- | ---------- |
| src/components/traceDetail                               | 0          | 0          | 0           | 0           | 1         | 17        | 17         | 0          |
| src/layouts/dashboard                                    | 0          | 0          | 0           | 0           | 1         | 16        | 16         | 0          |
| src/routes/sections                                      | 0          | 0          | 0           | 0           | 1         | 17        | 17         | 0          |
| src/sections/common/EvaluationDrawer                     | 19         | 95         | 95          | 0           | 19        | 100       | 100        | 0          |
| src/sections/common/Lenses                               | 4          | 35         | 35          | 0           | 5         | 38        | 38         | 0          |
| src/sections/evals/components                            | 0          | 0          | 0           | 0           | 1         | 17        | 17         | 0          |
| src/sections/experiment-detail/ExperimentData            | 5          | 24         | 24          | 0           | 6         | 29        | 29         | 0          |
| src/sections/experiment-detail                           | 32         | 233        | 233         | 0           | 34        | 285       | 285        | 0          |
| src/sections/experiment-detail/results                   | 27         | 239        | 239         | 0           | 27        | 246       | 246        | 0          |
| src/sections/projects/Alerts                             | 85         | 603        | 597         | 6           | 88        | 632       | 631        | 1          |
| src/sections/task-compare                                | 24         | 121        | 106         | 15          | 26        | 142       | 141        | 1          |
| src/theme/overrides/components                           | 0          | 0          | 0           | 0           | 1         | 8         | 8          | 0          |
| src/sections/experiment-detail/ExperimentBarRightSection | 6          | 28         | 28          | 0           | 6         | 28        | 28         | 0          |
| src/sections/projects/Alerts/components                  | 2          | 11         | 11          | 0           | 2         | 11        | 11         | 0          |
| **all reached**                                          | 204        | 1389       | 1368        | 21          | 218       | 1586      | 1584       | 2          |

BASE counts are only for files that also ran at the tip; per-file values for both arms are in PERFILE.tsv. NOT_RUN means not reached.

Drift (> 10% below BASE): none

Tip collect errors / 0-test files: none

## Failing ids at the tip

- src/sections/task-compare/**tests**/ome146-phone-steps.test.jsx :: keeps an actual recorded span bound to its source as later lanes page at 390 px. Failed once in the sweep under load; re-run alone: **14/14 passed** (19:36Z). Flaky under load, not a regression.
- src/sections/projects/Alerts/**tests**/alert-edit-preview-range-sentence.test.jsx :: the edit drawer's chart when the preview of an edit fails shows the range sentence of a service_provider_error_rates alert saved at 400 and 300, not the generic line. **Fails at BASE too** (base sweep, and re-run alone at BASE 19:36Z: 1 failed / 6 passed). Pre-existing.

## NEW failures (pass at BASE, fail at TIP): **P2F EMPTY**

## Load/collect errors

- [BASE] src/sections/experiment-detail/**tests**/compare-analysis-owner.test.jsx: no json (rc=124, the 300 s cap under load; the same file hit the cap in #19050). At the TIP it ran 41/41 in the lane runs (evals builder and verifier).
- TIP: none in the files reached. 0-test files: none.

## Files not reached at the TIP (KNOWN LIMIT)

337 of 555 listed files were not reached by 19:35Z: src/sections/experiment-detail/results (39), src/sections/experiment-detail/ExperimentSummary/Analysis (29), src/api/develop (35), src/components/traceDetail (73), src/sections/evals/components (88), src/layouts/dashboard (35), src/routes/sections (8), src/routes (4), src/sections/keys/view (18), src/theme/overrides/components (8).
Next step: resume with `/srv/fleet/work/tools/sweep.sh /srv/fleet/work/w1/frontend <list> <outdir>`; it is resume-safe and skips files that already have results. Or run `npx vitest run <file>` one file at a time, 2 at a time, over the NOT_RUN rows of PERFILE.tsv at both arms.
Every changed or new test file, and the regression files the lanes named, ran at the TIP in the lane, verifier and sweep runs (counts in RESULT.md).
