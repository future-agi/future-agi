# Differences between the Go scrubber and the Python scrubber

The Go package `recognize` ports the parts of Presidio 2.2.362 that
`futureagi/tracer/utils/pii_scrubber.py` uses for ingestion: the pattern
recognizers for the eight requested entities, the analyzer's de-duplication and
the anonymizer's default conflict handling. `ScanText` in `scan.go` ports
`scrub_pii_in_string`. The parity target is the `strings` layer of
`testdata/golden/expected.json`, checked byte for byte by `golden_test.go`.

The rule for every difference below is that Go redacts at least as much as
Python. The one exception is phone numbers, listed first.

## Go redacts less: phone numbers

**PHONE_NUMBER is not detected.** Presidio finds phone numbers with
`phonenumbers.PhoneNumberMatcher` (regions US, UK, DE, FE, IL, IN, CA, BR;
leniency 1; score 0.4). That is a library matcher with no regular expression of
its own, and no phone-number library is approved for this module yet.
`recognize/phone.go` is a hook that returns no findings until one is.

- Phone numbers in scanned values are stored as sent.
- Where a phone span would have contained or merged with another entity, the
  other entity is still redacted on its own.
- `golden_test.go` skips the 22 corpus strings whose expected findings include
  PHONE_NUMBER (`goldenPhoneSkips`) and fails if that list drifts from
  `expected.json`. The server test that sends the corpus through both
  receivers (`pkg/server/pii_scrub_test.go`) leaves out the same strings.
- Two of those strings are not written as phone numbers: `ssn-invalid-09`
  (`078-05-1120`, the voided sample SSN the SSN recognizer rejects) and `ssn-boundary-02`
  (`9005550123`). Python stores both as `<PHONE_NUMBER>`; Go stores them as
  sent.
- Closing this needs a phone-number library with a matcher, approved for
  this module, checked against these 22 strings.

## Ported exactly

These Python behaviours are reproduced, not approximated.

