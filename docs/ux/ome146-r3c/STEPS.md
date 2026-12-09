# OME-146 r3C shots (rows 37, 38) - steps

All shots: light theme, Chromium (Playwright 1.48.2), DPR 1, viewport 390x844 or
1440x900, tip of ome-146/seal-fixes-r3c. Each drawer is rendered by itself with
the app's theme, react-query, router and snackbar providers (component harness,
no backend; every API call answers `{}`), opened through the same store or prop
the dataset page uses.

| File | Steps |
|------|-------|
| 37a-run-prompt-390-light.png, 37a-run-prompt-1440-light.png | Run prompt drawer open (useRunPromptStore openRunPrompt = true). |
| 37b-run-evaluation-390-light.png, 37b-run-evaluation-1440-light.png | Run evaluation drawer open (RunEvaluation open). |
| 37b2-run-evaluation-create-eval-390-light.png, 37b2-run-evaluation-create-eval-1440-light.png | Run evaluation drawer, then click "+ Create eval". |
| 37c-execute-code-390-light.png, 37c-execute-code-1440-light.png | Execute code drawer open (useExecuteCodeStore openExecuteCode = true). |
| 37d-extract-json-key-390-light.png, 37d-extract-json-key-1440-light.png | Extract JSON Key drawer open (useExtractJsonKeyStore openExtractJsonKey = true). |
| 37e-run-annotations-390-light.png, 37e-run-annotations-1440-light.png | Run annotations drawer open (useRunAnnotationsStore openRunAnnotations = true). |
| 37f-evaluations-drawer-390-light.png, 37f-evaluations-drawer-1440-light.png | Evaluations drawer open (EvaluationDrawer open). |
| 38c-compare-base-columns-390-light.png, 38c-compare-base-columns-1440-light.png | Compare datasets "Select Base Columns" drawer open with datasets A and B. |
| 38d-compare-data-evaluate-390-light.png, 38d-compare-data-evaluate-1440-light.png | Compare datasets tab bar (DevelopBar, compare mode, Data tab) with its toolbar: columns, Show Diff, Evaluate, download. |
| 38d1-compare-evaluate-opens-run-evaluation-390-light.png, 38d1-compare-evaluate-opens-run-evaluation-1440-light.png | Same screen, then click Evaluate: the Run evaluation drawer opens. |
| 38d2-compare-run-evaluation-drawer-390-light.png, 38d2-compare-run-evaluation-drawer-1440-light.png | Compare Run evaluation drawer open (RunCompareEvaluation open). |
