# OME-32 r6e (fi-sec fold condition): the plain shape in the work-count gate; result

**Status: DONE.** `TestRedactSecretEchoesWorkIsLinearInTheInput` now gates all 7 `costShapes`, "plain" included. Its counts are identical in 10 of 10 default runs, and every work ratio is between 3.9997 and 4.0000 (limit 4.2). Every shape is OK at every size. P3 (a) is done: the generator fails closed on local function variables. P3 (b) is documented below as a known gap, not charged. The non-test diff is empty. `go vet ./...`, `-race` and gitleaks are clean.

This report gives case ids and LEAK/OK only. No credential-shaped value appears in it or in `raw/`.

## Branch, head, commits

Branch `ome-32/fold-899`, fast-forwarded from bfab10e8a305004ada82056b2220f2b988c84db9 (its head at start, as required; code 2ff7821f).

**Code head: 99b84570c773cf14f350644e8b573a09d28959c1.** The commit that adds this RESULT and `raw/` sits on top of it, and the task result gives the final head.
- Author and committer are nik13 <oss@futureagi.com> on every commit.
- There are no trailers and no merges, and nothing was force-pushed.
- Each commit was pushed as soon as it was made.

| Commit | What |
|---|---|
| 526ba673 | Item 1: the work gate checks every shape of `costShapes`, so "plain" is gated with the six adversarial shapes |
| 72a16e79 | P3 (a): the copy generator fails closed on calls through local function variables that are not local closures |
| 99b84570 | Review fix for P3 (a): range assignments and selectors on a local closure also fail generation |

**Files, bfab10e8..99b84570 (+137 −15).** Both are `_test.go`:
- `agentcc-gateway/internal/models/redact_echo_cost_test.go`: comment on `linearTimeShapes` only.
- `agentcc-gateway/internal/models/redact_echo_work_test.go`.

**Non-test diff: EMPTY.** `git diff --stat bfab10e8 99b84570 -- . ':(exclude)*_test.go'` prints nothing. `redact.go` and every production file are byte-identical. The generated `redact_echo_work_counted_test.go` is unchanged too: `TestEchoWorkCopyIsCurrent` passes.

**Format-patch sha256** (bfab10e8..99b84570, `git format-patch --stdout`): 0063d70786cc153473effeafd8f9d890df5aae98fd7510455976b12a20dfb0ac (18504 bytes).

## Item 1: "plain" in the work-count gate

**The change.** `checkEchoWorkLinear` now ranges over `costShapes` (chain, prefixes, plain, leftward, periodic, fan-left, fan-right) instead of `linearTimeShapes`. Everything else is the same check, now on "plain" too:
- default sizes 4 MB → 16 MB, and 256 KB → 1 MB under `-race` or `-short`;
- the limit `maxEchoWorkRatio16To4 = 4.2`, applied separately to work, steps and charged probe bytes;
- a check that work is counted at each size;
- output parity with `redactSecretEchoes` at every size;
- LEAK/OK at every size.

Because the gate uses `costShapes` itself, a shape added to `costShapes` later is gated without another edit.

**Unchanged.**
- `linearTimeShapes` is still used by the wall-clock test, which is non-gating. That test still leaves "plain" out, because a few-millisecond time ratio measures scheduler noise. Its comment now says so and says the work gate covers all of `costShapes`.
- The rescan-mutant test shares `checkEchoWorkLinear`, so it now also runs "plain" at 2 KB → 8 KB. The counted replacer passes there (plain 3.8756). The mutant still fails on periodic only (15.82 work, 15.92 steps), with no output difference and no LEAK.

### The 7-shape table (identical in all 10 runs)

From `raw/tenrun-counts.txt`, which compares all 10 runs: `identical counts across runs: True`, and every shape is OK at both sizes.

| Shape | 4 MB work (steps + probe bytes) | 16 MB work (steps + probe bytes) | work 16/4 | steps 16/4 | probe bytes 16/4 | probe calls 4 MB / 16 MB | LEAK/OK |
|---|--:|--:|--:|--:|--:|--:|---|
| chain | 43,800,735 (11,206,931 + 32,593,804) | 175,200,415 (44,826,899 + 130,373,516) | 3.9999 | 3.9999 | 3.9999 | 87,443 / 349,587 | OK/OK |
| prefixes | 34,868,523 (26,479,479 + 8,389,044) | 139,463,979 (105,909,111 + 33,554,868) | 3.9997 | 3.9997 | 3.9998 | 52 / 52 | OK/OK |
| **plain** | **4,259,930 (65,587 + 4,194,343)** | **17,039,450 (262,195 + 16,777,255)** | **3.9999** | **3.9977** | **4.0000** | **8 / 8** | **OK/OK** |
| leftward | 25,297,008 (16,908,290 + 8,388,718) | 101,187,696 (67,633,154 + 33,554,542) | 4.0000 | 4.0000 | 4.0000 | 14 / 14 | OK/OK |
| periodic | 126,156,710 (59,047,942 + 67,108,768) | 504,627,110 (236,191,750 + 268,435,360) | 4.0000 | 4.0000 | 4.0000 | 48 / 48 | OK/OK |
| fan-left | 127,271,192 (102,104,919 + 25,166,273) | 509,083,928 (408,420,183 + 100,663,745) | 4.0000 | 4.0000 | 3.9999 | 46 / 46 | OK/OK |
| fan-right | 127,271,321 (102,105,049 + 25,166,272) | 509,084,057 (408,420,313 + 100,663,744) | 4.0000 | 4.0000 | 3.9999 | 47 / 47 | OK/OK |

