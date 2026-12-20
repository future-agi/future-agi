package models

import (
	"net/url"
	"strings"
	"testing"
	"time"
)

// Cases an adversarial pass found against the first fix-forward: each
// credential goes, each control stays, and nothing takes super-linear time.
func TestRedactFixFwd_RefutedBypasses(t *testing.T) {
	enc := func(s string, n int) string {
		for i := 0; i < n; i++ {
			s = url.QueryEscape(s)
		}
		return s
	}
	for _, tt := range []struct{ name, in string }{
		// (i) a layer that does not unescape, and an encoded URL before a literal one.
		{"bad escape at depth 2", `https://h.invalid/cb?next=` + url.QueryEscape("%zz"+enc("https://u:SYNTHRB01@h.invalid/", 3))},
		{"bad escape at depth 3", `https://h.invalid/cb?next=` + enc("%zz"+enc("https://u:SYNTHRB02@h.invalid/", 2), 2)},
		{"encoded before literal", `https://h.invalid/cb?next=` + enc("https://u:SYNTHRB03@h.invalid/", 4) + `+ftp://h.invalid/`},
		// (ii) a scheme-relative userinfo before the tail pair, escaped names,
		// a soft byte before the hard one, a value running into "://".
		{"scheme-relative before tail pair", `https://h.invalid/?a=<//u:SYNTHRB04@h.invalid/&key=SYNTHRB04K`},
		{"escaped name", `https://h.invalid/p?a=1"&token=SYNTHRB05`},
		{"escaped equals", `https://h.invalid/p?a=1"&token=SYNTHRB06`},
		{"comma then less-than", `https://h.invalid/p?a=1,b<x&key=SYNTHRB07`},
		{"apostrophe then quote", `https://h.invalid/p?a=1'b"x&key=SYNTHRB08`},
		{"value into a scheme", `https://h.invalid/p?a=1"&token=SYNTHRB09://x.invalid/`},
		{"tab in the tail", "https://h.invalid/p?a=1<x\t&key=SYNTHRB10"},
		// (vi) a cut scheme-relative URL.
		{"cut scheme-relative", ``},
	} {
		if tt.in == "" {
			continue
		}
		t.Run(tt.name, func(t *testing.T) {
			if got := RedactCredentials(tt.in); strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
		})
	}
	if got := RedactCutText("refused x //u:SYNTHRB11", true); strings.Contains(got, "SYNTH") {
		t.Errorf("a cut scheme-relative credential survived: %q", got)
	}
	if got := RedactCutText("refused x //SYNTHRB12TOKEN", true); strings.Contains(got, "SYNTH") {
		t.Errorf("a cut scheme-relative token survived: %q", got)
	}
}

// Controls the first fix-forward changed: they stay byte for byte.
func TestRedactFixFwd_RefutedControls(t *testing.T) {
	for _, in := range []string{
		`see //cdn/react@18.2.0/x.js`,
		`see //unpkg/react@18.2.0`,
		`see //registry:4873/lodash@4.17.21`,
		`see //host#frag@section.v2`,
		`see "//api/v1@2.0"`,
		`see //wiki/User@Example.org`,
		`https://h.invalid/search?q=50%25off`,
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("changed text with no credential:\n in  %q\n got %q", in, got)
		}
	}
}

// A run of "=//" inside nested query values stays linear to redact.
func TestRedactFixFwd_NestedSchemeRelativeStaysLinear(t *testing.T) {
	for _, in := range []string{
		strings.Repeat("=//a?b", 4000) + "=c@x.y",
		"https://a.invalid/?q" + strings.Repeat("=//a?b", 4000) + "=c@x.y",
		strings.Repeat("=//SYNTHTOKEN1/a?b", 2000) + "=c@x.y",
	} {
		start := time.Now()
		RedactCredentials(in)
		if d := time.Since(start); d > 2*time.Second {
			t.Errorf("%d bytes took %v", len(in), d)
		}
	}
}
