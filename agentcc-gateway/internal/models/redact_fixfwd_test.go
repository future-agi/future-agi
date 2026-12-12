package models

import (
	"net/url"
	"strings"
	"testing"
)

// fixfwdEncode %-encodes s n times, as a redirect target nested n deep is
// written.
func fixfwdEncode(s string, n int) string {
	for i := 0; i < n; i++ {
		s = url.QueryEscape(s)
	}
	return s
}

// Class (i): a URL nested in a query value deeper than maxNestedURLDepth,
// %-encoded or written as is, loses its value to the placeholder rather than
// going out as written.
func TestRedactFixFwd_NestedDepthFailsClosed(t *testing.T) {
	const lit = `https://h.invalid/?n=`
	for _, tt := range []struct{ name, in, want string }{
		{"encoded four times",
			`https://h.invalid/cb?next=` + fixfwdEncode("https://u:SYNTHFD01@h.invalid/", 4) + `&alt=media`,
			`https://h.invalid/cb?next=REDACTED&alt=media`},
		{"encoded five times",
			`https://h.invalid/cb?next=` + fixfwdEncode("https://u:SYNTHFD02@h.invalid/", 5),
			`https://h.invalid/cb?next=REDACTED`},
		{"encoded four times, user-only token",
			`https://h.invalid/cb?next=` + fixfwdEncode("https://SYNTHFD03@h.invalid/", 4),
			`https://h.invalid/cb?next=REDACTED`},
		{"encoded four times, sensitive query",
			`https://h.invalid/cb?next=` + fixfwdEncode("https://h.invalid/?key=SYNTHFD04", 4),
			`https://h.invalid/cb?next=REDACTED`},
		{"encoded four times, scheme-relative",
			`https://h.invalid/cb?next=` + fixfwdEncode("//u:SYNTHFD05@h.invalid/", 4),
			`https://h.invalid/cb?next=REDACTED`},
		{"literal four deep, userinfo",
			`https://h.invalid/cb?n=` + lit + lit + lit + `https://u:SYNTHFD06@h.invalid/`,
			`https://h.invalid/cb?n=` + lit + lit + lit + `REDACTED`},
		{"literal four deep, scheme-relative",
			`https://h.invalid/cb?n=` + lit + lit + lit + `//u:SYNTHFD07@h.invalid/`,
			`https://h.invalid/cb?n=` + lit + lit + lit + `REDACTED`},
		{"literal four deep, encoded inside",
			`https://h.invalid/cb?n=` + lit + lit + lit + url.QueryEscape("https://u:SYNTHFD08@h.invalid/"),
			`https://h.invalid/cb?n=` + lit + lit + lit + `REDACTED`},
		{"in a fragment, encoded four times",
			`https://h.invalid/cb#next=` + fixfwdEncode("https://u:SYNTHFD09@h.invalid/", 4),
			`https://h.invalid/cb#next=REDACTED`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			if got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
}

// Class (ii): a byte that ends a URL (< > " \) inside its query, before a
// sensitive pair. The rest of the query, from the first sensitive name on,
// loses its value; the bytes before it stay.
func TestRedactFixFwd_TerminatorBeforeSensitivePair(t *testing.T) {
	for _, tt := range []struct{ name, in, want string }{
		{"less-than", `got https://h.invalid/p?a=1<x&key=SYNTHFT01&b=2 back`, `got https://h.invalid/p?a=1<x&key=REDACTED back`},
		{"greater-than", `got https://h.invalid/p?a=1>x&key=SYNTHFT02&b=2 back`, `got https://h.invalid/p?a=1>x&key=REDACTED back`},
		{"quote", `got https://h.invalid/p?a=1"x&key=SYNTHFT03&b=2 back`, `got https://h.invalid/p?a=1"x&key=REDACTED back`},
		{"backslash", `got https://h.invalid/p?a=1\x&key=SYNTHFT04&b=2 back`, `got https://h.invalid/p?a=1\x&key=REDACTED back`},
		{"right after the terminator", `got https://h.invalid/p?a=1<token=SYNTHFT05 back`, `got https://h.invalid/p?a=1<token=REDACTED back`},
		{"two sensitive pairs", `https://h.invalid/p?a=<x&key=SYNTHFT06&access_token=SYNTHFT06B`, `https://h.invalid/p?a=<x&key=REDACTED`},
		{"word-matched name", `https://h.invalid/p?a=<x&clientSecret=SYNTHFT07`, `https://h.invalid/p?a=<x&clientSecret=REDACTED`},
		{"in a fragment", `https://h.invalid/p#a=<x&access_token=SYNTHFT08`, `https://h.invalid/p#a=<x&access_token=REDACTED`},
		{"terminator after a sensitive pair", `https://h.invalid/p?key=SYNTHFT09<x&token=SYNTHFT09B`, `https://h.invalid/p?key=REDACTED<x&token=REDACTED`},
		{"several terminators", `https://h.invalid/p?a=<"x>&key=SYNTHFT10`, `https://h.invalid/p?a=<"x>&key=REDACTED`},
		{"JSON-escaped", `https:\/\/h.invalid\/p?a=1<x&key=SYNTHFT11`, `https:\/\/h.invalid\/p?a=1<x&key=REDACTED`},
		{"JSON-escaped quote", `{"m":"https:\/\/h.invalid\/p?a=1\"x&key=SYNTHFT12"}`, `{"m":"https:\/\/h.invalid\/p?a=1\"x&key=REDACTED`},
		{"next URL follows", `https://h.invalid/p?a=<x&key=SYNTHFT13 https://h2.invalid/?q=1`, `https://h.invalid/p?a=<x&key=REDACTED https://h2.invalid/?q=1`},
		{"next URL in the same word", `https://h.invalid/p?a=<x&key=SYNTHFT14,https://h2.invalid/?q=1`, `https://h.invalid/p?a=<x&key=REDACTED://h2.invalid/?REDACTED`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			if got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
}

// Controls for both classes: text with no credential stays byte for byte.
func TestRedactFixFwd_ControlsStay(t *testing.T) {
	const lit = `https://h.invalid/?n=`
	for _, in := range []string{
		`https://h.invalid/cb?next=` + fixfwdEncode("https://h.invalid/a?alt=media", 3),
		`https://h.invalid/cb?next=a%252520b`,
		`https://h.invalid/cb?n=` + lit + lit + lit + `plain`,
		`https://h.invalid/cb?n=` + lit + lit + lit + `a%20b`,
		`https://h.invalid/p?a=1<x&q=2 tail`,
		`https://h.invalid/p?a=1<b>bold</b> and key words`,
		`<a href="https://h.invalid/p?a=1">see</a> the key=value docs`,
		`{"url":"https://h.invalid/p?a=1","key":"value"}`,
		`https://h.invalid/p?a=1"x&page=2&max_tokens=5`,
		`https://h.invalid/p?a=1<x&token_type=bearer`,
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("changed text with no credential:\n in  %q\n got %q", in, got)
		}
	}
}
