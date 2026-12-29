package recognize

import (
	"fmt"
	"regexp"
	"strings"
)

// IbanRecognizer, pattern "IBAN Generic", score 0.5, run with IGNORECASE (the
// registry overwrites the class's own flags):
//
//	(?<![A-Z0-9])([A-Z]{2}[0-9]{2}(?:[ -]?[A-Z0-9]{4}){2,6})((?:[ -]?[A-Z0-9]{4})?)((?:[ -]?[A-Z0-9]{1,3})?)(?![A-Z0-9])
//
// Both lookarounds become one consumed rune outside the case-folded
// alphanumerics; under IGNORECASE those are [A-Za-z0-9] plus U+017F (long s,
// folds to s) and U+212A (Kelvin sign, folds to k). Consuming the trailing
// rune keeps Python's backtracking through {2,6} and the two optional groups.
//
// The recognizer has its own loop: for each match it tries the end of group 3,
// then 2, then 1, keeps the first prefix that validates and resumes after the
// whole match.
var ibanRE = regexp.MustCompile(
	ibanOutside +
		`(?i:([A-Z]{2}[0-9]{2}(?:[ -]?[A-Z0-9]{4}){2,6})((?:[ -]?[A-Z0-9]{4})?)((?:[ -]?[A-Z0-9]{1,3})?))` +
		ibanOutside)

const (
	ibanOutside = `[^A-Za-z0-9\x{017F}\x{212A}]`
	ibanScore   = 0.5
)

func findIBANs(w string, out []Finding) []Finding {
	eachMatch(w, ibanRE, true, func(loc []int, start, end int) int {
		for g := 3; g >= 1; g-- {
			e := loc[2*g+1]
			// Python: span(g)[1] if span(g)[1] > 0 else span(0)[1], in text
			// offsets (wrapped offset minus one).
			if e-1 <= 0 {
				e = end
			}
			if e <= start {
				continue
			}
			if score := ibanValidate(w[start:e]); score > 0 {
				out = append(out, Finding{Entity: EntityIBAN, Start: start - 1, End: e - 1, Score: score})
				break
			}
		}
		return end
	})
	return out
}

// ibanValidate is validate_result folded into the final score: 1.0 when the
// checksum and the country format hold, the pattern score 0.5 when the format
// only holds upper-cased (validate_result returns None), 0 otherwise.
func ibanValidate(match string) float64 {
	iban := strings.NewReplacer("-", "", " ", "").Replace(match)
	digits, ok := ibanCheckDigits(iban)
	if !ok || digits != runeSlice(iban, 2, 4) {
		return 0
	}
	if ibanFormatValid(iban) {
		return 1
	}
	if ibanFormatValid(strings.ToUpper(iban)) {
		return ibanScore
	}
	return 0
}

// ibanCheckDigits is __generate_iban_check_digits: upper-case iban with "00"
// as check digits, move the first four characters to the end, map 0-9 to
// themselves and A-Z to 10-35, and return 98 minus the remainder mod 97 as two
// digits. A character outside 0-9A-Z is the ValueError path (false).
func ibanCheckDigits(iban string) (string, bool) {
	r := []rune(iban)
	if len(r) < 4 {
		return "", false
	}
	t := []rune(strings.ToUpper(string(r[:2]) + "00" + string(r[4:])))
	if len(t) < 4 {
		return "", false
	}
	rotated := append(append([]rune{}, t[4:]...), t[:4]...)
	mod := 0
	for _, c := range rotated {
		switch {
		case '0' <= c && c <= '9':
			mod = (mod*10 + int(c-'0')) % 97
		case 'A' <= c && c <= 'Z':
			mod = (mod*100 + int(c-'A') + 10) % 97
		default:
			return "", false
		}
	}
	return fmt.Sprintf("%02d", 98-mod), true
}

// ibanFormatValid is __is_valid_format with an empty bos_eos: the country
// regex of the first two characters must match at the start of iban
// (re.match, case-sensitive). The country length is therefore a minimum.
func ibanFormatValid(iban string) bool {
	re, ok := ibanFormats[runeSlice(iban, 0, 2)]
	return ok && re.MatchString(iban)
}

// runeSlice is Python's s[i:j] on code points, with clamped bounds.
func runeSlice(s string, i, j int) string {
	r := []rune(s)
	i = min(i, len(r))
	j = min(j, len(r))
	if i >= j {
		return ""
	}
	return string(r[i:j])
}

// Building blocks of iban_patterns.py.
const (
	ibanCK = `[0-9]{2}[ ]?`
	ibanA  = `[A-Z][ ]?`
	ibanA2 = `([A-Z][ ]?){2}`
	ibanA4 = `([A-Z][ ]?){4}`
	ibanC  = `[a-zA-Z0-9][ ]?`
	ibanC2 = `([a-zA-Z0-9][ ]?){2}`
	ibanC3 = `([a-zA-Z0-9][ ]?){3}`
	ibanC4 = `([a-zA-Z0-9][ ]?){4}`
	ibanN  = `[0-9][ ]?`
	ibanN2 = `([0-9][ ]?){2}`
	ibanN3 = `([0-9][ ]?){3}`
	ibanN4 = `([0-9][ ]?){4}`
)

