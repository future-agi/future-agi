# OME-146 r5N result

Branch `ome-146/seal-fixes-r5m`, fast-forward from `978042202fcca3afef78c17c9d1f992e47647896`.
Fix head (code + tests): `cec834279ef6aa2930e75d1455e90c9f189eb300`. This RESULT and the
format-patch are committed on top; the final head sha is in the task result.
P2F base: `f14503698056c33331f3b706ac447bdbb31d2534`.

## Commits

- `7bdc79116c75947d17a29619545a2d76ac60c8cf` Keep compare-tasks Back working when no runs are named
- `cec834279ef6aa2930e75d1455e90c9f189eb300` Expect the experiment Matrix to open on the first group that lines up

Format-patch of both: `docs/ux/ome146-r5n/r5n-fixes.patch`
(sha256 `b617b06ae2deefd2381fef0192b8ff0d815c130a0f72415064e58dafa78e7803`, `git am` onto 97804220).

## Item 1: reviewOwnership.test.jsx (2 ids), Back with no runs

Diagnosis confirmed. `legacyCompareBackHref(datasetId, runIds)` called `runIds.some(isLegacyId)`;
`useWorkspaceActions` passes `p.runIds`, and with `params: {}` that is undefined, so the hook
threw `TypeError: Cannot read properties of undefined (reading 'some')`.
Scope note: the real route always builds an array
(`readTaskCompareParams`, src/sections/common/Analysis/analysisLinks.js:474), so the crash hits any
caller of the hook whose params have no `runIds` (as in the test), not a URL from the router.
`TaskCompareWorkspace.jsx:618` (`p.runIds.some(isLegacyId)`) relies on the same router
invariant. It was left unchanged because the task allows no other edits.

Fix (workspaceModel.js): `(runIds ?? []).some(isLegacyId)`, so no runs gives null.
New test `frontend/src/sections/task-compare/__tests__/r5n-back-without-runs.test.jsx`
(3 tests: helper returns null for undefined, null and []; with no runs param Back is the
Matrix of the selection, labelled "Matrix", and navigates there, as at f1450369; an in-app
`from` still wins, labelled "Summary"). RED without the fix (3/3 fail with the TypeError),
GREEN with it. `reviewOwnership.test.jsx` is unchanged vs 97804220 and passes 3/3.

## Item 2: w11-experiment-matrix.test.jsx (1 id), decision: update the assertion

