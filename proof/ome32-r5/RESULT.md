# OME-32 fix r5 (ECHO-ORDER-1): result

**Status: CHANGES_REQUIRED.** The 110-minute limit was reached with one direct-call leak class still open (see "Verifier 4").
- ECHO-ORDER-1 and the three follow-up classes found by the adversarial verifiers are closed. The four prior probes show NEW 0. PASS_TO_FAIL is empty and gitleaks reports 0.
- Verifier 4 found 15 NEW ids at the final tip 0c7f99bc compared with f9cbb8b6, all reached by calling `redactSecretEchoes` directly. It did not reach them end to end.
- The tested one-line fix is not committed.

Ids and LEAK/OK only. No credential-shaped value appears in this report.

## Branch and commits

Branch `ome-32/redact-fixfwd-r4`, fast-forwarded from e62eceb57492d15552ff7146113d2da385037364. Head: **0c7f99bc7e098c16ad4e7c15026c65c76ee46cbc**.

Author and committer on every commit are nik13 <oss@futureagi.com>, with no trailers and no merges. Every commit was pushed. Format-patch sha256s are in `gitleaks/formatpatch.txt`; the range e62eceb5..0c7f99bc has sha256 bd2820baf915a4fa73bd63ac5ba9563d90180314eedf6241d8b617b29f8a0251.

| Commit | Kind | What |
|---|---|---|
| d5f62501 | RED | Echo goes whole when an earlier, shorter credential is a piece of it (the E1/V27 tail and E2/V28 front shapes, n=1..3; the E4/V29 scheme-relative controls; plain URLs; overlapping echoes; a self-overlapping echo; order independence) |
| 6552b189 | fix | `redactSecretEchoes` marks every echo on the original text (one KMP pass per piece, overlaps included), then replaces each run once |
| 2bfc0ac6 | RED | Echo of a credential recorded after a scheme-relative rewrite (verifier 1 NEW class) |
| b7c2327c | fix | The parts around the marker in such a credential are matched too (fail closed past 16) |
| f5b47286 | RED | Short parts (<6 bytes) beside the earlier credential (verifier 2 NEW class) |
| 97f1fac9 | fix | A short part is marked where it touches an echo |
| 925be4ad | RED | Chained rewrites, any recording order, output growth bounded (verifier 3 NEW class) |
| 0c7f99bc | fix | Touching reaches a fixed point (<=17 rounds, fail closed); touching runs merge, so growth is <=8/6 |

## REDs, LEAK -> OK (`reds/matrix.tsv`, 105 ids, 7 trees plus FINAL -race)

LEAK cells per set, in tree order BASE / PREV / f9cbb8b6 / 6552b189 / b7c2327c / 97f1fac9 / FINAL / FINAL-race:

| Set | Ids | LEAK cells |
|---|--:|---|
| ECHO-ORDER-1 | 49 | 49 / 49 / 49 / 0 / 0 / 0 / 0 / 0 |
| Recorded after a rewrite | 14 | 14 / 14 / 0 / 14 / 0 / 0 / 0 / 0 |
| Short parts | 18 | 14 / 14 / 0 / 18 / 18 / 0 / 0 / 0 |
| Chained/growth | 24 | 18 / 18 / 1 / 22 / 22 / 20 / 0 / 0 |

- Every ECHO-ORDER-1 RED leaks at f9cbb8b6 and is OK at the final tip. The scheme-relative controls (E4/V29 shape) also leak at BASE.
- "privacy and models disagree": 0 at every tree.

## Proof (BASE 39234347 vs final tip 0c7f99bc)

