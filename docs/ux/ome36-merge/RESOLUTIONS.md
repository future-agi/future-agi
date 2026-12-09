# OME-36 merge: wire (368b48a6) + Phase 2A fix (78369e73)

`dsx/o36-wire-2a` merges `ome-36/build-2a-fix` into `ome-36/wire`. The two grew from `e311f908`.

The rule throughout:

- **The wire decides what renders.** A confirmed "Sandboxes are off" answer shows the redesigned recovery screen (`components/RecoveryPanel.jsx`, `data-testid="sandboxes-recovery"`). The legacy off screen does not render for it.
- **2A decides which data is trusted.** The model the redesign renders always comes out of `guardRecovery`, built from the 2A list owner's (`createRecoveryRead`) scoped, generation-stamped answer.
  - A model from another workspace, an older read or another viewer is refused.
  - So is an unverified off shape, or a projection that doesn't match.
  - A refused model shows only the neutral shell: "Couldn't show sandbox recovery." with Check again and nothing else.

No vitest, build or browser run happened on this machine. A cloud run proves the merge.

## The four conflicted files

### `frontend/src/sections/omega/sandboxes/SandboxesListPage.jsx`

**From 2A (all of the data path):**

- `WorkspaceList` / `ListOwner` keyed per workspace, with the `createRecoveryRead` owner.
- `ListAccess` / `UpdatesAccessProbe`.
- `ListBody`'s evidence, `guardRecovery`, `unverifiedOff` / `heldOffFallback`, the edit bit and viewer.
- The `isFetchedAfterMount` gate (the 5 s cache stick).
- The legacy banner's `pendingListJoin` / `failedSettingsJoin` retry (the duplicate list GETs and the banner vanishing on a failed first read).
- `networkNotice`. The raw reason is never passed to the banner.
- The drawer-caps guard (rejected list evidence stays out of the open drawer).
- Focus return, and the `NewButton` `recoveryEntry` 390 wrap.

**From the wire:**

