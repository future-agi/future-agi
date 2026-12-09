# OME-36 merged finish — browser walk steps

This walk repeats the ome-36/wire walk (`docs/ux/ome36-wire/RESULT.md`, "Browser walk — Standalone stack", and its receipt `docs/ux/ome36-wire/walk/walk.json`) against the merged page. It uses the same 6 scenes, 2 roles and 3 variants, the same names and the same receipt fields. It also adds a flash probe, a focus probe and swap probes. The script is committed this time: `walk.mjs`.

## Result

- **36/36 screens ok, plus 12/12 `-checked` shots ok.** Each screen has the right `data-cause`, the expected h2 title and the redesigned screen (`[data-testid=sandboxes-recovery]`). None shows the legacy screen (`[data-testid=sandboxes-unavailable]` or "Couldn't show sandbox recovery.") or the generic "Omega can't complete this request right now." After Check again and after a reload, each screen keeps the same cause.
- **The flash was never seen.** The MutationObserver probe recorded zero appearances of the legacy fallback text or the legacy screen. It also recorded zero appearances of the generic session panel. The probe watched these documents:

  - 36 first loads
  - 36 reloads
  - 12 Check again rounds, plus the preview opening afterwards
  - the 6 swap probes (load, check and reload each)

  In every document, the first recovery node to appear already had its final cause (`recoveryCauses` has exactly one entry per document). It appeared 1.3–3.1 s after navigation start on first load, and 1.1–2.7 s on reload.

- **Focus was never lost.** In all 12 Check again rounds, focus started on Check again and stayed there (`focusAfterCheck: recovery-action-check-again`). No confirmed `<body>` focus was recorded. That includes the 6 swap probes, where Check again got a different answer and the screen swapped (HOST→SERVICE, REASON→REASON with a new reason, SERVICE→REASON). In those, focus stayed on Check again and the result slot said "Availability changed — checked …".
- **The Check again result lines match the wire receipt word for word** for all 12 checked screens (timestamps aside). For example, S5 gives "Still unavailable — checked … / Try again after the upgrade finishes." and S6 for a member gives "… / Ask your workspace admin to pass the request on."
- **e2e walk WALK-E2E-020 fails before reaching the page (KNOWN LIMIT below).** Output: `e2e-walk.txt`.

## Stack

- Install: `./bin/install -y --no-telemetry` from the worktree `/srv/fleet/work/o36-stack` at `aa69aaf2a0f85a403cdaecd95e4048455f94c02a`. This installs the published `futureagi/standalone:latest` image (`sha256:9fb56deb1180a27d026cd6a65a13e7fb2dfaa83d031b63aad6c7a1d9d1663e88`). Containers: `futureagi-app-1`, `futureagi-postgres-1`, `futureagi-clickhouse-1`, `futureagi-code-executor-1`. The UI is on `http://localhost:3000` and the API on `:8000`.
- **UI build (the shots come from this one):** `d5ee6c9d0` (the tip product: swapped labels start-aligned), `/srv/fleet/work/o36-stack/frontend/dist.v4`, `index.html` sha256 **`1133b2069ee4c5c2387c06a36e78aa6ae832161df161d5a55495ec66b9f0ed0a`** (served by `curl localhost:3000/`), walk re-run by the lead at 07:10–07:18 UTC: 36/36 ok, 12 checked ok, flash never seen, generic never seen, focus never lost, 6 swap probes ok.
- **Third build (superseded):** the lead's rebuild after the second panel fix, walk re-run at 06:18–06:25 UTC with this same `walk.mjs` (log: 36/36 ok, 12 checked ok, flash never seen, generic never seen, focus never lost, 6 swap probes ok).
  - Source sha: **`35c6ecea1`** ("Keep the recovery panel's copy feedback with the request it copied"), checked out in `/srv/fleet/work/o36-stack`.
  - Dist: `/srv/fleet/work/o36-stack/frontend/dist.v3`.
  - `dist.v3/index.html` sha256: **`636d466f928bf288679c57d2e54c346bfd4a6e676d522db26f53aa62cccefd22`**; `curl localhost:3000/` serves the same hash.
  - `deploy/standalone/nginx.conf` is unchanged between `aa69aaf2` and `35c6ecea1`.
