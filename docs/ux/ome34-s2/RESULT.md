# OME-34 S2 proof: a webhook Create with no reply never sends a second POST

Branch `ome-34/s2-fix`, fast-forward from `ome-34/ux-r11` at `e8fa9fcae2b9eaa1f3c1dbd72e780f7af0ecd5ff`.

- Input bundle `fa/ome34-s2` at `3670f0e08604e6a59491c865c2837d4853969fea`. SHA256SUMS checked OK. It holds 3 commits on top of e8fa9fca.
- `94602bb1466102b64a7084b15bbd3411e75e9262` is "Format the webhook save path". It is a prettier-only change to WebhookManagementSection.jsx: one statement is joined onto one line, and behaviour is unchanged.
- Then the commit that adds this file, the shots and the harness.

No product fix was needed: every new test passes at the tip.

## 1. vitest (one file per run, at most 2 at a time)

The suites are the 25 test files under `frontend/src/sections/gateway/webhooks/**`. The 3 commits touch no other frontend folder.

Counts are total/passed/failed.

- **base:** e8fa9fca.
- **tip-3670:** the bundle tip.
- **tip:** 94602bb1, after formatting.

| file | base | tip-3670 | tip |
|---|---|---|---|
| WebhookEventLog.g2.test.jsx | 3/3/0 | 3/3/0 | 3/3/0 |
| WebhookEventLog.g24cWords.test.jsx | 4/4/0 | 4/4/0 | 4/4/0 |
| WebhookEventLog.g4b.test.jsx | 8/8/0 | 8/8/0 | 8/8/0 |
| WebhookEventLog.r5g2.test.jsx | 5/5/0 | 5/5/0 | 5/5/0 |
| WebhookEventLog.r6b.test.jsx | 4/4/0 | 4/4/0 | 4/4/0 |
| WebhookEventLog.test.jsx | 5/5/0 | 5/5/0 | 5/5/0 |
| WebhookManagementSection.r6b.test.jsx | 9/9/0 | 9/9/0 | 9/9/0 |
| WebhookManagementSection.r9.test.jsx | 4/4/0 | 4/4/0 | 4/4/0 |
| __tests__/WebhookCreateNoReply.test.jsx | absent (new file) | 9/9/0 | 9/9/0 |
| __tests__/WebhookDialog.test.jsx | 14/14/0 | 14/14/0 | 14/14/0 |
| __tests__/WebhooksPage.g2.test.jsx | 7/7/0 | 7/7/0 | 7/7/0 |
| __tests__/WebhooksPage.g24cWords.test.jsx | 3/3/0 | 3/3/0 | 3/3/0 |
| __tests__/WebhooksPage.g24dLayout.test.jsx | 7/7/0 | 7/7/0 | 7/7/0 |
| __tests__/WebhooksPage.g2c.test.jsx | 2/2/0 | 2/2/0 | 2/2/0 |
| __tests__/WebhooksPage.g4.test.jsx | 5/5/0 | 5/5/0 | 5/5/0 |
| __tests__/WebhooksPage.g4a.test.jsx | 2/2/0 | 2/2/0 | 2/2/0 |
| __tests__/WebhooksPage.r5g2.test.jsx | 7/7/0 | 7/7/0 | 7/7/0 |
| __tests__/WebhooksPage.r5g2b.test.jsx | 4/4/0 | 4/4/0 | 4/4/0 |
| __tests__/WebhooksPage.test.jsx | 68/68/0 | 68/68/0 | 68/68/0 |
| __tests__/WebhooksReadback.test.jsx | 11/11/0 | 11/11/0 | 11/11/0 |
| __tests__/ownerOrAdminWrites.test.jsx | 12/12/0 | 12/12/0 | 12/12/0 |
| __tests__/useWebhooks.test.jsx | 14/14/0 | 14/14/0 | 14/14/0 |
| __tests__/webhookEvents.test.js | 11/11/0 | 11/11/0 | 11/11/0 |
| __tests__/webhookHttpWarning.test.jsx | 22/22/0 | 22/22/0 | 22/22/0 |
| __tests__/webhooksTableFit.test.jsx | 17/17/0 | 17/17/0 | 17/17/0 |
**Totals:**

