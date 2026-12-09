# OME-146 r3E — residuals of r3A (rows 32/33): saved-view close by keyboard, Observe search at 360

Branch `ome-146/seal-fixes-r3e`, from `e3b1c6120f82de12d92bc62bfd8463be800b627a` (origin/ome-146/seal-fixes-r3a head, checked).
Base for RED proofs and "unchanged" checks: e3b1c612. Fast-forward only; no merges, no force.
All commits are nik13 <oss@futureagi.com> (author and committer) with no trailers.

## Commits

| sha | what |
|---|---|
| 2a04d284 | item 1: the saved-view tab's close (x) can be reached and used from the keyboard (CustomViewTab.jsx + CustomViewTab.keyboardClose.test.jsx) |
| 5d60b4ab | item 2: the Observe search fills its toolbar line on phones (InputOutputSearch.jsx + InputOutputSearch.phoneWidth.test.jsx) |
| 0f2ed8bf | shots + STEPS.md (docs/ux/ome146-r3e/) |
| 71e7d138, next | this report (draft, then final) |

Patch: `git format-patch e3b1c612..HEAD`. Its size and sha256, together with the final head, are on board note `patch:ome-146/seal-fixes-r3e` and in the task result. They cannot be stated here, because this commit is part of the patch.

Files touched: only the 2 allowed files, their 2 new tests, and docs/ux/ome146-r3e/.

## Items

