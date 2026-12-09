# OME-34 fold on F35: proof

- Base arm F35 `fa/final35-o36` = `ad07e3ec9ba8847d1d753b2832a0155dec7adc43`.
- Fold input `fa/f35-fold-o34` = `5bff2d81ced79c4e3080a5080127172bb501ae65`: one commit on F35 with 9 files carrying conflict markers, from `fa/f10-fold-ome34` `5240d894`.
- Commits on `fa/f36-o34`, each pushed, never forced, nik13 author and committer:
  - `3234ff98` Resolve the OME-34 fold onto F35 (the 9 files).
  - `4f313aad` Your accounts rows pass again after the OME-34 fold (step 3b).
- Conflict markers left: **0** (checked with `grep -E '^(<<<<<<<|=======|>>>>>>>)'` on the 9 files).

## Resolution per file

The marker blocks had no base section: `<<<<<<< fa/final35-o36` is the FA line, `>>>>>>> fa/f10-fold-ome34` is OME-34. Six lanes resolved them, one writer per file, and an independent verifier then diffed each file against both sides, ran eslint and the lane's tests.

| file                                            | FA line kept                                                                                                                                                                                                             | OME-34 kept                                                                                                                                                                                      | wording                                                                                                                                                                                                                                                                              |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `connectors/IntegrationsSection.jsx`            | Owners and admins turn connectors on in place: the banner gets the pending state and the saved-server count. Config and status refresh, deployment gates and catalog gates are unchanged.                                | The connect-to-enable check: no hint while the catalog loads or is empty, or for held, already-added or not-ready apps. One add-server action on an empty catalog; a failed read offers a retry. | "Try again" (OME-34): browse and r11 tests pin it at the tip.                                                                                                                                                                                                                        |
| `connectors/components/ConnectorsOffLine.jsx`   | The role-gated Turn on connectors button and its pending state, phone stacking and the saved-server sentence. Members read who can turn connectors on, with no button and no link.                                       | Owners and admins also get a link to the MCP servers tab. ", or by connecting an app." appears only when an app can actually be added.                                                           | FA text kept, because `IntegrationsSection.turn-on-connectors.test.jsx` (F35, newer feature) pins "Connectors are off for this organization.", "Turn on connectors" and "An owner or admin can turn them on." and rejects "MCP page". The link reads "MCP tools", the sidebar label. |
| `connectors/mcp-turn-on.js`                     | Every FA export (turn-on, failure, member and saved-server copy; switch helpers; refusal handling). Each importer was checked.                                                                                           | `OR_BY_CONNECTING`, plus `CONNECTORS_OFF_ADMIN_ALTERNATIVE` to introduce the link.                                                                                                               | As above.                                                                                                                                                                                                                                                                            |
| `connectors/components/IntegrationsGrid.jsx`    | Desktop columns and saved layout, connected-first order, auth labels, approval-aware tool counts, the held-app link, and Connect only for eligible users. With connectors off, Connect opens the drawer without writing. | Stacked cards below 640 px, a shared skeleton, the full status on cards, a 44 px Connect target, and one status renderer for grid and cards.                                                     | FA "Not added" and the Connect title stay: `IntegrationsGrid.auth-cards.test.jsx` and `catalog-repairs.test.jsx` pin them.                                                                                                                                                           |
| `connectors/components/ConnectForm.jsx`         | Credential-completeness and MCP-readiness guards, multipart validation and secret clearing, masked inline refusal and retry, and the replace, sign-in and drawer flows.                                                  | The key field takes focus when a submit fails key validation.                                                                                                                                    | No wording conflict.                                                                                                                                                                                                                                                                 |
| `mcp/MCPManagementSection.jsx`                  | Owner/admin deployment remedy and member notice, the fresh-status gate before any grants request, and the pending approvals count on the desktop tab and the phone shortcut.                                             | The banner is the single retry for an unreachable gateway, with retry progress. Clients keeps its status-only retry.                                                                             | FA owner/admin OAuth text kept: `MCPManagementSection.clients-switch.test.jsx` pins it.                                                                                                                                                                                              |
| `mcp/approvals/ApprovalsTab.jsx`                | Linked-approval highlight and cache guards; approve only with fully reviewable, non-private recorded arguments, sending their fingerprint; previews, results, Deny-only cases, role and route gates.                     | Save deadline, explicit retry, late-acknowledgement handling, announcements, inline refusals, refresh recovery, focus return; stale confirmations close when a binding changes.                  | FA chips and empty-state guidance (`ApprovalsTab.state-wording.test.jsx`) and "Virtual server: Deleted virtual server" (`g24cWords`) kept; OME-34 tooltip kept.                                                                                                                      |
| `mcp/approvals/ApprovalsTab.g24cWords.test.jsx` | Exact sentence-case server labels, hidden IDs, Copy reference contents.                                                                                                                                                  | The Unknown server tooltip, the stored-ID fallback, and exact-key precedence over a colliding stored ID.                                                                                         | As ApprovalsTab.                                                                                                                                                                                                                                                                     |
| `mcp/approvals/useApprovals.js`                 | 2-second polling while a call is `awaiting_record`; approve refused without a 64-hex `args_hash`.                                                                                                                        | The acknowledged-decision cache, duplicate-decision suppression, list overlay, cleanup listener and status normalisation.                                                                        | No wording. **No "unmatched reply throws" check** (lead ruling): a decision reply is never rejected for naming another request.                                                                                                                                                      |