| arm | files | tests | passed | failed |
|---|---|---|---|---|
| base | 24 | 248 | 248 | 0 |
| tip-3670 | 25 | 257 | 257 | 0 |
| tip | 25 | 257 | 257 | 0 |

- No file had 0 tests or a collect error. No count dropped below base.
- **NEW failures at tip: none.**
- **Missing at tip:** one test is gone. `WebhooksReadback.test.jsx > keeps the first create visible as pending readback across late replies` was rewritten as `... while a create with no reply is checked`.
  - The old test clicked Try again while the first Create was still open and expected 2 POSTs, so it encoded the S2 defect.
  - The new test expects 1 POST, no Try again, and no "No webhooks yet" through the check, the late reply and the readback.
  - Run against the base product code, the new version FAILS: no list read happens at the timeout. That failure is the intended RED.
- **Added at tip:** the 9 tests in WebhookCreateNoReply.test.jsx and the rewritten Readback test.

The 9 new tests, each at the tip and run against the base product code (the tip test file copied into the base worktree, then removed):

| # | test | tip | base code |
|---|---|---|---|
| 1 | waits for a create with no reply instead of sending it again, then closes once when it lands | pass | FAIL |
| 2 | closes a create with no reply as created when the list shows the new webhook, and stays quiet when the reply lands later | pass | FAIL |
| 3 | does not treat a webhook that was already listed under the same name as the new one | pass | FAIL |
| 4 | does not send a create with no reply again when the webhook list cannot be read | pass | FAIL |
| 5 | does not send the same webhook from a reopened dialog while the first create has no reply | pass | FAIL |
| 6 | keeps the draft when a create with no reply then fails, and sends it again only after the list shows no webhook | pass | FAIL |
| 7 | finishes a failed create with no reply as created when the list shows it landed after all | pass | FAIL |
| 8 | keeps the draft and the server's refusal on a create that is refused after no reply | pass | pass (a guard, as NOTE.md predicted) |
| 9 | reads the list again before sending when the first create failed while the earlier check was still reading | pass | FAIL |

An independent verifier recomputed all 49 JSON reports. It also re-ran 4 files at tip-3670: NoReply 9/9, Readback 11/11, r9 4/4 and Dialog 14/14. Everything matched.

## 2. eslint, prettier, banned words

- **eslint** (`npx eslint --no-cache` on the 4 changed files): 0 errors, 0 warnings, at both tip-3670 and tip.
- **prettier 3.3.0** (`--check` on the 4 files):
  - At tip-3670, WebhookManagementSection.jsx was unclean (one wrapped `new Set(...)`).
  - Fixed in 94602bb1. At the tip all 4 files are clean.
- **Banned test-title words** (charge|billing|credit|money|cost|double|paid): 0 of 20 titles. There are also 0 hits in the whole added diff.

## 3. Browser check (Playwright 1.49.1, mocked HTTP, real timers)

- **Container:** `mcr.microsoft.com/playwright:v1.49.1-noble`, run with `--network none` and `--user` set to the host uid.
  - Not privileged, and no host PID, network or IPC namespace.
  - Vite and Chromium run in the same container; the checkout is mounted read-only.
- **Harness:** `harness/webhook-no-reply.mjs`. Rerun it with `bash docs/ux/ome34-s2/harness/run.sh`.
- **Raw log:** `s2-noreply-run.json`. It records every request with its method, URL and time, plus the UI labels.

**Scenario:**
1. Start with an empty list and create `s2-late-alerts`.
2. The mocked POST is held for over 30 s, then replies 201.
3. List GETs return no row until the POST lands.
4. Check again is clicked once while the POST is still held.

