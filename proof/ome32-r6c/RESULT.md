# OME-32 r6c (fi-sec ruling on #18303): G1 skips under -race and runs serially; result

**Status: STOPPED at the 10-run proof.** One of the 10 consecutive default-suite runs went above the limit: run 8, shape leftward, 16 MB / 4 MB = **5.93** (limit 5).

The task says: if any run is > 5, stop and report, and send it back to fi-sec as a cost-path question. It is never a limit change. So:
- the 10 runs had been started as one preset batch, so runs 9 and 10 still ran after run 8's breach and are reported; the STOP took effect when the batch ended;
- the limit is still 5, and nothing was rerun to get a clean set;
- the `-race` suite proof and its PASS_TO_FAIL comparison against 9df5b3c4 were **not run**.

This report gives case ids and LEAK/OK only. No credential-shaped value appears in it.

## Branch, head, commits

Branch `ome-32/fold-899`, fast-forwarded from 9df5b3c4837601dea4aa95d8a0309786d8e8ad76.

**Code head: 6ecb91669ae0ee89ed745330b7a2b327fbde60cb.**
- This is the test commit. The commit that adds this RESULT and `proof/ome32-r6c/` sits on top of it. The task result gives the final head.
- Author and committer are nik13 <oss@futureagi.com>. There are no trailers and no merges, and nothing was force-pushed.
- The commit was pushed as soon as it was made.

| Commit | Kind | What |
|---|---|---|
| 6ecb9166 | test | Skip the echo redaction time-ratio test (G1) under the race detector, with a stated reason; it still runs serially in the default suite |

Files (+26 −4). No non-test Go file changed:
- `agentcc-gateway/internal/models/race_enabled_test.go` (new): `//go:build race`, `const raceEnabled = true`.
- `agentcc-gateway/internal/models/race_disabled_test.go` (new): `//go:build !race`, `const raceEnabled = false`.
- `agentcc-gateway/internal/models/redact_echo_cost_test.go`: the skip and the updated comment.

**Format-patch sha256**, 9df5b3c4..6ecb9166: f3e8d837e658f59739d7f9839a59824734d93a185f3968d7e3f1a87429da5e0d (3751 bytes).

## The change

1. **Skip under -race.** In `TestRedactSecretEchoesTimeIsLinearInTheInput`, right after the unchanged `-short` guard, comes `if raceEnabled { t.Skip("wall-clock ratio is not meaningful under the race detector; functional tests still run") }`.
   - With `-short -race` together, the `-short` reason is the one printed.
   - This is the race / norace build-tag const pattern the repo already uses in `internal/plugins/credits/race_{enabled,disabled}_test.go`.
   - Both new files are `_test.go`, so they build only into test binaries.
2. **Serial in the default suite.**
   - The test does not call `t.Parallel()`, and no test in `internal/models` or `internal/privacy` calls it (grep count 0). The repo has no serial-gate helper, so none is used.
   - A top-level test that does not call `t.Parallel()` runs alone. The testing package releases parallel top-level tests only after all sequential ones have finished.
   - The test comment now states this. It also drops the old sentence that said the test is not skipped under -race.
3. **Unchanged:**
   - the limit, `maxEchoTimeRatio16To4 = 5`;
   - the best of 3 per size, timed in turn;
   - the warm-up 4 MB run per shape;
   - the GC before each timed run;
   - the shapes;
   - the `-short` skip;
   - the marker (LEAK/OK) check.
4. **What still runs under -race.** G1 is the only test newly skipped because of `-race`. `raceEnabled` is used nowhere else in `internal/models`, and `internal/privacy` does not use it at all.
   - The existing opt-in `TestRedactSecretEchoesTimeBudget` still skips in every mode unless `REDACT_ECHO_TIME_BUDGET=1` is set.
   - The `-race` suite run that would show this was not taken, because of the STOP.

Targeted check before the commit, on a working tree identical to 6ecb9166's content (not the full proof):
- `go test -race -run TestRedactSecretEchoesTimeIsLinearInTheInput -v ./internal/models/` printed the skip line above and `--- SKIP`.
- `-short` printed the `-short` skip.

## 10 consecutive default-suite runs at 6ecb9166

**Command.** `go test -count=1 -json ./internal/models/...`, 10 times in a row at 6ecb9166 (`raw/tenrun-meta.txt`). `-json` was added only to capture G1's log, and is archived unstripped as `raw/tenrun-*.json.gz`.

**Conditions.**
- The VM was an 8 vCPU AMD EPYC 7B13.
- This agent started no other build or test during the 10 runs, and the runs were strictly sequential.
- A process list taken just before the batch showed only this agent's session and system services. Host-wide load during the batch was not recorded.
- Each run took 20.1 to 20.8 s of wall time.

**Results.**
- Runs 1 to 7, 9 and 10 exit 0.
- **Run 8 exits 1:** `TestRedactSecretEchoesTimeIsLinearInTheInput` FAIL, leftward 5.93.
- No other test failed in any run.

G1's 16 MB / 4 MB ratio per run (best of 3 at each size). The table is `raw/tenrun-table.txt`, recomputed from the archives:

| Shape | R1 | R2 | R3 | R4 | R5 | R6 | R7 | R8 | R9 | R10 | Worst | Median |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| chain | 4.11 | 4.05 | 4.06 | 4.09 | 4.09 | 4.13 | 4.10 | 4.06 | 4.10 | 4.13 | 4.13 | 4.09 |
| prefixes | 4.01 | 4.00 | 3.99 | 4.01 | 4.00 | 4.01 | 4.02 | 4.03 | 4.01 | 4.01 | 4.03 | 4.01 |
| leftward | 3.96 | 3.98 | 3.98 | 3.97 | 3.98 | 3.99 | 3.95 | **5.93** | 4.00 | 4.02 | **5.93** | 3.98 |
| periodic | 4.03 | 4.07 | 4.09 | 4.10 | 4.13 | 4.05 | 4.06 | 4.02 | 4.06 | 4.05 | 4.13 | 4.06 |
| fan-left | 4.08 | 4.08 | 4.06 | 4.08 | 4.07 | 4.07 | 4.01 | 4.06 | 4.09 | 4.08 | 4.09 | 4.08 |
| fan-right | 4.09 | 4.08 | 4.07 | 4.07 | 4.05 | 4.07 | 4.01 | 4.06 | 4.08 | 4.06 | 4.09 | 4.07 |
| fan (both, 20 values) | 4.09 | 4.08 | 4.07 | 4.08 | 4.07 | 4.07 | 4.01 | 4.06 | 4.09 | 4.08 | 4.09 | 4.07 |

**All ≤ 5: NO.** The worst value is 5.93 (leftward, run 8). The other 59 shape-runs are between 3.95 and 4.13.

Absolute best-of-3 times over the 10 runs, median (min–max):

| Shape | 4 MB ms | 16 MB ms |
|---|--:|--:|
| chain | 44.8 (44.8–46.3) | 184.1 (183.0–187.9) |
| prefixes | 87.2 (87.0–87.6) | 349.8 (348.2–352.2) |
| leftward | 62.7 (62.1–65.8) | 249.6 (248.0–388.4) |
| periodic | 127.2 (126.5–128.4) | 516.0 (513.9–522.5) |
| fan-left | 427.8 (426.8–434.4) | 1742.5 (1738.5–1746.5) |
| fan-right | 428.6 (426.7–435.4) | 1745.3 (1732.0–1752.1) |

### Run 8, leftward (facts only)

From the run's own `-json` log:
- leftward 4 MB took 65.4 ms, and 16 MB took **388.4 ms**. Its 16 MB time in the other 9 runs was 248.0 to 261.8 ms (median 249.4).
- The best of 3 is the minimum, so **all three** timed 16 MB runs took at least 388 ms. This was not one slow run.
- Measured from the event timestamps, the leftward step lasted about 1.55 s in run 8 against about 1.0 s in runs 7 and 9.
- The steps just before and after it were normal: chain 4.06, prefixes 4.03, periodic 4.02, fan 4.06.
- Nothing in the logs explains the slowdown. No cause was measured, and none is claimed. This is the question for fi-sec, as a cost-path question:
  - Is the leftward 16 MB path sensitive to something (heap layout or page faults on a 16 MB input, for example) that can hold for a whole best-of-3 window?
  - r6b saw the same kind of excursion on F9's leftward (8.47 and 10.56 at a few ms).
- The limit was not touched. No run was repeated or dropped.

## Other proof

- **`go vet ./internal/models/... ./internal/privacy/...`** at 6ecb9166: exit 0 (`raw/vet.txt`).
- **`go test -race -count=1 ./internal/models/... ./internal/privacy/...`** and the PASS_TO_FAIL comparison against 9df5b3c4: **not run, because of the STOP.**
- **gitleaks 8.30.1** (`raw/gitleaks.txt`), over 9df5b3c4..6ecb9166:
  - 0 findings with the repo `.gitleaks.toml` (exit 0);
  - 0 findings with the built-in defaults, scanning the format-patch on stdin from outside the repo (exit 0);
  - a positive control fires with the defaults (exit 1, 1 finding; random synthetic value, redacted, never written to disk).
  - The task result reports the final range, including this commit.
- **Toolchain** (`raw/toolchain.txt`):
  - go1.26.10 linux/amd64. The release tarball's sha256 matches go.dev/dl.
  - CC is a wrapper (`--sysroot`) around Ubuntu 24.04 gcc-13 13.3.0 .debs from the VM's apt mirror, unpacked without root, as in r6/r6b.
  - Before the STOP, `-race` builds and runs with it.

## For fi-sec

- The change is in, as specified: skipped under `-race` with the stated reason, serial, limit 5.
- One default-suite run in ten exceeded 5: leftward 5.93, at 16 MB 388 ms against 248–262 ms in the other nine runs.
- Per the ruling, this goes back to fi-sec as a cost-path question. The limit was not changed.

## Verifier round

One review workflow ran on gpt-6.2-sol: 3 read-only lanes, each finding checked by an adversarial verifier, 9 agents in all. No `go` command or timing run happened during the review.
- **Change conformance:** no findings. Upheld:
  - the build tags and const;
  - the exact skip string;
  - limit, best of 3, warm-up and GC unchanged;
  - no `t.Parallel` in models or privacy;
  - `raceEnabled` used only by G1;
  - the scheduling comment accurate for top-level tests in one binary;
  - only `_test.go` files changed.
- **RESULT number audit:** every ratio, median, range and run-8 figure, the exit codes, the diffstat and the format-patch sha256 and size were recomputed from `raw/` and match.
- **Hygiene / STOP:**
  - author and committer are correct, with no trailers, and the commit fast-forwards from 9df5b3c4;
  - no credential-shaped value appears in the proof;
  - the limit is untouched.
- **Six findings, all confirmed and all wording in this file, now fixed:**
  - what the STOP covers;
  - the claim about other load on the VM;
  - the order of the `-short` and race guards;
  - "only G1 skipped", narrowed to the race-specific skip;
  - the proof commit described before it existed (resolved by committing this file).