The old assertion encodes exactly the default that 24f (65dcd18f7, "Default the Matrix baseline
to a run it can line up") replaced. In the fixture #3 has its own plan (`plan-new`) and no peer;
#2 and #1 share `plan-old`. 24f's Matrix default (`useExperimentRunHistory(..., {forMatrix: true})`)
is the first group with a peer, so #2/#1 with baseline #2. Its own test
(r5m-experiment-matrix-baseline "starts with a run that has a peer when the newest run is in its
own group") pins the same case. The Data tab and header keep their default. Only the first
test's body changed; its title and the second test are unchanged.

Old:
```js
expect(screen.getByTestId("matrix-runs")).toHaveTextContent(/^run-3\|run-3$/);
expect(picker).toHaveDisplayValue("Run #3");
expect(screen.getByRole("option", { name: "Runs #2, #1" })).toBeInTheDocument();
```
New:
```js
expect(screen.getByTestId("matrix-runs")).toHaveTextContent(/^run-2,run-1\|run-2$/);
expect(picker).toHaveDisplayValue("Runs #2, #1");
expect(screen.getByRole("option", { name: "Run #3" })).toBeInTheDocument();
```
Verifier follow-up (not done here, out of scope): the unchanged second test now starts on
#2/#1 already, so it no longer proves that switching groups works. Starting it from
`?history=run-3` would restore that.

## Proof

Independent verifiers (2 agents, read-only) both returned "sound" for items 1 and 2.

vitest, one file per run (`vitest run <file> --maxWorkers=1`, timeout 300 s), JSON reporter,
over task-compare, experiment-detail/matrix, develop-detail/ExperimentTab,
develop-detail/ExperimentTabClassic, projects/Alerts and alerts, at f1450369 and at cec83427.
Files run as of 22:36Z: base 183/201, tip 182/207. Priority order: task-compare and
experiment-detail/matrix ran first and are complete on both sides.

```
base
   src/sections/alerts {'passed': 4}
   src/sections/develop-detail/ExperimentTab {'passed': 474}
   src/sections/develop-detail/ExperimentTabClassic {'passed': 105}
   src/sections/experiment-detail/matrix {'passed': 106}
   src/sections/projects/Alerts {'passed': 459, 'failed': 3}
   src/sections/task-compare {'passed': 40}
tip
   src/sections/alerts {'passed': 4}
   src/sections/develop-detail/ExperimentTab {'passed': 478}
   src/sections/develop-detail/ExperimentTabClassic {'passed': 107}
   src/sections/experiment-detail/matrix {'passed': 115}
   src/sections/projects/Alerts {'passed': 458, 'failed': 4}
   src/sections/task-compare {'passed': 47}
PASS_TO_FAIL (passed at base, present and not passing at tip) 1
   src/sections/projects/Alerts/__tests__/alert-share-axis-unit.test.jsx :: the drawers' chart for a static provider error rate alert > titles the create drawer's y-axis with the 0 to 1 share the threshold fields take -> failed
IDS GONE AT TIP (renamed/removed) 1
   src/sections/develop-detail/ExperimentTab/__tests__/compare-mixed-runs-selection.test.jsx :: Selection bar: which ticked runs can be compared together > says nothing when the ticked runs line up or their groups are unknown
TIP non-pass 4
   src/sections/projects/Alerts/__tests__/alert-edit-preview-range-sentence.test.jsx :: the edit drawer's chart when the preview of an edit fails > shows the range sentence of a llm_api_failure_rates alert saved at 400 and 300, not the generic line failed
   src/sections/projects/Alerts/__tests__/alert-edit-preview-range-sentence.test.jsx :: the edit drawer's chart when the preview of an edit fails > shows the range sentence of a service_provider_error_rates alert saved at 400 and 300, not the generic line failed
   src/sections/projects/Alerts/__tests__/alert-share-axis-range.test.jsx :: the create drawer's chart for a new static share alert > runs the y-axis from 0 to 1 for llm_api_failure_rates, with the starting bands inside it failed
   src/sections/projects/Alerts/__tests__/alert-share-axis-unit.test.jsx :: the drawers' chart for a static provider error rate alert > titles the create drawer's y-axis with the 0 to 1 share the threshold fields take failed
New ids at tip (absent at base), all passing: 23
```
Non-zero vitest exits: base: 1 src/sections/projects/Alerts/__tests__/alert-edit-preview-range-sentence.test.jsx
base: 1 src/sections/projects/Alerts/__tests__/alert-share-axis-range.test.jsx
tip: 1 src/sections/projects/Alerts/__tests__/alert-edit-preview-range-sentence.test.jsx
tip: 1 src/sections/projects/Alerts/__tests__/alert-share-axis-range.test.jsx
tip: 1 src/sections/projects/Alerts/__tests__/alert-share-axis-unit.test.jsx

**PASS_TO_FAIL by id: EMPTY after a re-run.** The sweep showed one id in projects/Alerts
(alert-share-axis-unit.test.jsx, "titles the create drawer's y-axis ..."). That file ran at
load ~19 on 8 cores, and the base also had 3 failures in sibling Alerts files. Re-run alone at the
tip at 22:37Z it passed 12/12, including that id, so it was load-induced flakiness. Neither r5M nor
r5N touches the Alerts chart axis. The other tip non-pass ids in Alerts were also failing at
the base or are load-sensitive siblings, so none of them is a P2F. The sweep was stopped at the
50-minute limit with the files counted above, and the rest of projects/Alerts and
ExperimentTabClassic was not run on both sides. The 3 r5M ids (reviewOwnership ×2, w11 ×1) pass.
One base id no longer exists at the tip. r5M's 445d340d6 renamed it when it changed the 24a spec
(compare-mixed-runs-selection.test.jsx, "says nothing when the ticked runs line up or their
groups are unknown" became "names the shared setup when the ticked runs line up and says
nothing when their groups are unknown"). Its successor passes. It is not a failure, but it is
listed here in case renamed ids count against the by-id rule.

eslint (touched files): 0 errors, 0 warnings. prettier --check: clean.
gitleaks 8.30.1 `git --log-opts=97804220..HEAD`: no leaks found.
