package recognize

import (
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/nyaruka/phonenumbers"
)

// This file is the PhoneParity recognizer, which runs only when the operator
// selects it (see PhoneMatcher); the default is phone_superset.go.
//
// Presidio's PhoneRecognizer runs python-phonenumbers' PhoneNumberMatcher at
// leniency 1 (VALID) once per default region and scores every match 0.4.
// github.com/nyaruka/phonenumbers parses and validates numbers but has no
// matcher: its NewPhoneNumberMatcher is an unimplemented stub. This file
// therefore ports the matcher: candidate extraction, the date, time-stamp,
// bracket and publication-page filters, the rule about the characters next
// to a number and the inner-match splits. The library decides only what
// Python's parse and the VALID checks decide, except the national-prefix
// check, which is ported in phone_national_prefix.go because the library's
// version never fails. Python's \d, \s and \w are Unicode-aware on str
// patterns and Go's are ASCII-only, so the patterns below spell out Unicode
// classes.

const phoneScore = 0.4

// phoneMaxTries is the matcher's default max_tries. After this many failed
// candidates a region pass stops looking, even if the text goes on.
const phoneMaxTries = 65535

// phoneRegions are Presidio's default regions (US, UK, DE, FE, IL, IN, CA and
// BR) without FE. UK and FE are not region codes, so for either the parser
// accepts only numbers written with a plus sign, and both passes find the
// same numbers. US and CA stay separate passes because the parser strips
// national prefixes using the default region's own metadata.
var phoneRegions = [...]string{"US", "UK", "DE", "IL", "IN", "CA", "BR"}

const (
	phoneOpening   = "(\\[（［"
	phoneClosing   = ")\\]）］"
	phoneNonParens = "[^" + phoneOpening + phoneClosing + "]"
	phoneLeadChars = "([（［" + phonenumbers.PLUS_CHARS
)

// pySpace is the body of a character class that matches Python's \s on str
// patterns: every character for which str.isspace() is true.
const pySpace = `\t-\r\x1c-\x20\x85\xa0\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`

var (
	phoneCandidateRE  = regexp.MustCompile(phoneCandidatePattern())
	phoneBracketsRE   = regexp.MustCompile(`^(?:[` + phoneOpening + `])?(?:` + phoneNonParens + `+[` + phoneClosing + `])?` + phoneNonParens + `+(?:[` + phoneOpening + `]` + phoneNonParens + `+[` + phoneClosing + `]){0,3}` + phoneNonParens + `*$`)
	phonePubPagesRE   = regexp.MustCompile(`\p{Nd}{1,5}-+\p{Nd}{1,5}[` + pySpace + `]{0,4}\(\p{Nd}{1,4}`)
	phoneSlashDateRE  = regexp.MustCompile(`(?:(?:[0-3]?\p{Nd}/[01]?\p{Nd})|(?:[01]?\p{Nd}/[0-3]?\p{Nd}))/(?:[12]\p{Nd})?\p{Nd}{2}`)
	phoneTimeStampRE  = regexp.MustCompile(`[12]\p{Nd}{3}[-/]?[01]\p{Nd}[-/]?[0-3]\p{Nd} +[0-2]\p{Nd}$`)
	phoneTimeSuffixRE = regexp.MustCompile(`^:[0-5]\p{Nd}`)
)

// phoneInnerREs split a candidate that is not itself a valid number, in the
// upstream order: slash, opening parenthesis, a hyphen with white space on
// one side, a wide dash, a full stop, white space. Group 1 is the next number.
var phoneInnerREs = [...]*regexp.Regexp{
	regexp.MustCompile(`/+(.*)`),
	regexp.MustCompile(`(\([^(]*)`),
	regexp.MustCompile(`(?:[` + pySpace + `]-|-[` + pySpace + `])[` + pySpace + `]*(.+)`),
	regexp.MustCompile("[‒-―－][" + pySpace + "]*(.+)"),
	regexp.MustCompile(`\.+[` + pySpace + `]*([^.]+)`),
	regexp.MustCompile(`[` + pySpace + `]+([^` + pySpace + `]+)`),
}

