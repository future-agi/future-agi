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

// A stored pattern that does not compile is passed over: the org's other
// patterns still mask, and the rest of the text is kept.
func TestRedactor_PatternThatDoesNotCompile_IsPassedOver(t *testing.T) {
	const text = "card 4111111111111111"
	card := &RedactPatternConfig{Name: "card", Pattern: `(?<!\d)\d{16}(?!\d)`}
	other := &RedactPatternConfig{Name: "other", Pattern: "secret"}
	visa := &RedactPatternConfig{Name: "visa", Pattern: "4111"}
	cases := []struct {
		name string
		cfg  *PrivacyConfig
		want string
	}{
		{"default mode", &PrivacyConfig{Enabled: true, Patterns: []*RedactPatternConfig{other, card}}, text},
		{"patterns mode", &PrivacyConfig{Enabled: true, Mode: "patterns", Patterns: []*RedactPatternConfig{card}}, text},
		{"beside one that matches", &PrivacyConfig{Enabled: true, Patterns: []*RedactPatternConfig{card, visa}}, "card [REDACTED:visa]111111111111"},
		{"mode full", &PrivacyConfig{Enabled: true, Mode: "full", Patterns: []*RedactPatternConfig{card}}, "[REDACTED]"},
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
		`\h*\d{16}`, `\Kfoo`, `[a\b]`, `a{2,1}`, `a**`, `a{2}{3}`, `*a`, `a|*b`, `(?i)*a`, `\C`, `a\E`, `\é`,
	} {
		if _, err := regexp.Compile(p); err == nil {
			t.Errorf("%s: expected Go to refuse it", p)
		}
	}
	for _, p := range []string{
		`\d{3}-\d{2}-\d{4}`, `[\w.+-]+@[\w-]+\.[\w.-]+`, `(?i)secret`, `(?i:key)=\S+`, `(?s-i)a.b`,
		`(?P<id>\d+)`, `(?<id>\d+)`, `\++1`, `[*+]+`, `\\Z`, `a{1000}`, `[{5000}]`, `\Q(?>a++\E`, `\p{L}+`,
		`\x{2014}`, `\x{41}{2}`, `[\x{41}-\x{5A}]`, `\_`, `a+?b`, `^*a`, `a*(?i)*`, `a{,5}`, `a{01}*`, `(a|b)*`,
	} {
		if _, err := regexp.Compile(p); err != nil {
			t.Errorf("%s: expected Go to compile it: %v", p, err)
		}
	}
}