**Notes on the table.**
- The six adversarial rows are exactly r6d's counts. Plain's work is almost all probe bytes: one pass over the text, with steps about 1/64 of the bytes.
- **Under `-race` (256 KB → 1 MB)** the work ratios are chain 3.9991, prefixes 3.9954, plain 3.9990, leftward 3.9998, periodic 4.0000, fan-left 3.9999 and fan-right 3.9998. All 14 size lines are OK (`raw/race-summary.txt`).
- **Three 10-run batches.** The same 10-run batch ran at 526ba673, at 72a16e79 and at 99b84570. All 30 runs exited 0, and every batch gave this same table. The table above and `raw/` are from 99b84570.

## P3 (a): local function variables fail closed (done)

**The bypass.** `checkEchoReplacer` accepted a call through any function variable declared inside the function's body. Any of these could therefore run uncounted work while generation still succeeded:
- a local holding a library function (`last := strings.LastIndex`);
- a closure later reassigned to one;
- a func literal's own parameter;
- a range variable.

**The fix.** `notLocalClosure` (in `redact_echo_work_test.go`) accepts a call through a function variable only if the variable is a **local closure**. All of these must hold:
- it is declared in the body, by `:=` or `var`, with a function literal as its value;
- every later assignment to it also gives it a function literal;
- no range loop assigns it (`for _, f = range …`);
- its address is never taken: no `&f`, and no selector `f.m`, which with a pointer receiver on a named function type takes the address implicitly.

Each accepted call therefore runs a literal of the body, whose loops and probes are copied and counted. Any other function variable makes generation fail, with the reason in the error. `redact.go`'s own closures (`lookFor`, `flush`, `full`) are all local closures, so the generated copy is byte-identical.

**Tests.** `TestEchoWorkSourceFailsOnUncountedWork` adds 8 cases that must fail and 3 that must pass. Each case is a statement inserted into the source bytes given to `echoWorkSource`; `redact.go` on disk is never changed.

Must fail:
- a local holding a library search (`:=`);
- the same declared with `var`;
- a closure reassigned to a library search;
- a closure assigned through its address;
- a literal's parameter;
- a range variable;
- a closure assigned by a range loop;
- a closure reset by a pointer-receiver method.

Must pass:
- a local closure;
- a `var`-declared local closure;
- a closure reassigned to another literal.

**RED** (`raw/p3a-red.txt`).
- With the check as it was at bfab10e8, the first 6 fail cases all got `error <nil>`: generation succeeded with the call uncounted.
- With the two review-found checks (range `=` and selector) disabled, the last 2 cases got `error <nil>`.
- With the fix, the test passes, and so does `TestEchoWorkCopyIsCurrent`.

## P3 (b): builtin O(len) work is not charged (documented known gap)

**Not charged.** Charging it is not trivial, for two reasons:
- The generator would need to wrap builtins, `make`, map operations and `strings.Builder` methods.
- That changes every count and the copy-is-current pin.

So it is documented here instead. The counter charges loop iterations and the five strings probes only. Work that the Go runtime does in proportion to a length, inside one statement, is **not counted**. In the counted copy of the replacer today, that is:

