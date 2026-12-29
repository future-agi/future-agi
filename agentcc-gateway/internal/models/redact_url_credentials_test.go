package models

import (
	"strings"
	"testing"
	"time"
)

func TestRedactCredentials_HardenedURLCases(t *testing.T) {
	cases := []struct {
		id, in string
	}{
		// '@' in username before '#' in password (scheme-relative & scheme-ful).
		{"at-before-hash/sr", `see //us@er:SYNTHH1PW#tail@h.invalid/x`},
		{"at-before-hash/sr-b", `see //a@b:SYNTHH1PWb#c@h.invalid/`},
		{"at-before-hash/scheme", `see https://us@er:SYNTHH1PWc#tail@h.invalid/x`},
		// '/' between '#' and '@' for single-word token and password.
		{"slash-between-hash-at/sr", `see //SYNTHH2TOK#x/y@h.invalid/x`},
		{"slash-between-hash-at/scheme", `see https://SYNTHH2TOKb#x/y@h.invalid/x`},
		{"slash-between-hash-at/sr-pw", `see //u:SYNTHH2PW#x/y@h.invalid/x`},
		// Second '@' after first in slash segment.
		{"double-at-slash/sr", `see //u:SYNTHS4PW/x@y@h.invalid/x`},
		{"double-at-slash/sr-tok", `see //SYNTHS4TOK/x@y@h.invalid/x`},
		{"double-at-slash/scheme", `see https://SYNTHS4SCH/x@y@h.invalid/x`},
		// Nested URL after '"' or '<' inside outer query context.
		{"nested-outer-query/path", `https://h.invalid/?q=1"next=https://n.invalid/p&key=SYNTHT1A`},
		{"nested-outer-query/auth", `https://h.invalid/?q=1<https://n.invalid&key=SYNTHT1B`},
		{"nested-outer-query/auth2", `https://h.invalid/?q=1"u=https://n.invalid&token=SYNTHT1C`},
		{"nested-outer-query/userinfo", `https://h.invalid/?q=1"next=https://u:SYNTHUPW@n.invalid&key=SYNTHT1U`},
		{"nested-outer-query/json-escaped", `{"m":"https:\/\/h.invalid\/?q=1\"next=https:\/\/n.invalid\/p\u0026key=SYNTHT1E"}`},
		{"nested-outer-query/bad-escape", `https://h.invalid/?q=1<https://n.invalid&key=SYNTHT1H%zz`},
		// Go lookup echo of misread host.
		{"misread-host-echo", `Get "https://SYNTHH2ECHO#x/y@h.invalid/x": lookup SYNTHH2ECHO: no such host`},
	}

	for _, tt := range cases {
		t.Run(tt.id, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("%s: credential leaked: in=%q out=%q", tt.id, tt.in, got)
			}
		})
	}
}

func TestRedactCredentials_NonCredentialControls(t *testing.T) {
	controls := []string{
		"plain error message without urls",
		"// just a comment without host",
		"see //cdn.example.com/assets/app.js for details",
		"contact support@example.com for help",
		"path //a/b/c/d has no credentials",
	}
	for _, in := range controls {
		if got := RedactCredentials(in); got != in {
			t.Errorf("control modified: in=%q got=%q", in, got)
		}
	}
}

func TestRedactCredentials_LinearTime(t *testing.T) {
	in := "see //" + strings.Repeat("a", 50000) + "@h.invalid/x"
	start := time.Now()
	got := RedactCredentials(in)
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("redaction took %s (expected linear time)", elapsed)
	}
	if strings.Contains(got, strings.Repeat("a", 100)) {
		t.Fatalf("expected long userinfo to be redacted")
	}
}