- **Second build (superseded):** `6f83dd837299b586be24217ed1cfbde9956f9fa0` ("Keep the recovery panel's buttons steady under press, touch and checking"), `dist.new/index.html` sha256 `7c12fc36f7f528e8d6ffae11b0c252bbff70d9b6fbaf93fa4ddedac14aa9e8ff`: same result (36/36 + 12, no flash, no focus loss).
- **First build (superseded):** `aa69aaf2a0f85a403cdaecd95e4048455f94c02a` ("Merge the Phase 2A guard fixes into the wired Sandboxes recovery screen"), `/srv/fleet/work/o36-stack/frontend/dist` (`vite v5.4.21`, "built in 11m 7s", log `EXIT 0`).
  - `dist/index.html` sha256: `7dc090286836318de991ac3e9005a3b467e783ac1ceeb33f4a6e21aecf5f114e`.
  - The walk ran twice on it with the same result (36/36 + 12, no flash, no focus loss). Every shot and receipt here comes from the final build `d5ee6c9d0`.
- **How the UI root was replaced** (the container's generated `config.js` was kept):
  ```
  docker exec futureagi-app-1 sh -c 'mkdir -p /tmp/newui && cp /srv/frontend/config.js /tmp/config.js.keep'
  docker cp /srv/fleet/work/o36-stack/frontend/dist.new/. futureagi-app-1:/tmp/newui/
  docker exec futureagi-app-1 sh -c 'cd /tmp/newui && rm -f config.js && find /srv/frontend -mindepth 1 -maxdepth 1 ! -name config.js -exec rm -rf {} + && cp -a /tmp/newui/. /srv/frontend/ && cmp /srv/frontend/config.js /tmp/config.js.keep'
  ```
- **nginx:** this branch's `deploy/standalone/nginx.conf` was copied to `/etc/nginx/nginx.conf`, then `nginx -t && nginx -s reload` (nginx 1.22.1). After that, `curl localhost:3000/omega/api/healthz` returns `200 {"live":false}`.
- **Users:**
  - Owner: created by the installer. Credentials come from `/srv/fleet/work/o36proof/creds` and are never printed. First-run onboarding (role, goals, organization) was completed in the UI; sign-in now lands on `/dashboard/develop`.
  - Member: invited by the owner through the app's own API, `POST /accounts/organization/invite/` with `org_level: 3` and workspace level 3 in the owner's default workspace. The invite was then accepted through `POST /accounts/accept-invitation/<uid>/<token>/` with a generated password. `user-info` reports `org_level 3`, `ws_level 3`. The credentials are in `/srv/fleet/work/o36proof/member-creds` (mode 600, outside the repo). The member's sign-in lands on `/dashboard/get-started`, a normal dashboard page with no onboarding gate.

## Scenes

Every scene does what `e2e/flows/walks/sandboxes-unavailable.spec.ts` `answerOmega` does in the browser:

- It switches the console on, with `context.route` on `/config.js` appending `VITE_OMEGA_CONSOLE: "1"`.
- It admits the product, with `context.route` on `/api/capabilities` adding `features.omega_sandboxes.allowed`.

| Scene                               | What is scripted beyond that                                                                                                                                           | Expected cause | Title                                        |
| ----------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------- | -------------------------------------------- |
| S1 Standalone install without Omega | nothing: real `POST /accounts/omega/session-exchange/` (404 on this image), real `GET /omega/api/readyz` (404), real `GET /omega/api/healthz` (nginx `{"live":false}`) | HOST           | Sandboxes are off on this deployment         |
| S2 off by admin                     | Omega answers only: session exchange 200 (synthetic sign-in), readyz 200, list `200` deployment refusal "Sandboxes are not enabled on this deployment."                | HOST           | Sandboxes are off on this deployment         |
| S3 off by deployment                | list `409 {code: sandboxes_unavailable, reason: "Sandboxes need file storage and account services, and neither is connected."}`                                        | REASON         | Sandboxes are unavailable on this deployment |
| S4 not available on this install    | list `200` deployment refusal with no reason                                                                                                                           | HOST           | Sandboxes are off on this deployment         |
| S5 recovering                       | list `200` refusal "Sandboxes are paused during an upgrade."                                                                                                           | REASON         | Sandboxes are unavailable on this deployment |
| S6 unknown                          | list `503 {code: sandboxes_unavailable}`                                                                                                                               | SERVICE        | Sandboxes are unavailable                    |

The bodies are the ones `frontend/src/sections/omega/sandboxes/__tests__/ListRecoveryWire.test.jsx` scripts: `caps.settings.canEdit` is true for the owner and false for the member. A settings-read route is installed, but the page never asked for `/workspace/sandboxes/settings` (see `omegaRequests` in the receipt). The only other failing requests were the image's own 404s on `/accounts/handoff/ws-ticket/` and `/omega-rollout/early-access/`, which this published image does not have. The receipt lists them under `failedResponses`, and there were no console errors.

Each scene runs for admin (the owner) and member, at 1440 light, 390 light and 1440 dark. On 1440 light the walk then:

1. focuses and clicks Check again;
2. waits for the result slot;
3. opens "Show what will be copied";
4. takes the `-checked` shot.

Each page is then reloaded and read again. The dark theme comes from the browser's `prefers-color-scheme: dark` (the app's theme mode defaults to `system`).

