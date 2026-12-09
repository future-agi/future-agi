# OME-32 r6d (fi-sec ruling (iii)): deterministic work-count linearity gate; result

**Status: DONE.** The work-count gate is in the default suite and passes all 10 consecutive default-suite runs. Its counts are identical in every run, and every shape's work ratio is between 3.9997 and 4.0000 (limit 4.2). The quadratic rescan mutant fails the gate (periodic 15.82). G1 no longer gates. The `-race` PASS_TO_FAIL against 9df5b3c4 is empty, and gitleaks found nothing.

This report gives case ids and LEAK/OK only. No credential-shaped value appears in it or in `raw/` (see "Raw files").

## Branch, head, commits

Branch `ome-32/fold-899`, fast-forwarded from e88737aef05acf0debdcd844d058f4d0394cd701 (its head at start, as required).

**Code head: 2ff7821f8f90f4ebec7e953df262e770e55031da.** The commit that adds this RESULT and `raw/` sits on top of it; the task result gives the final head.
- Author and committer are nik13 <oss@futureagi.com> on every commit, with no trailers and no merges. Nothing was force-pushed.
- Each commit was pushed as soon as it was made.

| Commit | What |
|---|---|
| b93d4b27 | A deterministic work-count gate for echo redaction (generated, counted, test-only copy of the replacer), the rescan mutant and its RED, and G1 made non-gating |
| 2ff7821f | The copy generator fails closed on work it could not count; the gate fails on zero counted work; comment fixes (from the review round below) |

Files, e88737ae..2ff7821f (+1395 −11). **Every file is `_test.go`. No production Go file changed, and there is no production seam.**
- `agentcc-gateway/internal/models/redact_echo_work_test.go` (new): the counter, the generator, the gate and its tests.
- `agentcc-gateway/internal/models/redact_echo_work_counted_test.go` (new, generated): the counted copy and the mutant.
- `agentcc-gateway/internal/models/redact_echo_work_rescan_test.go` (new): `//go:build echowork_rescan`.
- `agentcc-gateway/internal/models/redact_echo_cost_test.go`: G1.

**Format-patch sha256** (e88737ae..2ff7821f, `git format-patch --stdout`): 7369775836d3b12d5a69cf5f3730d9ae926781c600411d53909df6d2c3acec8f (58285 bytes).

## The counter: how it works

**Production seam: none.** `git diff --stat e88737ae 2ff7821f -- . ':(exclude)*_test.go'` is empty. `redact.go` is not touched, so its behaviour and output cannot change. Counting is done on test-only copies of the replacer, and a test proves those copies are mechanically the production code.

1. **A generated, counted copy.** `echoWorkSource` (in `redact_echo_work_test.go`) does the following:
   - It parses `redact.go` and type-checks it on its own (`go/types`, stdlib imported from source).
   - It collects `redactSecretEchoes` and every function and method of the package that it calls, directly or not, following each call to the object it resolves to. Today that is 17 declarations.
   - It writes a copy of each one with the suffix `Counted` into `redact_echo_work_counted_test.go`. That is a `_test.go` file, so it compiles only into the test binary. Three changes are made:
     - every call to a copied function or method is renamed to its copy;
     - `echoWork.step(site)` becomes the first statement of every `for` and `range` loop body (20 loops);
     - every `strings.Index`, `IndexByte`, `IndexAny`, `Contains` and `Split` call goes to an `echoWork` method of the same name. That method makes the same `strings` call, returns its result unchanged, and counts one probe plus its charged bytes.
2. **What is counted.**
   - **Steps:** each loop iteration, by site.
   - **Charged probe bytes:** a fixed weight from each probe's result. It is the text up to and including the match, or the whole text on a miss; `Split` charges the whole text. It is a weight, not a measure of the bytes the library reads.
   - **Work** = steps + charged probe bytes.
