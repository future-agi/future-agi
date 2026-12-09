# OME-34 gateway console UX round 12: result

- Branch `ome-34/ux-r11`, fast-forward from `caa3db496b354d16ff068c3e5fc2a06a959ec63a` (round 11, grade 12 = 3.87 / min 2). Frontend only, no backend change.
- Code head: `856fd99fa33cdecb31485b6e09ba7119507dbc6c`. After it come only the evidence commits under `docs/ux/ome34-r12/`.
- Round 11's own best graded version is still fe79ebb6 (grade 11 = 4.05). Round 12 replaces it only after an independent grade scores it higher.
- Run history: three supervisor restarts (20:12, 20:22, 20:27Z) killed every agent. All three were memory exhaustion: parallel vitest runs and one Vite dev server per area, with only 1.5 GB of memory free at 20:26Z. From 20:33Z the run used a 3-to-7-slot vitest semaphore, at most 3 dev servers and a memory guard, and had no further restarts.

## Step 0

[PRIOR-ART.md](PRIOR-ART.md) covers four topics, with links:

- Stripe, Vercel, Cloudflare, Linear and GitHub on one-time secrets;
- React and TanStack Query on save ownership and mutation scopes, plus HTTP If-Match;
- Stripe, GitHub, Svix and Hookdeck on test sends;
- Radix, React Aria, MUI/Base UI, Apple HIG, Material and WAI on touch submenus.

What was applied:

- tap-only submenu opening, with hover limited to `pointerType === "mouse"`;
- Cancel locked while a key is being created;
- per-form submission ownership for webhooks;
- a "Sending…" lock on test sends.

## Items

Each item was built by one writer per area, in its own worktree. An independent verifier then checked each area:

- a RED check: the item's tests copied into a caa3db49 tree fail there for the behaviour they pin;
- GREEN at the tip, and no test that passed in the touched folders now fails;
- lint and commit identity;
- for 1a-1d, a browser reproduction at caa3db49 and at the tip.

A verifier rejection got one repair pass, and the repaired commit is the one integrated.

| item                                  | status | commit                  | proof (verifier)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | shot                                                                                               |
| ------------------------------------- | ------ | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| 1a shell touch flyouts (390 drawer)   | DONE   | 7c5289631               | Touch context (hasTouch, isMobile), trusted taps at 390x844. Base: the Workspace, Organization and Theme flyouts close after the tap. Tip: all three are still open at 1 s and 3 s; search "staging" filters; Dark applies. A repeated tap, an outside tap, Esc and ArrowLeft dismiss. At 1440, mouse hover and the keyboard are unchanged. Files: layouts/dashboard/WorkspaceSwitcher/{WorkspaceSwitcher, SwitcherSubmenu, ThemeSelector, SelectWorkspace, SelectOrganization, SwitcherList}.jsx | shell-workspace-search-390, shell-account-theme-submenu-390, shell-organization-choices-flyout-390 |
| 1b keys Cancel during save            | DONE   | 43baeb082 (+ dafa508e6) | Create POST held 5.5 s. Base: Cancel closed at 342/544 ms; the 200 refreshed the list with no reveal. Tip: "Creating key…" with Cancel, Close, Esc and backdrop locked; the 200 opens "Copy your new key" once. dafa508e6 keeps a server name error on the submitted name, so a retry still reveals its key                                                                                                                                                                                       | keys-create-pending-cancel-_, keys-create-cancelled-but-saved-_                                    |
| 1c webhooks late Create vs Edit       | DONE   | fa40e27ae               | Delayed create plus an unsaved edit on another webhook, at 1440 and 390. Base: the edit is discarded. Tip: the edit survives and the toast says "Webhook <name> created". A late failure stays in its own form                                                                                                                                                                                                                                                                                    | webhooks-create-slow-success*, webhooks-create-slow-success-after*                                 |
| 1d webhooks second test while pending | DONE   | 4b666a51e               | Base: the second Send is silently dropped. Tip: every Send test entry is disabled, with "Sending…", until the pending send settles                                                                                                                                                                                                                                                                                                                                                                | webhooks-deliveries-second-test-pending*, -after*                                                  |
| 2a guardrails logs rule names         | DONE   | 8feb83816               | Built-in and custom rules show their display names in the Rule cell, the cards and all Blocked results. Same-name filter options read "Custom 1/2", not raw ids. The id is behind Copy rule ID                                                                                                                                                                                                                                                                                                    | pgf-guardrails-logs*, pgf-guardrails-logs-filtered*, pgf-guardrails-logs-duplicates\*              |
| 2b logs Run label                     | DONE   | ccf8a7b0a               | The run name or start time when known (runs cache or row metadata). Otherwise "Run · <short id>", with the full id in a tooltip and accessible name "Open run <id>". Stable across filters and pages                                                                                                                                                                                                                                                                                              | logs-run-column*, logs-run-link*                                                                   |
| 2c MCP approvals                      | DONE   | 253100547               | Unresolved bindings read "Unknown server" with the id in a tooltip. Runtime callers are named ("Requested by a user" / an API key name). Section heads are 14/600                                                                                                                                                                                                                                                                                                                                 | mcp-approvals-active*, mcp-approvals-unresolved*                                                   |
| 2d keys 390 rotate toast and secret   | DONE   | 533664fb3               | One-place app-wide change in components/snackbar/snackbar-provider.jsx: phone toasts sit at y=56, below the 48 px header (was y=8). The hamburger, product switcher and Falcon can be tapped again, and desktop is unchanged. The rotated secret wraps: clientWidth 208 = scrollWidth 208 (was 300)                                                                                                                                                                                               | keys-rotate-toast-390, keys-rotate-result-\*                                                       |
| 2e "Rule ID copied" toast at 390      | DONE   | fa78b7bda               | The toast is replaced by inline "Copied" feedback on the button, announced in an aria-live region, with nothing over the header. The repair made a later click's feedback win over an earlier slow clipboard write                                                                                                                                                                                                                                                                                | pgf-guardrails-logs-copy-\*                                                                        |
| 2f srb alert threshold blocks submit  | DONE   | 7504c383a               | 101 and 150 send no request from Org config or Set budget, and the draft no longer turns 150 into 1.5. 1.5 means 1.5%. After the repair, malformed native number input also blocks Save, and clearing it restores a legal blank                                                                                                                                                                                                                                                                   | srb-org-alert-threshold-invalid*, srb-org-alert-threshold-150*                                     |

