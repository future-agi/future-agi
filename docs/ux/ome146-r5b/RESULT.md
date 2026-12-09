# OME-146 r5B result

Branch `ome-146/seal-fixes-r5b`, from 8dffad7b727f6bd39f86054d74896430ca866219 (tree e83a9419, inputs SHA256SUMS OK). Run 1 pushed the first four commits. Run 2 (this run) resumed from 223fbe11 without recreating or force-pushing the branch, and added the owner's addendum items 4 and 5. Every commit is authored and committed by nik13 <oss@futureagi.com> and was pushed as soon as it was made.

Head: see the last section (the RESULT commit is the head).

## Commits (8dffad7b..head, oldest first)

| sha | what |
|---|---|
| 16234348473ad8e1e61d583539fd7a894425bf6c | Add column search with no match says why (item 5, first version) |
| ed5cd3ea3c1cbd3a3bca5bd5136f16ea6bb22d5b | Extract JSON key drawer: title and close pinned; on a phone the Test confirmation shows under the title (item 1) |
| a06523409fc2d7e499718f10c5b541e06bac019c | Phone selection bar: one line under the grid, count + Actions menu + Cancel (item 2) |
| 223fbe116f3ad7eff03f4b627600dc4139b56ea3 | Select Base Columns is its own top-level dialog: focus, Tab, Escape, focus return (item 3) |
| d1ab2e6789abe679fcbc626374e2f07be588f00f | Add column search: matches whole words only and keeps the hints short and readable (item 5, verifier fix) |
| c102709b71816d79896f650e6cbcf6894d6a20fc | Extract JSON key: header stays pinned through long phone previews (item 1, verifier fix) |
| 7bf7eb473e09a7212b77a2203213c1ec657ea0d6 | Select Base Columns: Back and Escape return to Open; wider phone gutters (item 3, verifier fix) |
| ae42ddc829cdb9c6930829529b216eb58f1899a3 | Phone selection bar: count and Clear stay visible when viewing an older dataset version (item 2, verifier fix) |
| 1d583523653156b22be98bb8f62d39336c97a0c5 | Phone cell sheet: the edited row stays above the sheet; after Save the column clears the pinned Row column (item 4) |
| c4dbf9aea2d4db6c4439224f34743160cbcdef7f | Phone cell sheet: the row is laid out again when the screen gets shorter, e.g. when the keyboard opens (item 4, verifier finding) |
| 54ab97d962470dc6a9e53df394efe751f59d4fae | Screenshots + STEPS.md |

