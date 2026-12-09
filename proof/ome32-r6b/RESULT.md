**No shape is above 3 s at 16 MB on this VM (G2 runs, no -race), at F9, R5 or the tip.**
- Slowest overall: R5 chain, 2.04 s (median and worst).
- Slowest at the tip: fan-left at 1.76 s median, and fan-right at 1.90 s worst run.
- Under `-race`, which is not a G2 figure, four tip shapes do exceed 3 s; see G1.

# OME-32 r6b (fi-sec G1/G2: the linear claim as a default-suite test): result

**Status: DONE.**
- G1: `TestRedactSecretEchoesTimeIsLinearInTheInput` is in the default suite. It passed 5 times in a row at the tip on this VM, with the highest 16 MB / 4 MB ratio at 4.45 (limit 5).
- G2: the table below gives each shape's absolute time at 16 MB at F9, R5 and the tip.
- No product Go file changed. P2F against 0c06e30f is empty, both plain and `-race`.

This report gives case ids and LEAK/OK only. No credential-shaped value appears in it.

## Branch, head, commits

Branch `ome-32/redact-fixfwd-r4`, fast-forwarded from 0c06e30f5c9d137894113b746f639cd3505bad0f (r6 proof; code tip 1ec23c84).

**Head: 449d1c1345d1810f781e3e601e9003d9d880e634.**
- This is the test commit. The commit that adds this RESULT and `proof/ome32-r6b/` sits on top of it.
- Author and committer on every commit are nik13 <oss@futureagi.com>. There are no trailers and no merges.
- Every commit was pushed as soon as it was made.

| Commit | Kind | What |
|---|---|---|
| 449d1c13 | test (G1) | Default-suite test that echo redaction takes linear time on every adversarial shape: time(16 MB) / time(4 MB) ≤ 5 |

- The only changed file is `agentcc-gateway/internal/models/redact_echo_cost_test.go`, with 61 lines added and none removed.
- The new test sits next to r6's memory assert (`TestRedactSecretEchoesMemoryIsLinearInTheInput`, 16 B per input byte) and the gated budget test. Both are unchanged.
- **Format-patch sha256**, 0c06e30f..449d1c13: de0273102eba195e0f64409016fc4ad41cb0baa8a15948d3c92454c08b7eb8d5 (4325 bytes).

## G1: the test

`TestRedactSecretEchoesTimeIsLinearInTheInput` (models, `redact_echo_cost_test.go`):

**Shapes.** It covers chain, prefixes, leftward, periodic, fan-left and fan-right. These are the 4 adversarial shapes plus chain, with fan split by direction as in r6. They are built by r6's `costMessage`.
- "plain" is not asserted. It takes a few ms, so its ratio would measure scheduler noise. It stays in r6's gated budget test.

**Bound.** `maxEchoTimeRatio16To4 = 5`: best(16 MB) / best(4 MB) ≤ 5 for each shape. Linear is 4 and quadratic is 16.

**Robustness:**
- *Warm-up.* One untimed 4 MB run per shape.
- *Best of 3.* The two sizes are timed in turn (4, 16, 4, 16, 4, 16), and the best of each size is compared.
- *GC before each run.* Each timed run follows `runtime.GC()`, so no run pays for an earlier run's garbage.
- *GOMAXPROCS-independent inputs.* The inputs are fixed text from `costMessage`. Nothing depends on GOMAXPROCS, NumCPU or randomness.
  - It passes at GOMAXPROCS=1 and 2 (`raw/g1-gomaxprocs.txt`) and at the default of 8.
  - Ratios at GOMAXPROCS=1: 4.00 to 4.12. At GOMAXPROCS=2: 3.99 to 4.13.
- *Non-vacuous with today's constants.* At both 4 and 16 MB, `max(0, echoScanBudget/(len+1) - maxEchoSecrets)` gives 0 extra passes, and every shape has at most 8 credentials. Both sizes are far below `maxEchoText`, and the largest part trie has 15 nodes, far below 255. So both sizes do the same per-byte work, and no fail-closed cap fires at one size only. The test does not itself check this; see the open items.
- *Marker check.* The last 16 MB output is checked for the synthetic marker (LEAK/OK). This is not a full leak check, and it only bites for chain, leftward and fan-left/right. The prefixes and periodic credentials are repeated bytes with no marker string, and their redaction is covered by r6's suites.

**-short.** The test is skipped (`raw/g1-short.txt`). It takes about 20 s.

