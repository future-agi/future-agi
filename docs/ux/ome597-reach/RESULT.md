# OME-597 reach: result

- **Branch:** `ome-597/reach`, from `4233b06153c9d33dd0a24475e8b5ff4bdd5df23b` (BASE). Fast-forward only, pushed after every commit.
- **Code and docs head:** `b0ca7df0e306cb957f74b26ca8d5fdcd58b4ebc6`. This file is the commit after it.
- **Format-patch:** `git format-patch 4233b06153c9d33dd0a24475e8b5ff4bdd5df23b..origin/ome-597/reach`

**Verdict:** partly reachable. The Your code card is no longer hidden or greyed, and every blocked state names its missing piece. The full run → result walk was NOT shown on Standalone: the published Standalone API has no `experiment-runs` route, and the source-built stack did not finish in time. **NEEDS-OWNER-PUBLISH:** no package contains `futureagi-py`.

## FINDINGS (details in FINDINGS.md)

- **Gate.** The card is held unless `sdkCommandsAvailable()`. That needs `SDK_RUN_COMMANDS_PUBLISHED` (a build constant, false) or a valid `VITE_SDK_PRERELEASE_INSTALL` (runtime `/config.js`, `https://….whl#sha256=<64 hex>`). The published Standalone v1.59.1 image doesn't pass that key through, and nothing in the app's UI sets it.
- **Runner command source.** None. PyPI `futureagi` 0.8.0 and 0.8.1 (the latest, 2026-11-28) ship no `futureagi-py` script and no `experiments` extra, and this repo doesn't build one.

## What changed

| Commit                 | Change                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `a2e0b86b`             | RED: `yourCodeReach.test.jsx`, 7 of 8 failing at BASE. The 8th, the prerelease regression check, passes at BASE as it should.                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `1ee9fbc5`             | Your code is offered while the CLI is unavailable: by click, number key, search Enter and `src=code`. It opens `YourCodeRunnerPanel`, which shows the missing-piece line, the docs and admin links, the install line, the keys, `run_and_upload.py` (Copy and Download) and `python run_and_upload.py --agent agent.py:target`. Upload results and a waiting run's Run command now say `SDK_UPLOAD_NEEDS_CLI_LINE` and link the docs. The "Ask your administrator" and "isn't available on this deployment yet" lines are gone. A valid release-candidate wheel still opens the old SDK panel. |
| `22b26e5a`, `2656682b` | The script is regenerated only when its inputs change. Two launch tests are updated to the offered card.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `cbd079c2`, `5f83241c` | RED then fix: the card reads Python only in runner mode. A new experiment's panel says how to list the run.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `596af879`             | Walk screenshots and STEPS.md.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `94a47de4`             | `docs/experiments/your-code.md` (new; `## For administrators`) and an INSTALLATION.md section, Contents entry and cross-links.                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `5b2e1ee0`             | The missing-piece line said only `requests` was needed, but the script also imports `fi_instrumentation`. It now points to the install line (`pip install futureagi fi-instrumentation-otel requests`).                                                                                                                                                                                                                                                                                                                                                                                        |
| `b0ca7df0`             | FINDINGS.md                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

**What an admin now does.** Nothing has to be switched on for the runner. Users pick New experiment > Your code, install the packages from the install line, set `FI_API_KEY`, `FI_SECRET_KEY` and `FI_BASE_URL`, and run the command. The API has to be a build that has `POST /model-hub/experiment-runs/`: this branch, or `./bin/install --from-source` of it. The published v1.59.1 doesn't have it. The `futureagi-py` path stays closed until a release contains it. `docs/experiments/your-code.md#for-administrators` documents the key `VITE_SDK_PRERELEASE_INSTALL` for a trusted release-candidate wheel. No compose, env or values file was edited.

## Standalone walk (STEPS.md, 1440 light and 390 light)

| Step                   | Result                                                                                                                                                                                                                                                             |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 01 open New experiment | PASS                                                                                                                                                                                                                                                               |
| 02 pick Your code      | PASS: offered, not greyed                                                                                                                                                                                                                                          |
| 03 copy runner         | PASS: panel, Copy and Download; the downloaded file has `DATASET_ID` set                                                                                                                                                                                           |
| 04 run                 | **BLOCKED** on three things. (1) The walk installed only `requests`, so `ModuleNotFoundError: fi_instrumentation`; the copy is fixed in `5b2e1ee0`. (2) No runner keys were provisioned. (3) The published API returns 404 for `POST /model-hub/experiment-runs/`. |
| 05 result arrives      | **BLOCKED**: nothing was uploaded.                                                                                                                                                                                                                                 |
| 06 Upload results gate | PASS: the exact line, with the docs link                                                                                                                                                                                                                           |
| 07 docs link           | PARTIAL: the page and anchor are in the branch; the `…/blob/main/…` URL returns 404 until this is merged to main.                                                                                                                                                  |

