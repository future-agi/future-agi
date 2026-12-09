# OME-34 fold on F41: proof (fa/f42-o34)

- Base arm: F41 `fa/final41-gwfx1` = `ac1029da3aef595f8465078ea4ec4cb2737f752d`.
- Fold input: `fa/f41-fold-o34` = `e39f8e77364940fc4e6587c881909aabb6d4508c`. It is a 2-parent merge of F41 and `fa/f36-o34` `0b8dee9a1f219d4464a9a044027680d0031368e8`, with 6 files carrying conflict markers (16 blocks). Merge base `ad07e3ec`.
- There was no earlier-run `fa/f42-o34` on origin, so the work started at `e39f8e77`.
- Commits, all by nik13 <oss@futureagi.com> as author and committer, each pushed and never forced:
  - `4bbb22ccf68a5aeac020c41e1dbfd60ae3936032`: Resolve the OME-34 fold onto F41
  - `0b73daf48cd4f98df29a67af99937df3bc089276`: Approvals tests carry recorded arguments for the approve guard
  - this PROOF commit

## 1. Resolutions (markers left: 0)

`git grep -cE '^(<<<<<<<|>>>>>>>)' HEAD -- frontend/src` finds nothing.

Each file had one writer and one independent adversarial verifier. The verifier compared the file against both parents and the merge base, hunk by hunk, and re-ran the tests itself. All four verifiers returned ok with no defects.

| File                                                                                                             | F41 kept                                                                                                                                                                              | OME-34 kept                                                                                                                                            | Tests run by the verifier                                                                                        |
| ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| `layouts/dashboard/WorkspaceSwitcher/SwitcherList.jsx`, `ThemeSelector.jsx`, `WorkspaceSwitcher.jsx` (12 blocks) | `rowHeightSx`: 32 px desktop rows and 44 px phone rows, including the search field; left-aligned theme choices; full name and email on hover; the 240 px desktop width pinned by G-4b | Sentence-case labels; `touchTargetSx` coarse-pointer targets on auxiliary controls; `openedByTouch` touch activation with focus return; `flipOnNarrow` | g24c, g4b, org-settings, r5g4, r6b, menu-accessibility, organization-scope, SwitcherSubmenu.gutter: 72/72 passed |
| `sections/evals/components/TracingTestMode.jsx` (1 block)                                                        | The newer OME-146 mapping row: responsive variable label, full-path preview, in-flow suggestions                                                                                      | The lowercase "(optional)" suffix, rendered by the kept label; the redundant OME-34 fragment was dropped                                               | 4 TracingTestMode files (108 tests) and TaskConfigPanel.drawer (14 tests): all passed                            |
| `sections/gateway/logs/RequestDetailDrawer.jsx` (2 blocks)                                                       | The Denied-call title when no model is set; the Overview/Metadata-only layout; the `denied_by` refusing layer; 429 category wording                                                   | A 404 takes precedence over cached details; loading, not-found and unavailable titles; inline copy feedback                                            | All 97 gateway/logs files, one per run: all passed                                                               |
| `sections/gateway/providers/ProviderManagementSection.jsx` (1 block)                                             | The gateway fix 2 request-access line (`GatewayPageFrame` adminNotice) and the statistics notice                                                                                      | The single-notice rule: a failed list refresh's warning wins and its Try again also retries statistics                                                 | 8 provider files: 90/90 passed                                                                                   |

Formatting: `lint-staged-frontend.mjs` re-wrapped merged-in lines in TracingTestMode.jsx with prettier. The change is whitespace only.

## 2. The 23 ApprovalsTab failures (`ApprovalsTab.decision.test.jsx`, `ApprovalsTab.r11.test.jsx`)

The approve guard (OME-29) is unchanged, and no product file was touched. The fixtures now carry a recorded call the way F41's `ApprovalsTab.approveGate.test.jsx` builds one:

- `call: {recorded: true, reason: "recorded", call_id, kind: "fields", args_hash: HASH, over_limit: false, fields: [...]}`
- `args_hash: HASH`, with HASH a 64-hex value
- `features.tool_call_explorer: true`

Decided rows drop the pending `call`.

Counts compared with OME-34's own files at `0b8dee9a`:

| File     | Cases (`it`/`it.each`) | `expect(` calls |
| -------- | ---------------------- | --------------- |
| decision | 8 → 8                  | 43 → 43         |
| r11      | 22 → 22                | 91 → 91         |

No titles changed and no case was skipped.

Disclosed expectation updates. Each one follows F41-pinned product behaviour and none is weaker:

- **(a) decision, "keeps an ambiguous refusal neutral until the list confirms expiry".**
  - The mocked 409 keeps the realistic server text, "This approval is no longer pending. Refresh the list.".
  - The unresolved copy now equals that text exactly (`notPending.message`). F41's `ApprovalsTab.jsx` shows a 409's message as the refusal, and `ApprovalsTab.finisher.test.jsx` pins that.
  - The first writer had rewritten the mock to the generic client line instead. That would have hidden the difference, so it was reverted.
