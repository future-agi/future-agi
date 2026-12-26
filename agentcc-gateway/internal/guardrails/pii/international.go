package pii

import (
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

// shortNumbers are the country codes of three digits whose numbers have six: the Faroe
// Islands, Greenland, Andorra, Saint Pierre, Suriname, Australia's outer territories,
// Wallis and Futuna, and New Caledonia.
var shortNumbers = []string{"298", "299", "376", "508", "597", "672", "681", "687"}

// readsAsAmount reports whether number, which begins with "+", is one that a text means as
// an amount or a change: millions, or nine digits written as other numbers are, whole or
// in groups of three, unless they are those of a country with such short numbers.
func readsAsAmount(number string, digits int) bool {
	zeros, group, groups := 0, 0, true
	for _, r := range number[1:] {
		if r < '0' || r > '9' {
			groups, group = groups && group%3 == 0, 0
			continue
		}
		if group++; r == '0' {
			zeros++
		} else {
			zeros = 0
		}
	}
	return zeros >= 6 || digits == minPhoneDigits && groups && !slices.Contains(shortNumbers, number[1:4])
}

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
			if atEnd && digits >= minPhoneDigits && (country != '1' || digits == 11) && !readsAsAmount(text[start:i], digits) {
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

// spacedIBANs are the IBANs in text as they are printed, in groups of four. Words and
// numbers can look like one, so its check digits must be right. In a longer row of groups
// it can begin and end with each of them.
func spacedIBANs(text string) (matches [][]int) {
	for i := 0; i+4 < len(text); {
		if !isUpper(text[i]) || !isUpper(text[i+1]) || !isDigit(text[i+2]) || !isDigit(text[i+3]) || i > 0 && (isASCIIAlphaNum(text[i-1]) || text[i-1] == '_') {
			i++
			continue
		}
		if end := spacedIBANEnd(text, i); end > 0 {
			matches = append(matches, []int{i, end})
			i = end
		} else {
			i += 4 // the next group
		}
	}
	return matches
}

// An IBAN has 15 (Norway's) to 34 characters.
const minIBAN, maxIBAN = 15, 34

// spacedIBANEnd is the end of the longest IBAN that begins at start, with its country and
// its check digits, or 0 when there is none. The check digits are right (ISO 13616) when
// the number of the characters after them, and then of these first four, with A to Z as
// 10 to 35, is 1 modulo 97.
func spacedIBANEnd(text string, start int) (end int) {
	rest, characters := 0, 4
	for i := start + 4; characters < maxIBAN; {
		i += ibanSeparator(text[i:])
		group := i
		for ; i < len(text) && i < group+4 && (isUpper(text[i]) || isDigit(text[i])); i++ {
			rest = ibanRest(rest, text[i])
		}
		characters += i - group
		if i == group || i < len(text) && isASCIIAlphaNum(text[i]) {
			break
		}
		if characters >= minIBAN && characters <= maxIBAN {
			whole := rest
			for _, c := range []byte(text[start : start+4]) {
				whole = ibanRest(whole, c)
			}
			if whole == 1 {
				end = i
			}
		}
		if i < group+4 {
			break // only the last group is shorter
		}
	}
	return end
}

func ibanRest(rest int, c byte) int {
	if isUpper(c) {
		return (rest*100 + int(c-'A') + 10) % 97
	}
	return (rest*10 + int(c-'0')) % 97
}

// ibanSeparator is the length of the separator that text begins with, or 0.
func ibanSeparator(text string) int {
	switch r, size := utf8.DecodeRuneInString(text); r {
	case ' ', '-', '\u00a0', '\u202f':
		return size
	}
	return 0
}

func isUpper(c byte) bool { return c >= 'A' && c <= 'Z' }
func isDigit(c byte) bool { return c >= '0' && c <= '9' }