Themed 3s (item 3), one commit each:

- 0207e725a: a failed workspace list says so and offers Try again; focus stays in the flyout.
- 80d8a7f36: a typed provider restriction is kept.
- 0341ab7f8: the Integrations catalog id is behind Copy.
- c93eb3d7e, fe5404b1c, 326242fde, 5035a83e7, 8707339d3, 3eeab7503: logs no-match, expired link, agent ids, phone skip link, sort copy, short search.
- 4628b1b0f: MCP confirmation goes stale.
- 6ec24c3cb, 349991f47, 1e27367ed, 34e862c76: budget limit copy, save receipt at 390, run detail headings, keeping the flat-config threshold.
- 8ed1d8a8f, 2899bb226, 467d2878f: webhooks validation copy, server-rejected name, delivery drawer ids.
- 856fd99fa: pins a test clock.

Order note: the shell and keys theme commits (0207e725a, 80d8a7f36, dafa508e6) were pushed before 2f (7504c383a), because 2f was still in repair. Nothing was rewritten.

## Edited pre-existing assertions (all deliberate product changes)

- mcp ApprovalsTab.r11 / g24cWords / approvalBindings:
  - "Requester not identified" becomes "Requested by an API key";
  - 12/500 becomes 14/600 heads;
  - the visible binding id becomes "Unknown server" with the id in a tooltip;
  - a stale confirmation now closes with a review-again line (the no-POST assertion is unchanged).
- logs RequestTable.gateway / r9 / r11: Run link names change from the suffix label to "Open run <id>" and the new short label. RequestDetailDrawer.v2: "planner (version 3) · omega" becomes "Version 3 · omega", with the agent id behind Copy.
- pgf TriggeredRequestsTab.r11 / TriggeredRequestsTab: the visible raw rule id is now absent (Copy rule ID remains), and duplicate options read "Custom 1/2".
- keys OneTimeKeyReveal.r11: a horizontal scroll box (overflowX auto, pre, tabindex 0) becomes wrapping (overflowWrap anywhere, pre-wrap).
- srb SetBudgetDialog.g24cWords: "Enter a limit above 0" becomes "Enter a limit of 0 or more." RunsPages: the H1 "run-1" becomes "Run details".
- webhooks WebhookDialog: "Start with https://" becomes aria-invalid plus "Enter a full URL, like https://example.com/webhook."

## Proof

See the task result for the final counts:

- vitest one file per run in every touched folder, caa3db49 vs tip, with the PASS_TO_FAIL list;
- yarn build;
- eslint and prettier;
- gitleaks over caa3db49..tip.

Walk: grade 12's rows below 4, plus every touched row, at 1440 light, 390 light (touch context for the shell rows) and 1440 dark. Production build served by vite preview, with grade 12's stub on :8100. File names are in STEPS.md. Shots are from the production build of the code head 856fd99f (243 shots, 0 failed steps); they replace the first set, which was shot on the pre-repair stack 79e9f4a28.