// ibanCountryLayouts is regex_per_country from iban_patterns.py (70 entries).
var ibanCountryLayouts = map[string]string{
	"AL": `(AL)` + ibanCK + ibanN4 + ibanN4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"AD": `(AD)` + ibanCK + ibanN4 + ibanN4 + ibanC4 + ibanC4 + ibanC4,
	"AT": `(AT)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"AZ": `(AZ)` + ibanCK + ibanC4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"BH": `(BH)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC2,
	"BY": `(BY)` + ibanCK + ibanC4 + ibanN4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"BE": `(BE)` + ibanCK + ibanN4 + ibanN4 + ibanN4,
	"BA": `(BA)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"BR": `(BR)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3 + ibanA + ibanC,
	"BG": `(BG)` + ibanCK + ibanA4 + ibanN4 + ibanN + ibanN + ibanC2 + ibanC4 + ibanC2,
	"CR": `(CR)` + ibanCK + `[0]` + ibanN3 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"HR": `(HR)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN,
	"CY": `(CY)` + ibanCK + ibanN4 + ibanN4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"CZ": `(CZ)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"DK": `(DK)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"DO": `(DO)` + ibanCK + ibanA4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"TL": `(TL)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3,
	"EE": `(EE)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"FO": `(FO)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"FI": `(FI)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"FR": `(FR)` + ibanCK + ibanN4 + ibanN4 + ibanN2 + ibanC2 + ibanC4 + ibanC4 + ibanC + ibanN2,
	"GE": `(GE)` + ibanCK + ibanC2 + ibanN2 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"DE": `(DE)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"GI": `(GI)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC3,
	"GR": `(GR)` + ibanCK + ibanN4 + ibanN3 + ibanC + ibanC4 + ibanC4 + ibanC4 + ibanC3,
	"GL": `(GL)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"GT": `(GT)` + ibanCK + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"HU": `(HU)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"IS": `(IS)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"IE": `(IE)` + ibanCK + ibanC4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"IL": `(IL)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3,
	"IT": `(IT)` + ibanCK + ibanA + ibanN3 + ibanN4 + ibanN3 + ibanC + ibanC3 + ibanC + ibanC4 + ibanC3,
	"JO": `(JO)` + ibanCK + ibanA4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"KZ": `(KZ)` + ibanCK + ibanN3 + ibanC + ibanC4 + ibanC4 + ibanC4,
	"XK": `(XK)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"KW": `(KW)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC2,
	"LV": `(LV)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC,
	"LB": `(LB)` + ibanCK + ibanN4 + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"LI": `(LI)` + ibanCK + ibanN4 + ibanN + ibanC3 + ibanC4 + ibanC4 + ibanC,
	"LT": `(LT)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"LU": `(LU)` + ibanCK + ibanN3 + ibanC + ibanC4 + ibanC4 + ibanC4,
	"MT": `(MT)` + ibanCK + ibanA4 + ibanN4 + ibanN + ibanC3 + ibanC4 + ibanC4 + ibanC4 + ibanC3,
	"MR": `(MR)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3,
	"MU": `(MU)` + ibanCK + ibanA4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3 + ibanA,
	"MD": `(MD)` + ibanCK + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"MC": `(MC)` + ibanCK + ibanN4 + ibanN4 + ibanN2 + ibanC2 + ibanC4 + ibanC4 + ibanC + ibanN2,
	"ME": `(ME)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"NL": `(NL)` + ibanCK + ibanA4 + ibanN4 + ibanN4 + ibanN2,
	"MK": `(MK)` + ibanCK + ibanN3 + ibanC + ibanC4 + ibanC4 + ibanC + ibanN2,
	"NO": `(NO)` + ibanCK + ibanN4 + ibanN4 + ibanN3,
	"PK": `(PK)` + ibanCK + ibanC4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"PS": `(PS)` + ibanCK + ibanC4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN,
	"PL": `(PL)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"PT": `(PT)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN,
	"QA": `(QA)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC4 + ibanC,
	"RO": `(RO)` + ibanCK + ibanA4 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"SM": `(SM)` + ibanCK + ibanA + ibanN3 + ibanN4 + ibanN3 + ibanC + ibanC4 + ibanC4 + ibanC3,
	"SA": `(SA)` + ibanCK + ibanN2 + ibanC2 + ibanC4 + ibanC4 + ibanC4 + ibanC4,
	"RS": `(RS)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"SK": `(SK)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"SI": `(SI)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN3,
	"ES": `(ES)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"SE": `(SE)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"CH": `(CH)` + ibanCK + ibanN4 + ibanN + ibanC3 + ibanC4 + ibanC4 + ibanC,
	"TN": `(TN)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
	"TR": `(TR)` + ibanCK + ibanN4 + ibanN + ibanC3 + ibanC4 + ibanC4 + ibanC4 + ibanC2,
	"AE": `(AE)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN3,
	"GB": `(GB)` + ibanCK + ibanA4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"VA": `(VA)` + ibanCK + ibanN4 + ibanN4 + ibanN4 + ibanN4 + ibanN2,
	"VG": `(VG)` + ibanCK + ibanC4 + ibanN4 + ibanN4 + ibanN4 + ibanN4,
}

// ibanFormats holds the country layouts compiled with a start anchor, which
// gives re.match semantics.
var ibanFormats = compileIBANFormats()

func compileIBANFormats() map[string]*regexp.Regexp {
	formats := make(map[string]*regexp.Regexp, len(ibanCountryLayouts))
	for country, layout := range ibanCountryLayouts {
		formats[country] = regexp.MustCompile(`^` + layout)
	}
	return formats
}
