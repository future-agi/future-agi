// Package recognize finds personal data in text and replaces it with entity
// tokens.
//
// It ports the parts of Presidio 2.2.362 that the backend scrubber uses: the
// pattern recognizers for the eight requested entities, the analyzer's
// de-duplication and the anonymizer's default conflict handling. Offsets are
// UTF-8 byte offsets. Every known difference from the Python engine is listed
// in ../DIVERGENCES.md.
//
// There are two phone recognizers (see PhoneMatcher). The default,
// PhoneSuperset, masks a region-free superset of phone shapes. PhoneParity
// ports python-phonenumbers' matcher onto github.com/nyaruka/phonenumbers and
// runs only when an operator selects it.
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
// start, then longest first, then by entity name. This inspection API has no
// refusal result; ingest uses FindingBudget.Redact, not Analyze. It uses the
// default phone recognizer.
func Analyze(text string) []Finding {
	return AnalyzeWith(text, PhoneSuperset)
}

// AnalyzeWith is Analyze with the given phone recognizer.
func AnalyzeWith(text string, phone PhoneMatcher) []Finding {
	return removeDuplicates(findCandidates(text, phone))
}

const maxValueFindings = 10_000

// MaxRequestFindings bounds pre-deduplication candidate work across all leaves
// and projects of one export attempt. The near-16 MiB coding batch in the receiver
// tests needs over 65,000 candidates for namespace separators and numeric logs
// alone. Allow roughly one candidate per 210 wire bytes at the default body cap.
const MaxRequestFindings = 80_000

// UnscannableValue replaces text that cannot be scanned within the limits.
const UnscannableValue = "[REDACTED: could not be scanned]"

// RequestBudget protects a minimum for each redacting project. After spending
// its reserve a project draws from a common pool, in scan order. A finished
// project returns its unspent reserve to the pool (FindingBudget.Release). No
// text is shared. Use one cache per distinct project, sequentially. The zero
// value is for a single project.
type RequestBudget struct {
	used      int
	unclaimed int
	share     int
	pool      int
	reserved  bool
}

// NewRequestBudget sets aside one share per redacting project.
func NewRequestBudget(projects int) *RequestBudget {
	r := new(RequestBudget)
	r.ReserveProjects(projects)
	return r
}

// ReserveProjects sets aside a quarter of the unspent allowance, divided
// among the projects and rounded down, with a floor of one candidate each.
// Discard previous project budgets before reserving again.
func (r *RequestBudget) ReserveProjects(projects int) {
	projects = max(1, projects)
	left := MaxRequestFindings - r.used
	r.share = max(1, left/4/projects)
	// Never promise more one-candidate reserves than there are units left.
	r.unclaimed = min(projects, left)
	r.pool = left - r.unclaimed*r.share
	r.reserved = true
}

// Project allocates the next project's share. Even an extra cache cannot
// increase the global cap. A nil request gives a standalone project budget.
func (r *RequestBudget) Project() *FindingBudget {
	if r == nil {
		return new(FindingBudget)
	}
	if !r.reserved {
		r.ReserveProjects(1)
	}
	b := &FindingBudget{request: r}
	if r.unclaimed > 0 {
		b.remaining = r.share
		r.unclaimed--
	}
	return b
}

// FindingBudget counts candidate work in one project cache. Its zero value
// has the full request allowance. A nil budget enforces only the per-value
// limit. Neither budgets nor their caches are safe for concurrent use.
type FindingBudget struct {
	request   *RequestBudget
	remaining int
	used      int
}

// Release returns the unspent reserve to the request's common pool. Call it
// when the project has no more text to scan in this attempt; any later
// candidate of the project draws only from the pool. Releasing again, or
// releasing a nil or standalone budget, has no effect.
func (b *FindingBudget) Release() {
	if b == nil || b.request == nil {
		return
	}
	r := b.request
	r.pool = min(r.pool+b.remaining, MaxRequestFindings-r.used)
	b.remaining = 0
}

// Limit describes the result without retaining the text or reporting offsets.
type Limit uint8

const (
	WithinLimits Limit = iota
	RequestLimit
	ValueLimit
)

// admit charges one candidate immediately before validation or collection.
// The first candidate beyond either inclusive limit stops the walk without
// being validated or stored. There is no charge for initiating a scan.
func (b *FindingBudget) admit(work int) Limit {
	if work == maxValueFindings {
		return ValueLimit
	}
	if b == nil {
		return WithinLimits
	}
	switch {
	case b.request == nil:
		if b.used >= MaxRequestFindings {
			return RequestLimit
		}
	case b.request.used >= MaxRequestFindings:
		return RequestLimit
	case b.remaining > 0:
		b.remaining--
	case b.request.pool > 0:
		b.request.pool--
	default:
		return RequestLimit
	}
	if b.request != nil {
		b.request.used++
	}
	b.used++
	return WithinLimits
}

