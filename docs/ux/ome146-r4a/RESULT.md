# OME-146 r4A result: Observe trace drawer and Tasks at 390

Branch `ome-146/seal-fixes-r4a`, based on the seal candidate `fc5e1f0d795b75a5fdf184cd84546d65c3b59ce5`
(tree `d264e3a0dad71f8d8bb55b2788a3095d7353323b`, checked after the bundle fetch). All comparisons below use fc5e1f0d as BASE.
Every commit is authored and committed by nik13 <oss@futureagi.com>.

## Commits (in order)

1. `43ee8c2d2144640a6539b0cf836c2add44103b5e`: Span detail: card header controls and span name fit on phones (item 1)
2. `4a68de6f47649cd4a6a4e4acdac881ad1876bfdc`: Task Usage tab: date-range chips and runs grid usable on phones (item 3)
3. This report (RESULT.md).
4. The final commit holds only the shots and STEPS.md.

## Items

| # | walk r6-D row | status | fix (file:line at head) | test | shots |
| --- | --- | --- | --- | --- | --- |
| 1 | 32 trace drawer: the Input/Output card header clipped ("Markdown Raw YAML Tre", Copy and collapse hidden), span name "ope…" | FIXED | `frontend/src/components/traceDetail/SpanDetailPane.jsx:197-228` (span header row, name box and name sx), `:272-297` (card control group and toggle-row sx), `:392-394` (card header uses them), `:506` (chevron does not shrink), `:2203-2207` (span header uses them). Every change sits under `theme.breakpoints.down("sm")`. | `frontend/src/components/traceDetail/__tests__/SpanDetailPane.phoneCardHeader.test.jsx` (5 tests) | item1-span-card-390-light.png, item1-span-card-1440-light.png, base-item1-span-card-390-light.png |
| 2 | 34 Tasks list: "Create task" clipped to "Create tas" | NOT FIXED: the file is outside the r4A area | see "Item 2" below | (proposed test included in the diff below) | none committed |
| 3 | 34 task results: date chips 7D/30D/3M/6M/12M off-screen and unreachable, runs grid shows ~2 rows | FIXED | `frontend/src/sections/tasks/components/TaskUsageTab.jsx:1156-1158` (the tab content scrolls vertically on xs), `:1175-1196` (the picker group is capped at its line's width and can shrink, so the picker's own strip scrolls sideways; a chip reached with Tab is scrolled fully into the strip), `:1320` and `:1378-1388` (on xs the runs grid gets a 360 px basis and min-height and keeps its own scroller) | `frontend/src/sections/tasks/components/__tests__/TaskUsageTab.phoneLayout.test.jsx` (3 tests) | item3-usage-chips-grid-390-light.png, item3-usage-chips-grid-1440-light.png, item3-usage-chips-12M-focused-390-light.png, item3-usage-runs-grid-scrolled-390-light.png, base-item3-usage-chips-grid-390-light.png |

### Item 2: NOT FIXED (outside the area)

The Tasks list at `/dashboard/tasks` renders `pages/dashboard/tasks/TasksPage.jsx`, then
`sections/common/EvalsTasks/EvalsTasksViewV2.jsx` (it adds the `p: 2` gutter), then
`sections/common/EvalsTasks/TaskListView.jsx`. None of these files is in the r4A area, and nothing in the area wraps them or
passes styles into them.

Root cause:
- `frontend/src/sections/common/EvalsTasks/TaskListView.jsx:669` gives the search field a fixed `minWidth: "250px"`.
- The toolbar row (`:650`) does not wrap.
- So the row needs 250 + 12 + 112 = 374 px inside a 358 px content box, and the root Box (`:638`) has `overflow: hidden`.
- The button is cut at x 374, and the Project cell is cut at the same line.

Exact change, measured in a scratch worktree with the real-browser harness and then discarded:
- At 390 "Create task" sits at x 262-374, fully visible, and the hit test at x 372 lands on the button.
- At 1440 all 17 controls have the same rects as base, and the full-page shots are byte-identical.

```diff
--- a/frontend/src/sections/common/EvalsTasks/TaskListView.jsx
+++ b/frontend/src/sections/common/EvalsTasks/TaskListView.jsx
@@ -660,13 +660,18 @@ const TaskListView = ({
             display: isFirstRun ? "none" : "flex",
             alignItems: "center",
             gap: 1,
+            // Phones: the search takes what is left beside the action
+            // buttons instead of pushing them past the content gutter.
+            flex: { xs: "1 1 0%", sm: "0 1 auto" },
+            minWidth: { xs: 0, sm: "auto" },
           }}
         >
           <FormSearchField
             size="small"
             placeholder="Search tasks..."
             sx={{
-              minWidth: "250px",
+              minWidth: { xs: 0, sm: "250px" },
+              width: { xs: "100%", sm: "auto" },
               "& .MuiOutlinedInput-root": { height: "30px" },
             }}
             searchQuery={searchQuery}
```