- In the off branch, a guarded model with a cause renders `GuardedRecoveryPanel` (the wire's `RecoveryPanel`). This replaces 2A's `SandboxesOffState` resolved view.
- `SessionGate renderAbsent` → `AbsentInstall` → `ListRecoveryOff` for the Standalone "not available on this install" cause, with its own `recoveryFrame`.

**Dropped:**

- The wire's `useHeldListAnswer` / `isDeploymentOff` held answer in `ListBody`. The 2A owner's answer replaces it; it is already held through polls and checks, scoped and guarded.
- The legacy `useSandboxesUnavailable` / `useSettingsOffer` path. 2A had already removed it.

**Why:** the wire's adapter built its own answer straight from the query, with `generation: 1` and no workspace stamp. Rendering from it would have bypassed the 2A cross-workspace guard. Instead, the redesign takes the guarded model, so every guard sits in front of what it renders.

**Small changes made in the merge:**

- `AbsentInstall` takes its scope from `useScope()` (`"none"` when unset), so the guard always has a scope.
- `recoveryFrame` uses the 2A 390 `recoveryEntry` button and tolerates a null (refused) model.

### `__tests__/SandboxesListPage.test.jsx`

- **"when only the gateway check fails":** kept the wire's rewrite (`sandboxes-recovery`, `data-cause="SERVICE"`, h2 heading). Added 2A's `SERVICE_FINDING` visibility check and 2A's `expectBlockedOffEntry()`, which also proves a click opens no drawer. Kept the wire's Check again check and a legacy-panel-absent check.
- **The 2A "when sandboxes are off on this deployment" block** (real client, 503): the panel is now the redesign. Moved to `sandboxes-recovery` with the cause and an h2 heading, plus a legacy-absent check.
  - 2A's checks stay as they were: `SERVICE_FINDING`, the canonical reason replacing the raw one, no operator words, no Try again, `expectBlockedOffEntry`.

### `__tests__/SandboxesOffRound11PageFix.test.jsx`

- **Timeout and sign-in cases:** kept the wire's rewrite (`recovery-check-result`, `data-outcome="failed"`, the cause held). Added 2A's exact two-line checks: `assertTwoLines`, the exact `<p>` lines, and the "Sign in" result button.
- **Wire-message cases:** both blocks kept, since they test different things.
  - The wire's "distinguishes %s in the diagnostic and copy preview" checks the wire facts, the status shown once, and the preview rows.
  - 2A's "handles %s in the diagnostic and copied details" checks the Server message rows in the copied text, and that the raw message is never shown or copied. It now opens the redesign's preview instead of the old diagnostic table.
- **`openPage` default:** now `sandboxes-recovery`. Every page in this file reads a confirmed off answer through the real wire adapter.
- **2A's "no result published" checks:** the old checks were `sandbox-check-result` absent. That id now never exists, so the checks would pass vacuously. They became `expectNoPublishedResult`: the redesign's always-mounted slot has `data-outcome=""` and no "— checked/tried" line.

### `__tests__/Unavailable.test.jsx`

- **The three conflicted cases** (EE's real 200, and the two 503 "switched off" cases): kept the wire's rewrite, which includes the status in the preview. Added 2A's checks: `expectCalm(HOST_BLOCK)`, `SERVICE_FINDING` / `SERVICE_OFF_TITLE` visible, and the legacy panel absent.
- **Non-conflicting 2A list-page tests over the real client** (confirmed answers): now find the redesign via `findRecoveryPanel(cause)`, which also asserts the legacy panel is absent. `offPanel()` uses it.
- **`sandbox-off-actions` → `recovery-actions`.**
- **The diagnostic `table` → the redesign's `recovery-preview` rows.**
- **The setup guide:** 2A asserted an `<a>` with href, target and rel. The redesign's action is a button that calls `window.open(SELF_HOST_DOCS, "_blank", "noopener,noreferrer")`, so the test now spies on `window.open` for the URL, the target and noopener.
- **Absences checked by action id:** "member gets no setup guide / no Settings link / no Learn more" is now checked by `recovery-action-<id>` as well as by role and name. Otherwise a button would pass a link-only negative.
- **Unchanged:** Settings, detail and Files-tab tests (still the legacy `sandboxes-unavailable` off state, which this merge does not touch). List tests that stay on the list also gained a `sandboxes-recovery` absent check next to their `sandboxes-unavailable` one.

## Files changed beyond the four

- **`list/ListRecoveryOff.jsx`:**
  - New exported `GuardedRecoveryPanel`, the one place the list page and Standalone render `RecoveryPanel`. It takes only a guard-passed model, plus its evidence and viewer.
  - It carries 2A's focus behaviour: the sign-in and Updates return intent via `useRecoveryFocusReturn`, and a return from the setup-guide tab focusing the guide, else Check again.
  - Sign-in only logs out an authenticated session (2A), with a same-origin `returnTo`.
  - The Standalone view shows the neutral shell when the guard refuses its model.
- **`lib/useListRecovery.js`:** `useListRecovery` (Standalone only now) returns `guardRecovery(evidence, viewer)` instead of a raw `resolveRecovery` result, so Standalone sits behind the same guard. `useHeldListAnswer` and `isDeploymentOff` are now unused exports, kept for a follow-up removal.
- **`components/RecoveryPanel.jsx`:**
  - Adds `data-recovery-action` on its actions and the result's sign-in, and `data-recovery-heading` on its h2, so 2A's focus-return helpers find them.
  - No change to markup, test ids, text or control types.
- **`components/OffActions.jsx`:** new `rememberRecoveryReturn(action, workspaceId)`. It records 2A's sign-in and Updates focus intent for the redesign's actions, with the same storage key, TTL and route rules.

## Not adapted here: other 2A list-page tests that read a confirmed off answer

These auto-merged without conflict. Their confirmed-answer cases render the full page over the real client, or `fakeApi` with `facts`. They assert 2A's resolved legacy view:

- `findByTestId("sandboxes-unavailable")`;
- `sandbox-check-result`;
- `sandbox-off-actions`;
- the `table` / `rowheader` "Sandbox diagnostic";
- `getByRole("link")` for setup guide, Learn more and Updates.

On the merged page they will fail until they are moved to the redesign's hooks the way the four files above were. Swapping only the panel id would let their negative checks pass vacuously, so this was not done blind. Counts per file, from grep:

| File                      | legacy panel refs | `sandbox-check-result` | off-actions | table/rowheader | link-role | `it` |
| ------------------------- | ----------------- | ---------------------- | ----------- | --------------- | --------- | ---- |
| SandboxesOffRound8        | 13                | 1                      | 0           | 2               | 8         | 46   |
| SandboxesOffRound7        | 12                | 1                      | 0           | 0               | 4         | 30   |
| SandboxesOffRound6b       | 12                | 0                      | 0           | 0               | 8         | 25   |
| SandboxesOffRound6        | 13                | 1                      | 0           | 0               | 0         | 9    |
| SandboxesOffRound5        | 8                 | 1                      | 0           | 0               | 2         | 20   |
| SandboxesOffRound4        | 8                 | 0                      | 0           | 0               | 9         | 7    |
| SandboxesOffRound11Page   | 8                 | 2                      | 0           | 6               | 1         | 11   |
| SandboxesOffRound10C2b    | 1                 | 1                      | 0           | 4               | 5         | 8    |
| SandboxesOffRound10C2bFix | 1                 | 1                      | 0           | 2               | 1         | 4    |
| SandboxesOffRound9Reason  | 1                 | 0                      | 1           | 0               | 4         | 10   |
| SandboxesOffRound11Hold   | 3                 | 0                      | 0           | 0               | 0         | 1    |
| SandboxesOffHost          | 3                 | 0                      | 0           | 0               | 4         | 6    |
| SandboxesOffRound3        | 4                 | 0                      | 0           | 0               | 0         | 8    |
| SandboxesOff              | 1                 | 0                      | 0           | 0               | 2         | 6    |
| ListRejectedDrawerReason  | 1                 | 0                      | 0           | 0               | 0         | 1    |

Some of these references sit on fallback (unverified) paths, which still render the legacy `sandboxes-unavailable` neutral shell and stay valid. Only the confirmed-answer cases need moving. The 2A browser harness (`__tests__/browser/*`, `run-sandboxes-browser.mjs`) still drives 2A's resolved DOM for confirmed answers, so it needs the same pass. The wire's `e2e/flows/walks/sandboxes-unavailable.spec.ts` already expects the redesign, but needs a re-run against the merged page.

Expected to pass unchanged on the merged page:

- `RecoveryGuardWorkspace` (its confirmed parts use role and name; its guard parts use the neutral shell);
- `OffStateLongWorkspaceWrap` (the redesign's body has `overflow-wrap: anywhere`);
- `ListRecoveryWire`;
- `StandaloneInstallRecovery`.
