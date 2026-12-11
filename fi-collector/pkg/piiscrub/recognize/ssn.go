package recognize

import (
	"regexp"
	"strings"
)

// UsSsnRecognizer has five patterns, each scanned on its own and each checked
// by invalidate_result:
//
//	SSN1 (very weak) 0.05  \b([0-9]{5})-([0-9]{4})\b
//	SSN2 (very weak) 0.05  \b([0-9]{3})-([0-9]{6})\b
//	SSN3 (very weak) 0.05  \b(([0-9]{3})-([0-9]{2})-([0-9]{4}))\b
//	SSN4 (very weak) 0.05  \b[0-9]{9}\b
//	SSN5 (medium)    0.5   \b([0-9]{3})[- .]([0-9]{2})[- .]([0-9]{4})\b
//
// Every match starts and ends with a digit, so both \b become one consumed
// non-word rune. [0-9] stays ASCII, as in Python.
var ssnPatterns = []struct {
	re    *regexp.Regexp
	score float64
}{
	{regexp.MustCompile(nonWordRE + `[0-9]{5}-[0-9]{4}` + nonWordRE), 0.05},
	{regexp.MustCompile(nonWordRE + `[0-9]{3}-[0-9]{6}` + nonWordRE), 0.05},
	{regexp.MustCompile(nonWordRE + `[0-9]{3}-[0-9]{2}-[0-9]{4}` + nonWordRE), 0.05},
	{regexp.MustCompile(nonWordRE + `[0-9]{9}` + nonWordRE), 0.05},
	{regexp.MustCompile(nonWordRE + `[0-9]{3}[- .][0-9]{2}[- .][0-9]{4}` + nonWordRE), 0.5},
}

func findSSNs(w string, out []Finding) []Finding {
	for _, p := range ssnPatterns {
		score := p.score
		out = scanPattern(w, p.re, EntitySSN, func(match string) float64 {
			if ssnInvalid(match) {
				return 0
			}
			return score
		}, out)
	}
	return out
}

// ssnInvalid is invalidate_result.
func ssnInvalid(match string) bool {
	delimiters := 0
	for _, d := range []string{".", "-", " "} {
		if strings.Contains(match, d) {
			delimiters++
		}
	}
	if delimiters > 1 {
		return true
	}
	var digits strings.Builder
	for i := 0; i < len(match); i++ {
		if c := match[i]; '0' <= c && c <= '9' {
			digits.WriteByte(c)
		}
	}
	only := digits.String()
	if only == "" || strings.Count(only, only[:1]) == len(only) {
		return true
	}
	if sliceString(only, 3, 5) == "00" || sliceString(only, 5, len(only)) == "0000" {
		return true
	}
	for _, sample := range []string{"000", "666", "123456789", "98765432", "078051120"} {
		if strings.HasPrefix(only, sample) {
			return true
		}
	}
	return false
}

// sliceString is Python's s[i:j] for byte strings: bounds are clamped.
func sliceString(s string, i, j int) string {
	i = min(i, len(s))
	j = min(j, len(s))
	if i >= j {
		return ""
	}
	return s[i:j]
}