The walk used the published Standalone v1.59.1 API with this branch's frontend (Vite) at `5f83241c`.

## Proof

- **RunSources plus Experiment sdk/waiting/newExperimentButton vitest, one file per run.** Environment: docker `node:22.18.0`, Python 3.11.2, requests 2.28.1, `--network none`.
  - **BASE:** 89 files, 1495 tests, 1493 passed, 0 failed, 2 skipped (the `FI_REPO_SCANS` opt-ins), 0 load errors. Per file: `/srv/fleet/work/ome597reach-shared/base-vitest.tsv`. `runnerUploadTs.execution` passes 88/88 but logs a Vitest worker-RPC timeout at both arms.
  - **TIP:** run started 19:36Z at `94a47de4`, one file per run, same environment. Result: 90 files, 1505 tests, 1503 passed, 0 failed, 2 skipped, 0 load errors.
    - Every BASE file has the same total/passed/failed as at BASE. The one new file is `yourCodeReach.test.jsx` (BASE: absent; TIP: 10/10/0).
    - No file has 0 tests and no count drifts below BASE.
    - `5b2e1ee0` changed one copy line in the middle of the run; `yourCodeReach` re-ran at `5b2e1ee0` and passed 10/10.
    - Per file: `/srv/fleet/work/ome597reach-shared/tip-vitest/results.tsv`.
  - **P2F: EMPTY.** No test fails at TIP.
  - **Tests changed on purpose.** The tests that pinned the old greyed card, the generic line or the old way counts were updated to the new exact lines. The files are listed in the UI commit `1ee9fbc5`.
- **eslint:** 0 errors, 3 warnings, all on lines this branch didn't add, in files it touched: `CatalogTile.jsx:28,47` `react-refresh/only-export-components`, and `WaitingForResultsPanel.jsx:108` unused `onOpen`.
- **prettier:** clean on all changed frontend files.
- **Banned test-title words:** 0.
- **gitleaks** over `4233b061..94a47de4` (8 commits): no leaks found.
- **Model_hub pytest:** not run, because no backend file changed.

## Known limits (next steps)

1. **Published Standalone can't run it.** v1.59.1 has neither the card nor the external-run routes. Next: re-walk on `./bin/install --from-source` of this branch with real keys and the full install line, then replace shots 04 and 05.
2. **Edit passes an empty experiment id** (review MAJOR). `ConfigureStepLLM.jsx:500-519` passes only `reserved.experimentId`. On Edit it should pass `ctx.experimentId` (`RunExperiment.jsx:1428-1434`), so the run is recorded in the saved experiment. A new draft gives a dataset-level run, which the panel says.
3. **Deep links and keys** (review MINOR). `source=code` isn't recognised, Back leaves `src=code` in the URL, and number keys still pick other cards while the panel is open (`SourcePicker.jsx`, `sourceModel.js`).
4. **TypeScript search** (review MINOR). A search for `typescript` offers the Python-only runner. Only add the alias when `sdkCommandsAvailable()` (`catalog.js:710`).
5. **Waiting drawer wording** (review MINOR). In fallback mode the waiting drawer still says rows land in this run (`waitingModel.js:165-168`).
6. **NEEDS-OWNER-PUBLISH:** a `futureagi` release that contains `futureagi-py`.

## Docs self-score (rubric DOCS-GRADE-RUBRIC-1128)

| Axis        | Score | Why                                                                                                          |
| ----------- | ----- | ------------------------------------------------------------------------------------------------------------ |
| clarity     | 4     | Every blocked line is quoted, with its next step and the admin key format                                    |
| accuracy    | 3     | The docs match the code, but the Standalone run is unverified live and the Edit path loses the experiment id |
| findability | 3     | Linked from INSTALLATION.md Contents and from the panel; the GitHub `main` link 404s until merged            |

The overall self-score is 3, below SHIP.
