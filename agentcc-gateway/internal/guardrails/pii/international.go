package pii

import (
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

// A phone number with "+" and a country code is found in the groupings that people use:
// +34 612 345 678, +44 (0)20 7946 0958, +49 30 / 1234567, +4915123456789. Without the "+"
// a number of another country looks like any other number, so it is not looked for.

// A phone number has at most 15 digits with its country code (ITU-T E.164). One of less
// than nine looks like an amount: "+34 612 345".
const minPhoneDigits, maxPhoneDigits = 9, 15

// numberLengths is how many digits fixed and mobile numbers have behind each country code,
// by the metadata of libphonenumber.
var numberLengths = func() map[string][]int {
	codes := map[string][]int{}
	for line := range strings.Lines(`
4,5: 290
4-7: 690
4-11: 352
4-13: 43
4,7: 683
5: 247 500 682
5-7: 688
5-9: 27
5-10: 358
5-13: 49
5-7,10: 685
5,6,8-10: 82
5,7: 676 677 678
5,8: 686
6: 298 299 672 681 687
6,7: 597
6-9: 252 359
6-10: 95 880
6-12: 39
6-8,10: 53
6,7,9: 421
6,7,10: 98
6,8-10: 63
6,9: 40 376 508
7: 238 239 246 248 269 291 297 501 592 673 674 679 680 691 692 960
7,8: 230 241 267 372 507 599 670 675 961 975
7-9: 46 231 254 595 967
7-10: 243 353
7-11: 86
7-12: 62 381
7-10,12: 882
7,9: 48 220 265 354 423
8: 45 47 65 216 222 223 226 227 228 232 235 236 253 257 266 268 350 356 357 370 371 373 374 382 386 389 502 503 504 505 506 509 591 598 689 852 853 965 968 973 974 993
8,9: 32 36 51 66 213 224 250 258 264 355 377 385 387 593 855 886 962 963 970 971
8-10: 20 60 64 856 964 976
8-12: 383
8,9,11,12: 972
8,10: 57 378 850 977
9: 33 34 41 56 61 93 94 211 212 218 221 233 237 240 242 244 245 249 251 255 256 260 261 262 263 351 375 380 420 590 594 596 966 992 994 995 996 998
9,10: 44 81 84 92 881
9,11: 31
9,12: 870
10: 1 7 30 52 58 90 91 225 229 234
10,11: 54 55
`) {
		lengths, list, _ := strings.Cut(strings.TrimSpace(line), ":")
		var all []int
		for part := range strings.SplitSeq(lengths, ",") {
			from, to, isRange := strings.Cut(part, "-")
			first, _ := strconv.Atoi(from)
			last := first
			if isRange {
				last, _ = strconv.Atoi(to)
			}
			for n := first; n <= last && n > 0; n++ {
				all = append(all, n)
			}
		}
		for code := range strings.FieldsSeq(list) {
			codes[code] = all
		}
	}
	return codes
}()

// isPhoneNumber reports whether digits are a country code and as many more as numbers
// there have. The 0 in front of a number at home can be among them, though it is not
// dialled from abroad.
func isPhoneNumber(digits []byte) bool {
	for n := 1; n <= 3 && n < len(digits); n++ {
		if lengths, ok := numberLengths[string(digits[:n])]; ok {
			national := len(digits) - n
			return slices.Contains(lengths, national) || digits[n] == '0' && slices.Contains(lengths, national-1)
		}
	}
	return false
}

// withInternationalPhones is matches, which are of the US and in order, and the phone
// numbers with "+" in text. One that is a part of a longer number is not counted twice,
// and one that begins inside a longer number and goes on behind it ends that number: no
// digit of matches is ever left out.
func withInternationalPhones(text string, matches [][]int) [][]int {
	var found [][]int
	next := 0 // the first of matches that ends behind what was read
	for from := 0; ; {
		plus := strings.IndexByte(text[from:], '+')
		if plus < 0 {
			break
		}
		start := from + plus
		from = start + 1
		for next < len(matches) && matches[next][1] <= start {
			next++
		}
		end := internationalPhoneEnd(text, start, len(text))
		for i := next; i < len(matches) && matches[i][0] < end; {
			if matches[i][1] <= end {
				i++
			} else {
				end, i = internationalPhoneEnd(text, start, matches[i][0]), next
			}
		}
		if end > 0 {
			found = append(found, []int{start, end})
			from = end
		}
	}
	if len(found) == 0 {
		return matches
	}
	next = 0
	matches = slices.DeleteFunc(matches, func(m []int) bool {
		for next < len(found) && found[next][1] < m[1] {
			next++
		}
		return next < len(found) && found[next][0] <= m[0]
	})
	matches = append(matches, found...)
	slices.SortFunc(matches, func(a, b []int) int { return a[0] - b[0] })
	return matches
}

// internationalPhoneEnd is the end of the longest number that begins with the "+" at start
// and ends with a whole group of digits before limit, or 0 when there is none.
func internationalPhoneEnd(text string, start, limit int) (end int) {
	if start > 0 && (isASCIIAlphaNum(text[start-1]) || text[start-1] == '_') {
		return 0 // 1e+34, a version's build number
	}
	if beginsWithDate(text[start+1:]) {
		return 0 // the first word of a line that a change adds
	}
	var number [maxPhoneDigits + 1]byte
	digits := number[:0]
	for i := start + 1; i < limit; {
		group := i
		for ; i < limit && isDigit(text[i]); i++ {
			if len(digits) == cap(digits) {
				return end
			}
			digits = append(digits, text[i])
		}
		if i == group || len(digits) > maxPhoneDigits {
			break
		}
		if len(digits) >= minPhoneDigits && endsNumber(text, i) && isPhoneNumber(digits) && !readsAsAmount(text[start+1:i]) {
			end = i
		}
		join := phoneJoin(text[i:])
		if join == "" {
			break
		}
		i += len(join)
	}
	return end
}

// beginsWithDate reports whether text begins with a day of this century or the last one,
// written from the year on: 2026-12-26.
func beginsWithDate(text string) bool {
	if len(text) < 10 || text[:2] != "19" && text[:2] != "20" || !isDigit(text[2]) || !isDigit(text[3]) ||
		strings.IndexByte("-./", text[4]) < 0 || text[7] != text[4] || len(text) > 10 && isDigit(text[10]) {
		return false
	}
	for _, i := range []int{5, 6, 8, 9} {
		if !isDigit(text[i]) {
			return false
		}
	}
	month, day := text[5:7], text[8:10]
	return month >= "01" && month <= "12" && day >= "01" && day <= "31"
}

// endsNumber reports whether a number can end at i: before no letter and no digit, but
// before an extension, as in 0958x204, and not before a point and the cents of an amount.
func endsNumber(text string, i int) bool {
	digitsBehind := 0 // the sign at i
	for j := i + 1; j < len(text) && isDigit(text[j]); j++ {
		digitsBehind++
	}
	switch {
	case i == len(text):
		return true
	case text[i] == 'x' || text[i] == 'X':
		return digitsBehind > 0
	case text[i] == '.':
		return digitsBehind == 0 || digitsBehind > 2
	}
	return !isASCIIAlphaNum(text[i]) && text[i] != '_'
}

// phoneJoin is what joins two groups of a phone number at the beginning of text: one sign,
// a bracket with a space or a hyphen, or a slash or a dash between spaces. Two spaces are
// between columns. It is "" for anything else.
func phoneJoin(text string) string {
	size, signs := 0, make([]rune, 0, 4)
	for _, r := range text {
		if !strings.ContainsRune(" \u00a0\u202f.-\u2011\u2013/()", r) {
			break
		}
		if signs = append(signs, r); len(signs) > 3 {
			return ""
		}
		size += utf8.RuneLen(r)
	}
	isSpace := func(r rune) bool { return r == ' ' || r == '\u00a0' || r == '\u202f' }
	isBracket := func(r rune) bool { return r == '(' || r == ')' }
	switch len(signs) {
	case 1:
		return text[:size]
	case 2:
		if isBracket(signs[0]) != isBracket(signs[1]) {
			return text[:size]
		}
	case 3:
		if isSpace(signs[0]) && isSpace(signs[2]) && strings.ContainsRune("-\u2011\u2013/", signs[1]) {
			return text[:size]
		}
	}
	return ""
}

// readsAsAmount reports whether number is one that a text means as an amount, a change or a
// place on a map: one with a single point that has one or two digits behind it, or no other
// sign beside it; and one written as other numbers are, whole or in groups of three, that
// ends in six zeros, or has nine digits and no country code of three.
func readsAsAmount(number string) bool {
	groups := strings.FieldsFunc(number, func(r rune) bool { return r < '0' || r > '9' })
	if strings.Count(number, ".") == 1 && (len(groups) == 2 || len(groups[len(groups)-1]) <= 2) {
		return true
	}
	for _, group := range groups[1:] {
		if len(group) != 3 {
			return false
		}
	}
	bare := strings.Join(groups, "")
	return strings.HasSuffix(bare, "000000") || len(bare) == minPhoneDigits && numberLengths[bare[:3]] == nil
}

// spacedIBANs are the IBANs in text as they are printed, in groups of four. Words and
// numbers can look like one, so its check digits must be right. In a longer row of groups
// it can begin and end with each of them.
func spacedIBANs(text string) (matches [][]int) {
	for i := 0; i+4 < len(text); {
		if !isUpper(text[i]) || !isUpper(text[i+1]) || !strings.Contains(ibanCountries, text[i:i+2]+" ") || !isDigit(text[i+2]) || !isDigit(text[i+3]) || i > 0 && (isASCIIAlphaNum(text[i-1]) || text[i-1] == '_') {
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

// ibanCountries have IBANs, by the registry of SWIFT.
const ibanCountries = "AD AE AL AT AZ BA BE BG BH BI BR BY CH CR CY CZ DE DJ DK DO EE EG ES FI FK FO FR GB GE GI GL GR GT HN HR HU IE IL IQ IS IT " +
	"JO KW KZ LB LC LI LT LU LV LY MC MD ME MK MN MR MT MU NI NL NO OM PK PL PS PT QA RO RS RU SA SC SD SE SI SK SM SO ST SV TL TN TR UA VA VG XK YE "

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
