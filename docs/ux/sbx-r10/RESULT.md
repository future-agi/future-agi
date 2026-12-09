# OME-36 r10 result: Sandboxes off state

Branch `ome-36/sbx-r10`, from c55dddb62a2a606ce39674a2c0a1ec68b383c473. Head: the commit that adds this file (the proof below ran on its parent eead6b1590d6768b72b36457eacc25c1c8319f60, and this commit changes only this file).
Writers ran per file, each followed by an adversarial verifier: A Settings, B blocked drawer, C1 shared copy and actions, then C2b off-state pages and D2 banner and list. The lead pushed every commit after its verification. Commits are all by nik13 <oss@futureagi.com> (author and committer), with no merges and no force-pushes.

## Commits (c55dddb6..eead6b15)
- 5e71500ea8adbb8c9a4073fc64fb8c5b2d42238f docs(sandboxes): r10 plan for the off state round
- 25cd5695154491411fed67eb8651d41b7d5969ae docs(sandboxes): r10 prior art for an off capability, the admin diagnostic, asking an admin and a failed re-check, with the rules this round applies
- f75b2932171224493463a03c9040f0427a57bd4a test(sandboxes): R10 red — keep default fields local and explain unavailable choices once
- 1579e1859fd066c538b744b98bd5cef667e7c174 fix(sandboxes): R10 — keep template defaults usable and explain disabled settings in place
- 3c16000890b8657fb4e4680801c0c3b0baf1744e fix(sandboxes): R10 — keep guidance readable below disabled settings fields
- a178502c722f6b6565532147b55bc053a1aa8c4c test(sandboxes): R10 red — show why creation is blocked, what can run and who can help
- 487133f89cc0d0a2a0ad1fbd04ebc1f3a693a0cc fix(sandboxes): R10 — show what can run and who can unblock creation in a full drawer
- 530d3fb71bdc69e5660d14b7d055ee9cbc092241 test(sandboxes): R10 red — wait to name the right admin and explain failed checks
- 036a37310c1fbd155fa12b3babe6d3ba8299b3c1 fix(sandboxes): R10 — direct drawer requests to the right admin and explain failed checks
- 011980e8d9ad5ff8d62af040e27fbc62f9ada528 test(sandboxes): R10 red — preview admin messages and explain failed checks
- 6d4a12a469b17deb5eb01ac4c90612d55b148d73 fix(sandboxes): R10 — name the admin, preview what is copied, and explain failed checks
- 973fae1b50c112cfa716d2048e73ca8c5b9635c4 test(sandboxes): name the workspace admin in the reason-state request
- 517d01469c92da86ad83ccab3ed2b66fdd29c546 test(sandboxes): R10 red — withhold unknown 503 prose, keep Updates, and show one copy confirmation
- 655853c384a7171083c908f77f904d3b64663a88 fix(sandboxes): R10 — withhold unknown 503 prose, keep Updates, and show one copy confirmation
- 545e888e052e7db56617d0fd9dfc7b9775dd0ef2 test(sandboxes): R10 red — a deployment reason that names a cause still shows, and a plan limit travels in the copied details
- 1b3b74303d817cd3e57520dd91ab6018461dd682 fix(sandboxes): R10 — a reason that opens like the heading but names a cause is shown, and a plan limit is kept in the admin's details
- 0052d1204ef587f050a329546d41f45ffd8052bf test(sandboxes): R10 — the drawer's deployment-admin request is awaited once the settings read answers
- eead6b1590d6768b72b36457eacc25c1c8319f60 docs(sandboxes): r10 result so far

## PRIOR-ART.md rules (item 0, 25cd5695)
1. State the fact in the title (no split phrasal verb); put the cause in the next sentence.
2. Name who acts: "your workspace admin" (an Owner or Admin of the workspace) or "your deployment admin" (the person who runs this deployment).
3. Before copying, show who the request is for and the exact copied text. The label names the recipient, and the toast says "copied", never "sent".
4. A failed re-check says what was checked, the absolute time with timezone, the known cause and one next step, with an icon and words.
5. Admins get copyable diagnostics: what was checked, the status, the version if known, and no secrets.
6. Lead with the fix the viewer can use; Learn more is secondary.
7. Field messages describe only their own field.
8. While creation is blocked, the drawer says what is missing, shows what can be set, keeps Create disabled and offers one primary action.

## Items
- **Item 0: DONE.** 25cd5695, docs/ux/sbx-r10/PRIOR-ART.md. It covers 6 platforms with fetched URLs: GitHub Enterprise Server, GitLab, Vercel, Slack, Atlassian and Microsoft Entra.
- **Item 1: DONE.** Commits f75b2932, 1579e185 and 3c160008.
  - Default template keeps its stored or first offered template when only sizes are blocked, and never uses size words.
  - Default size owns the size messages.
  - Code: settings/SandboxSettingsPage.jsx (empty-field helper ~:184; defaults ~:568) and lib/settingsForm.js:109.
  - Tests: R10A-1, R10A-2, R10A-3 and R10A-5 in __tests__/SandboxesOffRound10A.test.jsx.
  - r8 pins R8-3 and R8V-2 ("Default template names a size cause") are deliberately reversed.