// phoneCandidatePattern is the matcher's PATTERN: at most two leading
// brackets or plus signs, at most 21 digit blocks of up to 20 digits with at
// most four punctuation characters between them, and an optional extension.
// The library's punctuation and plus sets are the same as Python's.
func phoneCandidatePattern() string {
	punct := "[" + phonenumbers.VALID_PUNCTUATION + "]{0,4}"
	digits := `\p{Nd}{1,` + strconv.Itoa(phonenumbers.MAX_LENGTH_FOR_NSN+phonenumbers.MAX_LENGTH_COUNTRY_CODE) + `}`
	lead := "[" + phoneOpening + phonenumbers.PLUS_CHARS + "]"
	return `(?i)(?:` + lead + punct + `){0,2}` + digits + `(?:` + punct + digits + `){0,20}(?:` + phoneExtnPattern() + `)?`
}

// phoneExtnPattern is python-phonenumbers' extension pattern for matching
// (not parsing). The library only has an older one with up to 7 digits.
func phoneExtnPattern() string {
	digits := func(n int) string { return `(\p{Nd}{1,` + strconv.Itoa(n) + `})` }
	const (
		beforeLabel = "[  \\t,]*"
		afterLabel  = "[:\\.．]?[  \\t,-]*"
		explicit    = "(?:e?xt(?:ensi(?:ó?|ó))?n?|ｅ?ｘｔｎ?|доб|anexo)"
		ambiguous   = "(?:[xｘ#＃~～]|int|ｉｎｔ)"
	)
	return phonenumbers.RFC3966_EXTN_PREFIX + digits(20) + "|" +
		beforeLabel + explicit + afterLabel + digits(20) + "#?|" +
		beforeLabel + ambiguous + afterLabel + digits(9) + "#?|" +
		"[- ]+" + digits(6) + "#"
}

// phoneDigitFloor is the fewest digits a valid number can have: the shortest
// national significant number that any metadata entry allows. A candidate
// with fewer digits (ASCII letters count too: the parser may read them as
// keypad digits) fails is_valid_number in every region. It is neither parsed
// nor charged, which gives the same output as parsing it.
var phoneDigitFloor = phoneMinNationalLength()

func phoneMinNationalLength() int {
	coll, err := phonenumbers.MetadataCollection()
	if err != nil || len(coll.GetMetadata()) == 0 {
		return phonenumbers.MIN_LENGTH_FOR_NSN
	}
	floor := math.MaxInt
	for _, md := range coll.GetMetadata() {
		lengths := md.GetGeneralDesc().GetPossibleLength()
		if len(lengths) == 0 {
			// Without a length list only the pattern limits the length.
			return phonenumbers.MIN_LENGTH_FOR_NSN
		}
		floor = min(floor, int(slices.Min(lengths)))
	}
	return max(floor, phonenumbers.MIN_LENGTH_FOR_NSN)
}

type phoneResult uint8

const (
	phoneNone phoneResult = iota
	phoneFound
	phoneRefused // the budget refused a candidate: discard the scan
)

// phoneScan is one text's parity scan across all region passes. A distinct
// candidate span is charged once, when it first reaches the parser, however
// many passes parse it. A distinct match is reported once.
type phoneScan struct {
	text       string
	admit      func() bool
	candidates map[int][2]int
	charged    map[[2]int]struct{}
	found      map[[2]int]struct{}
	verdicts   map[phoneVerdictKey]bool
}

// phoneVerdictKey caches a parse-and-validate verdict. It depends only on the
// candidate text and the default region; region "+" holds verdicts that hold
// for every region.
type phoneVerdictKey struct{ region, candidate string }

// phonePass is one PhoneNumberMatcher: one default region with its own count
// of remaining tries. plusOnly marks a region the library does not know.
type phonePass struct {
	*phoneScan
	region   string
	plusOnly bool
	tries    int
}

// findPhonesParity is collectPhonesParity without a budget or try limit,
// for Analyze (which has no refusal result).
func findPhonesParity(text string, out []Finding) []Finding {
	out, _ = scanPhonesParity(text, out, func() bool { return true }, math.MaxInt)
	return out
}