All changed product files are inside the r5B area: AddColumn/AddColumnDrawer.jsx, AddColumn/ExtractJsonKey/ExtractJsonKey.jsx, BaseColumnsDrawer.jsx, CompareDatasetDrawer.jsx, DataTab/DataGrid/FloatingSelectionBar.jsx and DataTab/DoubleClickEditCell/TextCellSheet.jsx. Nothing under experiment-detail/** or ExperimentTab/** was touched.

## Items

| item | status | where | test (RED at 8dffad7b) | shots |
|---|---|---|---|---|
| 1 Row 37d, Extract JSON key drawer after Test (390) | FIXED | AddColumn/ExtractJsonKey/ExtractJsonKey.jsx:204 (the phone form grows to hold the whole preview inside the scrolling paper), :230 (sticky header on phones only); the confirmation is an inline role=status under the title on phones | AddColumn/__tests__/ExtractJsonKey.phone-header-pinned.test.jsx (3) | 37d-test-output-390, 37d-test-output-scrolled-390, 37d-test-output-1440 |
| 2 Row 37e, selection bar (390) | FIXED | DataTab/DataGrid/FloatingSelectionBar.jsx:13+. Below sm the bar sits in the grid shell's flow under the grid: one 40 px row with the count, an Actions menu listing every action, and Cancel. At sm and up nothing changes | DataTab/DataGrid/__tests__/floating-selection-bar-phone.test.jsx (6) | 37e-selection-bar-390, 37e-more-menu-390, 37e-selection-bar-1440 |
| 3 Row 38c, Select Base Columns a11y (1440 and 390) | FIXED | BaseColumnsDrawer.jsx:89 (Back closes only this drawer), :106 (phone gutters), :132 (Escape = Back); portaled top-level named dialog, focus in on open, trap, focus return. CompareDatasetDrawer.jsx:126 keeps Open focusable while hidden | __tests__/BaseColumnsDrawer.dialog-keyboard.test.jsx (4) | 38c-select-base-columns-1440, 38c-select-base-columns-390 |
| 3b Row 38c, compare page left rail clipped at 390 ('Comp', 's', 's') | NOT FIXED (outside area) | see below | none | 38c-compare-page-390 (still clipped), 38c-compare-page-1440 |
| 4 Row 19, cell edit sheet (390), addendum | FIXED | DataTab/DoubleClickEditCell/TextCellSheet.jsx:18 (reserveGridRoom: temporary room above the sheet for the last rows, restored on close), :42 (revealColumn: ensureColumnVisible 'start' and header/body scroll sync), layout effect: ensureIndexVisible(row, 'top') on open and again on window resize, plus revealColumn after Save; sheet max height leaves the row visible | DataTab/DoubleClickEditCell/__tests__/text-cell-sheet-reveal.test.jsx (5) | 19-cell-sheet-390, 19-after-save-390, 19-keyboard-390, 19-adversarial-open-390, 19-adversarial-saved-390, 19-cell-edit-1440, 19-adversarial-text-1440 |
| 5 Row 37c, Add column search 'code', addendum | FIXED | AddColumn/AddColumnDrawer.jsx:60, :266. 'code' now reads: "You can't add custom code columns here, but you can search for 'Expression' to calculate values from other columns." (where Expression is offered; otherwise it says code columns can't be added and to clear the search). Other words get a short plain hint. Matching is by whole word, so "codebook" gets the generic hint | AddColumn/__tests__/add-column-search-empty.test.jsx (8) | 37c-search-code-390, 37c-search-code-1440 |

### 3b NOT FIXED: compare page left rail at 390
The rail is rendered by `frontend/src/sections/develop-detail/DatasetSummaryTab/CompareSummaryTab.jsx:31-108`, with a fixed `width: "17.5%"` at :34. DevelopDetailView.jsx:504-519 mounts it in a different render branch from the compare header, CompareDatasetsTop.jsx:213-224 and :372-409. No in-area file owns or wraps the rail, so I left it unchanged. The writer and an independent verifier both confirmed this. Exact change, in CompareSummaryTab.jsx:
- outer Box (:31): `flexDirection: { xs: "column", sm: "row" }`
- rail Box (:33-40): `width: { xs: "100%", sm: "17.5%" }`, `borderRight: { xs: 0, sm: "1px solid var(--border-light)" }`, `borderBottom: { xs: "1px solid var(--border-light)", sm: 0 }`, `flexShrink: { xs: 0, sm: 1 }`
- inner Box (:43): `width: { xs: "100%", sm: "90%" }`, `marginTop: { xs: 0, sm: "20px" }`, `display: { xs: "flex", sm: "block" }`, `flexWrap: "wrap"`, `gap: 1`, `padding: { xs: "12px 16px", sm: 0 }`
- Compare Button: `width: { xs: "auto", sm: "100%" }`, `flexShrink: 0`, `aria-pressed={isCompare}`
- dataset items (:70 `<Box onClick>`): change to `<ButtonBase component="div" aria-pressed={selectedModel === model}>` with `width: { xs: "auto", sm: "100%" }`, `minWidth: 0`, `marginTop: { xs: 0, sm: "18px" }` and a focus-visible outline, so the rail can be reached by keyboard
- name Typography (:96): `whiteSpace: { xs: "normal", sm: "nowrap" }`, `overflowWrap: { xs: "anywhere", sm: "normal" }`.

In Chromium the verifier ran this patch from a scratch copy (it is not in the branch). At 390 the rail is a 390x105 strip with every label in full, and an 80-character name wraps to two lines. At 1440 the rail, panel, Compare, A and B rects are identical to 8dffad7b.

## RED proof (each new test re-run at 8dffad7b by an independent verifier; copies removed after)
- Item 1: at 8dffad7b, :196 `expected null not to be null` (no sticky header) and :226 `Unable to find role="status"`. The strengthened test also failed at the pre-fix tip (:214, :254). At head: 3/3 pass.
- Item 2: at 8dffad7b, :103 (bar absolute), :112, :132, :161 (no Actions menu), :203. The older-version test failed at the pre-fix tip (:197, count hidden). At head: 6/6 pass, plus the 3 existing wrap tests.
- Item 3: at 8dffad7b, :137 and :164 (0 radios by role), :200 and :224 (no "Select Base Columns" dialog). The expanded test failed at 223fbe11 (:168, Escape closed both drawers). At head: 4/4 pass.
- Item 4: at 8dffad7b, 5/5 fail: no row reveal (:46), no column reveal after Save (:67), header scrollLeft 242 instead of 170 (:97), grid max-height 600px instead of 416px (:126), and no re-layout on resize (416px instead of 272px). The resize test also failed at 1d583523. At head: 5/5 pass, plus the 6 existing text-cell-sheet tests.
- Item 5: at 8dffad7b, 7 of 8 fail (no accessible status). 7 of 8 failed at 16234348 (wrong text). At head: 8/8 pass.

## Real browser (Playwright Chromium 1148 component harnesses, real components, app theme, mocked network)
- Item 1, verifier PASS. At 390, title [20,23,146,41] and Close [346,20,370,44] are topmost at 0.3 s, 2 s and 5 s after the confirmation appears, and at maximum scroll. Over 282 frames there were 0 header-visibility failures and 0 overlaps. The inline confirmation [20,44,370,68] sits under the title. Gutter is 20 px, page width 390, and all 14 control centres hit their own control. At 8dffad7b the toast overlapped the header and Close ended at y=-1771. At 1440, every rect equals 8dffad7b, the desktop toast included.
- Item 2, verifier PASS. At 390 the bar is (12,364,366,40) at head vs (8,236,374,128) over rows 3-4 at base. All 4 row checkboxes are topmost with the bar up, after Actions closes and after Add to queue closes. All 8 actions are in the menu by role, and touch and keyboard both work. At 1440 the bar (120,672,1200,64) and all 10 button/label rects equal 8dffad7b.
- Item 3, verifier PASS. At head there are 1 named dialog, 4 radios and 1 Compare by role, with 0 aria-hidden ancestors (at base: 0/0/0, under aria-hidden #root). Focus lands inside on open, 15 of 15 Tabs stay inside, Escape and Back return focus to Open, and a second Escape returns it to the page trigger. The same holds on the reopen path. At 390 the gutters are 17/16 px. At 1440 the drawer (936,0,504,900), title, radios and Compare equal 8dffad7b.
- Item 4, verifier PASS after c4dbf9ae. At 390x844 with row 8 of 12: base row y605-649 sits under sheet y306-844; at head the row is y584-628 and the sheet starts at y636. Row 11 of 12, long value, far-right column: head row y572-616, sheet y624. After Save, the cell and header text start at x84/x100, at or right of the pinned Row edge x84 (base: x12/x28 behind it). The verifier found that the row was lost when the screen shrank to 390x500 at 1d583523. Its tested candidate, now committed as c4dbf9ae, keeps the row at y247-291 above the sheet at y299. At 1440 the desktop popup and Attachment dialog rects equal 8dffad7b.
- Item 5, verifier PASS. At 390 the message stays inside x=195-340 of a 358 px drawer, including a 64-character unbroken query (it used to reach x=657). At 1440 every rect apart from the message equals 8dffad7b.

## Proof (head vs 8dffad7b, one tree at a time in separate worktrees)
- eslint on the 11 touched files: 0 errors, 1 warning (an existing react-refresh warning). prettier --check: clean.
- Conflict markers: 0. Banned words in test titles (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 `git --log-opts=8dffad7b..HEAD`: no leaks found.
- vitest: see "vitest counts" below.

## Agents
Run 2 used two Workflows with sub-agents on gpt-6.2-sol (the owner's workflow model rule): writer i4, writer rail, and verifiers v1, v2, v3, v4, v5 and vrail. No Sonnet. Main model: Opus 5.5.

## vitest counts
Every test file under develop-detail/AddColumn/**, develop-detail/DataTab/** and develop-detail/__tests__, one file per run, 300 s timeout, 2 at a time, the 2 OME-890 hang files (promptPrefillReadiness, snakeCase) skipped by name. Each tree was run in its own worktree. Head is 54ab97d9; the commits after it change docs only.

| tree | files | rc 0 | test ids | passed | failed |
|---|---|---|---|---|---|
| base 8dffad7b | 217 | 215 | 1814 | 1803 | 11 |
| head 54ab97d9 | 222 | 222 | 1840 | 1840 | 0 |

- PASS_TO_FAIL by test id: EMPTY. No ids were lost. 26 new ids from the 5 new or extended test files, all passing.
- Base-only failures: DataTab/__tests__/gridEditCancellation.test.jsx, 11 of 11 ("expected undefined to be 'Original saved value'"). They pass at head, and r5B does not touch the file or the editor it covers, so this looks load-related (the VM load average was about 20). Separately, DatapointDrawerV2/__tests__/RowRunsTab.serverShape.test.jsx exited 1 at base with every test passing; an unchanged-head pre-run at 223fbe11 showed the same exit, and at head it exits 0.