3. **The copy cannot drift.** `TestEchoWorkCopyIsCurrent` regenerates the file from today's `redact.go` and fails unless it is byte-for-byte what is checked in. `-update-echo-work` rewrites it.
4. **The copy cannot silently miss work (fail closed).** Generation fails, and so does that test, if the replacer does any of the following:
   - uses a package function or method other than by calling it (a method or function value);
   - calls a function value, a func-typed field or parameter, or an interface method;
   - uses anything not declared in `redact.go` (a helper in another file: `redact.go` alone then does not type-check there);
   - calls a `strings` or `bytes` function other than the five counted probes, or any other library function outside `math/bits`.

   `TestEchoWorkSourceFailsOnUncountedWork` shows three of these cases failing: a method value, a helper outside `redact.go`, and `strings.LastIndex`.
5. **Behaviour is checked as well.**
   - At every size the gate checks that the counted copy's output equals `redactSecretEchoes`'s on every gated message.
   - It checks each output for the fixtures' SYNTH credentials (LEAK/OK). Every run logged OK.
   - It fails a shape where no work is counted at a size, so a gate miswired to an uncounted replacer cannot pass with zero counts.
6. **Gate.** `TestRedactSecretEchoesWorkIsLinearInTheInput` runs in the default suite and does not skip.
   - For each shape (chain, prefixes, leftward, periodic, fan-left, fan-right), it builds the 4 MB and 16 MB messages with the existing `costMessage`.
   - It asserts count(16 MB) / count(4 MB) ≤ `maxEchoWorkRatio16To4 = 4.2`, for work, and separately for steps and for charged probe bytes.
   - Under `-race` or `-short` it uses 256 KB and 1 MB, the same 1:4 ratio. A count does not depend on the race detector, and a 16 MB counted run under `-race` takes minutes. This is stated in the test doc.
   - The `echoWork` counter is one package variable, reset before each run. No test in `internal/models` calls `t.Parallel`.

## Counts per shape (identical in all 10 runs)

From `raw/tenrun-counts.txt`, which compares all 10 runs: `identical counts across runs: True`. Every shape logged OK at both sizes.

| Shape | 4 MB work (steps + probe bytes) | 16 MB work (steps + probe bytes) | work 16/4 | steps 16/4 | probe bytes 16/4 | probe calls 4 MB / 16 MB |
|---|--:|--:|--:|--:|--:|--:|
| chain | 43,800,735 (11,206,931 + 32,593,804) | 175,200,415 (44,826,899 + 130,373,516) | 3.9999 | 3.9999 | 3.9999 | 87,443 / 349,587 |
| prefixes | 34,868,523 (26,479,479 + 8,389,044) | 139,463,979 (105,909,111 + 33,554,868) | 3.9997 | 3.9997 | 3.9998 | 52 / 52 |
| leftward | 25,297,008 (16,908,290 + 8,388,718) | 101,187,696 (67,633,154 + 33,554,542) | 4.0000 | 4.0000 | 4.0000 | 14 / 14 |
| periodic | 126,156,710 (59,047,942 + 67,108,768) | 504,627,110 (236,191,750 + 268,435,360) | 4.0000 | 4.0000 | 4.0000 | 48 / 48 |
| fan-left | 127,271,192 (102,104,919 + 25,166,273) | 509,083,928 (408,420,183 + 100,663,745) | 4.0000 | 4.0000 | 3.9999 | 46 / 46 |
| fan-right | 127,271,321 (102,105,049 + 25,166,272) | 509,084,057 (408,420,313 + 100,663,744) | 4.0000 | 4.0000 | 3.9999 | 47 / 47 |

Leftward, which went to 5.93 in r6c run 8, has a work ratio of exactly 4.0000 every run.

## Quadratic mutant RED

**The mutant.** `redactSecretEchoesRescan` is generated by the same generator, with the suffix `Rescan`, and differs from the counted copy in one statement only:
- in `mark`'s match loop, after each match, `n = int(border[n-1])` (keep the matched border) becomes `i, n = start, 0`;
- so the loop goes back to the byte after the match's start and reads the piece again from nothing: the inner loop rescans;
- the generator fails unless this replacement applies exactly once.

The mutant finds the same matches, so its output equals production's. The RED is cost alone.

**Sizes.** The mutant is run at 2 KB and 8 KB (still 1:4). At 4 MB its periodic run would be about 1.8 × 10^13 loop steps.

