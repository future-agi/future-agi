# OME-36 r10 plan: Sandboxes off state

Base: ome-36/sbx-r9 at c55dddb62a2a606ce39674a2c0a1ec68b383c473. Branch: ome-36/sbx-r10.
Scope: frontend/src/sections/omega/sandboxes/\*\* and docs/ux/sbx-r10/ only.

## Order

0. PRIOR-ART.md (capability off, admin diagnostic, ask your admin, failed re-check) and the rules this round applies.
1. Default template select describes templates only (s7b, s7e).
2. New sandbox, when creation is blocked: a full-height sheet at the product drawer width (full width on phones) that says what is missing, shows what can be set, and gives the one action that unblocks (s7c, s8c, s8f, s8i).
3. Older server (503): an admin diagnostic (what is unreachable, status, Copy details), with the in-app Updates path as the primary action and Learn more secondary (s9a).
4. Failed Check again: what was checked, when, the known cause and the next step, in a status tone (s2c, s9c, s9d).
5. Name who acts, and preview a copied request and its recipient before copying (s7g, s1b, s3, s4, s5).
6. P3s: the 390 title split, the toast close button at 390, the floating assistant button in dark mode.
7. Every other r9 issue, lowest step first: S7, S8, S9, S5, S1, S3, S6, S2, S4.

## Who owns which file (one writer per file at a time)

- Settings: settings/SandboxSettingsPage.jsx, lib/settingsForm.js (item 1, settings issues in S5, S7, S8, S9).
- Drawer: create/CreateSandboxDrawer.jsx and new create/\* files (item 2).
- Off state: components/SandboxesOffState.jsx, OffActions.jsx, SandboxErrorState.jsx, SandboxesUnavailable.jsx, lib/offerCopy.js, harness (items 3 to 6, page issues in S1 to S6 and S9).
- Banner, after the off state: components/CreateRefusalBanner.jsx, list toolbar, lib/offerCopy.js refusal copy (banner issues in S7 and S8).

Each change starts with a test that fails at c55dddb6. A separate verifier re-runs that test at c55dddb6 and runs the browser harness for the touched scenes (1440 and 390, light and dark) before the push.
