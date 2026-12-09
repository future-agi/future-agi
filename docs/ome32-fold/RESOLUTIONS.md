# OME-32 fold onto F10: resolutions

Base: F10, `fa/final10` @ 5b5eeb7725af90117ea67b740633e98dbeb46fb3.
Input: the 66 OME-32 patches after snapshot bdc06bd5 (`/srv/fleet/inputs/o32fold/patches/0001-0066`,
SHA256SUMS checked). Branch: `fa/final11-o32`.

## Summary

| Patches | Outcome |
|---|---|
| 0001-0020 | Skipped: already fully in F10 (one F10 commit per patch, listed below) |
| 0021-0066 | Applied in order with `git am -3`, 46 commits, no manual conflict resolution |

No redaction behaviour was dropped from either side, and no test was removed.

## 0001-0020: already in F10

F10 already carries the first 20 OME-32 commits. They came in through the FINAL line up to
31068b6aef, the counterpart of 0020. For each patch, `git patch-id --stable` of the patch file matches
`git show <F10 commit>`. The one exception is 0014; see below.

| Patch | F10 commit | patch-id (stable) | Match |
|---|---|---|---|
| 0001 | dd9ac9553c66 | e719a5188f07 | identical |
| 0002 | 022cf23cf90f | 042f1746ae65 | identical |
| 0003 | d3d69fff8437 | 95b3fe4ef410 | identical |
| 0004 | 1ce04d117baf | 7dfe4699c79b | identical |
| 0005 | e0685ce01eba | a1847134aad9 | identical |
| 0006 | 35f0b373ea61 | 40081bca690d | identical |
| 0007 | d67b52043c70 | ae517a5e2e1d | identical |
| 0008 | 276f20d7f5ba | d1571ad50a69 | identical |
| 0009 | f88cc61e1574 | e5fd686cb812 | identical |
| 0010 | 46a39b87e13a | d0f1b7145d4d | identical |
| 0011 | fdc28e6c9258 | 3d4d7785be5d | identical |
| 0012 | 4d7fe47e07d1 | 1ead4bc53cb8 | identical |
| 0013 | 726234d6510d | f5ff9e6ed647 | identical |
| 0014 | 0ba28be48fca | 1ff34cf370e2 | same change, see 0014 note |
| 0015 | a5ca1bcde695 | 47469255902b | identical |
| 0016 | 644b047a7412 | c0cd1cb72727 | identical |
| 0017 | c666ced3a0c6 | 5972fff1f435 | identical |
| 0018 | 2de85bc7f0b0 | ca95d7053047 | identical |
| 0019 | 76fe9db52742 | 0691cd62432e | identical |
| 0020 | 31068b6aef18 | c159eb41e9e2 | identical |

The F10 counterpart of 0001 has a different subject ("credentials stay out of ... (failing test)").
Its patch-id is the same as 0001's.

**0014** (`fix(gateway): redact the remaining raw upstream text ...`, F10 0ba28be48f): every file
has the same pre- and post-image blob as in the patch except `agentcc-gateway/internal/models/redact.go`.
F10's copy of that file also has FINAL's `IsSensitiveQueryParam` block from 85aaac91f6 ("drop a sig query
value from MCP tool-call span content"). If that 8-line block is removed from F10's post-image
(0ba28be48f:redact.go), the result hashes to c5970917c88a, which is the patch's own post-image blob. So
the change is fully present in F10, and the patch was skipped.

The `git am -3` conflict at 0003 in `internal/models/redact.go` (as seen in the DSX replay) comes
from this overlap: 0003 is already in F10 as d3d69fff84, with an identical patch-id.

## 0021-0066: applied

All 46 patches applied with `git am -3` in order, with each patch's message kept. Author and committer
were set to nik13 <oss@futureagi.com>. Six patches (0021-0026) had the author "Future AGI" in the input,
so the author was reset; their author dates were kept.

### `agentcc-gateway/internal/models/redact.go` (first touched by 0022)

- The patch pre-image f66f98326b86 is not in this repository. It is F10's redact.go
  (4145a0564a1b, unchanged since 31068b6aef) with FINAL's `IsSensitiveQueryParam` block removed.
  That content hashes exactly to f66f98326b8689c5ae721961807bb6ad65147f52. The blob was written to the
  object store so that `git am -3` could run a real 3-way merge.
- Kept: both sides. FINAL's `IsSensitiveQueryParam` (used by `internal/mcp/telemetry/content_url.go`
  for the exact-name `sig` match) plus every OME-32 redactor change from 0022 to 0066.
- Check: the tip's redact.go with the `IsSensitiveQueryParam` block removed hashes to 4fc5d21d0425,
  which is OME-32's final post-image of the file. Each of the 12 fold commits that touch
  redact.go still contains `func IsSensitiveQueryParam`.

### All other files

Every other file touched by 0021-0066 has a tip blob equal to the patch series' final post-image,
checked by comparing the last `index` line of each file across the series. No other file needed a merge.

## Post-fold fix: OME-32 redacted a scheme-relative password less fully than F10

An independent review of the fold (three read-only lanes plus an adversarial verifier) found that the
OME-32 code weakens one redaction FINAL already had. This comes from OME-32's own patch 0022
(`80152a0a7b` here, kept by 0026 / `829e6f8cee`), not from the fold.

- Shape: a scheme-relative URL right after a byte that ended a URL inside its query, with a sensitive
  query name inside its userinfo password, for example `...?view=ok<//svc:PRE!password=POST@host`.
- F10 (`RedactCredentials`) removes the whole password: `//svc:REDACTED@host`.
- The folded OME-32 query-tail recovery read `password=` as a query pair. It passed only the text before
  the name to the scheme-relative reader, which then saw no `@`. The output was
  `//svc:PRE!password=REDACTED`, so `PRE` went out as written.
- Sinks that call the shared redactor directly are affected, for example provider-health `last_error`
  (`internal/routing/healthmonitor.go`) and the stdout log handler (`internal/logredact/handler.go`).

Two commits on top of the fold keep both sides:

- `25a2d438308499f2d528c874255623a760db7a54` (RED test): `internal/models/redact_fold_f10_test.go`, five
  synthetic cases. All pass at F10 5b5eeb77 and all fail at the fold 67115e63.
- `b1b9a752f7f503654bacfed6160b73ba1da6007d` (fix): `internal/models/redact.go`, `RedactCredentials`
  query-tail branch, plus the helper `lastSchemeRelativeStart`. When a `//` (as is or JSON-escaped)
  comes before the sensitive name in that tail, the placeholder starts right after the `//`. The
  userinfo the scheme-relative reader finds in the whole word is recorded for the echo pass. OME-32's
  fail-closed tail (the value and the rest of the word go) still holds.
- Checks:
  - The `models`, `privacy`, `logredact`, `streaming`, `mcp/telemetry` and `routing` packages pass.
    This includes OME-32's exact-output tests and the work-count gates. The new helper is outside
    `redactSecretEchoes`' call graph, so the generated work-count copies are unchanged.
  - Probe matrix of 1890 cases: 7 query terminators × 9 sensitive names × 5 separators × 6 URL forms,
    including JSON-escaped `\/\/`, `#` and `/` in the password, and a `//` not at a word start.
    Synthetic markers only.
    - Unfixed fold: leaks in 306 cases where F10 is clean.
    - Fixed tip: 0 cases where it leaks and F10 is clean.
    - Total leaking cases: F10 1431, fixed tip 396 (shapes that also leak at F10).