// collectPhonesParity appends a finding for each distinct match of the region
// passes, scored like every other finding: de-duplication and the anonymizer
// resolve overlaps with other entities. A false result means the budget
// refused a candidate, or a region pass ran out of tries before it had
// searched the whole text; the caller discards the whole scan.
func collectPhonesParity(text string, out []Finding, admit func() bool) ([]Finding, bool) {
	return scanPhonesParity(text, out, admit, phoneMaxTries)
}

// scanPhonesParity is collectPhonesParity with maxTries tries per region pass.
func scanPhonesParity(text string, out []Finding, admit func() bool, maxTries int) ([]Finding, bool) {
	if strings.IndexFunc(text, unicode.IsDigit) < 0 {
		return out, true
	}
	s := &phoneScan{text: text, admit: admit}
	for _, region := range phoneRegions {
		p := phonePass{
			phoneScan: s,
			region:    region,
			plusOnly:  phonenumbers.GetCountryCodeForRegion(region) == 0,
			tries:     maxTries,
		}
		for index := 0; ; {
			start, end, r := p.find(index)
			if r == phoneRefused {
				return nil, false
			}
			if r == phoneNone {
				break
			}
			key := [2]int{start, end}
			if _, dup := s.found[key]; !dup {
				if s.found == nil {
					s.found = make(map[[2]int]struct{})
				}
				s.found[key] = struct{}{}
				out = append(out, Finding{Entity: EntityPhone, Start: start, End: end, Score: phoneScore})
			}
			// The matcher resumes at the end of its last match.
			index = end
		}
	}
	return out, true
}

// find is the matcher's _find: the next match at or after index. Python's
// loop ends silently once the tries run out, so any text after that point is
// never searched and failing filler can hide a number. Here a candidate that
// is left when the tries run out refuses the scan instead.
func (p *phonePass) find(index int) (int, int, phoneResult) {
	for {
		start, end, ok := p.candidateAfter(index)
		if !ok {
			return 0, 0, phoneNone
		}
		if p.tries <= 0 {
			return 0, 0, phoneRefused
		}
		candidate := p.text[start:end]
		// A slash or backslash before an "x" starts a second number's
		// extension, as in "(530) 583-6985 x302/x2303".
		if cut := phonenumbers.SECOND_NUMBER_START_PATTERN.FindStringIndex(candidate); cut != nil {
			candidate = candidate[:cut[0]]
		}
		// An earlier region pass already emitted this exact span. When the
		// candidate has no inner-split separator, extractInnerMatch cannot
		// produce any sub-match, and when remaining tries exceed the rest of
		// the text this candidate cannot exhaust the try limit.
		candEnd := start + len(candidate)
		if _, already := p.found[[2]int{start, candEnd}]; already && !phoneHasInnerSplit(candidate) && p.tries > len(p.text)-candEnd {
			index = candEnd
			continue
		}
		if s, e, r := p.extractMatch(candidate, start); r != phoneNone {
			return s, e, r
		}
		index = start + len(candidate)
		p.tries--
	}
}

// candidateAfter returns the leftmost match of the candidate pattern at or
// after index. A match can only begin with a digit, a bracket or a plus
// sign, and the pattern looks at nothing before its match, so searching from
// the first such rune gives the same match. Every region pass asks for
// mostly the same positions; cache the answer by that rune's offset so that
// the regular expression runs once per position, not once per pass.
func (s *phoneScan) candidateAfter(index int) (int, int, bool) {
	i := strings.IndexFunc(s.text[index:], phoneCanStart)
	if i < 0 {
		return 0, 0, false
	}
	from := index + i
	if m, ok := s.candidates[from]; ok {
		return m[0], m[1], m[0] >= 0
	}
	m := [2]int{-1, -1}
	if loc := phoneCandidateRE.FindStringIndex(s.text[from:]); loc != nil {
		m = [2]int{from + loc[0], from + loc[1]}
	}
	if s.candidates == nil {
		s.candidates = make(map[int][2]int)
	}
	s.candidates[from] = m
	return m[0], m[1], m[0] >= 0
}

func phoneCanStart(r rune) bool {
	return unicode.IsDigit(r) || strings.ContainsRune(phoneLeadChars, r)
}

