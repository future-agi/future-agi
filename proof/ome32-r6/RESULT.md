# OME-32 fix r6 (direct echo-call class + linear time bound): result

**Status: DONE.**
- The 15-id direct-call class from r5's verifier 4 is closed.
- The echo replacer now runs in linear time and memory, with no fixed-point loop over the message.
- Two adversarial verifiers ran on the final tip. Each opened a fix loop on its first runs (V-cost twice; within the 2 allowed). Every class found was closed RED-first, and the final rounds are PASS for both.

This report gives ids and LEAK/OK only. No credential-shaped value appears in it.

## Branch, head, commits

Branch `ome-32/redact-fixfwd-r4`, fast-forwarded from 594402101cb5732c6d948fc571ff95bfad2f2061.

**Head: 1ec23c842d61af4a7d389928ff2f08fa7d74d7cd.**
- The code tip is 1ec23c84. The commit that adds this RESULT and `proof/ome32-r6/` sits on top of it.
- Author and committer on every commit are nik13 <oss@futureagi.com>. There are no trailers and no merges.
- Every commit was pushed as soon as it was made.

| Commit | Kind | What |
|---|---|---|
| 35f6dd6c | RED | Short parts chain past a part an echo already covers, in every recording order (the 15 v4 ids, reconstructed). A credential present only in one recorded spelling is guarded. Memory ≤16 B per input byte. Gated 3x time budget |
| 1d32e160 | fix | `markTouching`'s 17-round fixed point becomes a one-pass worklist closure. Marks become bitsets, and output is one sweep over covered runs |
| f9913327 | fix | Matching loop reads each byte once per step (prefixes/16MB 544 → 507 ms, about 7%; the commit message says "about a tenth") |
| a15c343e | RED | Memory bound on a part chained back to the message start (V-cost round 1, VC04) and on long repeating credentials (VC14) |
| ce968666 | fix | One tagged pending stack, only for kinds that have parts. One matching table, sized for the longest piece |
| 524c26f6 | RED | Memory bound when every read makes several anchors (fan-out; V-cost round 2, VC17–VC20, VC26) |
| 1ec23c84 | fix | Pending stack in fixed blocks that are kept, ≤ 2·len(s)+1 entries. Output sized once (≤ 4/3 + 8 bytes) |

**Format-patch sha256** (`gitleaks/formatpatch-tip3.txt`):
- 0c7f99bc..1ec23c84: 259bf8a9bf016b13a0368a2208834e1fbca2cf8f242682abd1b1b267e8e50d14
- 594402101..1ec23c84: f6c48e42ba14271f8c478f8251900d8aef5aa10a5b06b638e9c451c18b704fb7
- 1ec23c84 alone: d614e1089560d28169215f92c24edc788c1d10abb7754fd8e0a3f9724cb47a3f

## Step 0 and the choice

Prior art, with links: `PRIOR-ART.md`. The standard method has three steps:
1. find every occurrence of every secret in the original text;
2. take the union of the intervals, merging overlapping and touching ones;
3. write one placeholder per merged interval, in one output sweep.

Examples are the GitHub Actions runner `SecretMasker`, Aho–Corasick and KMP.

**Choice: (a). r5's matcher and dictionary are kept, and only the touching closure is replaced, with a linear algorithm.**
- r5 already met steps 1 to 3 for the dictionary pieces: one KMP pass per piece over the original text, a union of the marks, and one output sweep.
- The only non-standard and non-linear part was the touching rule for short parts. That rule is a closure, not a dictionary match.
- The tip computes the rule's least fixed point with a worklist. Each start and end of a mark is read once, against a trie of the parts. A part found where text is already covered still makes its far end (or start) an anchor. This is the r5 `endAt` fix, by construction.
- So the result does not depend on discovery order or call path, and there is no loop over the message.
- Full Aho–Corasick, option (b), was not taken:
  - it would not remove the closure, so it would not mean less code;
  - its memory grows with the total dictionary length, which can be several times the input once nested and decoded spellings are counted, while KMP needs memory only for the longest piece;
  - r5's pass count is already bounded by the existing caps.

