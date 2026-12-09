# OME-146 r5C: Observe toolbar at 390/360 and trace drawer one pane on phone (grade rows 32b, 32)

Branch `ome-146/seal-fixes-r5c`, from `8dffad7b727f6bd39f86054d74896430ca866219`
(tree `e83a94198f6b93146392244545bc2344e610f7f7`, verified). Inputs `/srv/fleet/inputs/o146r5c/` SHA256SUMS OK.

## Item 2, row 32: trace drawer at 390 (FIXED, verified; gutter follow-up committed)

- `230bf634` On phones the trace drawer shows the span list first; a span opens its detail full width with
  "Back to spans" (focus returns to the row); a direct span link opens the detail; no resize handles on phones;
  Raw Input/Output lines wrap inside their cards. >= 600 px keeps the resizable split.
  Files: `components/traceDetail/TraceDetailDrawerV2.jsx`, `SpanDetailPane.jsx`, `SpanTreeTimeline.jsx`,
  `TraceLeftPanel.jsx`, `TraceTreeV2.jsx`.
- `fd188094` 16 px phone gutter for Find in trace, the Trace Tree / Agent Graph titles and the wrapped span tabs
  (the adversarial verifier's two findings).
- RED at 8dffad7b: `TraceDetailDrawerV2.phoneOnePane.test.jsx` phone cases fail (list and detail both render,
  resize handles present, no Back), desktop cases pass; `SpanDetailPane.phoneRaw.test.jsx` phone cases fail
  (no pre-wrap / overflow-wrap). At head all pass.
- Real browser (Playwright Chromium, real app on Vite with mocked API): at 390 one pane at a time, Raw boxes
  scrollWidth = clientWidth (313/313), no page overflow, no overlaps; at 1440 every measured rect equal to base (0 px).

## Item 1, row 32b: Observe header/tabs/toolbar at 390/360 (FIXED, verified)

- `e1b971b0` Below 600 px: one-row header (icon Back, project select, one "Project actions" menu holding
  Environment, Automation rules, Auto refresh, export, docs, Settings, Share; their dialogs stay open after the
  menu closes); toolbar row A [Trace|Spans][search][Reload], row B [7D][Filter][More][Evaluate]; tab strip shows a
  fade plus left/right chevrons outside the scroller when tabs are hidden. Files: `sections/projects/ObserveHeader.jsx`
  (the Observe header, one folder above `LLMTracing/`, treated as this area's "header"; no sibling area touches it),
  `LLMTracing/ObserveToolbar.jsx`, `LLMTracing/BulkExportButton.jsx`, `components/observe-tabs/ObserveTabBar.jsx`.
- RED at 8dffad7b: `ObserveHeader.phoneRow.test.jsx` and `ObserveTabBar.scrollCue.test.jsx`: 12 phone cases fail
  (no Project actions, no Reload in toolbar, no placeholder search, no "Scroll tabs right"); desktop cases pass. Head 16/16.
- Browser: first table row y 447 at 390x844 and 360x800 (base 710 / 744); header+tabs+toolbar = 4 bands; no overflow,
  gutters >= 16 px, 13/13 menu controls hit-tested; at 360 Query fully visible, chevron scrolls 0->208->0, no overlap.
  1440: 577 rects and 143 name/geometry entries equal to base.

## Proof (head vs 8dffad7b, one tree at a time; PARTIAL by time limit)

- Vitest, one file per run, 300 s, 2 at a time, OME-890 hang files skipped: base 90/219 files done (1101 pass, 0 fail),
  head 72/223 done (479 pass, 0 fail); 449 matching ids: PASS_TO_FAIL empty, FAIL_TO_PASS empty; 30 new tests pass.
  Writers' own sweeps: item 2 74 files / 953 tests pass; item 1 78/148 files, no failures. Not every file in the
  touched folders ran at head within 90 minutes.
- eslint 0 errors (15 warnings); prettier clean on all touched frontend files; conflict markers 0; banned
  test-title words 0; gitleaks 8dffad7b..HEAD: no leaks.
- Workflow agents ran on GPT (owner rule); they declined to commit, so the lead committed items' verified work.