## Probes (in the receipt)

- **Flash** (`page.addInitScript`, before any page script): a MutationObserver on `document`. It stamps with `performance.now()` every appearance of "Couldn't show sandbox recovery." or `[data-testid="sandboxes-unavailable"]` (`flash.*.legacy`) and of the generic panel text (`flash.*.generic`). It also records the first `[data-testid="sandboxes-recovery"]` and every change of its `data-cause` (`recoveryFirst`, `recoveryCauses`). There is one record each for `load`, `checkAgain`, `afterPreview` and `reload`, plus `flashSeen` and `genericSeen` per screen.
- **Focus:** whenever focus leaves an element inside the page and is still on `<body>` 150 ms later, it is recorded (`focusLoss`). Focus in transit between focusout and focusin is not counted. `focusAfterCheck` is the active element once the check settles, and `focusLost` is the per-screen verdict.
- **Swap probes** (`walk-swaps.json`, `swap-*.png`, 1440 light, both roles): the first list read gets one cause and Check again gets another (S2→S6, S3→S5, S6→S3). All 6 are ok: the new cause renders, focus stays on Check again, and there is no flash, legacy screen or generic panel.

## Files

- `s<N>-<role>-<1440|390>-<light|dark>[-checked].png`: 36 + 12 shots. `swap-<a>-<b>-<role>-1440-light[-checked].png`: 12 swap-probe shots.
- `walk.json`: the receipt, 36 entries with the wire's fields (scene, name, role, variant, cause, title, legacyPresent, genericPresent, ok, file, checkResult, checkedFile) plus expectedCause, checkOutcome, focusAfterCheck, previewOpen, causeAfterCheck, titleAfterCheck, causeAfterReload, flashSeen, genericSeen, flash, focusLost, omegaRequests, failedResponses, consoleErrors.
- `walk-swaps.json`: the receipt for the swap probes.
- `walk.mjs`: the walk script. To re-run it from the repo root, with the stack up and the UI root and nginx replaced as above:
  ```
  PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers node docs/ux/ome36-merged/walk.mjs
  ```
  It uses `e2e/node_modules`' Playwright. Env overrides are `WALK_BASE`, `WALK_CREDS`, `WALK_MEMBER`, `WALK_STATE` (signed-in storage states, kept outside the repo), `WALK_OUT`, and `WALK_ONLY` (for example `s3`, `s3-member` or `swap`).
- `e2e-walk.txt`: the attached-mode run of WALK-E2E-020.
- `receipts/`: not part of this walk (written there by another agent).

## KNOWN LIMITS

1. **e2e walk WALK-E2E-020 cannot run on the published Standalone image.** It was run in attach mode against this stack, with no compose or `.env` edits:
   ```
   cd e2e && E2E_APP_URL=http://localhost:3000 E2E_API_URL=http://localhost:8000 E2E_STACK=standalone E2E_WALK_WORKERS=1 \
     PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers ./node_modules/.bin/playwright test -c playwright.walk.config.ts \
     flows/walks/sandboxes-unavailable.spec.ts --project=chromium
   ```
   It failed in the fixture, before any page: `API 404 on /accounts/e2e/clean-signup/`. The walk fixture's ScopeActors provisions a fresh Owner A per test through `provisionActor`, and that calls `/accounts/e2e/clean-signup/`. `e2e/lib/provisioning.ts` notes: "Only the test image exposes this route". The published `futureagi/standalone:latest` answers it 404. Attach mode cannot supply a test-image route, so the run needs the managed Standalone e2e stack, which this round does not start. Next (e2e/README.md, "The Standalone stack"):
   ```
   bin/e2e build standalone
   E2E_STACK=standalone bin/e2e up
   E2E_STACK=standalone bin/e2e test -c playwright.walk.config.ts flows/walks/sandboxes-unavailable.spec.ts
   E2E_STACK=standalone bin/e2e down -v
   ```
2. **Check again only ever got an unavailable answer.** The swap probes cover a changed unavailable answer, but none covers a healthy one. A healthy answer leaves the off screen; that path is wire KNOWN LIMIT 5 and is not walked here.
3. **Owner onboarding was finished by hand before the walk** (role → goals → organization). A sign-in captured while the app was still on `/auth/jwt/setup-org` sent `/dashboard/sandboxes` to Get started. `walk.mjs` therefore waits for sign-in to leave `/auth/` before it saves the storage state.