**Guarantees kept:**
- **Placeholder property.** Matching reads only the original text and the output is written once, so a placeholder can never complete or create a match.
- **Merge before writing.** Overlapping and touching marks merge into one run of covered bits before any placeholder is written. There is no re-scan of the produced text (fi-sec condition 2).
- **Fail-closed caps unchanged.** These are `maxEchoText`, `maxEchoSecrets`/`echoScanBudget` and `maxMarkedParts`, plus `maxPartNodes` (trie of at most 255 nodes, otherwise the whole message is masked).
- **Growth ≤ 8/6.** Every merged run holds a ≥6-byte echo.

**Spellings, fi-sec condition 1.** This condition is written for (b). It holds trivially here, because the dictionary is r5's, byte for byte.

RedactCredentials records each removed credential in the spelling it was read in:
- the raw password;
- the raw userinfo of a password-less `TOKEN@`;
- a non-numeric port;
- a sensitive tail value;
- the password decoded through JSON escapes (`\/`, `\u002f`, `\u0026`, doubled backslashes) for an escaped URL;
- the password decoded through each %-encoding layer of a nested URL, up to `maxNestedURLDepth`;
- the scheme-relative `//user:pw@` password.

For each recorded spelling, the echo replacer looks for:
- the spelling itself;
- its front up to `#`, `?` or `/`;
- each long part (≥6 bytes, not a piece of the marker) around a marker;
- each short part, only beside an echo.

REDs for a credential present only in one recorded spelling are all OK at R5 and at the tip. They guard against dictionary shrinkage:
- `decoded-from-a-percent-encoded-nested-url`
- `decoded-from-a-twice-encoded-nested-url`
- `read-through-a-json-escape`

## REDs, LEAK → OK

**The 15 v4 direct-call ids** (`reds/anchors*.tsv`):
- v4's own probe source was not archived, so the ids are reconstructed from v4's names and its stated cause.
- Tests are named by behaviour. The mapping is below.
- "orders" means every permutation of the recorded list.

| v4 id(s) | Test case (models, direct `redactSecretEchoes`) | R5 | Tip |
|---|---|---|---|
| AS01, PERM-AS01 | part-covered-by-a-longer-credential | LEAK; orders 120/120 LEAK | OK; 120/120 OK |
| AS03, PERM-AS03 | part-covered-by-a-credential-that-covers-most-of-the-chain | LEAK; 120/120 | OK; 120/120 |
| AS04, PERM-AS04 | three-parts-past-a-covered-part | LEAK; 720/720 | OK; 720/720 |
| AS05 | part-covered-by-a-longer-short-part-recorded-first | LEAK; 12/24 | OK; 24/24 |
| AS05b (control) | part-covered-by-a-longer-short-part-recorded-last | OK; 12/24 LEAK in other orders | OK; 24/24 |
| AS06 | part-covered-by-the-front-of-a-credential | LEAK; 120/120 | OK; 120/120 |
| AS07 | part-covered-by-a-long-part-of-a-credential-that-holds-the-marker | LEAK; 120/120 | OK; 120/120 |
| AS09 | part-covered-in-two-echoes | LEAK; 120/120 | OK; 120/120 |
| PERM-PM06 | prefix-parts-where-the-longer-covers-the-anchor-of-the-next | LEAK; 12/24 | OK; 24/24 |
| AS10/AS11 (controls) | parts-before-the-echo-where-a-longer-short-part-covers-another | OK; 24/24 | OK; 24/24 |