The full proposal, including a RED vitest `TaskListView.phoneToolbar.test.jsx` for that folder, was produced as a scratch
diff and is not on this branch. The owner of `sections/common/EvalsTasks/` should apply it.

## RED proof (at fc5e1f0d)

Each new test file was copied into a worktree at fc5e1f0d, run there, and then removed. A separate adversarial verifier
then re-ran each one.
- Item 1: 2 failed and 3 passed (5).
  - "lets the card controls shrink and the view toggles wrap inside the card at 390" failed with `expected '0' to be '1'`
    (the control group's flex-shrink at 390).
  - "shows the span name in full at 390, moving Actions below it when needed" failed with `expected 'nowrap' to be 'normal'`.
  - The 3 tests that pass at base guard the unchanged 1440 layout and check that every control is present.
- Item 3: 3 failed (3).
  - The picker group's max-width at 390 was `undefined`, expected `100%`.
  - scrollIntoView was never called when the 12M chip got focus.
  - The grid box's min-height at 390 was 0, expected >= 252.
- At head, both files pass: 5/5 and 3/3.

## Real-browser measurements (Playwright Chromium)

The harness ran the full real app of each tree on a Vite dev server, with the real router, DashboardLayout and pages, and
mocked API answers. At base it reproduced the walk's numbers.

Item 1 (span "openai.chat", text input):

| | base, 390 | head, 390 |
| --- | --- | --- |
| Input header (client / scroll width) | 191 / 241 | 191 / 191 |
| Output header (client / scroll width) | 191 / 241 | 191 / 191 |
| Tree | 63% visible | fully visible |
| Copy and collapse | 0% visible | fully visible |
| span name | "ope…" (65 / 32) | "openai.chat" (65 / 65) |
| overlaps | 2 | 0 |
| anyBeyondViewport | true | false |

- At head 390, every toggle (Markdown, Raw / YAML, Tree on two rows), Copy and collapse lies inside the card and is hit at
  its centre. The document scrollWidth is 390.
- At 1440, 900 and 600, head equals base: 0 rect differences (tolerance 0.5 px).

Item 3 (task Usage tab, 18 runs):

| | base, 390 | head, 390 |
| --- | --- | --- |
| Yesterday, 7D, 30D, 3M, 6M, 12M | past x 390, in a strip that does not scroll | in a strip (x 16-374, 605/358) that scrolls sideways |
| chips unreachable by pointer | 6 | 0 |
| chips unreachable by keyboard | 1 (Yesterday) | 0 |
| runs grid scroller | 80 px, 2 rows | 328 px, 9 rows |
| document scrollWidth | 390 | 390 |
| overlaps | 0 | 0 |

- At head, touch tap, horizontal wheel and Tab each reach 12M. The Usage tab now scrolls down to the grid and pagination.
- At 1440, all 31 control rects equal base. The chips, grid (318 px, 8 rows) and pagination JSON are identical.
- 600, 768, 900 and 1024 also have 0 rect differences.

## Proof at head vs fc5e1f0d

Vitest ran over every touched folder: `components/traceDetail/**`, `components/traceDetailDrawer/**`, `sections/tasks/**`, and
`sections/evals/components/__tests__/UsageChart.test.jsx`.
- One file per run, 300 s timeout, 2 at a time, one tree at a time.
- The 2 OME-890 hang files were skipped by name (none sit in these folders).

| | test files | tests | passed | failed |
| --- | --- | --- | --- | --- |
| base fc5e1f0d | 155 | 1805 | 1805 | 0 |
| head | 157 | 1813 | 1813 | 0 |

- PASS_TO_FAIL by test id: EMPTY (0).
- The 8 new tests are the 5 in item 1's file and the 3 in item 3's file. All pass.
- ESLint (`frontend/.eslintrc.cjs`) on the 4 touched files: 0 errors and 9 warnings. Every warning was already in base code
  that this diff does not touch: unused vars and exhaustive-deps.
- Prettier `--check` on the touched files: clean.
- Conflict markers in fc5e1f0d..HEAD: 0.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 `git --log-opts=fc5e1f0d..HEAD`: no leaks found.

## Notes

- Workflow agents: harness builder, writer and verifier for item 1, writer and verifier for item 3, and an analyst for item 2.
  All ran on claude-opus-5-5 (high). No Sonnet agent was used. The item 3 verifier hit a rate limit once and was re-run.
- Nothing outside the r4A area was changed. DateTimeRangePicker.jsx, TaskDetailPage.jsx and UsageChart.jsx are untouched.
- Known limits, unchanged from base:
  - At 390 the run-detail panel opened from a grid row is still wider than the viewport.
  - Between 600 and about 760 px the runs grid is still short. The fix targets phones (xs) only.
