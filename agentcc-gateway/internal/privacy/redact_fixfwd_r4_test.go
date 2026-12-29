package privacy_test

import (
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The privacy scrubber agrees with models after a scheme-relative rewrite
// in a nested value (R3-depth-3: a token-shaped decoy word; SRS-1: a "/" in
// the userinfo's password), and a later %-encoded credential in the same
// value does not survive either. Only case ids and LEAK/OK are reported.
func TestRedactFixFwdR4_PrivacyAfterSchemeRelativeRewrite(t *testing.T) {
	enc := url.QueryEscape("https://u:SYNTHPR401@h.invalid/")
	for _, c := range []struct{ id, in string }{
		{"R3-depth-3/privacy-encoded-pair", `could not fetch https://provider.invalid/cb?next=//dec0y1234/x@cdn.invalid/a%3Fu%3D` + enc + ` for image_url`},
		{"R3-depth-3/privacy-adjacent", `could not fetch https://provider.invalid/cb?next=//dec0y1234/x@cdn.invalid/a` + enc + ` for image_url`},
		{"SRS-1/privacy-encoded-pair", `could not fetch https://provider.invalid/cb?next=//u:SYNTHPR402/x@cdn.invalid/a%3Fu%3D` + enc + ` for image_url`},
		{"SRS-1/privacy-literal-pair", `could not fetch https://provider.invalid/cb?next=//u:SYNTHPR402/x@cdn.invalid/a?u=` + enc + ` for image_url`},
	} {
		got := privacy.RedactCredentials(c.in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(c.in)
		if strings.Contains(got, "SYNTH") {
			t.Errorf("%s: privacy LEAK", c.id)
		}
		if strings.Contains(want, "SYNTH") {
			t.Errorf("%s: models LEAK", c.id)
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}