- **Totals:** at R5, 8/10 base cases and 1356/1416 orders LEAK. At the tip and tip `-race`, 0/16 and 0/1432 LEAK.
- **Privacy path:** `TestPrivacyRemovesChainedEchoWhoseFrontAnotherCredentialCovers`, 3 end-to-end cases. All are OK at R5 and at the tip, and privacy agrees with models. This class is reachable only by a direct call, as v4 found (EA01/EA02 OK).
- **Memory REDs:** `TestRedactSecretEchoesMemoryIsLinearInTheInput` asserts ≤16 B allocated per input byte across 7 shapes. It fails at the tree before each memory fix:
  - leftward and periodic: 21.8 and 17.1 B/B at f9913327;
  - fan-left and fan-right: 33.4 B/B at ce968666.

  It passes at the tip, with the maxima under "Memory" below.

## r5's 105 ids at F9, R5 and the tip (fi-sec condition 4)

Source: `reds/matrix.tsv` (F9 and R5 columns, equal to r5's archived f9cbb8b6 and 0c7f99bc columns, 0 differences) and `reds/matrix-tip3.tsv`.

| Set | Ids | F9 LEAK | R5 LEAK | Tip LEAK | Tip -race LEAK |
|---|--:|--:|--:|--:|--:|
| ECHO-ORDER-1 (first) | 49 | 49 | 0 | 0 | 0 |
| Recorded after a rewrite | 14 | 0 | 0 | 0 | 0 |
| Short parts | 18 | 0 | 0 | 0 | 0 |
| Chained/growth | 24 | 1 | 0 | 0 | 0 |

Per id:

| Set | Side | Id | F9 | R5 | Tip | Tip -race |
|---|---|---|---|---|---|---|
| first | models | `nested-password-is-front-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-front-of-later-echoed-password/n1/cut` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n1/cut` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-front-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-front-of-later-echoed-password/n2/cut` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n2/cut` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-front-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-front-of-later-echoed-password/n3/cut` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | models | `nested-password-is-end-of-later-echoed-password/n3/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n1/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n1/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n2/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n2/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-front-of-later-echoed-password/n3/cut` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | models | `scheme-relative-password-is-end-of-later-echoed-password/n3/cut` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-front-of-later-echoed-password` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-front-of-later-echoed-password/cut` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-end-of-later-echoed-password` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-end-of-later-echoed-password/cut` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-middle-of-later-echoed-password` | LEAK | OK | OK | OK |
| first | models | `earlier-password-is-middle-of-later-echoed-password/cut` | LEAK | OK | OK | OK |
| first | models | `overlapping-echoes-of-two-passwords` | LEAK | OK | OK | OK |
| first | models | `overlapping-echoes-of-two-passwords/cut` | LEAK | OK | OK | OK |
| first | models | `self-overlapping-echo-of-a-password` | LEAK | OK | OK | OK |
| first | models | `self-overlapping-echo-of-a-password/cut` | LEAK | OK | OK | OK |
| first | models | `order` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-front-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-end-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-front-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-end-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-front-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | privacy | `nested-password-is-end-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-front-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-end-of-later-echoed-password/n1` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-front-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-end-of-later-echoed-password/n2` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-front-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | privacy | `scheme-relative-password-is-end-of-later-echoed-password/n3` | LEAK | OK | OK | OK |
| first | privacy | `earlier-password-is-front-of-later-echoed-password` | LEAK | OK | OK | OK |
| first | privacy | `overlapping-echoes-of-two-passwords` | LEAK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/slash` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/slash/cut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/slash/uncut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/short-front` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/short-front/cut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/short-front/uncut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/query` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/query/cut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/query/uncut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/fragment` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/fragment/cut` | OK | OK | OK | OK |
| rewrite | models | `echo-of-credential-recorded-after-rewrite/fragment/uncut` | OK | OK | OK | OK |
| rewrite | privacy | `echo-of-credential-recorded-after-rewrite/slash` | OK | OK | OK | OK |
| rewrite | privacy | `echo-of-credential-recorded-after-rewrite/query` | OK | OK | OK | OK |
| short | models | `short-front-before-token` | OK | OK | OK | OK |
| short | models | `short-front-before-token/cut` | OK | OK | OK | OK |
| short | models | `short-front-before-token/uncut` | OK | OK | OK | OK |
| short | models | `short-front-before-empty-user` | OK | OK | OK | OK |
| short | models | `short-front-before-empty-user/cut` | OK | OK | OK | OK |
| short | models | `short-front-before-empty-user/uncut` | OK | OK | OK | OK |
| short | models | `no-front-before-token` | OK | OK | OK | OK |
| short | models | `no-front-before-token/cut` | OK | OK | OK | OK |
| short | models | `no-front-before-token/uncut` | OK | OK | OK | OK |
| short | models | `short-front-before-token/nested-twice` | OK | OK | OK | OK |
| short | models | `short-front-before-token/nested-twice/cut` | OK | OK | OK | OK |
| short | models | `short-front-before-token/nested-twice/uncut` | OK | OK | OK | OK |
| short | models-direct | `short-part-between-two-markers` | OK | OK | OK | OK |
| short | models-direct | `short-part-before-the-marker` | OK | OK | OK | OK |
| short | models-direct | `short-part-after-the-marker` | OK | OK | OK | OK |
| short | models-direct | `part-that-is-a-piece-of-the-marker` | OK | OK | OK | OK |
| short | privacy | `short-front-before-token` | OK | OK | OK | OK |
| short | privacy | `short-front-before-empty-user` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/two-byte-part` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/two-byte-part/cut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/two-byte-part/uncut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/no-part` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/no-part/cut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/no-part/uncut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/one-byte-part` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/one-byte-part/cut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/one-byte-part/uncut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/inner-user-and-password` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/inner-user-and-password/cut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/inner-user-and-password/uncut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/outer-front` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/outer-front/cut` | OK | OK | OK | OK |
| chained | models | `chained-rewrites/outer-front/uncut` | OK | OK | OK | OK |
| chained | models-direct | `chain-of-parts-before` | OK | OK | OK | OK |
| chained | models-direct | `chain-of-parts-before/outer-recorded-first` | LEAK | OK | OK | OK |
| chained | models-direct | `chain-of-parts-after` | OK | OK | OK | OK |
| chained | models-direct | `chain-of-parts-both-sides` | OK | OK | OK | OK |
| chained | models-direct | `chain-of-parts-that-are-pieces-of-the-marker` | OK | OK | OK | OK |
| chained | models-direct | `growth` | OK | OK | OK | OK |
| chained | models-direct | `growth/bound` | OK | OK | OK | OK |
| chained | privacy | `chained-rewrites/two-byte-part` | OK | OK | OK | OK |
| chained | privacy | `chained-rewrites/no-part` | OK | OK | OK | OK |

## Timing and memory

Raw output is in `timing/bench-final.txt` (benchmark at all three trees) and `timing/time-budget-tip.txt` (gated budget test at the tip). `timing/bench-raw.txt` holds the first-round numbers at 1d32e160.
- Benchmark: `BenchmarkRedactSecretEchoes`, mean of 3 runs per cell, run sequentially on a quiet 8-vCPU VM, F9 → R5 → tip.
- The gated budget test, `REDACT_ECHO_TIME_BUDGET=1 TestRedactSecretEchoesTimeBudget`, takes the best of 3 in one process. Its reference is F9's algorithm: one `ReplaceAll` per credential and per front.

**Shapes:**
- **chain:** a touching chain seven parts deep on each side, repeated. This is the v4 adversarial shape that took R5's 17 rounds.
- **prefixes:** credentials of one repeated byte that are prefixes of each other, plus short parts. This is the Aho–Corasick output worst case (fi-sec condition 3).
- **plain:** a log text holding one echo.
- **leftward:** a one-byte part chained from an echo at the end back to the start.
- **periodic:** eight half-message credentials of a two-byte pattern.
- **fan-left / fan-right:** parts of 1–5 bytes of the message's only byte on both sides of the marker.

**Benchmark:**

| Shape | MB | F9 ms | R5 ms | Tip ms | Tip/F9 | F9 B/B | R5 B/B | Tip B/B |
|---|--:|--:|--:|--:|--:|--:|--:|--:|
| chain | 1 | 15.0 | 234.1 | 55.9 | 3.73 | 1.81 | 6.01 | 2.03 |
| chain | 4 | 59.7 | 971.4 | 154.6 | 2.59 | 1.79 | 6.00 | 1.98 |
| chain | 16 | 245.7 | 6694.6 | 581.9 | 2.37 | 1.79 | 6.00 | 1.96 |
| prefixes | 1 | 8.9 | 180.9 | 65.8 | 7.39 | 1.34 | 6.01 | 2.02 |
| prefixes | 4 | 34.6 | 678.9 | 221.7 | 6.40 | 1.33 | 6.00 | 1.97 |
| prefixes | 16 | 156.9 | 2407.4 | 962.7 | 6.14 | 1.33 | 6.00 | 1.96 |
| plain | 1 | 0.8 | 33.1 | 1.2 | 1.58 | 1.00 | 6.01 | 1.47 |
| plain | 4 | 1.8 | 77.9 | 10.2 | 5.59 | 1.00 | 6.00 | 1.46 |
| plain | 16 | 27.9 | 304.1 | 54.2 | 1.95 | 1.00 | 6.00 | 1.46 |
| leftward | 1 | 3.2 | 45.7 | 62.8 | 19.37 | 3.00 | 6.01 | 2.02 |
| leftward | 4 | 18.5 | 135.1 | 252.5 | 13.64 | 3.00 | 6.00 | 1.97 |
| leftward | 16 | 83.9 | 590.7 | 931.2 | 11.09 | 3.00 | 6.00 | 1.96 |
| periodic | 1 | 4.9 | 243.6 | 118.3 | 24.39 | 0.00 | 70.01 | 3.47 |
| periodic | 4 | 18.6 | 804.9 | 445.0 | 23.89 | 0.00 | 70.00 | 3.46 |
| periodic | 16 | 79.3 | 3018.1 | 1314.6 | 16.58 | 0.00 | 70.00 | 3.46 |
| fan-left | 1 | 8.3 | 263.1 | 183.8 | 22.09 | 1.00 | 6.01 | 8.44 |
| fan-left | 4 | 30.4 | 693.5 | 754.2 | 24.80 | 1.00 | 6.00 | 8.40 |
| fan-left | 16 | 134.0 | 2707.6 | 2980.9 | 22.25 | 1.00 | 6.00 | 8.40 |
| fan-right | 1 | 7.4 | 233.4 | 182.3 | 24.50 | 1.00 | 6.01 | 8.44 |
| fan-right | 4 | 30.2 | 717.2 | 745.8 | 24.66 | 1.00 | 6.00 | 8.40 |
| fan-right | 16 | 126.5 | 2812.5 | 2954.8 | 23.36 | 1.00 | 6.00 | 8.40 |

The benchmark cells also include the garbage collection of the previous cells' large allocations. On this VM the cells varied up to about 2x between runs, for example R5 chain/16MB at 3.87 s in the first round and 6.69 s here.

**Gated time-budget test at the tip** (best of 3, same process; PASS):

| Shape | Tip 4 MB | Tip 16 MB | 16/4 | Reference (F9 algorithm) 16 MB | Tip / reference |
|---|--:|--:|--:|--:|--:|
| chain | 74.2 ms | 299.0 ms | 4.03 | 247.2 ms | 1.21 |
| prefixes | 113.0 ms | 452.9 ms | 4.01 | 135.7 ms | 3.34 |
| plain | 1.6 ms | 7.0 ms | 4.31 | 7.2 ms | 0.97 |
| leftward | 111.0 ms | 439.3 ms | 3.96 | 40.5 ms | 10.85 |
| periodic | 224.1 ms | 899.7 ms | 4.01 | 72.2 ms | 12.46 |
| fan-left | 720.3 ms | 2922.1 ms | 4.06 | 112.0 ms | 26.09 |
| fan-right | 735.6 ms | 2915.0 ms | 3.96 | 110.5 ms | 26.38 |

**Within 3x of F9:**
- The 16 MB adversarial chain message (the v4 shape) is within 3x of F9:
  - budget test: 1.21x;
  - benchmark: 2.37x;
  - first round, at 1d32e160: 270 vs 245 ms, 1.10x.
- The plain 16 MB message is within 3x of F9: 0.97x in the budget test.
- The other adversarial shapes are linear, with 16/4 between 3.9 and 4.1, but **not** within 3x of F9:
  - prefixes 3.3x;
  - leftward 10.9x;
  - periodic 12.5x;
  - fan 26x.

  F9 has no short-part rule at all (it does not mask those parts), and on those shapes it ran one replacement where the tip reads each part.

  Against R5 (benchmark, 16 MB):

  | Shape | R5 | Tip | Faster |
  |---|--:|--:|---|
  | prefixes | 2.41 s | 0.96 s | tip |
  | periodic | 3.02 s | 1.31 s | tip |
  | leftward | 0.59 s | 0.93 s | R5 |
  | fan | 2.71–2.81 s | 2.95–2.98 s | R5 |

  R5 is slightly faster on leftward and fan, and on fan it also allocates less (6.0 B/B against the tip's 8.4 B/B). The tip is order-independent and allocates less elsewhere.

**Peak memory at 16 MB** (fi-sec condition 3):
- Allocated per input byte, which is an upper bound on peak live memory: at most **8.40** at the tip (fan-left/right). Every other shape is at most 3.46.
- At R5 the figures were 6.0 to 70.0. At F9, 1.0 to 3.0.
- **Stated constant: 16 bytes per input byte**, asserted in the default suite at 1 MB for all 7 shapes (`TestRedactSecretEchoesMemoryIsLinearInTheInput`). It is derived from the parts:
  - five bitsets, 5/8 B;
  - the output, at most 4/3 B;
  - one matching table, at most 4 B times the longest piece;
  - the pending-anchor stack, at most 2·len(s)+1 entries of 4 B, block-rounded;
  - total at most 14 B plus O(1) (two 64 KB tries, 16 KB blocks).
- **V-cost round 3** saw at most 16 B/B on all 36 echo-replacer cases. The cases above 16 are end-to-end URL masking, EXISTING at F9.

## Proof (BASE 39234347 vs tip 1ec23c84)

**Toolchain.** Raw output is in `*/go-version.txt`, `*/go-env-CC.txt` and `*/gcc-version.txt`.
- `go version go1.26.10 linux/amd64`. This is the golang.org/toolchain module from proxy.golang.org; its h1 `5VAGHlY8yl8pTPVSNIez3SNMy6fWabs+QMR25f3oMT0=` matches sum.golang.org.
- `go env CC` = `/srv/fleet/work/tc/bin/gcc`. It is a wrapper around Ubuntu 24.04 gcc-13 13.3.0 .debs from the VM's mirror, unpacked without root.

**`go vet ./...`:** exit 0 at BASE and at the tip.

**`go test -race -count=1 -json` results:**

| Tree | models | privacy | server `-run 'Redact\|Privacy\|Secret\|Echo'` |
|---|---|---|---|
| BASE 39234347 | 554/0/0 | 74/0/0 | 1953/0/1 |
| Tip 1ec23c84 | 638/0/1 | 81/0/0 | 1961/0/1 |

- Cells are pass/fail/skip.
- The server skip at both trees is TestVideoContentRangeAndPrivacy (`TEST_REDIS_ADDR unset`). The models skip at the tip is the gated time-budget test.

**Transitions, BASE → tip** (`tip3/compare.json`):

| Transition | Count |
|---|--:|
| PASS_TO_FAIL | **0** |
| FAIL_TO_PASS | 0 |
| ABSENT_TO_FAIL | 0 |
| PASS_TO_ABSENT | 0 |
| PASS_TO_SKIP | 0 |
| ABSENT_TO_PASS | 99 |
| ABSENT_TO_SKIP | 1 (the gated time-budget test) |

No P2F reruns were needed.

**Archives:** unstripped `-json` gz in `base/` and `tip3/`. The tip's archive was captured at 1ec23c84. `tip/` (f9913327) and `tip2/` (ce968666) keep the earlier tips' runs, all with 0 failures.

**Prior probes** (sha256 4/4 OK, 208 cases; `probes/probes-208-tip3.tsv`):

| Tree | LEAK |
|---|--:|
| BASE | 136 |
| F9 | 66 |
| R5 | 66 |
| f9913327 | 66 |
| ce968666 | 66 |
| Tip 1ec23c84 | 66 |

- NEW: **0**. Changes from R5 to the tip: 0. LEAK did not rise.
- No case that is OK at R5 is LEAK at the tip.
- The BASE, F9 and R5 columns equal r5's archived columns cell for cell.

**gitleaks 8.30.1** (release sha256 verified), over 0c7f99bc..1ec23c84 (8 commits): 0 findings with the repo config and 0 with the built-in defaults (`gitleaks/gitleaks-tip3.txt`). There are 0 merges and 0 trailers. Before it was committed, `proof/ome32-r6/` itself was scanned with `gitleaks dir --max-archive-depth 2`, which decompresses the `-json` gz archives (about 28.8 MB scanned): 0 findings with the repo config and 0 with the defaults.

## Adversarial verifiers (`verifier/`)

**V-order: PASS at the tip.**
- The workflow agent was refused twice by its model's content filter before it did any work, so the lead ran V-order directly.
- Method (`verifier/vorder-summary.txt`, `vorder-check/`): a literal, slow oracle of the rule, compared with `redactSecretEchoes`. It ran on 29,921 random cases over a marker-rich alphabet, each in every recording order (913,378 runs).

| Tree | Orders differing from the oracle | Order-dependent cases |
|---|--:|--:|
| R5 | 73 (all keep more) | 1 |
| f9913327 | 0 | 0 |
| ce968666 | 0 | 0 |
| Tip 1ec23c84 | 0 | 0 |

- At the tip the result is the same with `-race`.
- The tip equals the rule's least fixed point in every order. NEW: 0. End-to-end paths are covered by the reds matrix and the 208 probe cases.

**V-cost: round 3 PASS at the tip.**

| Round | Tree | Cases | NEW | Closed by |
|---|---|--:|---|---|
| 1 | f9913327 | 16 | VC04 (25 B/B allocated on a leftward chain) | a15c343e (RED) → ce968666 (fix) |
| 2 | ce968666 | 26 | VC17–VC20, VC26 (fan-out, 20–38 B/B) | 524c26f6 (RED) → 1ec23c84 (fix) |
| 3 | 1ec23c84 | 36 | none | |

- Round 1 also flagged VC14 (17 B/B on long periodic pieces). It was not counted as NEW, but the same fix (ce968666, RED a15c343e) closed it.
- In round 3, no time ratio t16/t4 exceeds 6. Every echo-replacer case is ≤16 B/B and ≤8/6 growth.
- Three cases remain flagged as EXISTING, all end to end through `RedactCredentials`, where URL masking (not the echo replacer) adds the growth and allocation:
  - VC12: 20 B/B, F9 20, R5 25;
  - VC13: growth 2.24 and 32 B/B, identical at F9 and R5;
  - VC35: growth 1.94, F9 2.07. At R5 it masks the whole message because the fixed point hit its round cap.

## Open items / notes

- The repeated-prefix shape ("prefixes": six credentials of one repeated byte that are prefixes of each other, plus short parts, in a message of that byte) runs at 3.3x (budget test, best of 3; 6.1x in the noisier benchmark) of F9's time at 16 MB. That is above 3x. It is linear: six full KMP passes against F9's one effective `ReplaceAll`. It is faster than R5. The 3x budget is met on the touching-chain message (the v4 shape) and on the plain message.
- The full `-race` suite runs again before the fold onto the train, not in this run (fi-sec scoped proof a0fdc9f9).
- Cleanup: worktrees, the toolchain and scratch directories are removed after this commit.
