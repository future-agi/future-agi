# OME-146 r4D result

The branch is `ome-146/seal-fixes-r4d`, cut from fc5e1f0d795b75a5fdf184cd84546d65c3b59ce5 (tree d264e3a0dad71f8d8bb55b2788a3095d7353323b). Both ids were checked against the thin bundle; its SHA256SUMS are OK. The change is frontend only. "BASE" means fc5e1f0d, both for the RED runs and for "unchanged".

## Commits (author and committer nik13 <oss@futureagi.com>, no trailers)

| sha | change |
|---|---|
| 46118103 | Item 1: on a phone, Create New Evaluation shows one panel at a time; Dataset mapping rows wrap |
| 81797995 | Item 2: on a phone, the configure step covers the Run evaluation drawer (dataset and compare) |
| d138d43b | Item 3: the eval detail and create pages stack form over Test pane; Tracing long names get an ellipsis, select >= 200px |
| 8341d6c2 | Interim result notes |
| eb1bd12a | Item 3 follow-up: Simulation and Custom mapping rows wrap on a phone |
| 37ca356e | Item 3 follow-up: sm-up resets for the phone-only row styles (keeps 600-1000px as BASE); arrow hidden on a phone |
| (next) | Final result notes |
| (last) | Shots + STEPS.md |

## Items

### 1. Create New Evaluation at 390 (rows 38a/38b): FIXED
- Code: `frontend/src/sections/common/EvalPicker/EvalPickerCreateNew.jsx`. This is the "+ Create eval" > "Create New Evaluation" form; it sits under EvalPicker rather than sections/evals, so I treated it as the create-eval form named in the task.
  - `phonePanesSx` (~121-134) shows one ResizablePanels pane at a time on xs.
  - The pane switch "Variable mapping & test" / "Back to details" (~977-1009).
  - The tab strips wrap instead of scrolling (~1032-1123).
  - On a phone the action bar wraps, with Test Evaluation and Save & Add on one row (~1575-1684).
  - `openModelMenu` brings the details pane back when the model menu has to open (~310).
  - The header back button is named "Back to evaluations".
- Also `frontend/src/sections/evals/components/DatasetTestMode.jsx` (mapping rows ~1975-2050, ColumnTreeSelect root ~520). On xs a long variable wraps inside its chip and the select gets its own line.
- Tests: `EvalPickerCreateNew.phone-panes.test.jsx` (12) and `evals/components/__tests__/DatasetTestMode.mapping-row-phone.test.jsx` (2).
- Browser (Chromium 1140, the real EvalPickerDrawer, network stubbed):
  - 390, BASE: two panes of 170 and 139px, Eval Name 154px, 4 tab scroll arrows.
  - 390, HEAD: one pane, x=60 w=310 (paper 351). Tabs are whole with no arrows. Eval Name is 310, Mustache fits, and Test / Save & Add sit at y=792 on screen. The mapping pane is also 310 and Back keeps what was typed.
  - 1440: every rect equals BASE (paper 1296, panels 689.7 / 564.3).
- Shots: i1-details-390-light.png, i1-mapping-390-light.png, i1-model-menu-from-test-390-light.png, i1-details-1440-light.png.

### 2. Configure step on a phone (review P2): FIXED
- Code:
  - `frontend/src/sections/develop-detail/Common/EvaluationConfigure/EvaluationConfigureForm.jsx`
    - Phone styles at ~54-105.
    - Root, test pane and form pane at ~990-1035. The form covers the drawer paper.
    - Mapping rows stack with full-width selects.
    - The footer is pinned.
    - The test result opens as its own full-width pane.
  - `frontend/src/sections/develop-detail/Evaluation/RunEvaluation.jsx` (~58-64 and the Collapse timeouts; paper `{xs: 100dvh, sm: 100vh}` ~251).
  - `RunCompareEvaluation.jsx` (~122-128, ~318).
