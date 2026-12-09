# OME-146 r4C result (Dataset develop: Extract JSON Test, Add to queue, compare drawer)

Branch `ome-146/seal-fixes-r4c` from the seal candidate fc5e1f0d795b75a5fdf184cd84546d65c3b59ce5 (tree d264e3a0dad71f8d8bb55b2788a3095d7353323b, bundle SHA256SUMS OK). The baseline for RED and for "unchanged" is fc5e1f0d. Frontend only. Every commit is authored and committed by nik13 <oss@futureagi.com>, with no trailers and no merges, and was pushed right after it was made.

## Commits
- b59e40015aa29d895e898264682066b14537cfa8 Extract JSON key Test sends only the column and the key (37d)
- 8448ea93e0db5a42c6a23a9b0c71eac8328afb48 Selected rows bar wraps its actions instead of clipping them (37e bar)
- 1e7bf31b9752793f452d1bea8806ced79c5dadae Add to queue popover has a title and a Close button (37e popover)
- 67c2f8315afa56e3448cd77e657c965c49f87fec Compare datasets drawer fills a phone screen (38c)
- 190c4c468b1fcadcc9b4db6d58ca05867bcf9fb3 Screens at 390 and 1440 (docs/ux/ome146-r4c/*.png + STEPS.md)
- (this file) Report

## Items
### 1. Row 37d: Extract JSON key Test returned 400 "concurrency: Unknown field." FIXED
- Cause: Test posted the whole form (column_id, json_key, new_column_name, concurrency) to POST /model-hub/datasets/<id>/preview/extract_json/. That view (PreviewDatasetOperationView, futureagi/model_hub/views/dynamic_columns.py:4062) validates with PreviewDatasetOperationRequestSerializer (futureagi/model_hub/serializers/contracts.py:1640, fields column_id, json_key, labels, instruction, language_model_id, config, code) and `reject_unknown_fields=True`. `_preview_extract_json` reads only column_id and json_key. The backend is unchanged.
- Fix: frontend/src/sections/develop-detail/AddColumn/ExtractJsonKey/ExtractJsonKey.jsx:153-157. Test now posts only `{ column_id, json_key }`. The new-column drawer hit the same 400 through new_column_name and concurrency and is fixed too. The Add and Update calls are unchanged.
- Test: frontend/src/sections/develop-detail/AddColumn/__tests__/ExtractJsonKey.preview-body.test.jsx (2 tests: the edit drawer's prefilled concurrency is not sent, the body is exactly the accepted fields and the Test output pane shows; the new-column drawer leaves out name and concurrency).
- RED at fc5e1f0d: 2/2 fail with `expected {…(4)} to not have property "concurrency"`. Head: 2/2 pass.
- Browser (Playwright Chromium, real ExtractJsonKey + PreviewAddColumn, preview route mocked to reject unknown fields like the backend). Base: the body has concurrency, the 400 path runs and there is no Test pane. Head: the body is {column_id, json_key}, the response is 200 and the Test output pane renders. At 390 the pane is stacked under the form (x 0..390, no overlap, document scrollWidth = clientWidth = 390, every control hit-testable). At 1440 the drawer [889,0,551,844] and its buttons are identical to base; the Test pane opens to the left (existing PreviewAddColumn layout).
- Shots: 37d-test-output-390-light.png, 37d-test-output-1440-light.png

### 2. Row 37e: Add to queue popover and the selection bar. FIXED
- Popover: frontend/src/sections/annotations/queues/components/add-to-queue-dialog.jsx:312-361 (the "Annotation Queues" popover that Add to queue renders, component AddToQueueDialog). The paper now has role=dialog with aria-labelledby on an h2 "Annotation Queues" title row and a visible Close IconButton (aria-label "Close annotation queues") that calls onClose. It sits outside the list key handler, so Enter on Close closes the popover. It also has maxWidth calc(100vw - 32px). Width 320 is unchanged.
- Bar: frontend/src/sections/develop-detail/DataTab/DataGrid/FloatingSelectionBar.jsx:25-58. The bar is centred with left/right 0 and auto margins instead of left 50% + translate, which had left the absolute box only half the shell to lay out in. It no longer scrolls sideways, and the action row and action group wrap onto more lines. maxWidth on xs is calc(100% - 16px); from sm up it keeps calc(100% - 96px). The bottom offset is unchanged.
- Tests: frontend/src/sections/annotations/queues/components/__tests__/add-to-queue-title-close.test.jsx (3), frontend/src/sections/develop-detail/DataTab/DataGrid/__tests__/floating-selection-bar-wrap.test.jsx (3).
- RED at fc5e1f0d: 3/3 + 3/3 fail (no dialog named "Annotation Queues"; overflowX auto; left 50%; flex-wrap ''). Head: 6/6 pass.
- Browser (real FloatingSelectionBar, real SelectionBar and AddToQueueDialog; the bar children are a faithful replica of the widest branch of DevelopDataSelectionActive.jsx, 11 buttons with every capability on).
  - 390: base bar scrollWidth 432 > 292, 7 buttons outside, 5 not hit-testable. Head bar 8..382, scrollWidth = clientWidth, all 11 buttons inside 0..390, no overlap, no clipped label, all hit-testable. Popover 16..336 with title and Close visible and hit-testable.
  - 1440: base 858 > 718 with 3 actions clipped. Head: all 11 inside, same 2-row height (62) and same bottom (848). Popover 320 wide (height +2 px from the title row).
- Shots: 37e-selection-bar-390-light.png, 37e-selection-bar-1440-light.png, 37e-add-to-queue-open-390-light.png, 37e-add-to-queue-open-1440-light.png
- Note (not a FAIL in the walk, unchanged from base): the SelectionBar Stack in src/components/selection-bar keeps its own inner border inside the floating bar. That is outside this area, so it was left as is.

### 3. Row 38c: Compare datasets drawer from inside compare was ~137 px at 390. FIXED
- Fix: frontend/src/sections/develop-detail/CompareDatasetDrawer.jsx:135. The paper width is `rightDrawerPaperWidth("35%")` (shared helper in src/utils/drawerLayer.js, which is not edited): 100vw on xs and 35% from sm up as before.
- Test: frontend/src/sections/develop-detail/__tests__/CompareDatasetDrawer.phone-width.test.jsx. RED at fc5e1f0d fails with `expected '35%' to be '100vw'`; head passes.
- Browser (real CompareDatasetsTop, then "+", then the real CompareDatasetDrawer). 390 base: x=253.5, w=136.5, title on 2 lines, "Current:" clipped. 390 head: [0,0,390,844], title on 1 line, the current and list names shown in full, Cancel and Open reachable. 1440 head = base: [936,0,504,900], with Close, Cancel and Open at identical rects.
- Shots: 38c-compare-datasets-drawer-open-390-light.png, 38c-compare-datasets-drawer-open-1440-light.png

## NOT FIXED
None. Every fix stayed in the area.

## Proof (head vs fc5e1f0d, one tree at a time)
- vitest, one file per run, 300 s timeout, 2 at a time, over every test file under the touched folders: develop-detail/AddColumn/**, develop-detail/DataTab/**, develop-detail/__tests__, annotations/queues/components/**. The 2 OME-890 hang files (promptPrefillReadiness, snakeCase) are skipped by name; neither is in these folders. 6 files read backend fixtures, so they were run in full checkouts.
  - base fc5e1f0d: 220 files, 1823 passed, 0 failed
  - head: 224 files, 1832 passed, 0 failed (+9 new RED tests in 4 new files)
  - PASS_TO_FAIL by test id: EMPTY
- eslint (frontend/.eslintrc.cjs) on the 8 touched files: 0 errors, 1 warning. The warning (react-refresh/only-export-components) is on FloatingSelectionBar.jsx:6, where `export const GRID_SHELL_ID` was already present at base.
- prettier --check on the touched files: clean
- conflict markers in fc5e1f0d..HEAD: 0
- banned words in new test titles (charge|billing|credit|money|cost|double|paid): 0
- gitleaks 8.21.2 `git --log-opts=fc5e1f0d..HEAD`: no leaks found

Shots are from a component harness (real components; network mocked; the offline icon set shows some glyphs as placeholders) at 390x844 and 1440x900, light theme.

## Agents
Workflow wf_0b5a62b4-503: 3 writers and 3 adversarial verifiers, all claude-opus-5-5 (high). No Sonnet agents, and the repair round was not needed (all 3 verifiers PASS).