| viewport | POSTs | POST held | Checking… | Check again | Try again while open | dialog closed | created toasts | final state |
|---|---|---|---|---|---|---|---|---|
| 1440x900 | **1** | 30.668 s | seen | seen; click = 1 GET, 0 POST | never | once | 1 | one `s2-late-alerts` row, `Webhooks (1)` |
| 390x844 | **1** | 30.554 s | seen | seen; click = 1 GET, 0 POST | never | once | 1 | one `s2-late-alerts` card in the mobile list |

- **Button labels in order:** Create > Saving… > Checking… > Check again > Checking… > Check again > (closes).
- **Shots:** `s2-noreply-{filled,checking,waiting,landed}-{1440,390}.png`.
- **Verifier:**
  - Opened all 8 shots and confirmed each one's state and size.
  - Found no clipping at 390.
  - Re-ran the harness once: both sizes passed again with 1 POST each, held 30.675 s and 30.549 s.
- **Scope:** the browser run covers only the no-reply-then-lands case. "Try again after a real failure re-reads first" is covered by vitest tests 6, 7 and 9 only.

The harness held the first post-timeout GET until its shot was taken, so "Checking…" stays on screen long enough to capture. This does not change the POST count.

## 4. gitleaks

gitleaks v8.30.1 ran config-free, with built-in rules and `--redact`, in `--network none`. It scanned `e8fa9fca..3670f0e0` (3 commits) and found **0**. The verifier re-ran it and got the same result.

The formatting and docs commits after that were scanned again with the same tool. The final tip is in the task result.

## Code review: KNOWN LIMITs (not fixed: this round fixes only failing tests)

A read-only review of the 3 commits checked each finding with a second agent, which tried to refute it. All 8 findings survived. Line numbers are at 3670f0e0; after 94602bb1, subtract 2 for lines after 983.

1. **Major: Check again can send a POST, even with an invalid draft.**
   - Scenario: the first POST fails ambiguously while the automatic GET runs, then that GET fails, so the state is `unread`. The user clears the URL and clicks Check again.
   - Check again bypasses `isValid` (CreateEditWebhookDialog.jsx:485). With the list now read as empty, `save()` POSTs the blank URL.
   - A variant: a reopened dialog that is in `waiting` is renamed, and Check again then submits directly.
   - Next step: in `submit()`, while `checkOnly`, call only the list re-check. Never call `save()` with a payload.
2. **Major: a cancelled retry GET can count as an empty read.**
   - Another mutation's invalidation cancels the in-flight refetch. TanStack returns the cached `[]`, which `readList()` (line 809) accepts.
   - Next step: treat a refetch result whose `isFetching`/`fetchStatus` shows it was superseded (or a `dataUpdatedAt` older than the check start) as unread.
3. **Major: an empty list after a post-timeout 504 or network error does not prove the original will never land.**
   - Try again then sends a second same-name POST. The backend's unique active name only refuses the second insert; it does not dedupe the request.
   - Next step: add a server Idempotency-Key, or keep `waiting` after an ambiguous failure for a bounded period.
4. **Major: the readback match uses name and URL only.**
   - Another admin's webhook with the same name and URL, not cached yet, is taken as this Create. With a changed draft, the follow-up Save PATCHes that row.
   - Next step: match on a client nonce echoed by the server, or never turn a list-matched row into an Edit without a reply.
5. **Major: the same-name guard is per mount.**
   - Going to Logs and back while the POST is open drops the attempts ref, so a same-name Create posts again. NOTE.md lists only the reload case.
   - Next step: lift the attempt record into the query client or a module-level store.
6. **Minor: page state stays tied to the late POST.** After a list-confirmed create, deleting the row while the POST is still held shows "Creation not confirmed yet".
7. **Minor: a reopened dialog's Create does nothing while the cancelled form's check runs.** It returns at `attempt.checking` (line 827) with no checking state on the new form.
8. **Minor: test 2 doesn't prove the dialog closes before the reply.** It asserts closure only after the POST is released (WebhookCreateNoReply.test.jsx:186–215).

Also open from NOTE.md: there is no transport timeout, a reload drops the record, and a failure before the 30 s mark is not checked.