- Test: `develop-detail/Evaluation/__tests__/RunEvaluation.phone-configure.test.jsx` (4). It renders the real EvaluationConfigureForm and FieldSelection.
- Browser, the real RunEvaluation and RunCompareEvaluation:
  - 390, BASE: pane 137px, selects 62px, Close and Save and Run clipped.
  - 390, HEAD:
    - Pane: [1,0,389,844], Back on top.
    - Selects: 349px.
    - Footer: Test, Save and Save and Run at y=782, on top before and after scrolling.
    - Test result: opens as a full-width pane; its Close returns to the form.
    - Back: returns to the picker.
    - Compare drawer: the same.
  - 360: selects 319px.
  - 1440 and 768: identical to BASE.
- Shots: i2-configure-390-light.png, i2-test-result-390-light.png, i2-back-picker-390-light.png, i2-configure-1440-light.png, i2-test-result-1440-light.png.

### 3. Tracing split and mapping (row 38e): FIXED
- The component that lays out the Tracing pane split is `ResizablePanels`. It is used in `frontend/src/sections/evals/components/EvalDetailPage.jsx` (BASE line 1554, now the `DetailsSplit` wrapper) and `EvalCreatePage.jsx` (BASE line 1075, now `CreateSplit`). On xs both pages stack the form over a full-width Test pane. From sm up they render the same ResizablePanels as BASE.
  - The detail header wraps the eval name on a phone.
  - If `matchMedia` gives no result, the page keeps the split.
  - `src/components/resizablePanels` is not touched.
- `frontend/src/sections/evals/components/TracingTestMode.jsx` MappingRow (~338-349, ~503-541, list ~2728):
  - At sm+ the chip label gets a 320px max with an ellipsis, and `title` holds the full name.
  - The select keeps min-width 200.
  - A container query wraps the row when the pane is under 350px.
  - On xs, r3D's stacked rows are kept.
- Follow-up (eb1bd12a, 37ca356e): on xs, the Simulation (`SimulationTestMode.jsx` ~2225-2275) and Custom (`TestPlayground.jsx` ~565-640) mapping rows wrap the long name inside the chip, put the select on its own full-width line and hide the arrow. From sm up they are the same as BASE.
- Tests:
  - `EvalDetailPage.phone-split.test.jsx` (5)
  - `EvalCreatePage.phone-split.test.jsx` (2)
  - `TracingTestMode.mapping-row-long-name.test.jsx` (6)
  - `SimulationTestMode.mapping-row-phone.test.jsx` (2)
  - `__tests__/CustomJsonInput.mapping-row-phone.test.jsx` (2)
- Browser:
  - 390, BASE: Test pane [229, w145], selects stick out past 390, page scrollWidth 505.
  - 390, HEAD:
    - Detail and create pages: scrollWidth 390, Test pane w358.
    - Tracing: the project select and every mapping select are w358, and the Tracing, Dataset, Simulation and Custom tabs are whole.
    - Buttons: Test Evaluation and Save Version are reachable after scrolling.
    - Long names: wrap inside the chip.
    - Custom and Simulation: rows fit, with selects w358.
  - 1440: pane rects equal BASE. The one intended exception is the long Tracing rows: chip 356 with an ellipsis and select 230, where BASE had the name spilling and a select of about 42-160. Custom and Simulation rows equal BASE.
  - 600-1000: the Custom and Simulation rows at eb1bd12a differed from BASE, because the phone-only text styles had no sm reset. The verifier applied the 37ca356e values as inline styles in the browser, and the rows then matched BASE at 600, 768 and 900. 37ca356e itself was checked in jsdom only, by asserting the sm-up rules; there was no second browser pass.
- Shots: i3b-detail-form-390-light.png, i3b-detail-tracing-390-light.png, i3b-create-tracing-390-light.png, i3b-detail-tracing-1440-light.png, i3b-create-tracing-1440-light.png, i3a-mapping-390-light.png, i3a-select-open-390-light.png, i3a-mapping-1440-light.png, i3a-narrow-pane-1440-light.png, i3c-custom-rows-1440-light.png, i3c-simulation-rows-1440-light.png.