**-race.** The test is **not** skipped, because the race detector does not make it meaningless. The test comment says so.
- Under `-race` each best-of-3 time is about 2.4 to 21 times the plain tip's time (prefixes 4 MB 2.4x; leftward 16 MB 21x). The test comment says "up to 20 times" and "between 4.0 and 4.3"; the logs show 21x and 3.98 to 4.23. This rounding is a NIT in the comment only. Even so, 16/4 stayed linear:
  - first probe: 4.03 to 4.23 (`raw/g1-race-probe.txt`). This was taken while a race skip was still being considered, with the same test body.
  - full `-race` suite: 3.98 to 4.15 (`raw/g1-tip-race-suite.txt`).
- Cost (`raw/tip-race.json.gz`): under `-race`, the models package takes 318.6 s against the 600 s default timeout. The new test takes 312.3 s of that, with fan-left/right at about 32 s per 16 MB run. The whole command took 321.9 s (`raw/tip-race.time`).
- On this VM:
  - a `-race` run of models needs a timeout well above 320 s;
  - `-race -count=2` (about 625 s) would exceed the default 10 minutes, so give it a larger `-timeout` or separate invocations.

**G1 at the tip, 5 runs in a row** (`raw/g1-tip-5x.txt`, all at 449d1c13, all PASS):

| Shape | Run 1 | Run 2 | Run 3 | Run 4 | Run 5 | Max |
|---|--:|--:|--:|--:|--:|--:|
| chain | 4.15 | 4.13 | 4.14 | 4.07 | 4.05 | 4.15 |
| prefixes | 4.01 | 4.02 | 3.99 | 4.00 | 4.00 | 4.02 |
| leftward | 4.11 | 4.06 | 4.05 | 3.98 | 3.97 | 4.11 |
| periodic | 4.06 | 4.03 | 4.05 | 4.10 | 4.07 | 4.10 |
| fan-left | 4.43 | 4.12 | 4.21 | 4.07 | 4.07 | 4.43 |
| fan-right | 4.45 | 4.09 | 4.22 | 4.09 | 4.06 | 4.45 |

Wall time per run is 19.3 to 20.3 s.

**The same test at the older trees** (the test file copied in; `raw/g2-f9.txt`, `raw/g2-r5.txt`):
- **R5:** PASS 3/3, ratios 4.01 to 4.34.
- **F9:** FAIL 2/3, on leftward only (10.56 and 8.47, then 4.47 in the PASS run).
  - F9's leftward takes about 4 ms at 4 MB and 18 to 45 ms at 16 MB, and the third run gave 4.47. Run-to-run variation of this size on a few-ms measurement is not a quadratic cost. Fresh-heap allocation or page faults are a likely cause, but they were not measured.
  - Every other F9 shape is 3.96 to 4.56.
- At the tip, the smallest 4 MB time is 44 ms (chain). Its ratios are stable within 3.97 to 4.45.

## G2: absolute time at 16 MB on this VM

**Method:**
- The cells come from the G1 test's own log: the best of 3 per run, after warm-up and GC.
- Each cell gives the median over runs and the (min–max) range. The tip has 5 runs; F9 and R5 have 3 each.
- All runs were sequential on a quiet VM: 8 vCPU AMD EPYC 7B13, go1.26.10.

| Shape | F9 f9cbb8b6 ms | R5 0c7f99bc ms | Tip ms | Tip / F9 | Tip / R5 |
|---|--:|--:|--:|--:|--:|
| chain | 129.5 (129.4–129.9) | 2041.4 (2037.6–2041.7) | 184.0 (182.9–184.5) | 1.4x | 0.09x |
| prefixes | 78.6 (78.6–79.9) | 653.1 (653.1–653.2) | 349.2 (348.5–351.6) | 4.4x | 0.53x |
| leftward | 35.0 (18.4–44.6) | 147.3 (147.2–147.3) | 252.8 (250.1–258.7) | 7.2x | 1.72x |
| periodic | 44.5 (44.4–44.5) | 946.8 (944.5–958.6) | 515.3 (513.8–519.8) | 11.6x | 0.54x |
| fan-left | 71.6 (71.6–77.3) | 868.4 (867.2–869.2) | 1756.7 (1741.9–1896.7) | 24.5x | 2.02x |
| fan-right | 74.1 (71.1–74.1) | 921.4 (920.7–922.6) | 1749.9 (1747.0–1903.4) | 23.6x | 1.90x |

