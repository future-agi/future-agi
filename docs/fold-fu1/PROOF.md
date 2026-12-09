# Observe follow-ups fold onto F14: proof

Arms: F14 `db165014f7464347ec6a3a3b9bcb8d9893bd4fa1` and the tip `3e97ced742bd3b905969c0b937f05b2d4a11ac85`. The first 3 tip files ran at `7de71fdc`, which differs from the tip only by one line of whitespace in `eval-movement.js`.

Vitest 3.2.3 on Node 22.18.0, with dependencies from `yarn install --frozen-lockfile`. One file per run (`--maxWorkers=1`, JSON reporter), at most 2 runs at a time, resume-safe. The folder set is the fix round's (hooks, experiment-detail/results, api/develop, projects/**tests**, projects/LLMTracing and the 4 `CallLogsGrid*` tests), plus develop-detail/ExperimentTab and projects/Alerts, plus the 2 conflicted MCP test files. Every run exited 0. No file had 0 tests or a load or collect error at either arm.

| Suite                                        | F14 files / total / passed / failed | Tip files / total / passed / failed |
| -------------------------------------------- | ----------------------------------- | ----------------------------------- |
| `src/hooks/`                                 | 13 / 163 / 163 / 0                  | 14 / 170 / 170 / 0                  |
| `src/sections/experiment-detail/results/`    | 99 / 760 / 760 / 0                  | 103 / 790 / 790 / 0                 |
| `src/api/develop/`                           | 35 / 329 / 329 / 0                  | 35 / 329 / 329 / 0                  |
| `src/sections/projects/__tests__/`           | 26 / 256 / 256 / 0                  | 26 / 258 / 258 / 0                  |
| `src/sections/projects/LLMTracing/`          | 169 / 2206 / 2206 / 0               | 171 / 2222 / 2222 / 0               |
| `src/sections/agents/CallLogs/`              | 4 / 37 / 37 / 0                     | 4 / 37 / 37 / 0                     |
| `src/sections/develop-detail/ExperimentTab/` | 79 / 479 / 479 / 0                  | 79 / 479 / 479 / 0                  |
| `src/sections/projects/Alerts/`              | 87 / 614 / 614 / 0                  | 87 / 614 / 614 / 0                  |
| `src/sections/gateway/mcp/`                  | 2 / 33 / 33 / 0                     | 2 / 33 / 33 / 0                     |
| `ALL`                                        | 514 / 4877 / 4877 / 0               | 521 / 4932 / 4932 / 0               |

No suite's count fell below F14's. Comparison by test id (file + full name):