type scanPurpose uint8

const (
	contentScan scanPurpose = iota
	idScan
	idContentPhones
	metadataName   // content rules, except where an email address ends
	identifierScan // all recognizers except the unvalidated phone shape matcher
)

// id reports an end-user ID scan, which protects emitted tokens and UUIDs.
func (purpose scanPurpose) id() bool { return purpose == idScan || purpose == idContentPhones }

// Redact analyzes valid, length-checked text. Refusal discards the entire
// partial result, even in best-effort mode. The exact-limit case succeeds if
// there is no further candidate. It uses the default phone recognizer.
func (b *FindingBudget) Redact(text string) (string, Limit) {
	return b.RedactWith(text, PhoneSuperset)
}

// RedactWith is Redact with the given phone recognizer.
func (b *FindingBudget) RedactWith(text string, phone PhoneMatcher) (string, Limit) {
	return b.redactContent(text, contentScan, phone)
}

// RedactWithoutPhones is Redact without the phone recognizer. Every other
// recognizer runs and charges the budget as in Redact. It is for identifier
// values such as dated model ids, whose date digits form a phone shape that
// the reference matcher rejects as an invalid number.
func (b *FindingBudget) RedactWithoutPhones(text string) (string, Limit) {
	return b.redactContent(text, identifierScan, PhoneSuperset)
}

// RedactMetadataName is Redact for the suffix of a flattened metadata
// attribute name or a top-level key of the nested metadata. An address
// followed by more name segments ends at a '.' segment boundary
// (metadataEmailEnd) instead of being rejected whole.
func (b *FindingBudget) RedactMetadataName(text string) (string, Limit) {
	return b.RedactMetadataNameWith(text, PhoneSuperset)
}

// RedactMetadataNameWith is RedactMetadataName with the given phone recognizer.
func (b *FindingBudget) RedactMetadataNameWith(text string, phone PhoneMatcher) (string, Limit) {
	return b.redactContent(text, metadataName, phone)
}

func (b *FindingBudget) redactContent(text string, purpose scanPurpose, phone PhoneMatcher) (string, Limit) {
	found, reason := b.findings(text, purpose, phone)
	if reason != WithinLimits {
		return UnscannableValue, reason
	}
	return Anonymize(text, found), WithinLimits
}

// RedactID uses ID phone boundaries and the same work limits as Redact.
// Each overlapping run is signed over its entire original text. A nil signer
// uses plain entity tokens, never the original finding.
func (b *FindingBudget) RedactID(text string, sign func(string) string) (string, Limit) {
	return b.redactID(text, sign, idScan)
}

// RedactIDWithContentPhones keeps ID signing and token boundaries while
// recognizing bare phone numbers, as in content.
func (b *FindingBudget) RedactIDWithContentPhones(text string, sign func(string) string) (string, Limit) {
	return b.redactID(text, sign, idContentPhones)
}

func (b *FindingBudget) redactID(text string, sign func(string) string, purpose scanPurpose) (string, Limit) {
	found, reason := b.findings(text, purpose, PhoneSuperset)
	if reason != WithinLimits {
		return UnscannableValue, reason
	}
	return anonymizeID(text, found, sign), WithinLimits
}

func (b *FindingBudget) findings(text string, purpose scanPurpose, phone PhoneMatcher) ([]Finding, Limit) {
	work := 0
	var reason Limit
	found, ok := purpose.collectCandidatesWith(text, phone, func() bool {
		reason = b.admit(work)
		if reason != WithinLimits {
			return false
		}
		work++
		return true
	})
	if !ok {
		if reason == WithinLimits {
			// No admit refused, so the parity phone matcher ran out of tries
			// (phone.go). That depends only on the text, like the per-value
			// cap, so report it as one: callers then count and cache the mask.
			// The superset refuses only through admit and never gets here.
			reason = ValueLimit
		}
		return nil, reason
	}
	return removeDuplicates(found), WithinLimits
}

func findCandidates(text string, phone PhoneMatcher) []Finding {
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
	return phone.find(text, found)
}

// collectCandidates is collectCandidatesWith for the default phone recognizer.
func collectCandidates(text string, admit func() bool) ([]Finding, bool) {
	return collectCandidatesWith(text, PhoneSuperset, admit)
}

// collectCandidatesWith runs the streaming content scan with the chosen phone recognizer.
func collectCandidatesWith(text string, phone PhoneMatcher, admit func() bool) ([]Finding, bool) {
	return contentScan.collectCandidatesWith(text, phone, admit)
}

