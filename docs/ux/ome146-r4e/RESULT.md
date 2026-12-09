# OME-146 r4E: Settings > API keys (walk row 28)

Branch: `ome-146/seal-fixes-r4e`, from the r4 merged head
`6305de233866f5f4668722993800c2d821e4f357` (tree `c6832c3ce66c2fa5284557295d4b650fd98d67d3`,
verified from `ome146-seal-r4-merged-6305de23-thin.bundle`, SHA256SUMS OK).

## Behaviour

Settings now lists **API keys** in its Organization group, between "Members" and
"MCP server". It navigates to `paths.dashboard.keys` (`/dashboard/keys`), the page the
sidebar's Keys entry opens. No new page and no new route. Icon: `SettingsIcons.Keys`.

### Gate (confirmed by reading, not assumed)

The task suggested `if (realApp)`. Reading the code shows the sidebar's Keys entry has
**no gate**:

- `useNavData` pushes `{ title: "Keys", path: paths.dashboard.keys }` unconditionally
  (`frontend/src/layouts/dashboard/config-navigation.jsx`, the `buildItems.push` after
  Evals); it is not wrapped in `notInPrototype`, unlike the gateway items after it.
- The `/dashboard/keys` route has no `RoleProtection` ("Everyone manages their own
  personal keys", `frontend/src/routes/sections/dashboard.jsx` ~2094) and is not in
  `PROTOTYPE_ABSENT_ROUTES` (`frontend/src/routes/sections/prototypeAbsentRoutes.js`),
  so a prototype build serves it too.

So the Settings item uses the same (absent) gate: every loaded, known role, cloud and
self-hosted, real app and prototype build. Gating it on `realApp` would hide it in a
prototype build where the sidebar still shows Keys. It is "off" exactly where the whole
Settings menu is off: user not loaded, role not loaded, or a role the app does not know.

## Commits (author and committer nik13 <oss@futureagi.com>)

1. `78af0addb7c1212e67512e679206b57d8859376c` RED test
   `frontend/src/layouts/dashboard/__tests__/settings-nav-api-keys.test.jsx`.
2. `7167f8b7d838470bc359341f0bb00ab48f9a6c17` the item in `useNavSettingsData`, the nav
   baseline snapshot re-recorded, and its header comment noting the re-record.
3. `b74e7bb397ebf3a9161c6118e04ec47488410b8a` this RESULT.md (first version).
4. `6b374c2f67d0207e4b4d30ac29e4e255393cf521` the new test answers capabilities
   locally (verifier note: no request leaves); still 14/14.
5. this RESULT.md, completed.

## RED proof

At `78af0add` (test only, product code = 6305de23):
`vitest run src/layouts/dashboard/__tests__/settings-nav-api-keys.test.jsx` →
**11 failed | 3 passed (14)**: all 7 roles, both deployments and the prototype build
fail "lists API keys" (and placement); the 3 "not listed" guards pass.
At `7167f8b7`: **14 passed (14)**.

## Snapshot diff

`nav-baseline.test.jsx` fails 4/4 with the fix and the old snapshot; passes 4/4 at
6305de23 (pre-existing state green). After `vitest -u`, a string diff of each of the 4
snapshots (common prefix/suffix) shows **0 characters removed** and one inserted span: a
single `<a … href="/dashboard/keys">` link labelled "API keys" (vertical: 678 chars;
mini rail: 486 chars, its aria-label "API keys"). **Entries added: 1 per snapshot.
Entries removed: 0. Nothing else changed.**

## Proof

- eslint (changed files): 0 errors, 0 warnings.
- prettier --check (changed files): clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 (`git --log-opts=6305de23..HEAD`): no leaks found.
- vitest, one file per run (timeout 300 s), at 6305de23 and at the tip (`6b374c2f`):
  every test file under `frontend/src/layouts` (48) plus the 16 test files elsewhere that
  import the nav config (command palette, routes, settings, omega shell): 64 files.
  - base: 641 tests, 638 passed, 3 failed. tip: 655 tests, 652 passed, 3 failed
    (+14 = the new file).
  - Failing at both base and tip with the same ids (unrelated, already failing):
    `settings-nav-hosted-sandboxes` "still renders the real not-found page for the
    direct URL as Owner / null" and `gateway-billing-access` "legacy
    /dashboard/gateway/billing redirects Owner to v2 Billing with check…".
  - Flaky under parallel load, green alone: `nav-omega` "navigates to the real Deployments
    route when its entry is clicked" failed once in the parallel tip run, then passed
    8/8 twice at the tip and 8/8 at base when run alone; `hosted-deployments-coming-soon`
    failed once in the parallel base run and passed 53/53 at the tip.
  - **PASS_TO_FAIL by id: EMPTY** (after the alone rerun of the one load flake).

## Independent verification (4 read-only verifier lanes, Opus 5.5)

- Gate: confirmed no gate mismatch. Nav renderers drop items only on `roles`, which
  neither entry sets; launch redirects and `launchSurfaces` list keys as shown, gate
  "none"; the Keys page itself has no role check, so no role hits a dead end.
- Consumers: the command palette drops repeated links, so `/dashboard/keys` stays one
  "Go to Keys" command (no duplicate). No test pins the full Settings list.
- Scope and snapshot: only the 4 allowed files changed; `SettingsLayout.jsx` untouched;
  each snapshot only gains one `/dashboard/keys` link ("API keys"; `<a ` count 32 → 33),
  nothing removed; author/committer nik13; no trailers; no merges; banned words 0.
- Test quality: RED is real; the "not listed" cases test the menu's own role guard;
  the prototype case really re-evaluates `PROTOTYPE_BUILD` (MCP server drops out as a
  control). One minor note (capabilities request not mocked) was fixed in `6b374c2f`.

## Notes

- Like every link out of Settings, "API keys" goes to a page outside `/dashboard/settings`,
  so the Settings panel closes and the sidebar shows Keys as the current page.
- `SettingsIcons.Keys` is also License's icon; both show only for an Owner/Admin on a
  self-hosted deployment. Settings already shares icons (Integrations/Connectors).
- No browser screenshots (optional check skipped).
