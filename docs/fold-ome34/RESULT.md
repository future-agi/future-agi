# OME-34 fold onto F10: result (#19794)

- Branch `fa/f10-fold-ome34`, fast-forward from the fold commit `d0b21dca23751754593b7ee4444b1106794b816e` (parent F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`). Every commit is by nik13 <oss@futureagi.com> as author and committer, carries no trailers and was pushed on its own. Nothing was forced.
- Commits:
  1. `366841f4` resolves all 158 conflicted files (`RESOLUTIONS.md`, one row per file).
  2. `ca06c9da` fixes the five places the fold broke outside the conflicts (`BUILD.md`).
  3. `dd866bc4`, `b96ab3d6`, `5b2c27c7`, `ba71bd46` and `0873bb8e` are the S2 patches 0001-0005, applied with `git am -3` with their messages kept. They applied with no conflicts.
  4. `c41851d1` adds the proof (`PROOF.md` plus per-file TSVs). This file comes in the commit after it.
- Code tip `0873bb8e0a1b98e0f46a73d87acf9961fb82032d`. The commits after it change only docs.

## Resolution summary

- 158/158 files resolved; none left unresolved. The marker gate is empty.
- 27 backend and repo-level files keep F10's version byte-for-byte: gateway Go, accounts/model_hub/tfc Python, the e2e spec, fi-collector go.mod and `.env.example`. OME-34 is frontend-only, and its side of those hunks is older FINAL snapshot code. `.env.example` is excluded by name, so it was resolved by `git checkout 5b5eeb77 --` and never opened.
- The 131 frontend files plus e2e/FLOWS.md were resolved in 8 folder lanes, each with an independent verifier. The verifiers found and fixed these merge defects:
  - the compact rotate result had dropped F10's warning that the old key may still be accepted;
  - rotation examples used grants captured before a refresh;
  - an admission refusal state was lost after a read failure that had no status;
  - the shared empty tile was missing;
  - workspace pagination could fetch while organization scope was unavailable;
  - an approval confirmation could come back from the cache after its gate closed;
  - stored-ID server-name lookup could collide with a config key;
  - a run id could be shown as a run name;
  - the expired-link route came from the browser path instead of the router.
- e2e/FLOWS.md passes `flow-catalog.mjs --check`.

## Proof (details in PROOF.md)

| suite                                                                                                 | base 5b5eeb77 (total/passed/failed) | tip 0873bb8e (total/passed/failed) | NEW at tip                                                          |
| ----------------------------------------------------------------------------------------------------- | ----------------------------------- | ---------------------------------- | ------------------------------------------------------------------- |
| vitest, conflict folders, files run on both arms (473 base / 511 tip; 38 OME-34 files absent at base) | 4982/4974/8                         | 5295/5287/8                        | none (the 8 are the same SIEM-controls ids at both arms)            |
| vitest, gateway/webhooks/\*\* (23 base / 25 tip)                                                      | 218/218/0                           | 257/257/0                          | none; WebhookCreateNoReply 9/9                                      |
| go test ./internal/server/...                                                                         | 46,724/46,717/0 (7 skip)            | 46,724/46,717/0 (7 skip)           | none                                                                |
| accounts pytest, 83 files run on both arms                                                            | 1602/1556/18 (+26 cut by timeouts)  | 1602/1554/21 (+25 cut)             | 4 ids, environmental (identical tree; same PG slot after a timeout) |

gitleaks 8.30.1, config-free on a bare clone over 5b5eeb77..c41851d1 (9 commits): 1 finding.

- Rule `generic-api-key` matched `frontend/src/sections/gateway/keys/rotate.js:15` in d0b21dca.
- That line is the comment `// Site wording bindings: KEYS-ROTATE-8, KEYS-ROTATE-13.` The match is a wording-binding id, not a credential, so it is a false positive.
- The commits added by this task contain no secrets.

## KNOWN LIMITs

1. **Vitest TIP coverage.** 99 of 610 conflict-folder files were not run at TIP before the stop. All of them are tail-of-queue files: neither conflicted test files nor webhooks. Next step: `python3 vt.py tip <tip worktree> 3` (resume-safe) for the NOT RUN rows in `vitest-perfile.tsv`.
2. **Accounts pytest is partial.** 83 of 234 files ran on both arms. The tree is identical at both arms. Next step: run the remaining files and rerun `test_api_secret_system_keys.py` and `test_api_secrets_command.py` alone on a fresh database at both arms, to clear the 4 environmental NEW ids.
3. **Shared environment FAILs** on both arms: 1 collect error from an MCP 2.2.0 test-lock mismatch, and 5 timeouts at the 600 s cap on a saturated host.
4. **For the lead (admission viewer read).** With OME-34's r10/r11 design, a viewer's admission panel reads the key list to name capped keys. If the server refuses, it shows a plain label and stays quiet. F10's UI read the key list only for an Owner/Admin with a draft open. No F10 test forbids the new read, and all 190 admission tests pass. If FINAL requires a viewer never to request `/agentcc/api-keys/`, gate `useAdmissionKeys` on `canEdit` in `AdmissionCapEditor.jsx` and update OME-34's two viewer cases in `AdmissionPanelLoaded.r10.test.jsx`.
5. **Not committed.** A verifier tightened `useApprovals.js` so that an unmatched approval reply throws. That is new behaviour outside the fold, so it was reverted and not committed (see BUILD.md). It can be raised as a separate item if wanted.