```
P2F []
NEW-ID FAILURES []
REMOVED IDS 0
ADDED IDS 55
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane refits when the header above the pane grows by 40 px
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane refits when the notice above the pane grows by 48 px
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane refits when a newly inserted sibling above the pane grows
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane refits after text moves the grid without resizing observed elements
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane does not schedule a fit for text changes after the pane
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane coalesces layout mutations and drops a queued refit on unmount
  + src/hooks/__tests__/use-fit-height-above-pane.test.jsx > fitting a grid inside an Observe scroll pane keeps the parent-resize behavior without opting in
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'a known pin' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'no pin field' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'a summary failure' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'a stale catalog with a changed pin' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'a failed catalog' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > reads each comparison once after 'an experiment detail read before the …' settles
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > waits for the stale catalog refresh on focus
  + src/sections/experiment-detail/results/__tests__/eval-movement-cold-load.test.jsx > waits for the stale catalog refresh on reconnect
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > names the new pinned run inline with Retry when its read fails
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > retries only the failed read, one request per click, and shows its results
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > tags the newly pinned run as Baseline as soon as the pin is saved
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > keeps the stale-pin reads at two requests, one error and no error toast
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > words the cause of a failed read plainly for a missing run
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > words the cause of a failed read plainly for no permission
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > words the cause of a failed read plainly for a dropped connection
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > words the cause of a failed read plainly for a server failure
  + src/sections/experiment-detail/results/__tests__/eval-movement-pin-failure.test.jsx > words the cause of a failed read plainly for a refusal in the server's words
  + src/sections/experiment-detail/results/__tests__/eval-movement-pinned-compared.test.jsx > does not compare the pinned run with itself when the view first opens
  + src/sections/experiment-detail/results/__tests__/eval-movement-pinned-compared.test.jsx > does not compare the pinned run with itself after the pin changes
  + src/sections/experiment-detail/results/__tests__/eval-movement-pinned-compared.test.jsx > does not reread the newly pinned run on focus right after the pin succeeds
  + src/sections/experiment-detail/results/__tests__/eval-movement-pinned-compared.test.jsx > does not reread the newly pinned run on focus after the catalog refresh starts
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > handles missing-pin replies from two runs as one inline hint and no error toasts
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > does not read movement for known empty pin null
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > does not read movement for known empty pin ""
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > offers an enabled pin action from the Results Data page with no pinned run
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > keeps the inline failure without an error toast for HTTP 409: Run cannot be compared with the current baseline
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > keeps the inline failure without an error toast for HTTP 500: No baseline run is pinned
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > replaces the missing-pin hint with a genuine refetch error
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > waits for a catalog read already in flight and skips movement if it finds no pin
  + src/sections/experiment-detail/results/__tests__/ome965-eval-movement.test.jsx > reads movement once the catalog has a pinned run
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant keeps Next visible mid-scroll and at the end of tall Traces at 1440x900
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant keeps Next visible mid-scroll and at the end of tall Traces at 390x844
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant keeps Next reachable when a 360px Sessions list scrolls sideways
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant clears the full Next target at the last trace row on a 768×1024 tablet
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant leaves only normal padding on a 50vh embedded grid above the assistant
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant leaves only normal padding on a 78vh embedded grid above the assistant
  + src/sections/projects/LLMTracing/__tests__/ome953-pager-footprint.test.jsx > list pagination beside the floating assistant refits the production Trace grid when the lazy graph grows after three seconds
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager clears Next after text above the pager grows without resizing it
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager clears Next when an earlier ancestor sibling resizes silently
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager clears Next when a late sibling's margin moves the pager
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager ignores text edits after the pager but still measures edits before it
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager updates clearance when the launcher mounts or unmounts after the pager
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager ignores text and child updates inside hidden content before the pager
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager rescans the sibling chain only when an earlier element changes
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager refreshes earlier sibling watches when React moves the keyed pager
  + src/sections/projects/LLMTracing/__tests__/pager-clearance-content-change.test.jsx > assistant clearance after content moves the pager batches text updates and ignores unrelated style mutations
  + src/sections/projects/__tests__/ObservePage.pagerWidth.test.jsx > Observe list pager width wraps a narrow embed without forcing a full line on a wide viewport
  + src/sections/projects/__tests__/ObservePage.pagerWidth.test.jsx > Observe list pager width clears a touch hint from Back
```

- PASS_TO_FAIL: EMPTY. NEW failures: none. No F14 test id is missing at the tip.
- The 55 added ids come from the follow-ups' new test files (use-fit-height-above-pane, eval-movement-cold-load, eval-movement-pinned-compared, ome965-eval-movement, ome953-pager-footprint, pager-clearance-content-change), the S6 `eval-movement-pin-failure` and `eval-movement-cold-load` cases, and 2 new `ObservePage.pagerWidth` cases (see RESOLUTIONS.md).

## Static checks

- eslint on the 17 JS/JSX files added or changed from db165014 to the tip: 0 errors. The 2 warnings are in `SpanGrid.jsx` and `TraceGrid.jsx`; the same 2 appear at F14.
- prettier --check: clean. S6 patch 0002 left `eval-movement.js` unformatted; commit 3e97ced7 fixes this.
- Banned words (charge|billing|credit|money|cost|double|paid) in added test titles: 0.
- gitleaks 8.30.1 (release checksum checked), run with no repo config (empty target dir, `--ignore-gitleaks-allow`), `--log-opts=db165014..3e97ced7`: 7 commits scanned, no leaks found.
- Commits db165014..tip: author and committer nik13 <oss@futureagi.com> on all 7, no trailers, no merges, never forced.

## Known limits

- `e98450b2`, `a981c771` and `16b8538e` are not on this origin. The follow-ups side was read from the fold commit and its result notes.
- The alerts verifier was stopped for time before it returned a verdict. Both alert files are byte-identical to F14.
- The four S6 patches were pushed together after `git am`, not one push per commit.
- No browser run was made in this fold; the proof is vitest, static checks and gitleaks.