- **(b) r11, "explains unresolved or unnamed virtual servers without exposing their ids".**
  - The original fixture is kept: the missing ID stays unresolved, and the `ops-vs` slug keeps a blank title.
  - The unresolved card now expects F41's "Virtual server: Deleted virtual server", pinned by `ApprovalsTab.g24cWords.test.jsx`. The blank-title card still expects "Unknown server".
  - The tooltip, no-ID-exposure and focus assertions are kept for both.
  - The first writer had reshaped `state.vs` so that the unresolved case was no longer exercised. That was reverted.
- **(c) r11 empty state.** The regex is now `/Requests appear here when an agent/`, matching the FA empty-state guidance that f36 kept.
- **(d) decision.** Late-acknowledgement replies now carry the decided row instead of `{}`.

An independent verifier reviewed the commit against `ApprovalsTab.jsx` and `useApprovals.js` and ran both files: ok, no defects, decision 12/12 and r11 25/25.

## 3. Hook checks by name (rc)

Both checks were run inside node:22 against the staged files of each commit. Logs: `/srv/fleet/out/proof/hooks-commit{1,2}.log`.

| Commit               | `scripts/check-staged-safety.mjs` | `scripts/lint-staged-frontend.mjs` |
| -------------------- | --------------------------------- | ---------------------------------- |
| 1 (6 resolved files) | 0                                 | 0                                  |
| 2 (2 test files)     | 0                                 | 0                                  |

The git hooks were not skipped. The repository's `core.hooksPath` is the fleet pre-push guard, which ran on every push.

## 4. vitest, one file per run, at F41 `ac1029da` and tip `0b73daf4`

Each file ran in its own `vitest run <file> --maxWorkers=1 --reporter=json` inside node:22-bookworm, under the frontend lockfile. The per-test JSON for every file is in `/srv/fleet/out/proof/perfile-{base,tip}/`, and the per-file counts for both arms are in `perfile-counts.tsv`, which sits next to this file.

**Coverage is a KNOWN LIMIT and this proof is PARTIAL.** The brief's globs select 780 files at F41 and 811 at tip. At about 13–15 files per minute on this 8-core VM, both full arms (~1,590 runs) do not fit the 75-minute limit, so the files ran in priority order:

1. every ApprovalsTab and approvals test;
2. gateway/logs, gateway/providers and WorkspaceSwitcher;
3. every test that imports one of the 6 resolved files;
4. layouts/dashboard and evals/components;
5. gateway/mcp;
6. the rest.

- **F41 arm:** 248 files run.
- **Tip arm:** 213 files run.
- **Ran at both arms:** 205 files.
- **Not run at either arm:** the remainder of the 780/811, mostly gateway/connectors, keys, webhooks, budgets, settings and the tail of mcp. None of them contains a file changed by this run's two commits. They do carry OME-34 changes from the fold input `e39f8e77`; `docs/proof/f36-o34/PROOF.md` covers those at F35, and they were not re-run here.

No file loaded with an error or ran 0 tests. No file's count drifts more than 10% below F41.

| Suite (files actually run)          | F41 files | F41 total/passed/failed | tip files | tip total/passed/failed |
| ----------------------------------- | --------- | ----------------------- | --------- | ----------------------- |
| evals/components                    | 34        | 276/276/0               | 4         | 36/36/0                 |
| gateway/logs                        | 95        | 666/666/0               | 97        | 704/704/0               |
| gateway/mcp/approvals               | 28        | 200/200/0               | 30        | 241/241/0               |
| gateway/providers                   | 46        | 468/468/0               | 48        | 477/476/1               |
| layouts/dashboard                   | 36        | 375/374/1               | 24        | 234/229/5               |
| layouts/dashboard/WorkspaceSwitcher | 9         | 66/66/0                 | 10        | 80/80/0                 |
| **all run**                         | 248       | 2051/2050/1             | 213       | 1772/1766/6             |
| **files run at both arms**          | 205       | 1667/1666/1             | 205       | 1706/1700/6             |

**ApprovalsTab files at tip: every one has 0 failed.**