**RED 1, the gate test itself in a test-only build.** `go test -count=1 -tags echowork_rescan -v -run TestRedactSecretEchoesWorkIsLinearInTheInput ./internal/models/` at 2ff7821f gives **exit 1, `--- FAIL`** (`raw/mutant-red-tagged.txt`):
- `rescan mutant periodic: work 67371186 at 8192 bytes is 15.82x the 4259538 at 2048 bytes (limit 4.2x)`
- `rescan mutant periodic: steps 67223790 at 8192 bytes is 15.92x the 4222734 at 2048 bytes (limit 4.2x)`
- The other five shapes stay ≤ 4.2 on the mutant (chain 3.89, prefixes 3.92, leftward 3.97, fan 3.99/3.98). The rescan is quadratic only where pieces are long and overlap, which is what periodic stresses.

No default build includes that file.

**RED 2, kept in the default suite.** `TestRedactSecretEchoesWorkGateFailsARescanningMutant` runs the same check on both copies at 2 KB and 8 KB:
- it requires the counted replacer to pass (work ratios 3.50–4.0044 at these small sizes);
- it requires the mutant to fail;
- it requires none of the mutant's failures to be an output difference or a LEAK.

It passes in all 10 runs and under `-race` (`raw/mutant-red-default.txt` logs the same two RED lines).

## G1 (wall clock) is non-gating

`TestRedactSecretEchoesTimeIsLinearInTheInput` (`redact_echo_cost_test.go`):
- Above the limit it now calls `t.Logf("WARN …")` instead of `t.Errorf`.
- A SYNTH hit in its output is now logged rather than failed. The leak check on the 4 MB and 16 MB outputs is asserted by the work gate.
- It has no remaining `t.Error`/`t.Fatal`; it can only pass or skip.
- Still the same:
  - `maxEchoTimeRatio16To4 = 5`;
  - best of 3 with a warm-up, GC before each timed run;
  - the `-short` skip and the `-race` skip (`raceEnabled`);
  - serial (no `t.Parallel`).
- Comments updated: the shape list, the best-of-3 sampling, and what the work gate checks.

Its logged ratios in the 10 runs (`raw/tenrun-g1-wallclock.txt`):

| Shape | min–max 16/4 over 10 runs |
|---|---|
| chain | 4.09–4.14 |
| prefixes | 3.89–4.15 |
| leftward | 3.90–4.03 |
| periodic | 4.04–4.13 |
| fan-left | 4.06–4.10 |
| fan-right | 4.07–4.10 |

0 WARN lines and 0 LEAK lines. G1 passed in all 10 runs.

## Proof

- **`go vet ./internal/models/... ./internal/privacy/...`** at 2ff7821f: exit 0 (`raw/vet.txt`). `go vet -tags echowork_rescan ./internal/models/` also exits 0. The changed files are gofmt-clean.
- **10 consecutive default-suite runs** of `go test -count=1 -json ./internal/models/...` at 2ff7821f (`raw/tenrun-meta.txt`, `raw/tenrun-head.txt`):
  - all 10 exit 0, with 679 pass and 1 skip per run (the opt-in `TestRedactSecretEchoesTimeBudget`);
  - 34–35 s each, strictly sequential, 23:52:18–23:58:01Z;
  - the work gate passed in every run, with identical counts.
- **`-race`**, `go test -race -count=1`, at 9df5b3c4 (baseline) and at 2ff7821f, each in its own worktree (`raw/race-*.exit`, `raw/race-p2f.txt`):

| Set | 9df5b3c4 | 2ff7821f | PASS_TO_FAIL |
|---|---|---|---|
| `./internal/models/... ./internal/privacy/...` (full) | exit 0; 756 pass, 1 skip | exit 0; 759 pass, 2 skip | **0** |
| `./internal/server/... -run 'Redact\|Privacy\|Secret\|Echo'` | exit 0; 1961 pass, 1 skip | exit 0; 1961 pass, 1 skip | **0** |

  Notes on the race table:
  - The counts are test and subtest ids, by id.
  - The tip has 4 new tests, all passing: the work gate, the mutant RED, the copy-is-current test and the fail-closed test.
  - The second skip at the tip is G1 under `-race`. It was added in r6c (6ecb9166), after 9df5b3c4, where G1 still ran and passed. A pass-to-skip is not a P2F.
  - FAIL_TO_PASS is 0, and no id is missing at the tip.
  - P2F is empty, so no 5x re-runs were needed.
