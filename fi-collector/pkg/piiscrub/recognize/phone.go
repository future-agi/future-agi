package recognize

import (
	"regexp"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	phoneMinDigits = 7
	phoneMaxDigits = 15

	phoneOpen       = "(（[［"
	phoneClose      = ")）]］"
	phoneSeparators = "−.．/／~∼～⁓" + "­​⁠" // soft hyphen, zero-width space, word joiner
)

// Only continuous digit runs are indivisible. Capture the base separately so
// extension digits do not count towards its limit. Use the same punctuation
// here and in phoneJoinable, which handles gaps containing horizontal space.
func phonePartPattern() string {
	open := "[" + regexp.QuoteMeta(phoneOpen) + "]?"
	closeBracket := "[" + regexp.QuoteMeta(phoneClose) + "]?"
	between := `[\p{Pd}` + regexp.QuoteMeta(phoneSeparators+phoneOpen+phoneClose) + `]+`
	return `((?:` + open + `[+＋][\p{Zs}\t]*)?` + open +
		`\p{Nd}+(?:` + between + `\p{Nd}+)*` + closeBracket + `)` +
		`(?i:(?:[\p{Zs}\t]*(?:ext(?:ension)?\.?|[x#])[\p{Zs}\t]*|;ext=)\p{Nd}+)?`
}

var (
	phonePartRE    = regexp.MustCompile(phonePartPattern())
	phoneDateRE    = regexp.MustCompile(`^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])$`)
	phoneSecondsRE = regexp.MustCompile(`^[0-5][0-9](?:\.[0-9]+)?$`)
	phoneIPv4RE    = regexp.MustCompile(`^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$`)
)

// Scan protected spans independently of dial punctuation. Only digit runs
// inside an exact UUID or emitted token are excluded, not nearby numbers.
const signedIDPattern = `<(?:EMAIL_ADDRESS|PHONE_NUMBER|CREDIT_CARD|SSN|IP_ADDRESS|IBAN_CODE|CRYPTO|API_KEY|LONG_ID|UNSCANNABLE):[0-9a-f]{12}>`

var (
	signedIDRE    = regexp.MustCompile(signedIDPattern)
	protectedIDRE = regexp.MustCompile(signedIDPattern + `|(?i:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})`)
)

// contains advances monotonically with the digit runs (no list of matches).
type idSpanCursor struct{ start, end int }

func (c *idSpanCursor) contains(re *regexp.Regexp, text string, start, end int) bool {
	for c.end <= start {
		loc := re.FindStringIndex(text[c.end:])
		if loc == nil {
			c.start, c.end = len(text), len(text)
			return false
		}
		c.start, c.end = c.end+loc[0], c.end+loc[1]
		if text[c.start] != '<' { // UUID, not a signed token
			left, _ := utf8.DecodeLastRuneInString(text[:c.start])
			right, _ := utf8.DecodeRuneInString(text[c.end:])
			if uuidAttached(left) || uuidAttached(right) {
				c.start = c.end // advance past the match without protecting its digits
			}
		}
	}
	return c.start <= start && end <= c.end
}

// An underscore delimits a UUID in an ID such as user_<uuid>_2.
func uuidAttached(r rune) bool { return unicode.IsLetter(r) || ('0' <= r && r <= '9') }

// A long digit run attached to a slug is not a bare phone. Test the
// outside edges of the match only: internal dashes separate dial groups.
func idAttachedRun(text string, start, end, partStart, partEnd int) bool {
	attached := func(r rune) bool { return unicode.IsLetter(r) || unicode.IsDigit(r) || r == '-' }
	left, _ := utf8.DecodeLastRuneInString(text[:start])
	right, _ := utf8.DecodeRuneInString(text[end:])
	return start == partStart && attached(left) || end == partEnd && attached(right)
}

func phoneExcluded(text string, start, end int) bool {
	part := text[start:end]
	if phoneDateRE.MatchString(part) || (phoneIPv4RE.MatchString(part) && ipValid(part)) {
		return true
	}
	// Do not join a clock to a neighbouring number. This also covers the
	// seconds field of an ISO timestamp with a fractional part.
	pair := func(s string) bool {
		return len(s) == 2 && '0' <= s[0] && s[0] <= '9' && '0' <= s[1] && s[1] <= '9'
	}
	if start >= 3 && text[start-1] == ':' && pair(text[start-3:start-1]) && phoneSecondsRE.MatchString(part) {
		return true
	}
	return end+3 <= len(text) && text[end] == ':' && pair(part) && part <= "23" && pair(text[end+1:end+3]) && text[end+1] <= '5'
}

