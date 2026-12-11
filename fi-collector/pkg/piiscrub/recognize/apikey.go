package recognize

import (
	"regexp"
	"strings"
)

// The scrubber's own API_KEY recognizer, pattern "api_key", score 0.9, run
// with the PatternRecognizer default flags (IGNORECASE among them), no
// validation and no context words:
//
//	\b(?:sk|pk)[-_](?:live|test|prod)[-_][A-Za-z0-9]{20,}\b
//
// The match starts and ends with a word character, so both \b become one
// consumed non-word rune. Case folding lets U+017F (long s) match "s" and
// U+212A (Kelvin sign) match "k", in Python and in Go.
var apiKeyRE = regexp.MustCompile(
	nonWordRE + `(?i:(?:sk|pk)[-_](?:live|test|prod)[-_][A-Za-z0-9]{20,})` + nonWordRE)

const apiKeyScore = 0.9

func findAPIKeys(w string, out []Finding) []Finding {
	if !strings.ContainsAny(w, "-_") {
		return out
	}
	return scanPattern(w, apiKeyRE, EntityAPIKey, func(string) float64 { return apiKeyScore }, out)
}
