package models

import (
	"strings"
	"testing"
)

// escapeJSONText is s as it is written inside a JSON string by an encoder
// that escapes "/" as \/ and "&" as \u0026 (or, with unicodeSlash, "/" as
// \u002f): the bytes between the quotes.
func escapeJSONText(s string, unicodeSlash bool) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		switch c := s[i]; c {
		case '\\':
			b.WriteString(`\\`)
		case '"':
			b.WriteString(`\"`)
		case '/':
			if unicodeSlash {
				b.WriteString(`\u002f`)
			} else {
				b.WriteString(`\/`)
			}
		case '&':
			b.WriteString(`\u0026`)
		default:
			b.WriteByte(c)
		}
	}
	return b.String()
}

// A URL escaped as a JSON string once, twice (the body was itself a JSON
// string inside another), or more: every level keeps its credential out and
// is written back at the same level of escaping.
func TestRedactCredentials_ARepeatedlyEscapedURL(t *testing.T) {
	plains := []string{
		`Post "https://svc:SYNTHPWrep0701@provider.invalid/v1?alt=1&key=SYNTHKEYrep0701": EOF`,
		`GET https://SYNTHUTrep0702@provider.invalid/v1/x?alt=sse&access_token=SYNTHATrep0702 refused`,
		`blob https://provider.invalid/c?sv=1&sig=SYNTHSIGrep0703&api_key=SYNTHAKrep0703 expired`,
	}
	for _, unicodeSlash := range []bool{false, true} {
		for level := 1; level <= 4; level++ {
			for i, plain := range plains {
				want := RedactCredentials(plain)
				if strings.Contains(want, "SYNTH") {
					t.Fatalf("plain case %d keeps a credential: %s", i, want)
				}
				in, wantEsc := plain, want
				for l := 0; l < level; l++ {
					in, wantEsc = escapeJSONText(in, unicodeSlash), escapeJSONText(wantEsc, unicodeSlash)
				}
				got := RedactCredentials(`{"detail":"` + in + `"}`)
				if strings.Contains(got, "SYNTH") {
					t.Errorf("level %d (unicode slash %v) case %d: the credential survived:\n in:  %s\n out: %s", level, unicodeSlash, i, in, got)
				}
				if got != `{"detail":"`+wantEsc+`"}` {
					t.Errorf("level %d (unicode slash %v) case %d: not written back at its level:\n got:  %s\n want: %s", level, unicodeSlash, i, got, `{"detail":"`+wantEsc+`"}`)
				}
			}
		}
	}
	// Control: an escaped URL without a credential stays as written.
	ctl := `see https://provider.invalid/v1/docs?page=2&lang=en`
	for level := 1; level <= 4; level++ {
		ctl = escapeJSONText(ctl, false)
		if got := RedactCredentials(ctl); got != ctl {
			t.Errorf("control level %d changed:\n got:  %s\n want: %s", level, got, ctl)
		}
	}
}

// A "#" in a base_url's password: Go cuts the URL at the "#" before quoting
// it, so no "@" is left, and the front of the password is read as a port and
// repeated in the error. A URL net/url cannot read fails closed: a port that
// is not a number goes, wherever it is repeated, and so does its whole query,
// listed names or not.
func TestRedactCredentials_AnUnparsableURLFailsClosed(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "hash in the password",
			in:      `creating responses request: parse "https://svc:SYNTHPWhash0801": invalid port ":SYNTHPWhash0801" after host`,
			want:    `creating responses request: parse "https://svc:REDACTED": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHPWhash0801"}},
		{name: "hash in the password, with a path",
			in:      `parse "https://svc:SYNTHPWhash0802/v1": invalid port ":SYNTHPWhash0802" after host`,
			want:    `parse "https://svc:REDACTED/v1": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHPWhash0802"}},
		{name: "unlisted name with a port that is not a number",
			in:      `parse "https://provider.invalid:abc/v1?alt=sse&session=SYNTHSESS0803": invalid port ":abc" after host`,
			want:    `parse "https://provider.invalid:REDACTED/v1?REDACTED": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHSESS0803"}},
		{name: "unlisted name with a bad escape in the userinfo",
			in:      `parse "https://u:SYNTHPW0804%zz@provider.invalid/v1?session=SYNTHSESS0804&alt=1": invalid URL escape "%zz"`,
			want:    `parse "https://u:REDACTED@provider.invalid/v1?REDACTED": invalid URL escape "%zz"`,
			secrets: []string{"SYNTHPW0804", "SYNTHSESS0804"}},
		{name: "unlisted name with a bad escape in the host",
			in:      `parse "https://provider%zz.invalid/v1?state=SYNTHSTATE0805": invalid URL escape "%zz"`,
			want:    `parse "https://provider%zz.invalid/v1?REDACTED": invalid URL escape "%zz"`,
			secrets: []string{"SYNTHSTATE0805"}},
		{name: "control: a numeric port and an unlisted name on a URL that parses",
			in:   `Get "https://provider.invalid:8443/v1?alt=sse&page=2": EOF`,
			want: `Get "https://provider.invalid:8443/v1?alt=sse&page=2": EOF`},
	})
}