// findPhones adds a region-independent superset of phone shapes, not a check
// that a number is assigned. The reference runs PhoneNumberMatcher for US,
// UK, DE, FE, IL, IN, CA and BR at leniency 1 (inventory 4.7). We require no
// country/trunk prefix, area code, grouping, context word or word boundary.
// Colons are not dial separators: a clock's hours/minutes stay separate.
//
// Determine the phone ranges before giving other entity tokens precedence
// on their own bytes. An overlapping entity cannot hide neighbouring digits.
func findPhones(text string, other []Finding) []Finding {
	remaining := phoneMinDigits
	for _, r := range text {
		if unicode.IsDigit(r) {
			remaining--
			if remaining == 0 {
				break
			}
		}
	}
	if remaining != 0 {
		return other
	}
	type group struct{ start, end, digits int }
	var phones []Finding
	var window [phoneMaxDigits]group
	n, digits := 0, 0
	emit := func() {
		if digits < phoneMinDigits {
			return
		}
		start, end := window[0].start, window[n-1].end
		if last := len(phones) - 1; last >= 0 && start < phones[last].End {
			phones[last].End = end
		} else {
			phones = append(phones, Finding{Entity: EntityPhone, Start: start, End: end, Score: 0.4})
		}
	}
	flush := func() {
		emit()
		n, digits = 0, 0
	}
	add := func(g group) {
		if g.digits > phoneMaxDigits {
			flush()
			return
		}
		if digits+g.digits > phoneMaxDigits {
			emit()
			// Keep the longest suffix that fits: a number may start at
			// any group, including inside the previous window.
			k := 0
			for digits+g.digits > phoneMaxDigits {
				digits -= window[k].digits
				k++
			}
			n = copy(window[:], window[k:n])
		}
		window[n] = g
		n++
		digits += g.digits
	}
	for pos := 0; pos < len(text); {
		loc := phonePartRE.FindStringSubmatchIndex(text[pos:])
		if loc == nil {
			break
		}
		start, end, baseEnd := pos+loc[0], pos+loc[1], pos+loc[3]
		pos = end
		if baseEnd == end && phoneExcluded(text, start, baseEnd) {
			flush()
			continue
		}
		if n > 0 {
			gap := text[window[n-1].end:start]
			if gap == "" || !phoneJoinable(gap) || strings.ContainsAny(text[start:baseEnd], "+＋") {
				flush()
			}
		}
		// Attach the optional prefix to the first run and the optional
		// closing parenthesis and extension to the last, not to each run.
		g := group{start: start}
		for i, r := range text[start:baseEnd] {
			if !unicode.IsDigit(r) {
				continue
			}
			at := start + i
			if g.digits > 0 && g.end != at {
				add(g)
				g = group{start: at}
			}
			g.end = at + utf8.RuneLen(r)
			g.digits++
		}
		g.end = end
		add(g)
		if baseEnd < end {
			flush()
		}
	}
	emit()
	return addUncoveredPhones(text, other, phones)
}

// addUncoveredPhones subtracts the union of the other entities from the
// ordered, disjoint phone ranges. Do not reapply the minimum digit count to
// a remainder: the original range has already qualified.
func addUncoveredPhones(text string, other, phones []Finding) []Finding {
	if len(phones) == 0 {
		return other
	}
	if len(other) == 0 {
		return phones
	}
	sort.Slice(other, func(i, j int) bool { return other[i].Start < other[j].Start })
	out := other
	next := 0
	for _, p := range phones {
		add := func(from, to int) {
			// A gap consisting only of delimiters between two protected
			// fields is not a phone. Otherwise cover the full remainder,
			// including its punctuation, just as for an unsplit number.
			if from > p.Start && to < p.End && strings.TrimFunc(text[from:to], phoneSeparator) == "" {
				return
			}
			out = append(out, Finding{Entity: EntityPhone, Start: from, End: to, Score: p.Score})
		}
		from := p.Start
		for next < len(other) && other[next].Start < p.End {
			f := other[next]
			if from < f.Start {
				add(from, f.Start)
			}
			from = max(from, f.End)
			if f.End >= p.End {
				break // This finding might also cover the next phone.
			}
			next++
		}
		if from < p.End {
			add(from, p.End)
		}
	}
	return out
}

func phoneSeparator(r rune) bool {
	return unicode.In(r, unicode.Zs, unicode.Pd) || strings.ContainsRune("\t"+phoneSeparators, r)
}

func phoneJoinable(gap string) bool {
	for _, r := range gap {
		if !phoneSeparator(r) && !strings.ContainsRune(phoneOpen+phoneClose, r) {
			return false
		}
	}
	return true
}
