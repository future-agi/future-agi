package tenant

import (
	"regexp"
	"testing"
)

func redactorFor(t *testing.T, cfg *PrivacyConfig) func(string) string {
	t.Helper()
	s := NewStore()
	s.Set("org", &OrgConfig{Privacy: cfg})
	return func(text string) string {
		if r := s.Redactor("org"); r != nil {
			return r.Redact(text)
		}
		return text
	}
}

// A stored pattern that does not compile must not leave the text it names in
// the clear: the org's content is redacted in full until it is corrected.
func TestRedactor_PatternThatDoesNotCompile_RedactsEverything(t *testing.T) {
	const text = "card 4111111111111111"
	card := &RedactPatternConfig{Name: "card", Pattern: `(?<!\d)\d{16}(?!\d)`}
	other := &RedactPatternConfig{Name: "other", Pattern: "secret"}
	cases := []struct {
		name string
		cfg  *PrivacyConfig
		want string
	}{
		{"default mode", &PrivacyConfig{Enabled: true, Patterns: []*RedactPatternConfig{other, card}}, "[REDACTED]"},
		{"patterns mode", &PrivacyConfig{Enabled: true, Mode: "patterns", Patterns: []*RedactPatternConfig{card}}, "[REDACTED]"},
		{"turned off", &PrivacyConfig{Patterns: []*RedactPatternConfig{card}}, text},
		{"mode none", &PrivacyConfig{Enabled: true, Mode: "none", Patterns: []*RedactPatternConfig{card}}, text},
		{"corrected", &PrivacyConfig{Enabled: true, Patterns: []*RedactPatternConfig{{Name: "card", Pattern: `\b\d{16}\b`}}}, "card [REDACTED:card]"},
		{"empty entries are not patterns", &PrivacyConfig{Enabled: true, Patterns: []*RedactPatternConfig{nil, {Name: "empty"}, other}}, text},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := redactorFor(t, tc.cfg)(text); got != tc.want {
				t.Fatalf("Redact = %q, want %q", got, tc.want)
			}
		})
	}
}

// The console refuses these at save; both sides pin the list
// (futureagi/agentcc/tests/test_org_redaction_patterns.py).
func TestRedactionPatternSyntaxPinnedWithConsole(t *testing.T) {
	for _, p := range []string{
		`(?<!\d)\d{16}(?!\d)`, `(a)\1`, `(unclosed`, `[unclosed`, `a++`, `a{2}+`, `(?>a)`, `(?#note)a`,
		`(?x)a`, `(a)?(?(1)b|c)`, `a\Z`, `\u0041`, `a{5000}`, `a{1,1001}`,
	} {
		if _, err := regexp.Compile(p); err == nil {
			t.Errorf("%s: expected Go to refuse it", p)
		}
	}
	for _, p := range []string{
		`\d{3}-\d{2}-\d{4}`, `[\w.+-]+@[\w-]+\.[\w.-]+`, `(?i)secret`, `(?i:key)=\S+`, `(?s-i)a.b`,
		`(?P<id>\d+)`, `(?<id>\d+)`, `\++1`, `[*+]+`, `\\Z`, `a{1000}`, `[{5000}]`, `\Q(?>a++\E`, `\p{L}+`,
	} {
		if _, err := regexp.Compile(p); err != nil {
			t.Errorf("%s: expected Go to compile it: %v", p, err)
		}
	}
}
