# OME-32 r6, step 0: prior art for masking many overlapping secrets in one pass

Ids and method only. No credential-shaped value appears here.

## The standard method

Three steps, in this order:

1. **Find every occurrence of every secret in the original text.** Each secret is searched for in the input as it arrived, never in text that has already been partly masked.
2. **Take the union of the covered intervals.** Overlapping and touching occurrences merge into one range.
3. **Write the output in one sweep.** Each merged range gets one placeholder, and the produced text is never scanned again.

Because the matcher reads only the original text, a placeholder can never complete or create a match. Because the ranges are merged before anything is written, the order in which secrets were registered cannot matter.

### Sources

- **GitHub Actions runner, `SecretMasker.MaskSecrets`.**
  https://github.com/actions/runner/blob/main/src/Sdk/DTLogging/Logging/SecretMasker.cs
  It works in three stages:
  - It collects `ReplacementPosition`s for every regex secret and every value secret over the input.
  - It sorts them by start. It merges a position into the current range when `Start <= current.End`, so both overlapping and touching positions merge.
  - It appends the text between ranges plus one `***` per range, in a single pass.

  Each value secret is located with its own `IndexOf` pass. That is one pass per secret, as in r5's `mark`, rather than a combined automaton.
- **Aho–Corasick automaton, the multi-pattern matcher.** It finds all occurrences of all patterns in one pass, in O(n + total pattern length + number of matches).
  - Aho, A. V.; Corasick, M. J. (1975). "Efficient string matching: an aid to bibliographic search". CACM 18(6):333–340. https://doi.org/10.1145/360825.360855
  - Overlapping vs leftmost match semantics, and the output blow-up when patterns are suffixes of each other: https://docs.rs/aho-corasick/latest/aho_corasick/enum.MatchKind.html and `find_overlapping_iter` in the same crate.
- **Knuth–Morris–Pratt matcher, single pattern.** It finds overlapping occurrences in O(n + m) with a border (failure) table. r5's `mark` already uses it, one pass per piece.
  - Knuth, D. E.; Morris, J. H.; Pratt, V. R. (1977). "Fast pattern matching in strings". SIAM J. Comput. 6(2):323–350. https://doi.org/10.1137/0206024
- **Go's `strings.Replacer`.** https://pkg.go.dev/strings#NewReplacer
  It shows what goes wrong without step 2. Its trie-based generic replacer takes leftmost, non-overlapping matches in argument order. A later, longer secret that overlaps an earlier match is therefore never seen whole. That is the ECHO-ORDER-1 failure mode.
- **Least fixed point of a monotone rule by worklist.** This is standard reachability, as in Kildall's dataflow worklist algorithm: each node is processed once when it first becomes true, so the cost is O(nodes + edges).
  - Kildall, G. A. (1973). "A unified approach to global program optimization". POPL '73. https://doi.org/10.1145/512927.512945

## How r5 compares

- **Step 1 is already met.** r5 runs one KMP pass per piece over the original text. The pieces are a credential, its front, and each long part around a marker.
  - Overlapping matches are included.
  - The number of passes is bounded by the existing `maxEchoSecrets` / `echoScanBudget` / `maxMarkedParts` caps, and the message is masked whole past them.
- **Steps 2 and 3 are already met.** r5 writes one marker per run of overlapping or touching marks, in one output sweep that never reads its own output.
- **The touching rule is the one thing outside the standard method.** A short part (under 6 bytes, or a piece of the marker) is marked only where it sits directly beside an echo. A part marked that way then anchors the next part. This is a closure, not a dictionary match:
  - a short part cannot be added to the step-1 dictionary, because it would mask ordinary words everywhere;
  - its intervals depend on other intervals.

  r5 computed the closure with repeated full sweeps until a fixed point, up to 17 rounds × 32 sweeps. That is the 6.8–10.7 s at 16 MB. Its "already covered, skip" shortcut also lost anchors, which is the open direct-call class (v4).
- **The standard fix for that piece** is to compute the least fixed point with a worklist. Each place an echo starts or ends is a node, and it is read once against a trie of the short parts. Every mark the rule allows is added, including one inside text that is already covered, so its own end or start still becomes an anchor. That is linear, independent of order, and not a loop over the message.

## Choice: (a), r5's matcher kept, with the touching closure made linear

**What the tip does:**
- It keeps r5's per-piece KMP passes and its exact dictionary: the same pieces, the same caps, the same fail-closed points.
- It replaces `markTouching`'s fixed-point rounds with the one-pass worklist closure described above. That closure applies the one-line `endAt` fix by construction, since every match at an anchor sets its far end.
- It stores marks as bitsets: start, end and covered, one bit per byte. The output is one sweep over the covered runs.

**Why not (b), a full Aho–Corasick rewrite:**
1. It would not remove the closure. The touching rule still needs a second stage after any matcher, so (b) is not less code.
2. An Aho–Corasick automaton's memory is proportional to the total dictionary length. With nested and decoded spellings, that dictionary can be several times the input. KMP needs memory only for the longest single piece, plus the bitsets.
3. r5's pass count is already bounded by the existing caps, so the matcher was never the super-linear part.

fi-sec ACK conditions (1) and (2) are written for (b). (2) holds here anyway: the marks are unioned before any marker is written, the output is one sweep, and the produced text is never re-scanned. (1) holds trivially: the dictionary is r5's, unchanged. The spellings are listed in RESULT.md.
