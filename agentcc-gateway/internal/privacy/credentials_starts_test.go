package privacy_test

import (
	"regexp"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/startregexp/startregexptest"
)

// Each shared pattern removes what the plain expression removes.
func TestCredentialPatternsMatchLikePlainExpressions(t *testing.T) {
	plain := map[string]struct{ often, letters, expr string }{
		"bearer":     {"bearer ", "abcXYZ019-._~+/", `(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+`},
		"sk_key":     {"sk-", "abcXYZ019-_", `\bsk-[A-Za-z0-9_-]{8,}`},
		"google_key": {"AIza", "abcXYZ019-_", `\bAIza[0-9A-Za-z_-]{20,}`},
		"aws_key":    {"AKIA", "ABCXYZ0189", `\b(?:AKIA|ASIA)[0-9A-Z]{16}\b`},
		"secret": {"key=", "abcXYZ019-._~+/", `(?i)\b((?:x-)?api[_-]?key|key|token|access[_-]?token|secret|password)` +
			`(["']?\s*[:=]\s*["']?)(?:[^\s"'&,;)}\\]|\\[^"\s])+`},
	}
	for _, p := range privacy.CredentialPatterns() {
		t.Run(p.Name, func(t *testing.T) {
			if plain[p.Name].expr == "" {
				t.Fatal("give the pattern a plain expression")
			}
			re := regexp.MustCompile(plain[p.Name].expr)
			startregexptest.Compare(t, 50_000, 1, plain[p.Name].often, plain[p.Name].letters,
				func(s string) string { return re.ReplaceAllString(s, p.Keep+"<>") },
				func(s string) string { return p.Re.ReplaceAllString(s, p.Keep+"<>") })
			startregexptest.Compare(t, 50_000, 2, plain[p.Name].often, plain[p.Name].letters,
				func(s string) string { return re.ReplaceAllStringFunc(s, strings.ToTitle) + "<" },
				func(s string) string { return p.Re.ReplaceAllStringFunc(s, strings.ToTitle) + "<" })
		})
	}
}