// collectCandidatesWith is the streaming ingest path. Unlike Analyze, it must
// be able to stop *before* checking a candidate or growing a result slice.
// Use the same patterns, validators, match order and body offsets as Analyze.
func (purpose scanPurpose) collectCandidatesWith(text string, phone PhoneMatcher, admit func() bool) ([]Finding, bool) {
	if text == "" {
		return nil, true
	}
	w := wrap(text)
	var out []Finding
	add := func(entity string, start, end int, score float64) {
		if score > 0 {
			out = append(out, Finding{Entity: entity, Start: start, End: end, Score: score})
		}
	}
	pattern := func(re *regexp.Regexp, entity string, score func(string) float64) bool {
		return eachMatch(w, re, false, func(_ []int, start, end int) int {
			if !admit() {
				return 0
			}
			add(entity, start-1, end-1, score(w[start:end]))
			return end
		})
	}
	hasDigit := strings.ContainsAny(text, "0123456789")
	if hasDigit {
		if !eachMatch(w, creditCardRE, false, func(_ []int, start, end int) int {
			if creditCardExcluded(w, start) {
				_, n := utf8.DecodeRuneInString(w[start:])
				return start + n
			}
			if !admit() {
				return 0
			}
			if luhnValid(w[start:end]) {
				add(EntityCreditCard, start-1, end-1, 1)
			}
			return end
		}) {
			return nil, false
		}
		for _, p := range ssnPatterns {
			if !pattern(p.re, EntitySSN, func(s string) float64 {
				if ssnInvalid(s) {
					return 0
				}
				return p.score
			}) {
				return nil, false
			}
		}
	}
	if purpose == metadataName && strings.Contains(text, "@") {
		// Resume after the address, so a following segment is scanned again.
		if !eachMatch(w, emailRE, false, func(_ []int, start, end int) int {
			if !admit() {
				return 0
			}
			if !emailHasDomain(w[start:end]) {
				end = metadataEmailEnd(w, start, end)
			}
			add(EntityEmail, start-1, end-1, 1)
			return end
		}) {
			return nil, false
		}
	} else if strings.Contains(text, "@") && !pattern(emailRE, EntityEmail, func(s string) float64 {
		if emailHasDomain(s) {
			return 1
		}
		return 0
	}) {
		return nil, false
	}
	if hasDigit && strings.Contains(text, ".") && !pattern(ipv4RE, EntityIP, ipScore(ipv4ScoreI1)) {
		return nil, false
	}
	if strings.Contains(text, ":") {
		i2 := len(out)
		if !pattern(ipv6RE, EntityIP, ipScore(ipv6ScoreI2)) {
			return nil, false
		}
		i2End := len(out)
		// :: itself validates. But if a stronger IPv6 finding already
		// covers it (including an exact match in source code), its literal
		// fallback cannot change any result. Both streams are in byte order.
		for pos := 0; ; {
			i := strings.Index(text[pos:], "::")
			if i < 0 {
				break
			}
			start := pos + i
			pos = start + 2
			for i2 < i2End && out[i2].End < pos {
				i2++
			}
			if i2 < i2End && out[i2].Start <= start {
				continue
			}
			if !admit() {
				return nil, false
			}
			add(EntityIP, start, pos, ipv6ScoreI3)
		}
	}
	if hasDigit {
		if !eachMatch(w, ibanRE, true, func(loc []int, start, end int) int {
			if !admit() {
				return 0
			}
			for g := 3; g >= 1; g-- {
				e := loc[2*g+1]
				if e-1 <= 0 {
					e = end
				}
				if e > start {
					if score := ibanValidate(w[start:e]); score > 0 {
						add(EntityIBAN, start-1, e-1, score)
						break
					}
				}
			}
			return end
		}) {
			return nil, false
		}
		for pos := 0; pos < len(text); {
			m := cryptoRE.FindStringIndex(text[pos:])
			if m == nil {
				break
			}
			if !admit() {
				return nil, false
			}
			start := pos + m[0]
			pos += m[1]
			if cryptoValid(text[start:pos]) {
				add(EntityCrypto, start, pos, 1)
			}
		}
	}
	if strings.ContainsAny(text, "-_") && !pattern(apiKeyRE, EntityAPIKey, func(string) float64 { return apiKeyScore }) {
		return nil, false
	}
	if purpose == identifierScan {
		return out, true
	}
	if phone == PhoneParity && !purpose.id() {
		return phone.collect(text, out, admit)
	}
	return purpose.collectPhones(text, out, admit)
}

// collectPhones runs the default superset content phone collector.
func collectPhones(text string, other []Finding, admit func() bool) ([]Finding, bool) {
	return contentScan.collectPhones(text, other, admit)
}