## RED proof
Every new test file was run against the BASE tree in a scratch worktree with node_modules linked.
- EvalPickerCreateNew.phone-panes: 8 failed. "opens on the details form alone at full width" fails with "expected true to be false" (the second panel is shown). The sm+ tests pass.
- DatasetTestMode.mapping-row-phone: 2 failed with "expected { display: 'flex', ... } to match object { 'flex-wrap': 'wrap' }".
- RunEvaluation.phone-configure: 3 failed ("expected '100vh' to be '100dvh'", the result still inside its Collapse, "expected '300ms' to be '0ms'"). The sm-up test passes.
- EvalDetailPage.phone-split and EvalCreatePage.phone-split: the phone tests fail because the "Resize panels" handle is present. The sm+ tests pass.
- TracingTestMode.mapping-row-long-name: 6 failed. One message is "expected { margin: '0', ... } to match object { overflow: 'hidden', ... }", another is the container-type rule missing.
- SimulationTestMode.mapping-row-phone and CustomJsonInput.mapping-row-phone: 2 failed each, on flex-wrap.

## Proof counts (vitest, one file per run, 300 s timeout, 2 at a time; the OME-890 hang files are skipped by name)
Folders: sections/common/EvalPicker, sections/develop-detail/Evaluation, sections/develop-detail/Common/EvaluationConfigure, sections/evals/components.

| tree | files | passed | skipped | failed |
|---|---|---|---|---|
| BASE fc5e1f0d | 119 | 1173 | 110 | 0 |
| d138d43b (items 1-3) | 125 | 1204 | 110 | 0 |

- PASS_TO_FAIL by test id (BASE vs d138d43b): **0** (empty).
- At 37ca356e, after the follow-ups to DatasetTestMode, SimulationTestMode and TestPlayground, I re-ran the following, all passing:
  - the 3 new phone row files;
  - DatasetTestMode code (4), column-mapping (22) and row-navigation (1);
  - SimulationTestMode.pagination (6);
  - CustomJsonInput (3);
  - TestPlayground unsaved-definition (5) and presentation (8);
  - EvalPickerCreateNew.phone-panes (12);
  - the 39 other test files in these folders that name TestPlayground, SimulationTestMode, DatasetTestMode or CustomJsonInput: 615 passed, 110 skipped, 0 failed; PASS_TO_FAIL against d138d43b is empty.

Other checks:
- **eslint** (frontend/.eslintrc.cjs) on all touched files: 0 errors. There are 20 warnings, the same count as on the BASE versions of the same files.
- **prettier:** clean on all touched files.
- **Conflict markers:** 0.
- **Banned title words** (charge|billing|credit|money|cost|double|paid): 0.
- **gitleaks 8.21.2** `git --log-opts=fc5e1f0d..HEAD`: no leaks found.

## Notes / not fixed
- Workflow agents all ran on Opus 5.5 (4 writers, 4 verifiers, 1 extra browser verifier). No Sonnet agents were used.
- On a phone the evaluations list under the configure cover can still take keyboard focus. Change: `RunEvaluation.jsx` ~154 and `RunCompareEvaluation.jsx` (list page), wrapping the list in a Box with `inert` and `aria-hidden` while a pane covers it.
- A long optional Tracing variable at sm+ loses its visible " (optional)" suffix to the ellipsis; the full text stays in `title`. Change: `TracingTestMode.jsx` ~505-528, splitting the name and suffix into two spans.
- Tablets (600-899) keep BASE's 35vw configure pane (`EvaluationConfigureForm.jsx` ~1002). That is outside this brief.
- Crossing 600px (for example rotating a phone) remounts the detail and create page panes, so unsaved Test-pane state resets.
- Tooling: dependencies were installed with `yarn --frozen-lockfile --ignore-engines`, because the VM has node 22.11 and package.json asks for >= 22.18. Browser checks used component harnesses (Vite + Playwright Chromium 1140), not the full app stack.