// phoneHasInnerSplit reports whether s contains any character that one of
// phoneInnerREs can split on.
func phoneHasInnerSplit(s string) bool {
	for _, r := range s {
		if r == '/' || r == '(' || r == '-' || r == '.' ||
			(r >= '\u2012' && r <= '\u2015') || r == '\uff0d' ||
			(r >= 0x1c && r <= 0x1f) || unicode.IsSpace(r) {
			return true
		}
	}
	return false
}

// extractMatch is _extract_match: the filters, then the whole candidate,
// then the numbers inside it.
func (p *phonePass) extractMatch(candidate string, offset int) (int, int, phoneResult) {
	// Skip a match that is more likely to be a date.
	if phoneSlashDateRE.MatchString(candidate) {
		return 0, 0, phoneNone
	}
	// Skip a time stamp followed by its minutes.
	if phoneTimeStampRE.MatchString(candidate) && phoneTimeSuffixRE.MatchString(p.text[offset+len(candidate):]) {
		return 0, 0, phoneNone
	}
	if r := p.parseAndVerify(candidate, offset); r != phoneNone {
		return offset, offset + len(candidate), r
	}
	return p.extractInnerMatch(candidate, offset)
}

// extractInnerMatch is _extract_inner_match. For the first split of each
// kind it also tries the text before the split. Every failed attempt uses up
// a try, as upstream. Upstream also stops silently when the tries run out
// here; a split left untried refuses the scan, as in find. find alone would
// not notice, because it resumes after this candidate.
func (p *phonePass) extractInnerMatch(candidate string, offset int) (int, int, phoneResult) {
	for _, re := range phoneInnerREs {
		loc := re.FindStringSubmatchIndex(candidate)
		first := true
		for loc != nil && p.tries > 0 {
			if first {
				group := phoneTrimEnd(candidate[:loc[0]])
				if r := p.parseAndVerify(group, offset); r != phoneNone {
					return offset, offset + len(group), r
				}
				p.tries--
				first = false
			}
			group := phoneTrimEnd(candidate[loc[2]:loc[3]])
			if r := p.parseAndVerify(group, offset+loc[2]); r != phoneNone {
				return offset + loc[2], offset + loc[2] + len(group), r
			}
			p.tries--
			// Search again from one character after this split's start.
			_, size := utf8.DecodeRuneInString(candidate[loc[0]:])
			next := loc[0] + size
			loc = re.FindStringSubmatchIndex(candidate[next:])
			for i := range loc {
				if loc[i] >= 0 {
					loc[i] += next
				}
			}
		}
		if loc != nil {
			return 0, 0, phoneRefused
		}
	}
	return 0, 0, phoneNone
}

// parseAndVerify is _parse_and_verify at leniency VALID.
func (p *phonePass) parseAndVerify(candidate string, offset int) phoneResult {
	// Formatting that shows the candidate is not a phone number: unbalanced
	// brackets, or a publication page range such as "211-227 (2003".
	if !phoneBracketsRE.MatchString(candidate) || phonePubPagesRE.MatchString(candidate) {
		return phoneNone
	}
	// Skip numbers next to a Latin letter (abc8005001234, 8005001234def) or
	// to "%" or a currency symbol. A leading bracket or plus sign shields
	// the number from the character before it.
	if offset > 0 {
		if first, _ := utf8.DecodeRuneInString(candidate); !strings.ContainsRune(phoneLeadChars, first) {
			if prev, _ := utf8.DecodeLastRuneInString(p.text[:offset]); phoneBadNeighbour(prev) {
				return phoneNone
			}
		}
	}
	if end := offset + len(candidate); end < len(p.text) {
		if next, _ := utf8.DecodeRuneInString(p.text[end:]); phoneBadNeighbour(next) {
			return phoneNone
		}
	}
	if phoneDigitCount(candidate) < phoneDigitFloor {
		return phoneNone
	}
	if !p.charge(offset, len(candidate)) {
		return phoneRefused
	}
	if p.verify(candidate) {
		return phoneFound
	}
	return phoneNone
}

