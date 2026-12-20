package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// A key=value value goes whole, backslashes included; only a JSON string's
// closing \" ends it, so the quote stays.
func TestRedactCredentials_AValueWithABackslashGoesWhole(t *testing.T) {
	mark := func(string) string { return "REDACTED" }
	for _, tt := range []struct{ name, in, want string }{
		{"password with a backslash", `login failed: password=SYNTHpwA\SYNTHpwB rest`, `login failed: password=REDACTED rest`},
		{"token with two backslashes", `token=SYNTHtkA\\SYNTHtkB`, `token=REDACTED`},
		{"api_key with an escaped slash", `api_key: SYNTHakA\/SYNTHakB done`, `api_key: REDACTED done`},
		{"value ending a JSON string", `{"m":"secret=SYNTHsecJ\"}`, `{"m":"secret=REDACTED\"}`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := privacy.RedactCredentials(tt.in, mark)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("part of the value survived: %q", got)
			}
			if got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
}

// The privacy scrubber agrees with models on the URLs that fail closed and
// on repeatedly escaped URLs.
func TestRedactCredentials_PrivacyMatchesModelsOnFailClosedAndRepeatedEscapes(t *testing.T) {
	for _, in := range []string{
		`parse "https://svc:SYNTHPWhash0811": invalid port ":SYNTHPWhash0811" after host`,
		`parse "https://provider.invalid:abc/v1?alt=sse&session=SYNTHSESS0812": invalid port ":abc" after host`,
		`{"detail":"{\"error\":\"Post \\\"https:\\\\\\/\\\\\\/svc:SYNTHPW0813@provider.invalid\\\\\\/v1?alt=1\\\\u0026key=SYNTHKEY0813\\\": EOF\"}"}`,
	} {
		got := privacy.RedactCredentials(in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(in)
		if strings.Contains(got, "SYNTH") || strings.Contains(want, "SYNTH") {
			t.Errorf("a credential survived:\n privacy: %s\n models:  %s", got, want)
		}
		if got != want {
			t.Errorf("privacy and models disagree:\n privacy: %s\n models:  %s", got, want)
		}
	}
}
