# FA polish 1 proof (task #19910)

Base: `fa/final35-o36` ad07e3ec9ba8847d1d753b2832a0155dec7adc43. Branch: `fa/polish1`.
Every commit is by nik13 <oss@futureagi.com> as author and committer. Each was pushed right after it was made, and nothing was force-pushed.

## Commits

| #   | Commit                                   | Item                  | What changed                                                                                                                                                                                                             |
| --- | ---------------------------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | 3cff6df065cfe9b1d56974daa005a6a9a3072f7e | OME-36 R2-FOCUS-KBD   | RED test `GuideRemovedFocus.test.jsx` and the fix: a layout effect in `GuardedRecoveryPanel` (`list/ListRecoveryOff.jsx`) moves focus from the heading to Check again when a newer answer removes the opened setup guide |
| 2   | 8a08ab65c1033850a9b1c43a400e31d75eeec920 | Python format         | "Format the sandbox policy tests": `ruff format` (0.17.3) on `futureagi/model_hub/tests/test_code_eval_sandbox_policy.py` only, 3 hunks                                                                                  |
| 3   | 78db7fdaebf609a3b7ec215a553c63ca7e8226e2 | OME-36 verifier fix 1 | When the guide comes back before the viewer returns from its tab, the window-focus return still lands on the guide (the redirect no longer clears the guide-open state). RED first                                       |
| 4   | f35d6050598e0b05667194fceafb9c23c37c6f31 | OME-36 verifier fix 2 | The redirect runs only when the focused guide itself was removed. A heading the viewer focused is not moved by a later answer. RED first                                                                                 |
| 5   | 012d46d6d11637a50b793d7206855cf4849f97af | OME-36 verifier fix 3 | A removed control is forgotten once its answer is handled. The heading the viewer chose stays put even when the guide was removed while focus was outside the panel. RED first                                           |

The brief asked for one commit for item 1. Commits 3 to 5 are fix-forward commits for defects that the independent adversarial verifiers found in commit 1 (see Verification). Nothing was squashed, because the branch is never force-pushed. The 6px Copied gap is unchanged.

### RED, then GREEN, for item 1

