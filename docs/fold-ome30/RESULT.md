# OME-30 fold onto F10: result

Branch `fa/f10-fold-ome30`. BASE = F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`. Fold commit `9a4b366af5`.
Every commit is by nik13 <oss@futureagi.com> (author and committer) and was pushed right after it was made.

| Commit | What |
|---|---|
| `870b492003` | The 4 conflicted files resolved by keeping both sides (see RESOLUTIONS.md) |
| `b6d46a5980` | Signing patch 0001 (a1627c7b) via `git am -3`, applied cleanly |
| `9046373819` | Signing patch 0002 (d228f420) via `git am -3`, applied cleanly |
| `d8726b3801` | `e2e/FLOWS.md` regenerated with `yarn catalog` (7 lines; `catalog:check` passes) |
| `123568bdd6` | Unsigned OME-18 review test runs its nine rows again from a fixture (it had become vacuous) |

## Build (step 2)

- Python: `py_compile` passes on all 48 touched files. Pinned ruff 0.17.3 shows 22 new diagnostics on OME-30's
  carried code (UP045/I001/B017/BLE001, format). None is on a line written by the conflict resolution, so none
  was changed here.
- Go `agentcc-gateway/cmd/agentcc-mcpmock`: gofmt, build, vet and test pass at both arms (BASE 53+9 subtests,
  TIP 64+9).
- e2e: `yarn typecheck` passes at both arms. `node --test scripts/*.test.mjs`: 684 at each arm, 5 failing at
  both, 0 new.

## Suites (step 4)

| Suite | BASE total/passed/failed/skipped | TIP total/passed/failed/skipped | NEW at TIP |
|---|---|---|---|
| deploy/update (`deploy/tests/test_update_*.py` + checker policy modules, `-n 4`) | 5202 / 4983 / 106 / 113 | 5241 / 5070 / 58 / 113 | 15, all environmental (below) |
| update-safety checker tests (`test_update_safety_gate.py`, `test_update_remedy_0108.py`) | 149 / 147 / 2 / 0 | 178 / 176 / 2 / 0 | 0 |
| `test_update_safety_gate.py` alone at `123568bd` | n/a | 148 / 146 / 2 (same 2 as BASE) | 0 |
| accounts/tests (pytest, partial: see KNOWN LIMIT) | 3164 run / 3135 / 26 / 3 | 3164 run / 3135 / 26 / 3 | 0 |
| agentcc (pytest, partial: see KNOWN LIMIT) | 6692 run / 6632 / 0 / 60 | 6621 run / 6561 / 0 / 60 | 0 |

Django collection: BASE 18367, TIP 18724 items, with no collection errors. Of the tests that ran at both arms
(accounts 3163, agentcc 6297), outcomes are identical. 325 tests ran only at TIP, and none failed.

The 15 NEW deploy failures: 11 in `test_update_baseline.py::BaselineCoreTests` and 4 OME-30 remedy tests in
`test_update_automatic_integration.py`, which do not exist at BASE. In the parallel run they failed with
`discovery_incomplete` and 30 s worker timeouts. A serial rerun with cosign v3.1.3 fails all 15 on
`GuardRefused: ownership_unconfirmed` (checkout path ownership on this VM). The 11 baseline tests fail
identically at BASE in the same serial rerun. These are not fold-caused. TIP also passes 63 tests that fail at
BASE, the same timing and ownership family. No suite dropped more than 10% below BASE.

`accounts/tests/test_hard_erase_sql_source.py::SQLSourceGuard::test_repository_has_zero_unclassified_candidates`
fails at TIP (10 unclassified sites). All 10 sites are in files that are byte-identical at F10, and the census
only gained entries in this fold, so the failure is pre-existing at F10.

## Checker (step 5), gitleaks

See CHECKER.md. `--static --base 5b5eeb77`: exit 0 at both arms. Bare `--static`: exit 1 at both arms,
because the script requires `--base`. gitleaks v8.30.1 with default rules, scanned from a bare clone so no repo
config or ignore file loads: 0 findings over 5b5eeb77..tip.

## KNOWN LIMITs

1. Django suites are partial. Building the 8 test databases took ~50 min on this 8-core VM, and the runs were
   stopped with SIGINT at 17:50Z to meet the deadline, at 41–67% per shard. Next step:
   `bin/test app accounts` and `bin/test app agentcc` at both arms on a less loaded runner (or the PR CI run).
2. The checker's `--django` mode could not run here (see CHECKER.md). The independent review found that
   `agentcc/migrations/0108_mcp_upstream_client_per_app.py` has no module-level `UPDATE_SAFETY` declaration.
   It expects the `--django` gate to refuse it as a data migration. That comes from OME-30, not from this
   fold. Next step: run `scripts/check_update_safety.py --django --base 5b5eeb77` in the locked backend
   environment. If it refuses, add a reviewed declaration in OME-30's own line.
3. Forwarded-link consent warning (RESOLUTIONS.md, "Not changed here") needs a lead ruling.
4. The deploy suites need Docker path ownership and real cosign discovery that this VM lacks. The 15 NEW ids
   above need the release PR's CI run as confirmation.
