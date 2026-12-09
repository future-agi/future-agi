# OME-34 UX r14a result (fleet task #18745)

Branch `ome-34/ux-r11`. Base 120d04ef1568bef1c5fe5915e9e7cc69f883d825 (AFTER). BEFORE 144bf1aa.
Fast-forward only. A push followed every commit. All commits are by nik13 <oss@futureagi.com> as author and committer, with no trailers.

## Commits on 120d04ef

| #   | sha                                      | item                                                             |
| --- | ---------------------------------------- | ---------------------------------------------------------------- |
| 1   | 9936beb73f4a8bc3f8857cee937ce710f7d17c53 | 1 webhooks: acknowledged rename never reverted                   |
| 2   | 886be10b84b40c1d33279008450a7c3489e56db5 | 2 MCP: acknowledged decision shown at once                       |
| 3   | dc05775cb1ec5ac58eb7511d4d7a7b7e0004a032 | 4 MCP: expiry explained, with next step                          |
| 4   | 470bbacbe31342c37c912e313603c6d6a18fc42f | 5 webhooks: no false empty state on first Create                 |
| 5   | 4631a41daefe1f4e1f15a36aeed58f544219fe6c | 6 phone feedback kept off View deliveries and the summary labels |
| 6   | 5b06d9473c482a7658fd28e25221f5d5ce9af9c8 | 7 admission reload 500 names the server error and offers Retry   |
| 7   | 5c0c471da73b2fe5ddbf83bc693232aa4eab6159 | browser shots, harness and results (docs only)                   |
| 8   | (this commit)                            | RESULT.md and format-patch (docs only)                           |

- Format-patch of the six code commits: `r14a-fixes.patch` in this folder.
  - It has 6 patches; sha256 8af54ed1b8768b2d639fd52cc1d310d8fd43b0ab515e8057b1b66f15f64c0f75.
  - It covers 17 files under frontend/src/sections/gateway only.

## Items

- **1. DONE.** Webhooks: an acknowledged rename is reverted by a stale Edit.
  - REDs (WebhooksReadback.test.jsx), both failing at 120d04ef:
    - "keeps an acknowledged rename when a reopened edit saves after a stale list reply"
    - "updates the name in an older open draft without replacing its description"
  - The verifier found two more defects; both were fixed and their tests added:
    - a stale focus refresh after confirmation;
    - a deliberate Name edit made while saving.
  - Browser:
    - AFTER: the description-only PATCH carried the stale name at 1440, 390 and 360.
    - Tip: the rename is preserved at all three widths.
    - BEFORE: the dialog waited in Saving… until read-back, and the rename was preserved. Tip is no worse.
- **2. DONE.** MCP: an acknowledged decision was shown as unanswered with Retry.
  - REDs (ApprovalsTab.decision.test.jsx), both failing at 120d04ef: Approve and Deny "acknowledged while the list read is held past the reply deadline".
  - The verifier found one defect, fixed with a test: returning to Approvals after an offline refresh could resubmit.
  - Browser:
    - AFTER: "did not reply" plus a repeat action at all widths.
    - Tip: Approved is shown before the held read returns, with no repeat action and one POST.
    - BEFORE: the confirmation stayed pending with no false timeout. Tip is no worse.
- **4. DONE.** MCP: an expiry 409 said "Someone already decided".
  - The 409 body does not tell expiry apart from another decision. The card uses the request deadline and the refreshed status instead.
    - Expired: "This request expired. Ask the agent to call the tool again for a new request."
    - Confirmed competing decision: the existing wording.
    - Unresolved 409: the neutral BEFORE wording ("could not be confirmed, so refresh before you try again"). ApprovalsTab.r11.test.jsx was updated to match.
  - Three REDs failed at 120d04ef.
  - The verifier found two defects, both fixed with tests: a delayed list mislabelling a real competing decision, and expiry blamed on another reviewer while read-back was pending.
  - Browser:
    - AFTER: expiry was attributed to another decision.
    - Tip: expiry is explained with the next step at all widths.
    - BEFORE: generic conflict copy. Tip is no worse.
- **5. DONE.** Webhooks: the first Create showed a false empty state.
  - REDs, both failing at 120d04ef: "replaces the empty state while the first create is in flight" and "does not show an empty list after the first create is acknowledged".
  - The verifier found two defects, both fixed with tests: a stale cached row that bypassed tracking, and Deliveries inviting another Create.
  - Browser:
    - AFTER: "Webhook created" over "No webhooks yet" at all widths.
    - Tip: "Refreshing webhooks…" with no empty-state copy.
    - BEFORE: Saving… gated the empty tile. Tip is no worse.
- **6. DONE.** At 390, the webhooks warning covered View deliveries and the logs copy toast covered the summary labels.
  - At 390 and 360, the receiver warning stays in the test result card, and copy feedback sits beside the copy controls. Desktop toasts are unchanged.
  - Nine REDs (WebhooksPage.g24dLayout.test.jsx, RequestDetailDrawer.ids.test.jsx) failed at 120d04ef.
  - The verifier found two defects, both fixed with tests: a tab switch dropped the warning, and a newer desktop copy hid an earlier failure.
  - Browser:
    - AFTER: the toast intercepted 9 of 9 sampled points on View deliveries and covered the Duration and Tokens labels.
    - Tip: no overlap at 1440, 390 or 360.
    - BEFORE: no overlap of View deliveries or the labels. Tip is no worse.
- **7. DONE.** Admission reload after a 500 blamed the release.
  - RED, failing at 120d04ef: "names the server error after reloading an active policy and retries without losing the draft".
  - The verifier found one defect, fixed with a test: Retry briefly showed active caps as inactive.
  - Browser:
    - AFTER: release-unavailable copy after the 500.
    - Tip: "A server error prevented reloading the admission policy. Your draft is still here." plus Retry. The draft and the revision guard are kept.
    - BEFORE: generic error, but the draft was lost. Tip is no worse.
- **3. STOPPED** under fi-sec C1. No item-3 code was changed.
  - POST /agentcc/api-keys/ (agentcc/views/api_key.py `create`, then services/auth_bridge.py `provision_key`, then gateway `create_key`) takes no idempotency key or request id.
  - Every POST mints a new gateway key, so the frontend alone cannot guarantee one key on retry.
  - Security verifier: not run, because item 3 has no change. SHOWN/NOT-SHOWN counts: none recorded.

## Proof

- **REDs.** The five new or changed test files from the tip were run against the 120d04ef sources: 30 tests failed there. All pass at the tip.
- **vitest P2F (pass-to-fail).** Every touched folder was run one file per run with at most 2 workers. Folders: webhooks, webhooks/**tests**, webhooks/hooks, mcp/approvals, budgets/admission, logs, models.
  - 120d04ef: 128 of 128 files PASS.
  - Tip: 130 of 130 files PASS, including 2 new files.
  - PASS_TO_FAIL: EMPTY.
- **Browser.** Real Chromium against production builds (vite preview) with mocked network, at 1440, 390 and 360. Each scenario ran on BEFORE 144bf1aa, AFTER 120d04ef and the tip (5b06d947).
  - 156 shots in this folder; STEPS.md lists the file names.
  - The harness is in harness/ and the per-build observations in results/.
- **Static checks.**
  - eslint on the touched files: 0 errors.
  - prettier: clean.
  - Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- **gitleaks 8.21.2** over 120d04ef..HEAD and over this folder: no leaks found.
