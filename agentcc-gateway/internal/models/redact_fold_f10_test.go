package models

import (
	"strings"
	"testing"
)

// A scheme-relative URL right after a byte that ended a URL inside its query
// (<, ", ', a tab, a comma or a backslash) can hold a sensitive query name in
// its userinfo password: //svc:pre!password=post@host. The query-tail
// recovery reads "password=" as a query pair; the userinfo before it must go
// too, as F10's scheme-relative reader removes the whole password there.
func TestRedactFoldF10_SchemeRelativeUserinfoAfterQueryTerminator(t *testing.T) {
	for _, tt := range []struct{ name, in string }{
		{"angle bracket, password name",
			`https://outer.invalid?view=ok<//svc:SYNTHFOLDA1!password=SYNTHFOLDA2@inner.invalid>`},
		{"angle bracket in a sentence",
			`upstream failed: https://outer.invalid/x?view=ok<//svc:SYNTHFOLDB1!password=SYNTHFOLDB2@inner.invalid> done`},
		{"quote, ampersand and token name",
			`https://outer.invalid?view=ok"//svc:SYNTHFOLDC1&token=SYNTHFOLDC2@inner.invalid`},
		{"comma, key name",
			`https://outer.invalid?view=ok,//svc:SYNTHFOLDD1;key=SYNTHFOLDD2@inner.invalid`},
		{"second scheme-relative URL in the word",
			`https://outer.invalid?view=ok<//a:SYNTHFOLDE0@one.invalid<//svc:SYNTHFOLDE1!password=SYNTHFOLDE2@inner.invalid`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTHFOLD") {
				t.Fatalf("RedactCredentials(%q) = %q, still holds a credential", tt.in, got)
			}
			if !strings.Contains(got, redacted) {
				t.Fatalf("RedactCredentials(%q) = %q, no placeholder", tt.in, got)
			}
		})
	}
}
