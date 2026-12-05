# Collector and Python scrubber differences

The reference is the strict ingestion scrubber with Presidio 2.2.362. The comparison is on stored text and typed values, not confidence scores. The golden tests require byte-identical string output (including tokens, whitespace and JSON spelling), except for the additional replacements listed below. An exception also fails if its output becomes identical to Python’s.

## Phone numbers

Python uses `PhoneNumberMatcher` from phonenumbers 9.0.26 at leniency 1 with region arguments `US`, `UK`, `DE`, `FE`, `IL`, `IN`, `CA`, `BR`. Those are the literal arguments, including the two non-ISO codes. Go uses a region-independent **superset of the phone shapes in the golden corpus**. It deliberately masks unassigned numbers rather than validating regional numbering plans. A later change replaces the shape matcher with libphonenumber parity.

- A base has 7–15 decimal digits. A leading plus is optional; spaces, dashes, dots and parentheses are accepted. The matcher also accepts horizontal tabs, slashes, square brackets, tilde variants, Unicode decimal digits, soft hyphens, zero-width spaces and word joiners. It accepts national and international forms without requiring a valid area code, country code, context word or word boundary.
- Extension digits do not count against the base limit. The extension marker and digits are part of the replacement, including `x`, `ext`, `ext.`, `extension`, `#` and `;ext=` forms.
- A continuous digit group is indivisible: a 16-digit numeric identifier does not become a phone by truncation. Whitespace or dial punctuation can separate numbers or groups of the same number. When grouping is ambiguous, overlapping 7–15 digit windows are combined, so two numbers joined by a slash or dash can become one token.
- Standalone ISO date shapes, clock fields and valid IPv4 addresses are excluded from phone candidates. Invalid octets and version labels do not exclude dotted phone shapes. Other recognizers still run. `phone-negative-date-01` and `phone-negative-order-id-01` stay unchanged. In `phone-negative-dotted-01`, the first four groups become `<IP_ADDRESS>` and the phone window also covers the final group.
- The base score is 0.4. Other entities keep their tokens on the bytes they cover, regardless of score. The rest of a qualifying phone window is masked even if the remaining digits alone would be too short. The replacement includes punctuation in that remainder; a gap made only of delimiters between two non-phone findings is left alone. For example, the phone-shaped local part in `mixed-contained-01` is covered by `<EMAIL_ADDRESS>`, not a second token. A distinct adjacent number can still match. The SSN validator declines `ssn-invalid-09`; it and `ssn-boundary-02` are both redacted as `<PHONE_NUMBER>`.

`golden_test.go` checks every strings input, including every reference phone finding: Go must cover its original UTF-8 byte range, even when a containing entity wins. The final text check keeps Python’s replacement tokens in place. `phone_test.go` exercises representative shapes across the region list; neither these examples nor the corpus establish equivalence to all metadata and candidate-extraction rules of the Python library.

### Additional replacements in the strings corpus

Each listed id allows **one additional phone token**, not an arbitrary different result. Its input byte range is pinned in the test; the Python-rendered text on both sides must remain byte-identical and no Python finding may intersect the added replacement.

| Input ids | Reason |
| --- | --- |
| `cc-lookahead-01` | The excluded card prefix is still a 13-digit phone shape. |
| `cc-sep-01`, `iban-sep-01` | Space-separated groups contain overlapping phone shapes. |
| `cc-trailing-01` | The phone window extends past the card into the trailing digit group. |
| `iban-absorb-01` | The phone window starts before the card and masks the leading digit group. |
| `ipv4-extra-octet-01`, `phone-negative-dotted-01` | The dotted phone shape extends past the address into the last digit group. |
| `ipv4-leading-zero-01`, `ipv4-nomatch-03` | The dotted groups form a phone shape, not a valid IPv4 address. |
| `phone-negative-version-01` | A version label does not exclude a dotted phone shape. |
| `crypto-eth-01` | An eight-digit run inside the alphanumeric identifier matches a phone shape. |
| `phone-adj-02`, `phone-adj-03`, `ssn-boundary-01`, `ssn-unicode-01` | A preceding letter does not exclude a phone shape. |
| `phone-reject-02` | Seven digits suffice without a regional validity check. |
| `ssn-invalid-01`, `ssn-invalid-02`, `ssn-invalid-03`, `ssn-invalid-04`, `ssn-invalid-05`, `ssn-invalid-06`, `ssn-invalid-07`, `ssn-invalid-08` | Nine digits still form a phone shape after SSN validation declines them. |

### Additional replacements in the values and attributes corpus

| Input ids | Reason |
| --- | --- |
| `attr-event-choice-01` | The collector treats gen_ai.choice as content. |
| `attr-media-01`, `value-media-audio-01`, `value-media-image-01`, `value-media-in-json-01`, `value-media-video-01` | Only a complete base64 media URI keeps its payload; trailing text is scanned. |
| `value-media-octet-01` | The media type must be exactly application/octet-stream. |
| `attr-messages-input-01`, `value-tool-args-01` | The phone-shaped matcher also masks the nine-digit sample rejected by Python. |

## Other recognition and anonymization details

