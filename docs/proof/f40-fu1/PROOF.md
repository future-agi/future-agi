# Observe follow-ups fold onto F39: proof

- Branch `fa/f40-fu1`. Fold input `e5aa57cd` (merge of F39 `efa4700c` and `fa/f36-fu1` `84326535`). Resolution commit `5e13121f0aedf0780d3f2c21e74d30bf60338b5f`.
- Conflict markers left: 0 (`git grep` over `frontend`).
- Hook checks, run by name on the 5 touched files: `scripts/check-staged-safety.mjs` rc 0, `scripts/lint-staged-frontend.mjs` rc 0 (eslint and prettier). See `hooks.txt`.
- Vitest, one file per run, in node 22.18 docker, at F39 `efa4700c` and at the tip: results, projects, LLMTracing and hooks `__tests__`. `frontend/src/api/develop/__tests__/` does not exist on either side. F39: 259 files, 2731/2731/0. Tip: 267 files, 2794/2794/0. NEW failures: EMPTY. No suite has 0 tests or fails to load, and no suite's count drifts more than 10% below F39. Per-file counts are in `counts.md`.
- Also passes at the tip, one file per run: `ExperimentData/__tests__/evaluation-drawer-baseline.test.jsx` 5/5/0. At F39 it is also 5/5.
- `yarn --cwd frontend build`: rc 0.
- gitleaks, config-free (builtin rules, no repo `.gitleaks.toml` or `.gitleaksignore`), over `git diff efa4700c..HEAD` and `git log -p efa4700c..HEAD`: no leaks.

## Resolution

- `eval-movement.js`: keeps OME-146's design. The 4-element `evalMovementKey`, strict `isNoPinnedBaseline`, refusal recording fenced by catalog generation, and `useEvalMovementRefusal` all stay. It uses the follow-ups' `useEvalMovements`, which is backed by `useQueries` and has F39's queryFn refusal recording, plus `pinReadCause`. An exact no-pin 409 stays cached as the rejection: no toast and no error line. Any other refusal is shown inline with its plain reason and Retry, with no toast (`errorHandled: true`). A changed pin resets the read, so the key stays stable and the run is re-read against the new pin. `isNoBaselineRefusal` (the follow-ups' looser wording) is kept for the toolbar hint only. `useEvalMovement` and `movementReason` have no remaining importers and were removed.
- `EvalBaselineChips.jsx`: the follow-ups' `ComparedRuns` handles the pin hint, the Baseline tag, the pin write (`baselinePinKey`) and the catalog skip rules. F39's `datasetId` prop is used, falling back to the detail read's `dataset_id`. F39's `onEligibleRunsChange` layout effect runs before any early return. `RunChips` renders nothing for an exact no-pin refusal.
- `eval-baseline-chips.test.jsx`: the F39 harness is the base, and every case from both sides is kept, including both "settles the exact no-pin refusal quietly: %j" and "shows the plain reason when the read is refused".
- `ObservePage.pagerWidth.test.jsx`: one CSSOM reader, `matchingRules`, replaces F39's `styleAtWidth` and the follow-ups' `exactPhoneStyle`. Both sides' cases and assertions are kept. It ignores inactive `@media print` rules, false `@supports` rules and negated media rules.

## Test cases changed because they asserted the opposite of a behaviour the other side intentionally replaced

1. `eval-baseline-chips.test.jsx` › "keeps ordinary reporting for status %s and result %s" (F39). It expected an error toast. The follow-ups (OME-953) replaced the toast with the inline plain reason plus Retry and no toast. The case still asserts one request and that the original rejection stays in the cache. It now expects the inline reason and no toast.
2. `evaluation-drawer-baseline.test.jsx`, a 5th file outside the four conflicted ones. It is F39's suite and failed 5/5 on the merged code. Its fixtures relied on movement reads while the catalog is known-null or in flight; the follow-ups (OME-965) skip those reads and show the pin hint. Two expectations also flip: unrelated refusals were expected to toast (the follow-ups show them inline with no toast), and there was to be no re-read after a new pin (the follow-ups re-read). All 5 cases are kept. The fixtures now use a stale catalog pin answered by the exact no-pin 409, so the drawer note path is exercised. Only the toast and read-count expectations listed above changed. The null-catalog case still asserts no note and no inferred refusal.

## Open verifier notes (raised at the 75-minute limit, not fixed)

- Pager: a verifier said the jsdom `@supports` fallback in `matchingRules` can be lenient for the follow-ups' wide-width scan.
- Eval: a verifier said re-pinning the same run can leave a stale no-pin hint until Retry.
