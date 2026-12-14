package models

import (
	"strings"
	"testing"
	"time"
)

// gateway-v2 adversarial lens regressions covering SRH-1, SRH-2, SRS-4, and TERM-1.
// All 11 probe cases must drop every SYNTH credential while preserving surrounding
// non-secret diagnostic text.
func TestRedactOME915_LensRegressions(t *testing.T) {
	cases := []struct {
		id, in, want string
	}{
		// SRH-1: '@' in the username before a '#' in the password.
		{"SRH-1/sr", `see //us@er:SYNTHH1PW#tail@h.invalid/x`, `see //us@er:REDACTED@h.invalid/x`},
		{"SRH-1/sr-b", `see //a@b:SYNTHH1PWb#c@h.invalid/`, `see //a@b:REDACTED@h.invalid/`},
		{"SRH-1/scheme", `see https://us@er:SYNTHH1PWc#tail@h.invalid/x`, `see https://us@er:REDACTED@h.invalid/x`},
		// SRH-2: '/' between '#' and '@' for a single-word token and password.
		{"SRH-2/sr", `see //SYNTHH2TOK#x/y@h.invalid/x`, `see //REDACTED@h.invalid/x`},
		{"SRH-2/scheme", `see https://SYNTHH2TOKb#x/y@h.invalid/x`, `see https://REDACTED@h.invalid/x`},
		{"SRH-2/sr-pw", `see //u:SYNTHH2PW#x/y@h.invalid/x`, `see //u:REDACTED@h.invalid/x`},
		// SRS-4: second '@' after the first in the slash segment.
		{"SRS-4/sr", `see //u:SYNTHS4PW/x@y@h.invalid/x`, `see //u:REDACTED@h.invalid/x`},
		{"SRS-4/sr-tok", `see //SYNTHS4TOK/x@y@h.invalid/x`, `see //REDACTED@h.invalid/x`},
		// TERM-1: tail scan stops at a nested URL's scheme separator after '"' or '<'.
		{"TERM-1/path", `https://h.invalid/?q=1"next=https://n.invalid/p&key=SYNTHT1A`, `https://h.invalid/?q=1"next=https://n.invalid/p&key=REDACTED`},
		{"TERM-1/auth", `https://h.invalid/?q=1<https://n.invalid&key=SYNTHT1B`, `https://h.invalid/?q=1<https://n.invalid&key=REDACTED`},
		{"TERM-1/auth2", `https://h.invalid/?q=1"u=https://n.invalid&token=SYNTHT1C`, `https://h.invalid/?q=1"u=https://n.invalid&token=REDACTED`},
	}

	for _, tt := range cases {
		t.Run(tt.id, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("%s: credential leaked: in=%q out=%q", tt.id, tt.in, got)
			}
			if got != tt.want {
				t.Errorf("%s: got %q, want %q", tt.id, got, tt.want)
			}
			if cutGot := RedactCutText(tt.in, true); strings.Contains(cutGot, "SYNTH") {
				t.Errorf("%s/cut: credential leaked: out=%q", tt.id, cutGot)
			}
		})
	}
}

func TestRedactOME915_CompoundVariants(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			"SRH-1+SRH-2 combined",
			`see //us@er:SYNTHH12PW#x/y@h.invalid/x`,
			`see //us@er:REDACTED@h.invalid/x`,
		},
		{
			"SRH-2 scheme token with Go lookup echo",
			`Get "https://SYNTHH2ECHO#x/y@h.invalid/x": lookup SYNTHH2ECHO: no such host`,
			`Get "https://REDACTED@h.invalid/x": lookup REDACTED: no such host`,
		},
		{
			"SRS-4 scheme-ful token with two @ signs",
			`see https://SYNTHS4SCH/x@y@h.invalid/x`,
			`see https://REDACTED@h.invalid/x`,
		},
		{
			"TERM-1 nested URL also carries userinfo",
			`https://h.invalid/?q=1"next=https://u:SYNTHUPW@n.invalid&key=SYNTHT1U`,
			`https://h.invalid/?q=1"next=https://u:REDACTED@n.invalid&key=REDACTED`,
		},
		{
			"TERM-1 nested URL followed by second hard terminator",
			`https://h.invalid/?q=1"next=https://n.invalid/p"x&key=SYNTHT1D`,
			`https://h.invalid/?q=1"next=https://n.invalid/p"x&key=REDACTED`,
		},
		{
			"TERM-1 JSON-escaped nested URL",
			`{"m":"https:\/\/h.invalid\/?q=1\"next=https:\/\/n.invalid\/p\u0026key=SYNTHT1E"}`,
			`{"m":"https:\/\/h.invalid\/?q=1\"next=https:\/\/n.invalid\/p\u0026key=REDACTED"}`,
		},
		{
			"TERM-1 outer sensitive pair before nested URL and another after",
			`https://h.invalid/?q=1"key=SYNTHT1F&next=https://n.invalid/p&token=SYNTHT1G`,
			`https://h.invalid/?q=1"key=REDACTED://n.invalid/p&token=REDACTED`,
		},
		{
			"TERM-1 bad escape in outer query fails closed",
			`https://h.invalid/?q=1<https://n.invalid&key=SYNTHT1H%zz`,
			`https://h.invalid/?q=1<https://n.invalid&REDACTED`,
		},
		{
			"TERM-1 outer path then nested URL with query",
			`https://h.invalid/?q=1<https://n.invalid&next=/a/b&key=SYNTHT1I`,
			`https://h.invalid/?q=1<https://n.invalid&next=/a/b&key=REDACTED`,
		},
	}
	for _, tt := range cases {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("%s: credential leaked: out=%q", tt.name, got)
			}
			if got != tt.want {
				t.Errorf("%s: got %q, want %q", tt.name, got, tt.want)
			}
		})
	}
}

func TestRedactOME915_ControlsUntouched(t *testing.T) {
	controls := []string{
		`https://example.com#/users/alice@example.com`,
		`https://localhost#/users/alice@example.com`,
		`https://app.invalid/p#/users/alice@example.com`,
		`https://example.com?next=/users/alice@example.com`,
		`see //host#x/y@section.v2`,
		`see //cdn/react@18.2.0/x.js`,
		`see //h.invalid/x@y@z.invalid`,
		`https://h.invalid/?q=1"next=https://n.invalid/p&page=2`,
		`https://h.invalid/?q=1<https://n.invalid&alt=media`,
		`{"a":"https://h.invalid/?q=1","b":"https://n.invalid/p","key":"value"}`,
		`<a href="https://h.invalid/?q=1">link</a> and https://n.invalid/p key=value`,
		`[docs](https://example.com/guide#mailto:support@example.com)`,
	}
	for _, in := range controls {
		if got := RedactCredentials(in); got != in {
			t.Errorf("control text changed:\n in  %q\n got %q", in, got)
		}
	}
}

func TestRedactOME915_LinearTime(t *testing.T) {
	const n = 100000
	for _, in := range []string{
		"https://h.invalid/?q=1\"next=https://n.invalid" + strings.Repeat("&a=1", n/4),
		strings.Repeat(`//a@b:pw`, n/8),
		"https://h.invalid/?q=1" + strings.Repeat(`"https://n.invalid`, n/20),
	} {
		start := time.Now()
		RedactCredentials(in)
		if d := time.Since(start); d > 2*time.Second {
			t.Errorf("redacting %d bytes took %v", len(in), d)
		}
	}
}