Verifier verdicts:

- `ok` for ConnectForm, MCPManagementSection, ApprovalsTab and IntegrationsGrid.
- The section-offline lane reported "broken". Its defects were all in OME-34 test files outside the lane (see NEW failures); it found none in the resolved files.

## Step 3b: Your accounts (`IntegrationsSection.r5-accounts.test.jsx`)

The file came in with the OME-29 fold (`135df4e9`). Six cases fail at F35 and at the fold input: 7 total, 1 passed, 6 failed. Neither the FA line nor OME-34 caused them. `MyConnections.jsx` is the same at F35 and at snapshot `a981c771`, and no later change made the expectations stale. All six were **product defects**, fixed in `IntegrationsSection.jsx`, `components/MyConnections.jsx` and `components/connection-cleanup.js`. No test was changed.

The inventory API names a person's connections by server slug, while the catalog holds the app name. The fix maps server to app name, and uses that name on the rows, the buttons and the cleanup notice. It also:

- leaves out finished revoked rows that have nothing left to do, and keeps the rows that still need cleanup or vendor action;
- names the vendor, and where to remove access, when the vendor never confirmed;
- has the empty Connected view say how to connect an app with a key or a sign-in.

Counts:

- r5-accounts at the tip: **7/7/0**.
- An independent verifier passed the fix ("ok") on 31 connectors test files, which all keep 388 passed and 0 failed.

Step 3b also brought in a third commit:

- `0fe565a8`: connector tests expect F35's empty-key guard and connectors-off wording.
  - `IntegrationsSection.r11.test.jsx`: 13 cases before and after; now 13/13/0.
  - `AppDetailDrawer.w07-connect-off.test.jsx`: 8 cases before and after; now 65/65/0.
  - No case was removed or skipped. An independent verifier passed it ("ok").

## Hook checks, by name (run inside `node:22.18`, deps from the lockfiles)

| commit            | files                                                                   | `check-staged-safety.mjs` | `lint-staged-frontend.mjs`                                                   |
| ----------------- | ----------------------------------------------------------------------- | ------------------------- | ---------------------------------------------------------------------------- |
| `3234ff98`        | the 9 resolved files                                                    | 9 checked, rc 0, passed   | 9 checked, rc 0, passed (prettier rewrote `ConnectorsOffLine.jsx`, restaged) |
| `4f313aad`        | `IntegrationsSection.jsx`, `MyConnections.jsx`, `connection-cleanup.js` | 3 checked, rc 0, passed   | 3 checked, rc 0, passed (prettier rewrote `MyConnections.jsx`, restaged)     |
| `0fe565a8`        | the 2 connector test files                                              | 2 checked, rc 0, passed   | 2 checked, rc 0, passed                                                      |
| this proof commit | `docs/proof/f36-o34/*`                                                  | see the RESULT            | n/a (no frontend files)                                                      |

## vitest, one file per run (`vitest run <file> --reporter=json`, 5 files at a time)

**PARTIAL: the 90-minute limit cut both arms short.**