- At ad07e3ec's `ListRecoveryOff.jsx`, `GuideRemovedFocus.test.jsx` failed with `expected <h2> to be <button>`. Focus landed on the heading, which is the browser cell's failure. At 3cff6df0 the test passed (3/3).
- Verifier case (a), the guide coming back: failed at 3cff6df0 (focus stayed on Check again) and passed at 78db7fda (4/4).
- Verifier case (b), the viewer's own heading: failed at 78db7fda (focus moved to Check again) and passed at f35d6050 (5/5).
- Verifier case (b'), focus outside the panel when the guide was removed: failed at f35d6050 and passed at 012d46d6 (6/6).
- Test titles contain none of the excluded words.

## Hook checks, by name, on the changed files

The fleet git config points `core.hooksPath` at the fleet guard, so the repo's husky pre-commit does not run on commit. Each lint-staged hook script was therefore run by name on the staged files before each commit. Node deps were installed from the lockfiles (`yarn install --frozen-lockfile`, root with `--ignore-scripts` so that `husky` does not rewrite `core.hooksPath`). Full output: `hooks.txt`.

| Script                                                              | Files                                                                    | Result                                                                                                                |
| ------------------------------------------------------------------- | ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| `scripts/check-staged-safety.mjs`                                   | `ListRecoveryOff.jsx`, `GuideRemovedFocus.test.jsx` (commits 1, 3, 4, 5) | exit 0 each time                                                                                                      |
| `scripts/lint-staged-frontend.mjs` (eslint --fix, prettier --write) | same                                                                     | exit 0. In the first run prettier rewrapped the new test, which was re-staged; every later run reported `(unchanged)` |
| `scripts/check-staged-safety.mjs`                                   | `test_code_eval_sandbox_policy.py` (commit 2)                            | exit 0                                                                                                                |
| `scripts/lint-staged-python.sh` (ruff 0.17.3 check + format)        | `test_code_eval_sandbox_policy.py`                                       | exit 0: "All checks passed!" and "1 file left unchanged"                                                              |

Ruff on the Python file: at ad07e3ec, `ruff format --check` reported 3 hunks. At the tip, `ruff format --check` passes and `ruff check` passes. A verifier compared the Python AST of the base and tip files and found them identical, with all string values and the 23 parametrize ids unchanged.

## vitest: one file per run, `frontend/src/sections/omega/sandboxes/__tests__/*.test.js*`

Node v22.18.0, Yarn 1.22.22 (frozen lockfile). Each file ran as `npx vitest run <file> --reporter=json`, 6 files in parallel. The base arm is a detached worktree at ad07e3ec that uses the same `node_modules`. Per-file counts: `vitest-base-ad07e3ec.tsv`, `vitest-tip-012d46d6.tsv`.

| Arm      | Files | Total | Passed | Failed | Skipped |
| -------- | ----: | ----: | -----: | -----: | ------: |
| ad07e3ec |    72 |  1259 |   1257 |      1 |       1 |
| 012d46d6 |    73 |  1265 |   1263 |      1 |       1 |

- **NEW failures: EMPTY.** Every file present at both arms has identical counts. The one new file, `GuideRemovedFocus.test.jsx`, is 6/6 at the tip. No file has 0 tests or a load error, and no count drifts below base.
- The failure at both arms is `SandboxesOffRound7.test.jsx` › R7-PRIMARY-HOVER (dark): `expected 'rgb(120, 87, 252)' to be 'rgb(239, 239, 241)'`. A solo rerun at ad07e3ec fails the same way, so it predates this branch.

## pytest: `futureagi/model_hub/tests/test_code_eval_sandbox_policy.py`

Services from `futureagi/bin/test up`. Each arm ran `.venv/bin/python -m pytest --reuse-db --import-mode=importlib -p no:cacheprovider -rA <file>` with the `bin/test` environment, from that arm's own `futureagi/` directory. The base arm is the ad07e3ec worktree using the same venv. The arms ran one after the other.

| Arm                                                          | Total | Passed | Failed | Errors | Skipped |
| ------------------------------------------------------------ | ----: | -----: | -----: | -----: | ------: |
| ad07e3ec                                                     |    34 |     34 |      0 |      0 |       0 |
| 8a08ab65 (format commit; later commits change only frontend) |    34 |     34 |      0 |      0 |       0 |

**NEW failures: EMPTY.** The count is unchanged (34/34). Test ids: `pytest-base.txt`, `pytest-tip.txt`.

## Verification (independent adversarial verifiers)

- Item 2: KEEP. The change is 3 hunks in one file. Ruff fails at base and passes at the tip, `ruff check` passes, and the AST is identical.
- Item 1, round 1 at 3cff6df0: REJECT. Clearing the guide-open state lost the return to a guide that came back. Fixed in 78db7fda.
- Item 1, round 2 at 78db7fda: REJECT. The stale state moved a heading the viewer had focused. Fixed in f35d6050.
- Item 1, round 3 at f35d6050: REJECT. A stale reference survived a removal that happened while focus was outside the panel. Fixed in 012d46d6.
- Item 1, round 4 at 012d46d6: REJECT, for behaviour that was **already present at ad07e3ec** and is listed below as a known limit. The answer-time redirect is not involved.

### KNOWN LIMIT: a later window return after the viewer moved on

At ad07e3ec, `GuardedRecoveryPanel` marks the guide as open when the viewer opens it. It clears that mark only on the next `window` focus event. If the page never loses focus (for example, the guide opens in a background tab) and the viewer keeps working in the panel, the next window return still runs the guide-return focus ("the guide, else Check again"). That return can take focus from a control the viewer chose afterwards, such as the request preview toggle. This branch keeps the mark on purpose, because verifier round 1 needs the return to land on a guide that came back. It does not change the window-focus handler.
Next step: in `GuardedRecoveryPanel`'s `onFocus`, clear `guideOpen` when the viewer focuses any panel control other than the guide. Exclude the redirect's own `check.focus()` (set a one-shot ref around it). Write the RED vitest first: open the guide, focus the preview toggle, dispatch window blur then focus, and expect the toggle to keep focus. Then re-run `node run-sandboxes-browser.mjs --gate 2A`.

The browser gate (`run-sandboxes-browser.mjs --gate 2A`) was not re-run in this task. The vitest cases reproduce the headless-Chromium condition: no window blur and no window focus event.

## gitleaks (config-free)

gitleaks v8.30.1 (docker `zricethezav/gitleaks`) ran over `ad07e3ec..<tip>` with the default rules. It scanned a `--no-checkout` clone, so the repo's `.gitleaks.toml` and `.gitleaksignore` were not loaded. Result over `ad07e3ec..012d46d6` (the 5 code commits): **no leaks found**. The scan of the range that includes this proof commit is reported in the task RESULT.
