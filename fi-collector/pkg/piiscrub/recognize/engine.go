// Package recognize finds personal data in text and replaces it with entity
// tokens.
//
// It ports the parts of Presidio 2.2.362 that the backend scrubber uses: the
// pattern recognizers for the eight requested entities, the analyzer's
// de-duplication and the anonymizer's default conflict handling. Offsets are
// UTF-8 byte offsets. Every known difference from the Python engine is listed
// in ../DIVERGENCES.md.
//
// Python's regex engine backtracks and has lookarounds and Unicode-aware \b,
// \w and \d; Go's regexp has none of these. Each pattern is therefore
// rewritten so that it consumes exactly one rune of context before and after
// the original match (see eachMatch), with explicit Unicode classes in place
// of \w and \d. The leftmost-first semantics of Go's regexp then pick the
// same match, alternative and group bounds that Python's backtracking picks.
package recognize

import (
	"fmt"
	"regexp"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Entity types reported in Finding.Entity.
const (
	EntityEmail      = "EMAIL_ADDRESS"
	EntityPhone      = "PHONE_NUMBER"
	EntityCreditCard = "CREDIT_CARD"
	EntitySSN        = "US_SSN"
	EntityIP         = "IP_ADDRESS"
	EntityIBAN       = "IBAN_CODE"
	EntityCrypto     = "CRYPTO"
	EntityAPIKey     = "API_KEY"
)

// Finding is one detected entity. Start and End are byte offsets into the
// analysed text; End is exclusive. Score is the recognizer score without the
// context-word boost (see DIVERGENCES.md).
type Finding struct {
	Entity     string
	Start, End int
	Score      float64
}

// Analyze returns the entities found in text, de-duplicated the way the
// analyzer de-duplicates them. The order is highest score first, then by
// start, then longest first, then by entity name.
func Analyze(text string) []Finding {
	return removeDuplicates(findCandidates(text))
}

// Limits apply to candidates before de-duplication, not just the tokens that
// survive conflict resolution. Every uncached scan costs at least one unit.
const (
	maxValueFindings   = 10_000
	maxRequestFindings = 4 * maxValueFindings
)

// UnscannableValue replaces text that cannot be scanned within the limits.
const UnscannableValue = "[REDACTED: could not be scanned]"

// FindingBudget counts work across scans in one request. The zero value is
// ready to use. It contains no text and is not safe for concurrent use.
// A nil budget enforces only the per-value limit.
type FindingBudget struct {
	used   int
	masked int
}

// MaskIfExhausted checks admission before looking up or processing a value.
// Each refusal counts one value, including a value encountered previously.
func (b *FindingBudget) MaskIfExhausted() bool {
	if b != nil && b.used == maxRequestFindings {
		b.masked++
		return true
	}
	return false
}

// MaskedValues counts refusals under either finding limit in this request.
func (b *FindingBudget) MaskedValues() int {
	if b == nil {
		return 0
	}
	return b.masked
}

// Redact analyzes valid, length-checked text and replaces its findings. A
// refused value returns the strict marker, never a partial scan result.
func (b *FindingBudget) Redact(text string) (string, bool) {
	if b.MaskIfExhausted() {
		return UnscannableValue, false
	}
	if b != nil {
		b.used++
	}
	found := findCandidates(text)
	fits := len(found) <= maxValueFindings
	if b != nil {
		additional := max(0, len(found)-1)
		remaining := maxRequestFindings - b.used
		b.used += min(additional, remaining)
		if !fits || additional > remaining {
			b.masked++
			return UnscannableValue, false
		}
	} else if !fits {
		return UnscannableValue, false
	}
	return Anonymize(text, removeDuplicates(found)), true
}

func findCandidates(text string) []Finding {
	if text == "" {
		return nil
	}
	w := wrap(text)
	var found []Finding
	found = findCreditCards(w, found)
	found = findSSNs(w, found)
	found = findEmails(w, found)
	found = findIPs(w, found)
	found = findIBANs(w, found)
	found = findCrypto(text, found)
	found = findAPIKeys(w, found)
	return findPhones(text, found)
}

// sentinel is the non-word byte placed before and after the text, so that the
// context rune every wrapped pattern consumes exists at both ends.
const sentinel = "\x00"

// wrap returns text between two sentinels. An offset in the wrapped text is
// the text offset plus one.
func wrap(text string) string {
	return sentinel + text + sentinel
}

// eachMatch runs re over the wrapped text w the way Python's finditer runs the
// original pattern over the text.
//
// re must consume exactly one rune of context before the original match (the
// body) and exactly one rune after it. visit gets the submatch indices (only
// when sub is set; nil otherwise) and the body bounds, all as offsets in w, and
// returns the offset in w where the scan resumes: the body end for a normal
// match, as finditer resumes there.
func eachMatch(w string, re *regexp.Regexp, sub bool, visit func(loc []int, start, end int) int) {
	for from := 1; from < len(w); {
		_, k := utf8.DecodeLastRuneInString(w[:from])
		base := from - k
		var loc []int
		if sub {
			loc = re.FindStringSubmatchIndex(w[base:])
		} else {
			loc = re.FindStringIndex(w[base:])
		}
		if loc == nil {
			return
		}
		for i, v := range loc {
			if v >= 0 {
				loc[i] = v + base
			}
		}
		_, first := utf8.DecodeRuneInString(w[loc[0]:])
		_, last := utf8.DecodeLastRuneInString(w[:loc[1]])
		next := visit(loc, loc[0]+first, loc[1]-last)
		if next <= from {
			// Every caller resumes past the start of the body; a stall would
			// loop forever, so fail loudly instead (the caller masks the value).
			panic("recognize: pattern scan did not advance")
		}
		from = next
	}
}

// scanPattern runs one wrapped pattern over w and keeps every match that check
// scores above zero. check gets the matched text and returns its final score,
// as validate_result and invalidate_result together decide it.
func scanPattern(w string, re *regexp.Regexp, entity string, check func(match string) float64, out []Finding) []Finding {
	eachMatch(w, re, false, func(_ []int, start, end int) int {
		if score := check(w[start:end]); score > 0 {
			out = append(out, Finding{Entity: entity, Start: start - 1, End: end - 1, Score: score})
		}
		return end
	})
	return out
}

// wordClass is the body of a regexp character class that matches a word
// character the way \w of Python's regex module does on str patterns:
// alphabetic characters (letters, letter numbers and Other_Alphabetic), marks,
// decimal digits, connector punctuation and the two joiners. isWord must
// accept exactly the same runes.
var wordClass = buildWordClass()

func buildWordClass() string {
	var b strings.Builder
	b.WriteString(`\p{L}\p{M}\p{Nd}\p{Nl}\p{Pc}\x{200C}\x{200D}`)
	for _, r := range unicode.Other_Alphabetic.R16 {
		writeClassRange(&b, rune(r.Lo), rune(r.Hi), rune(r.Stride))
	}
	for _, r := range unicode.Other_Alphabetic.R32 {
		writeClassRange(&b, rune(r.Lo), rune(r.Hi), rune(r.Stride))
	}
	return b.String()
}

func writeClassRange(b *strings.Builder, lo, hi, stride rune) {
	if stride == 1 {
		fmt.Fprintf(b, `\x{%X}-\x{%X}`, lo, hi)
		return
	}
	for r := lo; r <= hi; r += stride {
		fmt.Fprintf(b, `\x{%X}`, r)
	}
}

// wordRE and nonWordRE match one word rune and one non-word rune.
var (
	wordRE    = "[" + wordClass + "]"
	nonWordRE = "[^" + wordClass + "]"
)

// isWord reports whether r is a word character in the sense of wordClass.
func isWord(r rune) bool {
	if r < utf8.RuneSelf {
		return r == '_' || '0' <= r && r <= '9' || 'a' <= r && r <= 'z' || 'A' <= r && r <= 'Z'
	}
	return r == 0x200C || r == 0x200D ||
		unicode.In(r, unicode.L, unicode.M, unicode.Nd, unicode.Nl, unicode.Pc, unicode.Other_Alphabetic)
}

// digitValue returns the value of a decimal digit (general category Nd) the
// way Python's int() reads it. Unicode keeps decimal digits in runs of ten
// that start at zero, so the value is the distance from the start of the run,
// modulo ten.
func digitValue(r rune) int {
	if '0' <= r && r <= '9' {
		return int(r - '0')
	}
	start := r
	for unicode.IsDigit(start - 1) {
		start--
	}
	return int(r-start) % 10
}

// removeDuplicates is EntityRecognizer.remove_duplicates: drop exact
// duplicates and zero scores, sort by score (descending), start, and length
// (descending), and drop every finding contained in an already kept finding of
// the same entity. Ties that Python leaves to set order are broken by entity
// name so the result is deterministic.
func removeDuplicates(in []Finding) []Finding {
	uniq := make([]Finding, 0, len(in))
	seen := make(map[Finding]struct{}, len(in))
	for _, f := range in {
		if f.Score == 0 {
			continue
		}
		if _, dup := seen[f]; dup {
			continue
		}
		seen[f] = struct{}{}
		uniq = append(uniq, f)
	}
	if len(uniq) == 0 {
		return nil
	}
	sort.SliceStable(uniq, func(i, j int) bool {
		a, b := uniq[i], uniq[j]
		if a.Score != b.Score {
			return a.Score > b.Score
		}
		if a.Start != b.Start {
			return a.Start < b.Start
		}
		if la, lb := a.End-a.Start, b.End-b.Start; la != lb {
			return la > lb
		}
		return a.Entity < b.Entity
	})
	starts := make(map[string][]int)
	for _, f := range uniq {
		starts[f.Entity] = append(starts[f.Entity], f.Start)
	}
	index := make(map[string]*containIndex, len(starts))
	for entity, s := range starts {
		index[entity] = newContainIndex(s)
	}
	out := make([]Finding, 0, len(uniq))
	for _, f := range uniq {
		ix := index[f.Entity]
		if ix.covers(f.Start, f.End) {
			continue
		}
		ix.add(f.Start, f.End)
		out = append(out, f)
	}
	return out
}

// containIndex answers "is [start, end) inside one of the kept spans" in
// logarithmic time: a Fenwick tree over the distinct start offsets holds the
// largest end among kept spans, so a span is covered when some kept span with
// a start at or before its start ends at or after its end.
type containIndex struct {
	starts []int
	tree   []int
}

func newContainIndex(starts []int) *containIndex {
	s := append([]int(nil), starts...)
	sort.Ints(s)
	n := 0
	for i, v := range s {
		if i == 0 || v != s[n-1] {
			s[n] = v
			n++
		}
	}
	s = s[:n]
	tree := make([]int, n+1)
	for i := range tree {
		tree[i] = -1
	}
	return &containIndex{starts: s, tree: tree}
}

func (c *containIndex) covers(start, end int) bool {
	best := -1
	for i := sort.SearchInts(c.starts, start+1); i > 0; i -= i & -i {
		best = max(best, c.tree[i])
	}
	return best >= end
}

func (c *containIndex) add(start, end int) {
	for i := sort.SearchInts(c.starts, start) + 1; i < len(c.tree); i += i & -i {
		c.tree[i] = max(c.tree[i], end)
	}
}