| File                                | total | passed | failed |
| ----------------------------------- | ----- | ------ | ------ |
| ApprovalsTab.actionPreview.test.jsx | 37    | 37     | 0      |
| ApprovalsTab.approveGate.test.jsx   | 22    | 22     | 0      |
| ApprovalsTab.completeness.test.jsx  | 3     | 3      | 0      |
| ApprovalsTab.d4.test.jsx            | 6     | 6      | 0      |
| ApprovalsTab.decision.test.jsx      | 12    | 12     | 0      |
| ApprovalsTab.details.test.jsx       | 2     | 2      | 0      |
| ApprovalsTab.explorerLink.test.jsx  | 11    | 11     | 0      |
| ApprovalsTab.fieldsView.test.jsx    | 7     | 7      | 0      |
| ApprovalsTab.finisher.test.jsx      | 16    | 16     | 0      |
| ApprovalsTab.g2.test.jsx            | 1     | 1      | 0      |
| ApprovalsTab.g24cWords.test.jsx     | 5     | 5      | 0      |
| ApprovalsTab.graphql.test.jsx       | 3     | 3      | 0      |
| ApprovalsTab.layout1024.test.jsx    | 1     | 1      | 0      |
| ApprovalsTab.linked.test.jsx        | 5     | 5      | 0      |
| ApprovalsTab.marks.test.jsx         | 4     | 4      | 0      |
| ApprovalsTab.r11.test.jsx           | 25    | 25     | 0      |
| ApprovalsTab.r6b.test.jsx           | 3     | 3      | 0      |
| ApprovalsTab.r8.test.jsx            | 3     | 3      | 0      |
| ApprovalsTab.redis.test.jsx         | 9     | 9      | 0      |
| ApprovalsTab.reviewCopy.test.jsx    | 4     | 4      | 0      |
| ApprovalsTab.state-wording.test.jsx | 9     | 9      | 0      |
| ApprovalsTab.states-r6.test.jsx     | 10    | 10     | 0      |
| ApprovalsTab.summary.test.jsx       | 12    | 12     | 0      |
| ApprovalsTab.test.jsx               | 10    | 10     | 0      |
| ApprovalsTab.verbatim.test.jsx      | 5     | 5      | 0      |

**NEW failures (failed at tip, not failed at F41): EMPTY after an isolated rerun.** The primary run, with 8 files in parallel, had 5 cases in 4 files that failed only by timing out. Each file passes when run alone at both arms; the logs are in `/srv/fleet/out/proof/rerun/`:

| Primary-run failing case                                                                                                        | Tip alone  | F41 alone                                               |
| ------------------------------------------------------------------------------------------------------------------------------- | ---------- | ------------------------------------------------------- |
| `nav-omega.test.jsx`: navigates to the real Deployments route…; puts a collapsed switcher and the three entries in the mini nav | 8/8 passed | 7/8 (1 failed: the same 12 s timeout, flaky at F41 too) |
| `search-commands-button.test.jsx`: the command palette's button on a dataset page…opens the palette and names its key           | 12/12      | 12/12                                                   |
| `shortcut-sheet-command-key.test.jsx`: the ? sheet's Cmd/Ctrl+K row…Cmd+K opens the palette                                     | 2/2        | 2/2                                                     |
| `AddProviderDialog.httpSafety.test.jsx`: carries edit context AND replacement bytes through the real hook to HTTP               | 2/2        | 2/2                                                     |

Files that fail at both arms, unchanged by this fold:

- `falcon-launcher-placement.test.jsx`: 1 failed at both arms.

Flaky at F41 only: `RequestTable.gateway.test.jsx` exited 1 with 0 failed tests in the F41 primary run, then passed alone (F41 5/5, tip 6/6).

Tip-only files that ran: `ApprovalsTab.decision.test.jsx`, `ApprovalsTab.r11.test.jsx`, `SelectWorkspace.test.jsx`, `RequestDetailDrawer.refetch.test.jsx`, `RequestTable.r11.test.jsx`, `AddProviderDialog.r10.test.jsx`, `ProviderManagementSection.r10.test.jsx`, `workspace-switch.pending.test.jsx`.

## 5. Build, e2e, leaks

- `yarn --cwd frontend build`: **rc 0**, built in 6m29s at the tip source, which is identical to `0b73daf4` outside tests (`/srv/fleet/out/proof/build-tip.log`).
- e2e `yarn typecheck`: **rc 0**. `yarn catalog`: **rc 0**.
- `FLOWS.md`: **not clean, and the drift is pre-existing.**
  - The catalog adds 133 lines, the EXP-E2E-014 OME-146 compare-managed flow among them.
  - The same 133-line diff appears at F41 `ac1029da` (`cmp` identical; see `e2e-FLOWS-drift-{base,tip}.diff`).
  - This fold does not change it, so the regeneration was not committed here.
- **gitleaks** (zricethezav/gitleaks latest, no config) over `ac1029da..0b73daf4`: 1 finding, a false positive.
  - Rule: `generic-api-key` at `frontend/src/sections/gateway/keys/rotate.js:15` in `5bff2d81`, an OME-34-history commit.
  - The match is the code comment `// Site wording bindings: KEYS-ROTATE-8, KEYS-ROTATE-13.`, not a secret.
  - There are 0 findings in this run's commits.