// collectPhones streams the union of qualifying windows. At each digit group
// the longest suffix of at most 15 digits covers all shorter qualifying
// suffixes ending there. A single pending range thus suffices even for a long
// chain of overlapping windows. Subtract protected ranges as each union range
// closes; neither a phone list nor a list of its fragments is built up front.
func (purpose scanPurpose) collectPhones(text string, other []Finding, admit func() bool) ([]Finding, bool) {
	digitCount := 0
	for _, r := range text {
		if unicode.IsDigit(r) {
			digitCount++
			if digitCount == phoneMinDigits {
				break
			}
		}
	}
	if digitCount < phoneMinDigits {
		return other, true
	}
	sort.Slice(other, func(i, j int) bool { return other[i].Start < other[j].Start })
	out := other
	next := 0
	var pending Finding
	emit := func() bool {
		from := pending.Start
		add := func(start, end int) bool {
			if !admit() {
				return false
			}
			out = append(out, Finding{Entity: EntityPhone, Start: start, End: end, Score: 0.4})
			return true
		}
		for next < len(other) && other[next].Start < pending.End {
			f := other[next]
			if from < f.Start && (from == pending.Start || strings.TrimFunc(text[from:f.Start], phoneSeparator) != "") {
				if !add(from, f.Start) {
					return false
				}
			}
			from = max(from, f.End)
			if from >= pending.End {
				break
			}
			next++
		}
		return from >= pending.End || add(from, pending.End)
	}
	type group struct{ start, end, digits int }
	var window [phoneMaxDigits]group
	n, digits := 0, 0
	push := func(g group) bool {
		if g.digits > phoneMaxDigits {
			n, digits = 0, 0
			return true
		}
		k := 0
		for digits+g.digits > phoneMaxDigits {
			digits -= window[k].digits
			k++
		}
		if k > 0 {
			n = copy(window[:], window[k:n])
		}
		window[n] = g
		n++
		digits += g.digits
		if digits >= phoneMinDigits {
			start := window[0].start
			if start >= pending.End {
				if !emit() {
					return false
				}
				pending.Start = start
			}
			pending.End = g.end
		}
		return true
	}
	var protected idSpanCursor
	protectedRE := protectedIDRE
	if purpose == idContentPhones {
		protectedRE = signedIDRE
	}
	for pos := 0; pos < len(text); {
		loc := phonePartRE.FindStringSubmatchIndex(text[pos:])
		if loc == nil {
			break
		}
		start, baseEnd, end := pos+loc[0], pos+loc[3], pos+loc[1]
		pos = end
		if baseEnd == end && phoneExcluded(text, start, end) {
			n, digits = 0, 0
			continue
		}
		if n > 0 {
			gap := text[window[n-1].end:start]
			if gap == "" || !phoneJoinable(gap) || strings.ContainsAny(text[start:baseEnd], "+＋") {
				n, digits = 0, 0
			}
		}
		g := group{start: start}
		firstDigit := start
		finishRun := func(last bool) bool {
			if purpose.id() && protected.contains(protectedRE, text, firstDigit, g.end) {
				n, digits = 0, 0
				return true
			}
			bare := baseEnd == end && firstDigit == g.start && (!last || g.end == end)
			wholeID := firstDigit == 0 && g.end == len(text)
			if purpose == idScan && bare && g.digits >= phoneMinDigits &&
				(wholeID || idAttachedRun(text, firstDigit, g.end)) {
				if n == 0 || !strings.ContainsAny(text[window[0].start:window[0].end], "+＋") {
					n, digits = 0, 0
					return true
				}
			}
			if last {
				g.end = end // keep closing bracket and extension with this run
			}
			return push(g)
		}
		for i, r := range text[start:baseEnd] {
			if !unicode.IsDigit(r) {
				continue
			}
			at := start + i
			if g.digits > 0 && g.end != at {
				if !finishRun(false) {
					return nil, false
				}
				g = group{start: at}
			}
			if g.digits == 0 {
				firstDigit = at
			}
			g.digits++
			g.end = at + utf8.RuneLen(r)
		}
		if !finishRun(true) {
			return nil, false
		}
		if baseEnd < end {
			n, digits = 0, 0
		}
	}
	if !emit() {
		return nil, false
	}
	return out, true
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
// match, as finditer resumes there. Returning zero stops iteration; eachMatch
// then returns false so the caller can discard an incomplete scan.
func eachMatch(w string, re *regexp.Regexp, sub bool, visit func(loc []int, start, end int) int) bool {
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
			return true
		}
		for i, v := range loc {
			if v >= 0 {
				loc[i] = v + base
			}
		}
		_, first := utf8.DecodeRuneInString(w[loc[0]:])
		_, last := utf8.DecodeLastRuneInString(w[:loc[1]])
		next := visit(loc, loc[0]+first, loc[1]-last)
		if next == 0 {
			return false
		}
		if next <= from {
			// Every caller resumes past the start of the body; a stall would
			// loop forever, so fail loudly instead (the caller masks the value).
			panic("recognize: pattern scan did not advance")
		}
		from = next
	}
	return true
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