- **Item 2: DONE, with open edge cases.** Commits a178502c, 487133f8, 530d3fb7 and 036a3731.
  - The blocked drawer is full height, 480 px wide on desktop and full width on phones.
  - It explains what is missing and shows field rows (Template, Size, Network, Idle timeout) that name what can run.
  - The one primary is either Open sandbox settings at the refused card, or a request for the right admin, with its recipient and exact text shown first.
  - Create stays disabled with its reason beside it. The phone subtitle no longer orphans "timeout.".
  - Code: create/CreateBlockedPanel.jsx (new) and create/CreateSandboxDrawer.jsx. Tests: __tests__/SandboxesOffRound10B.test.jsx.
  - r8's compact-drawer pins (R8-8) are deliberately reversed.
  - Open verifier findings, not fixed: a template refused only because no fitting size can run can still offer an admin "Open sandbox settings"; and the drawer's Check again recognises only three host sub-reasons, so a 504 timeout or a network error reads "cause unknown".
- **Item 3: NOT DONE on this branch.** The 503 admin diagnostic UI (what answered, status, version "not reported", Copy details, Open Updates as primary) was written by C2b and is on `ome-36/sbx-r10-c2b-wip` (36e4d471). It did not finish verification and merging before the time limit. This branch has its building blocks: olderServerDiagnostic and olderServerDetailsText in lib/offStateCopy.js, which allowlist server prose (unknown prose is withheld, never shown or copied), plus a separate title for the older server.
- **Item 4: PARTLY DONE.**
  - Done: CheckResult in components/OffActions.jsx, with a warning icon, what was checked, absolute time with timezone, the cause and the next step; offCheckResult in lib/offStateCopy.js; and the blocked drawer's Check again uses it.
  - Not done: the list page and the banner still show the r9 line "Still no sandbox host. Checked just now." or "Still not available. Checked just now.". Wiring them is in the C2b and D2 WIP branches.
- **Item 5: PARTLY DONE.**
  - Done: the shared vocabulary in lib/recipients.js and RequestPreview (the copied text equals the previewed text).
  - Done: the member's off-state button now reads "Copy request for your workspace admin", with the toast "Request copied. Paste it to your workspace admin.".
  - Done: the blocked drawer names the recipient and previews the request.
  - Not done on this branch: the admin's "Copy details for them" rename on the page, and the banner's "Copy request" label and preview. Both are in the WIP branches.
- **Item 6: title DONE; toast and assistant button not fixed.**
  - Done: the off-state titles are now "Sandboxes are off on this deployment" / "Sandboxes are unavailable on this deployment" / "Sandboxes service is unavailable" (lib/offStateCopy.js:8-10), so there is no "set up" left to split at 390.
  - Not done: the toast close X at 390 (the cause is in src/components/snackbar/snackbar-provider.jsx, outside this area).
  - Not changed (outside this area): the floating assistant button in dark mode. The Settings sidebar gear icon is set at src/layouts/dashboard/config-navigation.jsx:577, also outside this area.
- **Item 7, r9 issues fixed on this branch:**
  - S7 s7e: rows that can't run are disabled and state their shared reason once (A).
  - S7 s7b: the empty default select shows its message as readable helper text, with a clear disabled state (A).
  - S8 s8b: a single kept template is named in the singular (A).
  - S8 s8h: the card no longer repeats the banner (A).
  - S8 s8b/s8e/s8h: one width and one disabled look for the template select (A).
  - S5: the off-state subtitle says when settings appear (A).
  - S9 s9b: Settings matches the list's 16 px phone padding (A).
  - S7/S8 s7c, s8c, s8f, s8i: the drawer (B).
  - S3, S4b, S5: the off-state bodies no longer repeat "this deployment" (C1).
  - S4: the Copied state keeps its outlined look (C1).

## Not on this branch (pushed for the record, not merged)
- `ome-36/sbx-r10-d2-wip` (8e77aef8): banner and list. It names what can run, previews requests, uses one primary and a distinct title for deployment-only fixes, opens the blocked drawer from New sandbox, and adds a timed banner check.
  - It was written before B's drawer landed, so its pins expect the old banner-in-drawer and conflict with B's work.
  - Verifier: two open findings, a check that ends while a poll changes the refusal, and a cause sentence that gets stripped.
- `ome-36/sbx-r10-c2b-wip` (36e4d471): off-state pages. It adds the 503 diagnostic, CheckResult on the page, Copy details for your deployment admin with a preview, and the harness pins. It is based on C1's earlier commits and was mid fix round at the stop.

## Proof (on eead6b15)
- ds-lint (.eslintrc.ds.cjs) on the 39 touched src files: 0 messages. The only lines are "file ignored" notices for test files.
- eslint: 0 errors. prettier --check: clean.
- vitest src/sections/omega, one tree at a time:
  - c55dddb6: 3350 tests, 3342 passed, 7 failed (all review-page tests outside sandboxes).
  - tip: 3397 tests, 3393 passed, 3 failed.
  - NEW by id: 1. It is hub/__tests__/decisionBarStepsAside.test.jsx "decision bar beside the Decision card…", outside sandboxes and untouched by this branch, and it passed 7/7 when that file was re-run alone (the same load-sensitive review-page family as base's 7).
  - The sandboxes area alone is 573/573 green at 0052d120.
- yarn build (vite build): rc 0.
- Banned test-title words: 0.
- gitleaks c55dddb6..HEAD: no leaks.
- Scope: nothing outside frontend/src/sections/omega/sandboxes/ and docs/ux/sbx-r10/.
- Browser harness, all 20 scenes at 1440 and 390, light and dark:
  - The stock runner hit its 30 s first-navigation timeout (Vite cold start while vitest ran).
  - A re-run from a temporary copy that only raises that timeout was still running at the time limit: 138 checks ok, 0 FAIL so far. Logs are in /tmp/w1-proof/harness.log on the VM.
  - Per-step harness: A 67/67 checks plus 28 shots reviewed; B 75/75 plus s7c/s8c shots reviewed.
- Harness pins changed: none on this branch (the C2b WIP branch changes the "checked just now" waits).