- **Toolchain** (raw output in `*/go-version.txt` and `*/go-env-CC.txt`):
  - `go version go1.26.10 linux/amd64`. This is the golang.org/toolchain module from the Go proxy; its h1 hash matches sum.golang.org.
  - `go env CC` = `/srv/fleet/work/tc/bin/gcc`. It is a wrapper around the Ubuntu 24.04 gcc-13 13.3.0 .debs (from the VM's Ubuntu mirror), unpacked without root.
- **go vet ./...:** exit 0 at both trees.
- **`go test -race -count=1 -json` results:**

| Tree | Package | Pass | Fail | Skip |
|---|---|--:|--:|--:|
| Final tip | models | 634 | 0 | 0 |
| Final tip | privacy | 80 | 0 | 0 |
| Final tip | server, `-run 'Redact\|Privacy\|Secret\|Echo'` | 1961 | 0 | 1 |
| BASE | models | 554 | 0 | 0 |
| BASE | privacy | 74 | 0 | 0 |
| BASE | server, same filter | 1953 | 0 | 1 |

  - The skip is TestVideoContentRangeAndPrivacy, skipped at both trees because there is no Redis.
- **Archives:** unstripped -json gz under `base/` and `tip/`.
- **BASE to tip transitions** (`tip/compare.json`):

| Transition | Count |
|---|--:|
| PASS_TO_FAIL | **0** |
| FAIL_TO_PASS | 0 |
| ABSENT_TO_FAIL | 0 |
| PASS_TO_ABSENT | 0 |
| PASS_TO_SKIP | 0 |
| ABSENT_TO_PASS | 94 |

  - No P2F reruns were needed.
- **Prior probes** (sha256 OK, 4/4; `probes/`):

| | Count |
|---|--:|
| Cases | 208 |
| LEAK at BASE | 136 |
| LEAK at f9cbb8b6 | 66 |
| LEAK at final tip | 66 |
| NEW | **0** (list empty) |
| Changed from f9cbb8b6 to tip | 0 |

  - Results are identical at 6552b189, b7c2327c, 97f1fac9 and the tip.
- **gitleaks 8.30.1**, f9cbb8b6..0c7f99bc (11 commits): 0 findings with the repo config and 0 with the built-in defaults (`gitleaks/`).

## Adversarial verifiers (one per fix round, Opus 5.5)

| Verifier | Tree | Verdict | Finding | Closed by |
|---|---|---|---|---|
| 1 | 6552b189 | FAIL | NEW "stale secret" ids E05, E06, E08, E09, CUT02, CUT03, PV03 | b7c2327c |
| 2 | b7c2327c | FAIL | NEW short-part ids SP01, SP02, SP04, SP07, SP08, SP15, CUT-SP01, CUTF-SP01, PV2-SP01, PV2-SP02, MP02, MP04, MP05, MP06 | 97f1fac9 |
| 3 | 97f1fac9 | FAIL | NEW chained ids CH-E01/E02/E04/E09, CH-CUT-E01, CH-CUTF-E01, CH-E10/E12/E13, DT01/02/03/09/10/11, PV3-CH01/02/04, plus growth up to 3x (G01-G03) | 0c7f99bc |
| 4 | 0c7f99bc | **FAIL** | See below | open |

### Verifier 4

**What still passes at the final tip:**
- The earlier v1, v2 and v3 sets show NEW 0. The EXISTING leaks, which also LEAK at f9cbb8b6, are: P04, R01, SP05, SP06, SP13, SP19, CH-E06, CH-E11, DT06, DT13, DT14.
- Growth is <=8/6 on every row, with G01-G03 at about 1.0x.

**What fails:**
- **NEW at the final tip vs f9cbb8b6:**
  - AS01, AS03, AS04, AS05, AS06, AS07, AS09;
  - the order permutations PERM-AS01 (2 orders), PERM-AS03 (2), PERM-AS04 (3) and PERM-PM06 (1).

  All are direct `redactSecretEchoes` calls. The end-to-end versions EA01 and EA02 are OK.
- **Cause:** in `markTouching`'s after-sweep, a part already covered at an `endAt` anchor is skipped without setting `endAt[i+n]`. The next after-part in the chain then has no anchor, and 1-6 bytes survive. PM06's output also depends on part order.
- **Fix direction, tested in the verifier's scratch copy only:** set `endAt[i+n]` whenever the part matches at an anchor, even when already covered. With that change all 7 ids and all 422 orders are OK, with the same output in every order.

**Other verifier-4 concerns:**
- **Timing.** The fixed point costs up to 17 rounds x about 32 sweeps. A 16 MB adversarial message took 6.8-10.7 s at the tip, against <=79 ms at f9cbb8b6. Possible fixes: sweep only at span boundaries, or cap the message size.
- **Over-redaction.** A repeated short part next to an echo removes the whole run (OV01-OV03). This fails safe.

### Bounds at the final tip
- **Passes over s:**
  - at most 2 KMP passes per scanned credential: the first 8 always, then more only within echoScanBudget, otherwise the message goes whole;
  - at most 16 more KMP passes for long parts;
  - `markTouching` at most 17 rounds x (before + after sweeps per short part, <=32), each sweep O(n x <=7).
- **Output growth:** <=8/6, because every merged run holds an echo of at least 6 bytes.
- **Placeholder:** matching reads only the original text, and the output is built in one sweep. So a marker can never complete or create a match; the PH01-PH08, PP01 and PP02 cases are OK.

## Next step for r6 (not done here)
1. RED for AS01-AS09 and PM06 (direct calls).
2. The `endAt` fix in `markTouching`'s after-sweep.
3. Bound `markTouching` time, for example by sweeping only at span boundaries.
4. Re-run this proof.