### 1. Inactive saved-view tab close (x) reachable without a mouse: FIXED
- frontend/src/components/observe-tabs/CustomViewTab.jsx:142-145: the close is in the tab order (`role="button"`, `tabIndex 0`) and named `Close view <name>` (Iconify's default `aria-hidden` is turned off).
- :150-163: Enter or Space call `onClose(view.id)` and stop the event, so the tab is not opened as well. Space keyup is stopped too, so the parent `<button>` does not click. Key repeat is ignored.
- :94 and :174-180: the close is visible (opacity 1) when the tab has keyboard focus (`&:focus-visible .close-btn`) or when the close itself has focus. When the close has focus it also gets a 1px primary outline, which takes no room.
- Unchanged: `&:hover .close-btn` opacity 1; the active tab's close is at opacity 1 with no hover (the touch rule); an inactive tab's close is at 0 when idle; icon width 12; the tab's sizes, colours and transition. The tab is still a `<button>` with the same accessible name (`<name> · Press N`). dnd-kit uses only PointerSensor, so keys on the close cannot start a drag.
- Test: src/components/observe-tabs/__tests__/CustomViewTab.keyboardClose.test.jsx (7 tests).
- Shots: view-tab-keyboard-close-390-light.png, view-tab-keyboard-close-1440-light.png.

### 2. Observe search at narrow phones: FIXED
- frontend/src/sections/projects/LLMTracing/InputOutputSearch.jsx:39-52: below sm only (`theme.breakpoints.down("sm")`), the search has width auto, min-width 160, flex-grow 1 and flex-basis 160px, so it fills its line. The base declarations (width xs 240 / md 140 / lg 240, max-width 100%, min-width 140, flex-shrink 1) are kept byte for byte, so sm and up get exactly the CSS they had at e3b1c612. The phone rule comes after the xs width rule, so it wins below 600px.
- Test: src/sections/projects/LLMTracing/__tests__/InputOutputSearch.phoneWidth.test.jsx (3 tests). The existing ObserveTabBar.layout.test.jsx md contract still passes unchanged.
- Shots: traces-toolbar-360-light.png, traces-toolbar-390-light.png, traces-toolbar-1440-light.png.

## Real-browser measurements (Playwright Chromium 1140, component harness, 3 saved views, Trace tab active, light)

| tree | width | toolbar lines | search x,y,w | page/main sideways | controls past the viewport outside the tab-strip scroller |
|---|---|---|---|---|---|
| e3b1c612 | 360 | 4 | 16,158,240 | 0 / 0 | 0 |
| head | 360 | **3** | 127,120,217 (right 344) | 0 / 0 | 0 |
| e3b1c612 | 390 | 2 | 127,120,240 (right 367) | 0 / 0 | 0 |
| head | 390 | **2** | 127,120,247 (right 374) | 0 / 0 | 0 |
| e3b1c612 | 1440 | 1 (under the tabs) | 663,72,240 | 0 / 0 | 0 |
| head | 1440 | 1 | 663,72,240 | 0 / 0 | 0 |

- 1440: every control rect in the tab bar and toolbar is equal to e3b1c612 (rounded to 0.1 px). The only difference is the 3 new focusable `Close view …` entries; the close svg sits at exactly the same place as at base.
- 390: the only difference is the search width (240 to 247, ending at the 16 px padding edge).
- 360: line 1 is Trace/Spans + search, line 2 is Past 7D, Filter and More, line 3 is Evaluate. At base, the search took a line of its own.
- Score analytics, Insights and the saved-view tabs that run past the edge at 360/390 sit inside the tab strip, which scrolls sideways. That is the same at base.
- Keyboard (head, 1440 and 390): Tab reaches the inactive tab (stop 8) and then its `Close view Errors last week` (stop 9). The close is at opacity 1 when the tab has focus and when the close has focus, with an outline, and it is inside the viewport. Enter opens the "Delete “Errors last week”?" confirmation and does not switch tabs; so does Space (checked after a reload). At base no close is reachable (opacity 0 while focused).
- Mouse (same at base and head): an inactive close is 0 when idle and 1 on hover; the active close is 1. After a mouse click on an inactive tab, it is active and shows its close; the others are 0 (no focus-visible after a click).
- Touch (390, hasTouch + isMobile; same at base and head): a tapped tab becomes active with its close at 1; the others stay at 0.
- A focused tab's bounding box at 1440 is the same as unfocused (743,38,144x26).

## RED proof (new tests copied into e3b1c612, run, then removed)
- CustomViewTab.keyboardClose.test.jsx: base 5 failed / 2 passed. The 2 that pass are guards that things are unchanged: Enter on the tab still opens it, and active 1 / inactive 0 at width 12px. Head: 7 passed.
- InputOutputSearch.phoneWidth.test.jsx: base 2 failed / 1 passed. The one that passes is the guard that sm and up are unchanged. Head: 3 passed.
- An adversarial verifier re-ran both at base and head independently, with the same counts.

## Proof (vitest, base vs head, one tree at a time)
- Folders: src/components/observe-tabs and src/sections/projects/LLMTracing (all test files). Also included, because they render CustomViewTab: UsersView UserDetailTabBar.test.jsx, UserDetailTabBar.dateWindow.test.jsx and CrossProjectUserDetailPage.layout.test.jsx. Each file was run on its own (`timeout 300 npx vitest run <file> --maxWorkers=1`), 2 at a time.
- Base e3b1c612: 176 files, every exit code 0, 2268 tests passed (2266 distinct ids), 0 failed.
- Head 5d60b4ab (later commits are docs only): 178 files, every exit code 0, 2278 tests passed (2276 distinct ids), 0 failed, 0 skipped.
- PASS_TO_FAIL by id: **EMPTY** (0). There are 10 new ids (7 CustomViewTab.keyboardClose, 3 InputOutputSearch.phoneWidth), and all of them pass. No ids were removed.

## Static checks
- eslint on the 4 files: 0 errors. There are 4 warnings in CustomViewTab.jsx (unused Box, IconButton, isDirty, theme), and the same 4 are there at e3b1c612.
- prettier --check: clean on the 4 files. Conflict markers: 0.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 `git --log-opts=e3b1c612..HEAD`: no leaks found.

## Notes (not blocking)
- The close is a `role=button` inside the tab's `<button>`, which is nested interactive content. The brief asks for a focusable close with an accessible name, and Chromium exposes it as a button that is reachable and works. Making the tab a non-button would break callers that look for `closest("button")`.
- If the close is clicked with the mouse and the delete dialog is closed with Escape, focus returns to the close. It then shows (focus-visible after a key press) until focus moves. If Cancel is clicked instead, it stays hidden.
- The full e2e stack was not run, because there is no backend on this VM. Browser checks used the component harness, which mounts the real components.

## Workflow
2 Workflow runs, 4 agents, all claude-opus-5-5 effort high (no Sonnet): a harness builder, a writer for item 1, a writer for item 2, and one adversarial verifier (PASS on both items). The orchestrator changed item 2's sx before committing: the writer's responsive `minWidth {xs,sm}` moved the plain `min-width:140px` declaration under `@media(min-width:0px)` and broke an existing md contract test. A phone-only `down("sm")` block keeps every base declaration as it was.