- **Offsets and boundaries.** Findings use UTF-8 byte offsets rather than Python code-point offsets. Wrapped patterns consume one rune of context for lookaround and word boundaries, preserving leftmost-first alternatives and backtracking at the trailing boundary. Non-word initial or terminal characters (email symbols, IPv6 colons) carry the appropriate opposite context. The card pattern’s excluded 13-digit prefix is checked in code. IBAN checks capture groups 3, 2, 1, resumes after the whole match, and uses the 70-country prefix table plus mod-97, trying the original case before uppercase. Crypto keeps the greedy unbounded-by-word match, Base58Check and Bech32/Bech32m checks. Failed validation does not retry a shorter regex match.
- **Unicode.** Go implements `\w` with letters, marks, decimal digits, letter numbers, connector punctuation, joiners and Other_Alphabetic; `\d` and Luhn accept Unicode decimal digits. Unicode tables and case folding come from Go, not Python’s `regex` module. Long s and the Kelvin sign have corpus cases; the Unicode email and fullwidth card gates require full-token coverage. The corpus is not exhaustive for characters that change class between Unicode versions.
- **Validation libraries.** Email uses the embedded tldextract 5.3.1 suffix snapshot’s ICANN section, not private suffixes or an implicit wildcard for unknown TLDs. URL-style host extraction and case/IDN handling affect the result. IP validation uses `net/netip.ParseAddr`, not Python’s version-dependent `ipaddress`. Leading-zero IPv4 octets and IPv6 zone and compressed forms have corpus coverage.
- **Scores and ties.** Go does not run spaCy’s context-word booster. The inclusion threshold is zero. Other than phone’s explicit precedence rule, scores matter to output in equal-span cross-entity conflicts; a hash-seed-dependent Python tie has a deterministic entity-name tie break in Go.
- **Resolving findings.** After phone precedence, Go de-duplicates findings and applies Presidio’s same-type merge, cross-type conflict removal, space merge and right-to-left clipping. The space merge accepts ASCII spaces and the optional final newline allowed by Python’s `$`. If the merged span encloses another surviving span, Go keeps the trailing bytes of the merged span masked. With more than 2,000 findings, Go instead replaces each overlapping run with the token of its first finding. This retains no covered characters, but token choice and token count can differ.
- **Resource limits.** Go’s RE2 patterns have no Python-style timeout that skips a pattern. Strings over 1,000,000 code points become `[REDACTED: could not be scanned]` even in best-effort mode. Within that bound, invalid UTF-8 is masked in strict mode. A recovered scan panic also masks the value without caching the result.
- **Candidate work.** Ingest admits up to 10,000 candidates per text leaf and 80,000 per export attempt (about one per 210 bytes at the default 16 MiB body limit). The near-limit coding-batch fixture has 65,536 namespace separators and phone-shaped log fields plus ordinary contact details. Pattern matches that reach validation count even when validation fails; uncovered phone findings count before anonymization. The first candidate beyond either limit stops collection and masks the whole leaf, not its container. The candidates already processed remain charged. A per-value refusal depends only on the text, so its marker can be cached for the project. Each hit counts as a `value_cap` mask without rescanning. A request-budget refusal is not cached. Cache capacity is shared across projects (65,536 entries and 16 MiB of key text per attempt); misses are still scanned when the cache is full. Empty text, searches with no candidates and cache hits cost nothing even after exhaustion.
- **Project reserves and restarts.** For `N` distinct redacting projects, each reserves `max(1, floor(20,000 / N))` candidates. The rest of the 80,000 units are shared in scan order after a project spends its own reserve. All resource groups for a project reuse one cache and reserve. If authentication restarts, the receiver discards the old caches, rechecks the settings and scans with a fresh allowance. One restart permits at most 160,000 admitted candidates across both attempts. Only the accepted attempt reports masks, with separate counts for request and per-value limits.
- **IPv6 in source code.** Bare `::` is the valid IPv6 unspecified address. As in the reference, it is detected even in `std::vector`; removing all matches without a hex group would change stored text. A literal already covered by a stronger, validated IPv6 match needs no additional candidate. Thus the separator in this example costs one unit, not two. More than 10,000 such separators can still mask a whole leaf. Across distinct leaves, code and numeric logs can exhaust the request allowance even when the underlying content is not personal data.

## Values and collector scope

- JSON containers retain their original bytes when unchanged and no object repeated a key. When rewritten, order, separators, numeric representation and key collision suffixes follow the Python serializer and walk. A refused document (depth or integer digit limit) is masked; syntax errors take the raw-text path. A lone surrogate in a scanned string fails UTF-8 validation and is masked; the golden case pins this outcome rather than relying on decoder substitution.
- Only a whole base64 media data URI can keep its payload. The header is scanned. Python skips any string starting with the media prefix. Trailing text, nonmatching media types and invalid payloads are scanned in Go.
- Go caps nesting at 200 across native containers and JSON text inside strings, rather than relying on Python’s recursion limit. A native map with more than 4,096 keys is masked as a whole if it must be rebuilt, either to rename one of its keys or to relocate it after an ancestor key was renamed. Where a map is rebuilt, repeated names retain the first position and last value. These bounds may mask values Python can scan.
- Bytes selected for scanning become a scanned string if valid UTF-8, otherwise the unscannable marker. Native integers use the length and epoch-window guards; floats, booleans and null are not scanned as text. A per-value failure masks that value instead of retrying the batch; a walk-level failure refuses the request.
- Span and resource attributes use the content predicate, including adapter prefixes, `span.input`, `span.output` and collector content keys such as `gen_ai.choice`. Every event attribute value and the span status message are scanned. Top-level attribute names, span and event names, links and scope attributes are not rewritten. These rules apply at ingest, not to previously stored rows or their replay.