| Behaviour | How Go does it |
|---|---|
| `\b`, lookbehind and lookahead (RE2 has none) | Each pattern consumes exactly one rune of context before and after the original match, written as an explicit class. The text is wrapped in a NUL byte on each side so the context rune always exists. Leftmost-first matching then picks the same match, alternative and group bounds as Python's backtracking, including where the trailing condition forces backtracking (IPv4 octets, the IPv6 alternative order, the IBAN `{2,6}` repeat and optional groups). |
| Leading `\b` before a non-word character | IPv6 alternatives that start with `:` and email local parts that start with a symbol need a word rune before them; they are separate alternatives with that context class, in Python's order. |
| Trailing `\b` after `:` | IPv6 alternatives that end with `:` need a word rune after them; each alternative carries its own trailing class. |
| Credit-card `(?!1\d{12}(?!\d))` | Checked in code at the start of each candidate; a rejected start is retried one rune later. |
| IBAN group fallback (3, 2, 1) and resuming after the whole match | Same loop, on the submatch bounds. |
| IBAN checksum and country formats | Same mod-97 check; `regex_per_country` (70 countries) from `iban_patterns.py` 2.2.362, anchored at the start only (`re.match`) and case-sensitive, tried on the text and then upper-cased (score 1.0, then 0.5). |
| Crypto Base58Check and Bech32/Bech32m | Same decoding, checks and constants (BIP-173 generator, Bech32m constant `0x2BC830A3`). |
| `finditer` resumes at the end of a match that fails validation | Same; no shorter retry. |
| Crypto greedy tail with no boundaries | The pattern is used as is. |
| `remove_duplicates` | Same order and containment rule (logarithmic containment index). |
| Anonymizer merge, conflict, space-merge and clipping rules | Same steps on mutable spans, including Python's `list.remove` by value. |
| Space merge `^( )+$` with stdlib `re` | One or more U+0020, optionally followed by one final `"\n"` (Python's `$` matches before a final newline). |
| Code-point offsets | Go works in UTF-8 byte offsets throughout; the order of offsets is the same, so the output text is the same. |
| `int()` on non-ASCII decimal digits in the Luhn check | `digitValue` reads any Nd digit. |
| `str.upper()` of U+017F (long s) in the IBAN checks | `strings.ToUpper` maps it to `S` too; U+212A (Kelvin sign) stays itself and fails the checksum in both. |

## Go may differ, conservatively or not observably

| # | Item | Python | Go | Effect |
|---|---|---|---|---|
| 1 | Context-word score boost | spaCy lemmas raise scores near context words. | Not ported; findings carry the base score. | Scores only decide equal-span conflicts between different entities. Among the seven entities Go detects, no two can produce the same span (their first and last characters and digit counts differ), so the text is unchanged. `golden_test.go` compares spans, not scores. |
| 2 | Equal span, equal score, different entities | Winner depends on the string hash seed. | Analyzer order breaks the tie by entity name. | Deterministic; not reachable with the seven detected entities (see 1). |
| 3 | Unicode `\w`, `\d`, `\b` | The `regex` module's Unicode classes, Unicode version of `regex` 2026.1.15. | `\w` is letters, marks, Nd, Nl, Pc, U+200C, U+200D and Other_Alphabetic, from Go's Unicode tables; `\d` is Nd. | Pinned by the corpus for é, ü, CJK, combining marks next to a space, Arabic-Indic and fullwidth digits. Characters whose class changed between the two Unicode versions, and the exact `\w` definition in `regex` (marks and Other_Alphabetic in particular), are not pinned. |
| 4 | Case folding under IGNORECASE | Simple folding. | RE2 simple folding. | Pinned by the corpus for U+017F (long s) and U+212A (Kelvin sign). Both fold the same way; no other non-ASCII character folds into an ASCII class. |
| 5 | Email domain check | `tldextract` 5.3.1 with its Public Suffix List snapshot; private suffixes ignored. | `golang.org/x/net/publicsuffix` (the list compiled into the pinned `x/net`); private and implicit `*` rules are skipped by repeating the lookup on the parent suffix; labels are lower-cased and converted to punycode. The URL-style host extraction (`/`, `?`, `#`, last `@`, port, trailing dots) follows `tldextract`'s `lenient_netloc`. | A suffix present in one list snapshot but not the other changes the result for addresses under it. Pinned by the corpus: `co.uk`, upper case, an IDN label, `.invalid`, an IPv4 host, `#` in the local part. |
| 6 | IP address validation | `ipaddress.ip_address`, Python-version dependent. | `net/netip.ParseAddr`. | Both reject leading-zero IPv4 octets and accept IPv6 zones; pinned by the corpus for leading zeros, `fe80::`, `::`, `::ffff:192` and zone forms. Other edge forms are not pinned. |
| 7 | Regex timeout | A pattern that runs past 60 s is skipped (fails open). | RE2 runs in linear time; there is no timeout and nothing is skipped. | Go is stricter. |
| 8 | Text too long | spaCy raises E088 above `nlp.max_length` (1,000,000 by default); strict mode stores `[REDACTED: could not be scanned]`. | `ScanTextMaxRunes` = 1,000,000 code points, same comparison (`>`). | Same, provided spaCy counts code points (not pinned). |
| 9 | Undecodable text | `UnicodeError` (a lone surrogate). | Invalid UTF-8. | Both become `[REDACTED: could not be scanned]` in strict mode. |
| 10 | Many findings in one value | The anonymizer compares every finding with every other one. | Above 2,000 findings in one value, each maximal run of overlapping findings becomes one token. | Every character a finding covers is still replaced; only the token choice and the merging of adjacent findings can differ. |
| 11 | Internal failure | Strict mode raises `PIIScrubError` and the batch is retried. | A recovered panic gives `[REDACTED: could not be scanned]` in strict mode and is not cached. | Stricter for that value; the batch is kept. |

## Value layer and walk (`keys.go`, `value.go`, `pyjson.go`, `traces.go`)

These follow `_is_content_key` and `_scrub_value` in `pii_scrubber.py`, the
adapter prefixes of `create_otel_span.py`, and the collector-side scope rulings.
Every item redacts at least as much as Python. Rows 12 to 16 describe the
behaviour as built; they still await a review decision.

| # | Item | Python | Go | Effect |
|---|---|---|---|---|
| 12 | Media data URIs | A value that starts with a media data-URI prefix is kept. | Only a value that is, as a whole, one base64 data URI of `image/*`, `audio/*`, `video/*` or `application/octet-stream` keeps its payload; its header is scanned. Anything else, for example text after the payload, is scanned as text. | Go redacts more (corpus `attr-media-01`). |
| 13 | Lone surrogate in a JSON string | The string is scanned and the surrogate kept. | The string becomes `[REDACTED: could not be scanned]`. | Go redacts more. |
| 14 | Nesting depth | Refused when the recursion limit runs out (varies, somewhat below 500 levels). | Refused past 200 levels, counted across pdata nesting and JSON text inside strings; JSON text becomes `[REDACTED: could not be scanned]`, a pdata value is masked whole. | Go may mask values Python scans. |
| 15 | Renaming keys of a very large map | Keys are renamed in a dict. | A pdata map with more than 4096 keys that needs a key renamed is masked whole. When a map is rebuilt, repeated keys merge (first position, last value), as in a dict. | Go may mask values Python scans. |
| 16 | `Bytes` values | Not a `str`; left unchanged. | Valid UTF-8 is scrubbed like a string (media, JSON, then text) and stored as a Str; anything else becomes `[REDACTED: could not be scanned]`. | Go redacts more. |
| 17 | Per-value failure | `PIIScrubError`; the batch is retried. | The one value becomes `[REDACTED: could not be scanned]`; a failure of the walk itself refuses the request as retryable. | Stricter for that value; nothing is stored raw. |
| 18 | Collector-side scope | Content keys for span and resource attributes; every span event attribute value, with names kept. | The same, plus `span.input` and `span.output` (any letter case) and each span's status message. Span and event names are not scanned. | Go redacts more. |