- **gitleaks 8.30.1** (`raw/gitleaks.txt`):
  - `gitleaks git` over e88737ae..2ff7821f with the repo `.gitleaks.toml`: 2 commits, no leaks, exit 0. Its two WRN lines are about pre-existing `.gitleaksignore` entries.
  - Built-in defaults on the format-patch via stdin, from outside the repo: no leaks, exit 0.
  - Positive control: a random synthetic AWS-style key id generated in the pipe, redacted, never written. It gave 1 leak, exit 1.
  - `gitleaks dir` over `raw/` (archives included): no leaks.
  - The task result reports the final range, including the RESULT commit.
- **Toolchain** (`raw/toolchain.txt`), set up the same way as r6c, on an 8 vCPU AMD EPYC 7B13:
  - go1.26.10 linux/amd64; the tarball's sha256 was checked before unpacking against the value r6c verified with go.dev/dl;
  - CC is a `--sysroot` wrapper around Ubuntu 24.04 gcc-13 13.3.0 .debs from the VM's apt mirror, unpacked without root;
  - gitleaks 8.30.1, with the release checksums verified.

## Review round (one, as allowed)

One review workflow ran on gpt-6.2-sol: 3 read-only lanes (generator fidelity, gate and mutant, G1 and hygiene), with each finding checked by an adversarial verifier. 12 agents in all, against b93d4b27.

**Upheld by the lanes:**
- The closure is complete: 17 declarations, and the `partTrie.next` field is not renamed.
- All 20 loops are instrumented.
- A normalized AST diff shows Counted identical to production once the counters are removed, and Rescan differing only by the one assignment.
- The probe wrappers return what `strings` returns, including on edge inputs.
- The tagged mutant fails; the default build passes.
- G1 cannot fail.
- Only `_test.go` files changed; the commit hygiene is right.

**All 9 findings were confirmed and fixed in 2ff7821f.**
- Medium:
  - *Method values could bypass the count.* The generator only followed direct calls by name. Fixed: closure and renaming now go by type-checked object identity, and generation fails closed (see item 4 above). Covered by a new test.
  - *A helper moved to another file would be counted as nothing.* Fixed: it is the same fail-closed rule, because `redact.go` alone no longer type-checks there.
- Low:
  - An uninstrumented replacer passed with zero counts: zero counted work now fails.
  - The probe-byte docs said "bytes read": they now say "charged".
  - The mutant estimate said 10^12: it now says about 1.8 × 10^13.
  - Three G1 comments were wrong: the shape list, the best-of-3 wording, and the leak-check wording.
  - The commit-message wording on probe bytes: corrected in 2ff7821f's message.

A verifier also noted that the gate counts a copy rather than hooking the production function. That is the design choice above: it avoids any production seam, as the task prefers. The copy is pinned to production by the byte-exact regeneration test and fails closed on anything it could not count.

## Raw files and other notes

**Raw files.** `raw/*.status.json.gz` keep only each test's pass, fail or skip events, plus the two echo tests' own count and timing lines (`raw/strip.py`).
- Two pre-existing subtest names of `TestRedactFinal4_BaseURLSlashInUserinfo` contain synthetic token strings from test source. In the archive these are masked to `SYNTH#<sha256[:8]>`; their ids stay distinct.
- The full logs stayed on the VM.

**A stopped batch.** A first 10-run batch at b93d4b27 was stopped after 7 complete runs (all exit 0), because the review fixes changed the test code (`raw/stopped-batch-at-b93d4b27-meta.txt`). None of its numbers is used here. The 10 runs above are a fresh batch at 2ff7821f, and the `-race` tip run was also re-taken at 2ff7821f.
