package models

import (
	"regexp"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/startregexp"
	"github.com/futureagi/agentcc-gateway/internal/startregexp/startregexptest"
)

// The search for the starts of a credential removes what the plain expression removes.
func TestCredentialShapesMatchLikePlainExpressions(t *testing.T) {
	const before = `(^|[^A-Za-z0-9_]|\\(?:[bfnrt]|u[0-9A-Fa-f]{4}))`
	for name, tc := range map[string]struct {
		often, letters, plain, template string
		search                          *startregexp.Regexp
		with                            string
	}{
		"key shapes": {"sk-", "abcXYZ019-_", before + `(?:sk-[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{30,}|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|pplx-[A-Za-z0-9]{20,}` +
			`|hf_[A-Za-z0-9]{20,}|r8_[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_\-]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16})`, "${1}<>", keyShapes, "<>"},
		"bearer": {"bearer ", "abcXYZ019-._~+/", `(?i)` + before + `(bearer\s+)[A-Za-z0-9._~+/\-]{16,}=*`, "${1}${2}<>", bearerToken, "${1}<>"},
		"basic":  {"basic ", "abcXYZ019+/", `(?i)` + before + `basic\s+[A-Za-z0-9+/]{16,}=*`, "${1}<>", basicCredential, "<>"},
	} {
		t.Run(name, func(t *testing.T) {
			plain := regexp.MustCompile(tc.plain)
			startregexptest.Compare(t, 10_000, 1, tc.often, tc.letters,
				func(s string) string { return plain.ReplaceAllString(s, tc.template) },
				func(s string) string {
					out := tc.search.ReplaceAllString(s, tc.with)
					if tc.search.MatchString(s) != (out != s) {
						t.Errorf("MatchString(%q) = %v", s, out == s)
					}
					return out
				})
		})
	}
}

// A text full of the beginnings of a credential takes time in proportion to its length.
func TestCredentialShapesTakeTimeInProportion(t *testing.T) {
	texts := []string{"sk-", "sk-abc ", "AIza", "gsk_", "xai-a ", "pplx-", "hf_ ", "r8_", "nvapi-", "AKIA ", "bearer ", "bearer  a ", "basic ", "basic", `\u003d`}
	for _, re := range []*startregexp.Regexp{keyShapes, bearerToken, basicCredential} {
		startregexptest.InProportion(t, texts, func(text string) { re.ReplaceAllString(text, "") })
	}
}
