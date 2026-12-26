package pii

import (
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"
)

// withInternationalPhones is matches and the phone numbers in text that are written with
// "+" and a country code, in any grouping: +34 612 345 678, +44 (0)20 7946 0958,
// +4915123456789. Without the "+" a number of another country looks like any other number,
// so it is not looked for.
func withInternationalPhones(text string, matches [][]int) [][]int {
	var found [][]int
	for from := 0; ; {
		plus := strings.IndexByte(text[from:], '+')
		if plus < 0 {
			break
		}
		start := from + plus
		from = start + 1
		if end := internationalPhoneEnd(text, start); end > 0 {
			found = append(found, []int{start, end})
			from = end
		}
	}
	if len(found) == 0 {
		return matches
	}
	// A number is one match, also when a part of it looks like a number of the US.
	// Both lists are in order.
	next := 0
	matches = slices.DeleteFunc(matches, func(m []int) bool {
		for next < len(found) && found[next][1] <= m[0] {
			next++
		}
		return next < len(found) && found[next][0] < m[1]
	})
	matches = append(matches, found...)
	slices.SortFunc(matches, func(a, b []int) int { return a[0] - b[0] })
	return matches
}

// A phone number has at most 15 digits with its country code (ITU-T E.164). The shortest
// ones in use have 9, and a shorter one looks like an amount: "+34 612 345".
const minPhoneDigits, maxPhoneDigits = 9, 15

// internationalPhoneEnd is the end of the number that begins with the "+" at start, or 0
// when there is none: the longest one that a whole group of digits ends.
func internationalPhoneEnd(text string, start int) (end int) {
	if start > 0 && (isASCIIAlphaNum(text[start-1]) || text[start-1] == '_' || text[start-1] == '+') {
		return 0 // 1e+34, a version's build number
	}
	digits, separators := 0, 0
	country := byte(0)
	for i := start + 1; i < len(text); {
		c := text[i]
		if c >= '0' && c <= '9' {
			if digits++; digits == 1 {
				country = c
			}
			if digits > maxPhoneDigits || country == '0' || digits == 1 && separators > 0 {
				break
			}
			separators = 0
			i++
			atEnd := i == len(text) || !isASCIIAlphaNum(text[i]) && text[i] != '_'
			// The numbers of country code 1 have 11 digits. A shorter one in a list of
			// changes ("+1761580000") is a time.
			if atEnd && digits >= minPhoneDigits && (country != '1' || digits == 11) {
				end = i
			}
			continue
		}
		size := phoneSeparator(text[i:])
		if separators++; size == 0 || separators > 2 {
			break
		}
		i += size
	}
	return end
}

// phoneSeparator is the length of the separator that text begins with, or 0.
func phoneSeparator(text string) int {
	switch r, size := utf8.DecodeRuneInString(text); r {
	case ' ', '-', '.', '/', '(', ')', '\u00a0', '\u202f', '\u2011':
		return size
	}
	return 0
}

// spacedIBAN is an IBAN as it is printed, in groups of four, and what can stand behind it.
var spacedIBAN = regexp.MustCompile(`\b[A-Z]{2}\d{2}(?:[ \x{00A0}\x{202F}-][A-Z0-9]{4}){2,7}(?:[ \x{00A0}\x{202F}-][A-Z0-9]{1,3})?`)

// spacedIBANs are the IBANs in text that are written in groups. Words and numbers can look
// like one, so its check digits must be right.
func spacedIBANs(text string) (matches [][]int) {
	for _, m := range spacedIBAN.FindAllStringIndex(text, -1) {
		for end := m[1]; end > m[0]; end = m[0] + strings.LastIndexFunc(text[m[0]:end], isIBANSeparator) {
			if (end == len(text) || !isASCIIAlphaNum(text[end])) && ibanChecks(text[m[0]:end]) {
				matches = append(matches, []int{m[0], end})
				break
			}
		}
	}
	return matches
}

func isIBANSeparator(r rune) bool { return r == ' ' || r == '-' || r == '\u00a0' || r == '\u202f' }

// ibanChecks reports whether the check digits of iban are right (ISO 13616): with the
// first four characters at the end and A to Z as 10 to 35, the number is 1 modulo 97.
func ibanChecks(iban string) bool {
	var characters []byte
	for _, r := range iban {
		if !isIBANSeparator(r) {
			characters = append(characters, byte(r))
		}
	}
	if len(characters) < 15 { // Norway's have 15
		return false
	}
	rest := 0
	for _, c := range append(characters[4:len(characters):len(characters)], characters[:4]...) {
		if c >= 'A' {
			rest = (rest*100 + int(c-'A') + 10) % 97
		} else {
			rest = (rest*10 + int(c-'0')) % 97
		}
	}
	return rest == 1
}