**Above 3 s at 16 MB:** none, at any tree. Every tree's worst run is below 2.1 s.

**Notes:**
- These figures are lower than r6's benchmark (for example, r6 had tip chain at 582 ms and R5 chain at 6.69 s), but the two are not directly comparable:
  - r6's `timing/bench-final.txt` ran on an Intel Xeon host; this run is on an AMD EPYC 7B13;
  - r6 used Go benchmark ns/op, where cells also pay for earlier cells' garbage. Here each run is the best of 3 after a full GC.

  The share of the difference due to each factor was not isolated.
- The ordering matches r6's:
  - the tip is faster than R5 on chain, prefixes and periodic;
  - R5 is faster than the tip on leftward (1.7x) and fan (1.9 to 2.0x);
  - F9, which has no short-part rule, is fastest on every shape.
- Under `-race` (not a G2 figure), tip fan-left/right take about 32 s at 16 MB.

## Proof

**Toolchain** (`raw/toolchain.txt`):
- go1.26.10 linux/amd64. The release tarball's sha256 matches go.dev/dl.
- CC is a wrapper around Ubuntu 24.04 gcc-13 13.3.0 .debs from the VM's mirror, unpacked without root, as in r6.

**`go vet ./internal/models/... ./internal/privacy/...`:** exit 0 at 449d1c13 (`raw/vet.txt`).

**`go test -count=1 -json ./internal/models/... ./internal/privacy/...`:**

| Tree | Mode | Pass | Fail | Skip |
|---|---|--:|--:|--:|
| 0c06e30f | plain | 719 | 0 | 1 |
| 449d1c13 | plain | 720 | 0 | 1 |
| 0c06e30f | `-race` | 719 | 0 | 1 |
| 449d1c13 | `-race` | 720 | 0 | 1 |

- The skip at both trees is r6's gated `TestRedactSecretEchoesTimeBudget`.
- The unstripped `-json` is archived as `raw/*.json.gz`.
- The `-race` tip run was taken on the working tree that was then committed unchanged as 449d1c13.

**Transitions, 0c06e30f → 449d1c13** (`raw/p2f.txt`; plain and `-race` give the same counts):

| Transition | Count |
|---|--:|
| PASS_TO_FAIL | **0** |
| FAIL_TO_PASS | 0 |
| ABSENT_TO_FAIL | 0 |
| PASS_TO_ABSENT | 0 |
| PASS_TO_SKIP | 0 |
| ABSENT_TO_PASS | 1 (`TestRedactSecretEchoesTimeIsLinearInTheInput`) |

**gitleaks 8.30.1** (release checksum verified; output in `raw/gitleaks.txt`):
- Over 0c06e30f..449d1c13: 0 findings with the repo `.gitleaks.toml`, and 0 with the built-in defaults (format-patch on stdin, from a directory without the repo config). A positive control fires with the defaults.
- `proof/ome32-r6b/` was scanned before it was committed (`gitleaks dir`, archives decompressed): 0 findings.
- The final range 0c06e30f..HEAD, including this commit, is reported in the task result.

## Open items for fi-sec (from the verifier round)

- **MAJOR, test design:** the time test checks only the ratio and a marker. A future change that made 16 MB alone take a constant-time fail-closed path (for example, a lower `maxEchoText`) would pass it vacuously. Masking the whole message is fail closed, so this would not be a leak. It cannot happen with today's constants (see Robustness).
  - A follow-up could compare both sizes' outputs, outside the timed region, against the expected redaction.
  - It was not added here, because the task allows one test-only commit and fi-sec did not ask for it.
- **MINOR:** the test is a two-size regression guard. On a path that takes a few ms, wall-clock noise can exceed 5x, as F9's leftward did. The tip's smallest time is 44 ms.
- **NIT:** the test comment's rounding is covered under -race above.

## Verifier round

One review workflow ran 4 read-only lanes on gpt-6.2-sol, with no timing runs during the review: G1 conformance, vacuity/robustness, RESULT number audit, and hygiene.
- **G1:** every condition was upheld.
- **Hygiene:** upheld. The author/committer, trailers and fast-forward are correct, only a test file changed, and no credential-shaped value appears in the proof.
- **RESULT audit:** the tables and counts were recomputed from `raw/` and match. Its findings on wording are fixed in this file, as is the first-line naming of the slowest case.

**Files.** The commits change only the files below. No non-test Go file changed:
- `agentcc-gateway/internal/models/redact_echo_cost_test.go`;
- `proof/ome32-r6b/`.
