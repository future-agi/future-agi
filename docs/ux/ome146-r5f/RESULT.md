# OME-146 r5F result

Branch ome-146/seal-fixes-r5f, from c54d8d107cc1520046d0903c468f00b5f44026ad (origin/ome-146/seal-fixes-r5d head checked; inputs SHA256SUMS OK). Files changed: frontend/src/sections/projects/Alerts/components/CreateAlertsDrawer.jsx and one new test, frontend/src/sections/projects/Alerts/__tests__/alert-create-focus-above-footer-390.test.jsx. AlertSettingsForm.jsx, AlertConfiguration.jsx and SelectAlertType.jsx are unchanged: the focusable fields are inside the drawer's scrolling paper, and the fix belongs to the drawer.

## Fix (r5D open point: a field reached with Tab sat partly under the phone footer)
Below sm only (the `isPhone` / `[phone]` paths):
- The sticky header and the sticky footer are measured (offsetHeight, kept current with a ResizeObserver). The drawer paper, which is the scroll container, gets `scroll-padding-top` = header height + 8 px and `scroll-padding-bottom` = footer height + 8 px, so the browser's own focus scrolling stops short of both bars.
- A `focusin` listener on the paper takes the focused control's visible box (its MUI input root or button root) and scrolls the paper just enough to put that box between the header's bottom edge and the footer's top edge, with an 8 px gap. Tab moves it up from under the footer; Shift+Tab moves it down from under the header. A control taller than the free space is aligned to the top. Controls inside the header and footer are left alone, because those bars are always on screen.
- sm and up: no style or listener is added. The paper and the header only get refs.

## Commits
8d3aa23c (RED test), 0b897fa8 (fix), 269a4b1f (test: longer lazy-load waits for a busy runner). fab3b317 (this file and the shots), ea678ffe (review follow-up).

## RED proof
- jsdom (mocked phone layout: 390x600, 140 px sticky header, 72 px sticky footer, 56 px control rows that move with scrollTop): with only CreateAlertsDrawer.jsx restored to c54d8d10, all 3 tests fail. Type step: 13 radios reached with the arrow keys sit under the footer. Configuration and edit: 14 Tab/Shift+Tab stops sit under the footer (e.g. "Preview at 1164..1204 (scrollTop 0)"). At the tip: 3 of 3 pass.
- Chromium at c54d8d10: 53 of 310 focus stops not fully visible. 390x844 configuration Tab: Metric 56.78 px past the footer top. 390x844 Shift+Tab: date presets up to 134 px under the header. 390x600: Preview 57.11 px past the footer top (configuration and edit), Feedback score 57 px (type, arrows), Interval 136.22 px under the header. Paper scroll-padding was auto.

## Real browser (Playwright Chromium 1140, headless, component harness mounting the real drawer with network mocked)
Focused control box = closest MUI input root or button root. Fully visible = top >= header bottom and bottom <= footer top. Tip 0b897fa8:
| viewport | step | direction | stops (content) | not visible | min gap to footer | min gap to header |
|---|---|---|---|---|---|---|
| 390x844 | type | Tab / Shift+Tab | 7 (1) / 7 (1) | 0 / 0 | 513 | 104 |
| 390x844 | type | ArrowDown / ArrowUp (13 radios) | 13 / 13 | 0 / 0 | 51 | 104 |
| 390x844 | configuration | Tab / Shift+Tab | 29 (23) / 29 (23) | 0 / 0 | 8.44 / 60.89 | 16 |
| 390x844 | edit | Tab / Shift+Tab | 31 (25) / 31 (25) | 0 / 0 | 23.44 / 60.89 | 16 |
| 390x600 | type | Tab / Shift+Tab | 7 (1) / 7 (1) | 0 / 0 | 269 | 104 |
| 390x600 | type | ArrowDown / ArrowUp | 13 / 13 | 0 / 0 | 8 / 187 | 104 / 8 |
| 390x600 | configuration | Tab / Shift+Tab | 29 (23) / 29 (23) | 0 / 0 | 39.23 / 60.89 | 16 |
| 390x600 | edit | Tab / Shift+Tab | 31 (25) / 31 (25) | 0 / 0 | 7.83 / 60.89 | 16 / 8 |
Footer 57 px in every run. Tip scroll-padding top/bottom 144/65 px (create) and 110/65 px (edit). No horizontal overflow. Footer buttons were focusable in both directions and inside the viewport at y=552..584 (390x600).
1440x900 and 768x1024, c54d8d10 vs tip: type step 146/146 rects, configuration 422 (768: 406), edit 434 (768: 418). 0 differ. The paper styles are equal, and the scrollTop sequences when tabbing at 1440 are identical.
Open point (base behaviour, not in this change's files): in the configuration and edit steps, some selects open their menu when focused. A real Escape keypress did not close them in the harness at c54d8d10 or at the tip, and the open menu's backdrop blocked pointer hits on the footer buttons. Keyboard focus still reached the buttons. Once a menu was closed, all footer buttons passed. Screenshots were taken with menus closed through their own outside-click path, except where a menu is visible in the shot.

## Review follow-up (ea678ffe)
The reviewer (gpt-6.2-sol) raised two points, and both are fixed. (1) Major: a mouse press on the visible edge of a partly covered button focused it, and the scroll then moved the button away before the click landed. The correction now runs only for keyboard focus: a pointerdown sets a flag on the paper, and the next keydown clears it. (2) Minor: the fixed 8 px gap could push a fitting tall field (Slack Notes) 4 px under the footer. The paper now scrolls only when the box is actually under a bar, and the gap shrinks to half of the spare space.
Re-check at ea678ffe: the new test (3) and alert-create-flow-390-footer (6) pass, 9 of 9. Chromium 390x600 walk again, 150 stops: type Tab/Shift+Tab 0 of 1 content stops hidden, arrows 0 of 13 each way; configuration Tab/Shift+Tab 0 of 23 each, min footer gap 39.23 px; edit Tab/Shift+Tab 0 of 22 each, min footer gap 7.83 px. eslint 0 errors, prettier clean. The 1440 path is untouched: the listener is added only when isPhone.

## Proof
- vitest, each file under frontend/src/sections/projects/Alerts run alone (300 s, 3 at a time, on a busy host with load around 26 on 8 CPUs):
  - c54d8d10: 82 files, 78 rc 0. 595 ids: 589 passed, 6 failed.
  - Tip 0b897fa8: 83 files, 78 rc 0. 598 ids: 592 passed, 6 failed.
  - PASS_TO_FAIL by id: EMPTY.
- Each failing file re-run alone, at c54d8d10 and at tip 269a4b1f. Only the known base failure remains at both: alert-edit-preview-range-sentence, service_provider_error_rates case (r5D recorded it too). alert-create-flow-390-footer, alert-share-axis-range and alert-share-axis-unit pass at both; their earlier failures were lazy-load timeouts under load. The new test passes 3 of 3 at 269a4b1f. PASS_TO_FAIL: EMPTY.
- eslint (.eslintrc.cjs) on both files: 0 errors. prettier --check: clean. Banned test-title words: 0. gitleaks c54d8d10..HEAD: no leaks.

## Agents
Main session: Opus 5.5 at high effort. Workflow wf_63226c0d-d3f had 6 agents, all on gpt-6.2-sol (owner rule): a harness builder, a 390x844 verifier, a 390x600 verifier, a verifier that reproduced the bug at the base commit, a check that 1440 and 768 are unchanged, and a code reviewer.