| arm | ran at                                       | files run (of total)                                                         | total / passed / failed |
| --- | -------------------------------------------- | ---------------------------------------------------------------------------- | ----------------------- |
| F35 | `ad07e3ec`                                   | 275 of 585: all budgets, connectors (79/79), keys and logs; 7 of 194 mcp     | 2157 / 2140 / 17        |
| tip | `4f313aad`, the fold and step 3b product fix | 188 of 612: all connectors (80/80 incl. the new r11), then mcp, then budgets | 1785 / 1753 / 32        |

Not run at either arm, so no counts: the rest of mcp, plus settings and webhooks.

Compared at both arms: 86 files run at both, plus 4 that exist only at the tip (`vitest-compared-perfile.tsv`).

| arm | total / passed / failed |
| --- | ----------------------- |
| F35 | 876 / 862 / 14          |
| tip | 931 / 903 / 28          |

- At the tip, no suite had 0 tests or a load error.
- No suite's count drifted more than 10% below base.
- Per-file tables:
  - `vitest-f35-perfile.tsv`
  - `vitest-tip-perfile.tsv`
  - `vitest-compared-perfile.tsv`, rows formatted total/passed/failed.

The 14 F35 failures:

- 6 are r5-accounts, fixed in step 3b.
- 8 are in oauth-config, disconnected-state, k2-registration and my-connections. All 8 pass at the tip; they are load-time failures at F35, as the F33 proof also saw.

### NEW failures at the tip (28, all in OME-34 test files that do not exist at F35)

1. **5 connector cases, fixed in `0fe565a8`.** They are in `IntegrationsSection.r11` (4) and `AppDetailDrawer.w07-connect-off` (1). Each asserted pre-F35 behaviour that a newer FA-line guard supersedes:

   - F35 disables Connect while the key is empty.
   - F35's `IntegrationsSection.turn-on-connectors.test.jsx` pins the split connectors-off wording and rejects "MCP page".
   - On a phone, an eligible admin gets Connect, not a per-card "Connectors off" label (`catalog-repairs.test.jsx`).

   RESOLUTIONS.md (fold-ome34) lines 222, 224, 225, 226 and 227 name the OME-34 intent each case keeps. The counts after the fix come from the verifier at `0fe565a8` content.

2. **23 approvals cases, NOT fixed: open.** They are in `ApprovalsTab.decision.test.jsx` (11) and `ApprovalsTab.r11.test.jsx` (12), both OME-34 files that do not exist at F35. Their fixtures carry no recorded call arguments. F35's approval guard keeps Approve off until the recorded arguments are fully reviewable and sends their 64-hex fingerprint, so the fixtures cannot reach the OME-34 paths they test: deadline, late acknowledgement, conflict focus and retry.

   - The product keeps both behaviours; the ApprovalsTab verifier found no resolution defect.
   - A fixture update (adding recorded arguments) was started in a scratch worktree. The time limit cut it before its independent verifier ran, so it was not kept.

   This is not an intended OME-34 change. It is stale OME-34 fixtures against F35's newer approval guard, and it is the remaining follow-up.

## Build and e2e

- `yarn --cwd frontend build` at the tip: **rc 1**, from the same single pre-existing lint error as F35.
  - The error: `src/sections/omega/deployments/__tests__/vaultContract.test.js:17:23 'process' is not defined`, raised by vite-plugin-checker's eslint. The fold does not touch this file.
  - F35 `ad07e3ec` builds with rc 1 and that same error: 1 error and 1204 warnings at F35, 1 error and 1208 warnings at the tip.
  - Vite transformed all 15048 modules at the tip.
- `cd e2e && yarn typecheck`: rc 0. `yarn catalog`: rc 0. `git diff --exit-code e2e/FLOWS.md`: rc 0, clean.

## gitleaks (v8.30.1, default rules only via `[extend] useDefault = true`; the repo's own config was not used) over `ad07e3ec..4f313aad`

- 2 findings, both `generic-api-key`, both in the fold input `5bff2d81` and not in this fold's commits:
  - `frontend/src/sections/gateway/keys/rotate.js:15`, a comment naming wording bindings (`KEYS-ROTATE-8, KEYS-ROTATE-13`).
  - `docs/fold-ome34/RESULT.md:38`, which quotes that comment.
- Both are false positives. The three fold commits have 0 findings.