// verify parses a candidate for this pass's region and applies the VALID
// checks. The verdict depends only on the candidate text and the region, so
// a repeat (the groups of a card number, or the same contact twice) reuses it.
func (p *phonePass) verify(candidate string) bool {
	if p.plusOnly && !strings.ContainsAny(candidate, phonenumbers.PLUS_CHARS) {
		// For a region it does not know, the parser rejects any number
		// without a plus sign.
		return false
	}
	if v, ok := p.verdicts[phoneVerdictKey{"+", candidate}]; ok {
		return v
	}
	key := phoneVerdictKey{p.region, candidate}
	if v, ok := p.verdicts[key]; ok {
		return v
	}
	number, err := phonenumbers.ParseAndKeepRawInput(phoneParseInput(candidate), p.region)
	// Use our national-prefix check (see phone_national_prefix.go).
	v := err == nil &&
		phonenumbers.IsValidNumber(number) &&
		phonenumbers.ContainsOnlyValidXChars(number, candidate) &&
		phoneNationalPrefixPresentIfRequired(number)
	if err == nil && number.GetCountryCodeSource() == phonenumbers.PhoneNumber_FROM_NUMBER_WITH_PLUS_SIGN {
		// After a leading plus the parser takes the country and the metadata
		// from the number, not from the default region, so every pass would
		// reach this verdict.
		key.region = "+"
	}
	if p.verdicts == nil {
		p.verdicts = make(map[phoneVerdictKey]bool)
	}
	p.verdicts[key] = v
	return v
}

// charge admits a candidate span the first time any pass parses it. Charging
// per pass would cost seven units for every number in the text.
func (s *phoneScan) charge(start, n int) bool {
	key := [2]int{start, start + n}
	if _, ok := s.charged[key]; ok {
		return true
	}
	if !s.admit() {
		return false
	}
	if s.charged == nil {
		s.charged = make(map[[2]int]struct{})
	}
	s.charged[key] = struct{}{}
	return true
}

// phoneParseInput prepares a candidate for the library's parser so that it
// sees what Python's parse sees. Python strips trailing characters other
// than letters, numbers and "#" itself; the library's pattern for this is
// Java class syntax that RE2 reads differently, so it never strips. Python
// also matches extension labels regardless of case, and the library's
// extension pattern is case-sensitive, so fold the Latin letters (ASCII and
// fullwidth) that the labels use. The raw input keeps the same digits, and
// only digits matter where the library reads it back.
func phoneParseInput(candidate string) string {
	return strings.Map(func(r rune) rune {
		switch {
		case 'A' <= r && r <= 'Z':
			return r + ('a' - 'A')
		case 'Ａ' <= r && r <= 'Ｚ':
			return r + ('ａ' - 'Ａ')
		}
		return r
	}, phoneTrimEnd(candidate))
}

// phoneTrimEnd removes what Python's (?:_|[^#\w])+$ matches: the trailing run
// of characters that are neither letters, numbers nor "#".
func phoneTrimEnd(s string) string {
	end := len(s)
	for end > 0 {
		r, n := utf8.DecodeLastRuneInString(s[:end])
		if r == '#' || unicode.IsLetter(r) || unicode.IsNumber(r) {
			break
		}
		end -= n
	}
	return s[:end]
}

// phoneBadNeighbour is the VALID leniency's test for the characters around a
// number: a Latin letter or combining mark, "%" or a currency symbol.
func phoneBadNeighbour(r rune) bool {
	if r == '%' || unicode.Is(unicode.Sc, r) {
		return true
	}
	if !unicode.IsLetter(r) && !unicode.Is(unicode.Mn, r) {
		return false
	}
	// Basic Latin through Latin Extended-B, Combining Diacritical Marks and
	// Latin Extended Additional.
	return r <= 0x24F || (0x300 <= r && r <= 0x36F) || (0x1E00 <= r && r <= 0x1EFF)
}

// phoneDigitCount counts the characters that can become digits of the
// national number: decimal digits and ASCII letters.
func phoneDigitCount(s string) int {
	n := 0
	for _, r := range s {
		if unicode.IsDigit(r) || (r < utf8.RuneSelf && unicode.IsLetter(r)) {
			n++
		}
	}
	return n
}
