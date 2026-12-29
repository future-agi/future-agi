package recognize

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// CreditCardRecognizer, pattern "All Credit Cards (weak)", score 0.3,
// validated by the Luhn checksum (a valid match scores 1.0, an invalid one is
// dropped):
//
//	\b(?!1\d{12}(?!\d))((4\d{3})|(5[0-5]\d{2})|(6\d{3})|(1\d{3})|(3\d{3}))[- ]?(\d{3,4})[- ]?(\d{3,4})[- ]?(\d{3,5})\b
//
// \d is Unicode in Python, so it becomes \p{Nd}. The match starts and ends
// with a digit, so both \b become one consumed non-word rune. The negative
// lookahead only depends on the start position and is checked in code
// (creditCardExcluded); a rejected start is retried one rune later, as the
// backtracking engine does.
var creditCardRE = regexp.MustCompile(creditCardPattern())

func creditCardPattern() string {
	const d = `\p{Nd}`
	return nonWordRE +
		`(?:4` + d + `{3}|5[0-5]` + d + `{2}|6` + d + `{3}|1` + d + `{3}|3` + d + `{3})` +
		`[- ]?` + d + `{3,4}[- ]?` + d + `{3,4}[- ]?` + d + `{3,5}` +
		nonWordRE
}

func findCreditCards(w string, out []Finding) []Finding {
	eachMatch(w, creditCardRE, false, func(_ []int, start, end int) int {
		if creditCardExcluded(w, start) {
			_, size := utf8.DecodeRuneInString(w[start:])
			return start + size
		}
		if luhnValid(w[start:end]) {
			out = append(out, Finding{Entity: EntityCreditCard, Start: start - 1, End: end - 1, Score: 1})
		}
		return end
	})
	return out
}

// creditCardExcluded is the lookahead (?!1\d{12}(?!\d)) at offset i of s: an
// ASCII "1" followed by exactly twelve more decimal digits.
func creditCardExcluded(s string, i int) bool {
	if s[i] != '1' {
		return false
	}
	j := i + 1
	for n := 0; n < 12; n++ {
		r, size := utf8.DecodeRuneInString(s[j:])
		if !unicode.IsDigit(r) {
			return false
		}
		j += size
	}
	r, _ := utf8.DecodeRuneInString(s[j:])
	return !unicode.IsDigit(r)
}

// luhnValid is validate_result: remove "-" and " ", then the Luhn checksum
// over the digit values (Python's int() reads any decimal digit).
func luhnValid(match string) bool {
	sanitized := strings.NewReplacer("-", "", " ", "").Replace(match)
	digits := make([]int, 0, len(sanitized))
	for _, r := range sanitized {
		if !unicode.IsDigit(r) {
			return false
		}
		digits = append(digits, digitValue(r))
	}
	sum := 0
	for i, n := 0, len(digits); i < n; i++ {
		d := digits[n-1-i]
		if i%2 == 1 {
			d *= 2
			d = d/10 + d%10
		}
		sum += d
	}
	return sum%10 == 0
}