| Uncharged work | Where | Why it stays linear today |
|---|---|---|
| `strings.Builder.Grow` / `WriteString` copies | the output loop | Each input byte is written at most once, plus one marker per covered run. Each run is one counted step at site 5. Grow is called once. |
| `make` zeroing | `newBitset` (cover, starts, ends: `len(s)/64+1` words each), `m.border` (`m.longest` ≤ `len(s)`), anchor blocks, trie node tables | Each is nil-guarded or happens once per run. An anchor block is allocated once per `anchorBlock` pushes. Trie growth is capped at `maxPartNodes`. |
| `append` growth copies | pieces, parts, anchor blocks, trie nodes | Amortised O(1) per append. Each append sits in a counted loop or is bounded by the secret count. |
| map key hashing and equality on string keys | `seen`, `looked` (pieces may be long: periodic's are half the message) | One hash per piece looked up. Each distinct piece is looked up once (`looked` dedups); the pieces come from the secrets and parts given. **This is the uncharged cost most worth charging later.** |
| `copy`, string concatenation of data, `[]byte`/`string` conversions | none in the replacer today | There are none (the `+` operators in the replacer are integer arithmetic). |

**Covered elsewhere.**
- `TestRedactSecretEchoesMemoryIsLinearInTheInput` bounds the allocation part of this empirically in all 7 shapes: ≤ 16 allocated bytes per input byte.
- The wall-clock test logs total time, but does not gate.

**Fail-closed status.** A new call to a non-probe `strings` or `bytes` function, or to another library function, still makes generation fail (item 4 of r6d). The generator does **not** fail on a new builtin or map use; that stays an open gap of the counter.

## Proof

All at 99b84570 unless stated. Run strictly in sequence, in a separate worktree checked out at that commit.

- **`go vet ./...`** (whole `agentcc-gateway` module): exit 0, no output (`raw/vet.txt`). The changed files are gofmt-clean.
- **10× `go test -count=1 -v -run WorkIsLinear ./internal/models/`** (default sizes; `raw/tenrun.sh`, `raw/tenrun-meta.txt`): 10 of 10 exit 0, about 13 s each, 02:48:02–02:50:14Z, counts identical (table above).
- **`go test -race -count=1 ./internal/privacy/... ./internal/models/...`** (`raw/race-summary.txt`): exit 0, 759 pass and 2 skip. The 2 skips are the wall-clock tests `TestRedactSecretEchoesTimeIsLinearInTheInput` (skipped under `-race`) and the opt-in `TestRedactSecretEchoesTimeBudget`. These totals equal r6d's tip (2ff7821f), because this round adds cases, not test functions. The gate ran at its `-race` sizes, as given above. The `-race` run at 526ba673 and at 72a16e79 gave the same totals.
- **gitleaks 8.30.1** (`raw/gitleaks.txt`):
  - `gitleaks git` over bfab10e8..99b84570: 3 commits, no leaks, exit 0.
  - Built-in defaults over the format-patch on stdin, from outside the repo: no leaks, exit 0.
  - Positive control, a synthetic AWS-style key id generated in the pipe and redacted: 1 leak, exit 1.
  - The task result reports the final range, including this RESULT commit.
- **Toolchain** (`raw/toolchain.txt`): go1.26.10 linux/amd64 (tarball sha256 checked against the value r6c/r6d verified), a gcc-13 13.3.0 sysroot wrapper as in r6d, and gitleaks 8.30.1 with release checksums verified. 8 vCPU AMD EPYC 7B13.

## Review round (one, as allowed)

One review workflow ran against 72a16e79 on gpt-6.2-sol. It had 3 read-only lanes, each finding checked by an adversarial verifier.

- **gate** (item 1): 0 findings.
- **hygiene** (non-test diff, commit identity and trailers, vet and gofmt, gitleaks, comment accuracy): 2 findings. Both were **confirmed** by their verifiers, reproduced in a scratch worktree, and **fixed in 99b84570**:
  - *Medium: range assignment bypass.* `for _, last = range []func(string, string) int{strings.LastIndex}` reassigned an accepted closure. A range loop with `=` that assigns the variable now fails generation.
  - *Medium: implicit address through a pointer-receiver method.* On a named function type, `last.reset()` with `func (f *T) reset() { *f = strings.LastIndex }` replaced an accepted closure. Any selector on a closure variable now fails generation.
- **closure** (an adversarial bypass hunt on `notLocalClosure`): **did not run.** The model provider rejected its prompt with a content filter error before any work was done.
  - Its scope was covered in part by the hygiene lane, whose two findings are exactly closure bypasses, and by the case list above.
  - Constructs I checked by reading the code, not with tests:
    - calls through an index, a type assertion or a call result: `calleeIdent` is nil, so generation fails;
    - struct fields of a local struct type: not declared by `:=`/`var`, so generation fails;
    - named results: generation fails;
    - multi-value assignment from a call: left and right sides differ in length, so generation fails;
    - channel receive into the variable, including a `select` case: the right side is not a literal, so generation fails;
    - shadowing: each variable is checked by object identity.
  - No second review round was run (fleet rule: one verification round).

## Scratch and raw files

`raw/` holds only the gate's count lines, run metadata, summaries and scripts. No full test log or credential-shaped value is in it. The full logs and the proof worktree stayed on the VM and were removed when the task finished.
