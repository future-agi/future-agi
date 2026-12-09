# OME-36 wire — RESULT

Start: `origin/ome-36/build` = `e71797d51f2335900cf927f9e4b0329f15c8b9b0` (verified). Branch `ome-36/wire` was created from it and pushed after every commit. `ome-36/build-2a-fix` was read for context only and not touched.

**Tip:** see the board result for the final 40-hex sha (this file is part of the last commit, so it cannot name its own sha). Product tip used for the counts and the walk is listed in each section.

## What changed

1. **resolveRecovery now drives the Sandboxes page's off screen** (S2–S6). When the list read is confirmed by the real wire adapter (`api/sandboxesApi.js` facts → `api/queries.js` `recoveryLegFor`) as "Sandboxes are off on this deployment", `SandboxesListPage` renders `components/RecoveryPanel.jsx` from the resolver's model instead of the legacy `SandboxesUnavailable` screen:
   - `lib/useListRecovery.js`: turns the list query into a recovery answer (`listRecoveryAnswer`), holds the last confirmed answer through a poll, a Check again in flight, or a failed read (`useHeldListAnswer`). It builds the evidence (check result with identities, same-second ordinal and failure kind) and calls `resolveRecovery`.
   - `components/RecoveryPanel.jsx`: renders only the model and `recoveryCopy.actionHelp` — title, both body sentences, C1 host help, C3 visible status row, operator line and timing cue above the actions, one filled primary (K4), outlined secondaries with Check again last (`aria-busy`, never natively disabled), the in-place 4 s "Copied" with one polite live line and the "Request text" fallback (K6), the fixed result slot with "Last checked …" before the first manual check (K7), Sign in for a signed-out check, and the "Show what will be copied" disclosure (For: + rows without Status) below the result. At 390 the actions stack full width with 44 px targets; text is capped at 72ch (K8).
   - `list/ListRecoveryOff.jsx`: builds the viewer (canEdit from the answer or the role, workspace role and name, Updates access with the Updates page's own gate) and binds the action targets (setup guide in a new tab, Updates, Sandbox settings cards, Sign in).
   - The page frame keeps "New sandbox" visible but disabled, with the resolver's `createReason` as its visible, `aria-describedby` reason (K5).
   - The legacy screen remains reachable only for a list answer without adapter facts, which the product's own client never returns (it is what `fakeApi`-based unit tests feed the page). Settings, detail and the refusal banner are unchanged (spec Phases 2B–2E).
2. **S1 Standalone** — see below. `components/SessionGate.jsx` gains an optional `renderAbsent`, and `lib/installProbe.js` reads the install's gateway health answer. The list page uses both to show the redesign's no-host cause.
3. `lib/recoveryRead.js`: `materialIdentity` is exported (no behaviour change).

## Causes now rendering the redesign (list page)

The five scripted causes, mapped to the closed K2 catalogue:

| Cause (task wording)          | Scripted answer                                                                                                   | Resolver cause             | Title                                        | Admin                                                                               | Member                                                                           |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------- | -------------------------- | -------------------------------------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| off by admin                  | 200, deployment refusal "Sandboxes are not enabled on this deployment."                                           | C1 HOST                    | Sandboxes are off on this deployment         | ✅ redesign (Copy request for your deployment admin, Open setup guide, Check again) | ✅ redesign (Copy request for your workspace admin, Check again, recipient help) |
| off by deployment             | 409 `sandboxes_unavailable`, reason "Sandboxes need file storage and account services, and neither is connected." | C2 REASON (artifact_store) | Sandboxes are unavailable on this deployment | ✅                                                                                  | ✅                                                                               |
| not available on this install | 200 deployment refusal with no reason; and the real Standalone stack (S1)                                         | C1 HOST                    | Sandboxes are off on this deployment         | ✅                                                                                  | ✅                                                                               |
| recovering                    | 200 deployment refusal "Sandboxes are paused during an upgrade."                                                  | C2 REASON (upgrade)        | Sandboxes are unavailable on this deployment | ✅ ("Try again after the upgrade finishes.")                                        | ✅                                                                               |
| unknown                       | 503 `sandboxes_unavailable`, no reason                                                                            | C3 SERVICE                 | Sandboxes are unavailable                    | ✅ (Status row, Copy details, Open Updates when allowed)                            | ✅ (forwarded request with "Status: 503")                                        |

Every row, for both roles, never shows the legacy screen (`sandboxes-unavailable`) — asserted in `__tests__/ListRecoveryWire.test.jsx` (24 cause cases plus 3 review follow-ups, real Omega client + real wire adapter) and in the browser walk.

## S1 Standalone: finding and fix

**Finding.** The documented Standalone install has no Omega gateway. With the Omega console switched on (the hub profile sets `VITE_OMEGA_CONSOLE=1`, `deploy/standalone/bin/start`), the Sandboxes page asks the backend for an Omega session (`POST /accounts/omega/session-exchange/`). That request is refused:

- On a fresh database the rollout check answers **404 `product_not_admitted`** before signing (`futureagi/omega_rollout/decision.py`). The published `futureagi/standalone:latest` image has no such route at all (404 HTML).
- When the workspace is admitted, the signer is not configured, so `HostAssertionSigner.from_environment` raises `DelegationUnavailable` and the view answers **503** `service_unavailable` "Omega delegation is unavailable" (`futureagi/accounts/views/omega_session.py` ~l.286–292). This is the walk-lead's 503.

The frontend maps every such refusal to `session_exchange_unavailable` (`shared/sessionAssertion.js` `mintFailure`), so `SessionGate` showed the generic "Omega can't complete this request right now." The backend code cannot tell "not configured" from "broken" or transient (DB, cache and rate-window failures share 503 `service_unavailable`), so mapping the 503 itself would misdiagnose real outages.

**Fix (smallest, frontend only, named).** The install already states the fact. Standalone's own nginx answers `GET /omega/api/healthz` with `200 {"live": false}` ("no gateway runs here", `deploy/standalone/nginx.conf`). When the session is not ready, the Sandboxes list page now asks that path (`lib/installProbe.js` `askOmegaInstall`):

- `{"live": false}` → a confirmed deployment-off answer with no reason (`absentInstallAnswer`) → the resolver's **C1 HOST** screen: "Sandboxes are off on this deployment / No sandbox host is connected." The admin gets Copy request for the deployment admin plus Open setup guide (the self-hosting guide); the member gets Copy request for the workspace admin. "New sandbox" is disabled with "Can't create sandboxes: no sandbox host is connected." Check again asks the session and the install again.
- `{"live": true}`, a network failure, a timeout, or HTML → unchanged: the existing session panel.

No compose, env or values file was edited. No backend change was needed (a backend "not configured" code was tried and reverted, because it would not cover the 404 path).

Tests: `__tests__/StandaloneInstallRecovery.test.jsx` (7 cases: exchange 503 and gateway-absent, admin and member; the unreadable and live health answers keep the generic panel; Check again re-asks).

## Proof

### Vitest — Sandboxes folder, one file per run

| Arm                                                             | Files | Tests | Passed | Failed |
| --------------------------------------------------------------- | ----- | ----- | ------ | ------ |
| `e71797d5` (base)                                               | 58    | 1105  | 1105   | 0      |
| `1f556be9` (last product commit; later commits touch docs only) | 60    | 1139  | 1139   | 0      |

P2F: **EMPTY**. No suite had 0 tests or a load error at either arm. No suite drifted more than 10% below base. New suites: `ListRecoveryWire.test.jsx` (27), `StandaloneInstallRecovery.test.jsx` (7). Per-file counts: `receipts/vitest-per-file.md`.

Nine legacy list cases read a real off answer and asserted the old screen. They were rewritten to the redesign's exact form, with the same inputs and intent, one writer per file plus an independent skeptic. They are listed in `CHANGED-ASSERTIONS.md`. One skeptic finding (loose negative checks on the copy preview) was fixed, and a mutation that leaks the Status row into the preview now fails all three preview cases.

Intermediate GREEN commit `7e86c514` (before the ledger migration) had 9 P2F in 3 files (`SandboxesListPage` 1, `SandboxesOffRound11PageFix` 5, `Unavailable` 3); all are fixed at the tip.

### Lint and checks

- eslint: 0 errors on all 12 changed JS/JSX files. prettier: clean.
- Banned words in test titles (charge|billing|credit|money|cost|double|paid): 0 in any added test line.
- E2E: `e2e/flows/walks/sandboxes-unavailable.spec.ts` (WALK-E2E-020) now expects the no-host recovery screen; `e2e/FLOWS.md` regenerated with `yarn catalog`; `tsc --noEmit` reports nothing for the file. **Not run on the managed e2e stack** (KNOWN LIMIT 1).

### Browser walk — Standalone stack

`walk/` and `STEPS.md`. Stack: `./bin/install -y --no-telemetry` (published `futureagi/standalone:latest`). Its UI root was replaced by the production build of `1f556be9`, and its nginx config by this branch's `deploy/standalone/nginx.conf`, which ships the `{"live":false}` health answer. Real sign-in for an owner and an invited member, with first-run onboarding completed. Every scene switches the Omega console on and admits the Sandboxes product in the browser, as the hub profile does. S1 is otherwise unscripted (the real exchange refusal and the real health answer). S2–S6 script only the Omega answers (session exchange, readyz, the sandbox list) with the causes above.

S1 Standalone (HOST) · S2 off by admin (HOST) · S3 off by deployment (REASON) · S4 not available on this install (HOST) · S5 recovering (REASON) · S6 unknown (SERVICE) — each for admin and member, at 1440 light, 390 light and 1440 dark. That is 36 screens, **36/36 ok**: right cause, no legacy screen, no generic error. On 1440 light, each scene also has a `-checked` shot after Check again with the copy preview open (12). Receipt: `walk/walk.json` (it includes each Check again result line, for example "Still unavailable — checked … / Try again after the upgrade finishes.").

### Review (one workflow, findings adversarially verified)

Two lenses: correctness, and spec/UI fidelity. 16 findings, each checked by an independent verifier told to refute it; all 16 were confirmed. 15 are fixed in `1f556be9` (regression tests added in `ListRecoveryWire.test.jsx`):

- The explicit `caps.settings.canEdit` now wins over the role.
- An unreadable 200 never replaces a confirmed cause.
- A same-answer poll keeps the request text and the copy confirmation.
- A changed answer retires the old check.
- Check again joins an in-flight poll.
- An unreadable health recheck keeps the Standalone no-host screen.
- Sign in ends the stale session and returns to the page.
- A repeated copy failure refocuses the request text and is announced again.
- The member's recipient help sits in the copy cell, and the result slot follows the actions directly.
- The host explainer is shown to admins only.
- The timing cue comes first, in body type.
- The result slot is labelled as the availability check.
- Timestamps don't wrap.
- Focus moves to the heading when an answer removes the focused control.

The one not fixed is KNOWN LIMIT 5.

### gitleaks

gitleaks 8.21.2 over `e71797d5..` the tip: no leaks (re-run on the final tip, which is in the board result).

## KNOWN LIMITS (with the exact next step)

1. **E2E flow not executed.** WALK-E2E-020 was updated but not run on the managed e2e stack (a full distributed compose with PeerDB; not started on this VM in the 120-minute box). Next (e2e/README.md Quickstart): `bin/e2e build backend && bin/e2e up`, then `bin/e2e test flows/walks/sandboxes-unavailable.spec.ts`; run it once on `e71797d5` to watch it fail, then on the tip to watch it pass.
2. **Scope is the list page.** Settings, the sandbox detail off panel, the refusal banner and the drawer still use their Phase 1 renderers (spec Phases 2B–2E, being worked on separately). The detail page's `SessionGate` does not pass `renderAbsent`, so on Standalone a deep link to a sandbox still shows the session panel. Next: pass the same `renderAbsent` from `SandboxDetailPage`, and move Settings to `ListRecoveryOff`'s pattern with `component: "settings"`.
3. **Legacy screen for unverified answers.** A list answer without adapter facts (only `fakeApi` in unit tests) still reaches `SandboxesUnavailable`. Next: once 2B–2E land, retire it in Phase 3 and move the remaining `fakeApi` off-state tests to adapter-backed fixtures.
4. **Walk build.** None: the walk was re-run on the production build of the last product commit `1f556be9`. All 36 screens are ok, and every shot in `walk/` comes from that build.
5. **A successful check that reopens the list drops its result.** When Check again finds Sandboxes healthy, the page returns to the normal list. The "available" result and the focus handoff are not carried over, and a size/template refusal does not wait for its Settings read before leaving the off screen. Next: lift `useListRecovery`'s check state into `ListBody` (above the off/normal branch). Render the accepted ready result at the top of the list after its header actions (SPEC §3.3 l.762) and focus the list heading. For refusals, keep the held model until `useSettingsOffer` settles.
