package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The echo of a credential recorded after chained rewrites goes whole
// through the privacy scrubber too when another credential in the same
// message already covers the front of that echo, and the scrubber agrees
// with models. Only case ids and LEAK/OK are reported.
func TestPrivacyRemovesChainedEchoWhoseFrontAnotherCredentialCovers(t *testing.T) {
	const pfx = "could not fetch https://provider.invalid/cb?next="
	for _, c := range []struct{ id, user, short, token, cover string }{
		{"chained-rewrites/front-covered-by-a-later-password", "u", "Qz", "SYNTHPANC1", "=//u:Qz="},
		{"chained-rewrites/part-covered-by-a-later-password", "u", "Qz", "SYNTHPANC2", "u:Qz=//"},
		{"chained-rewrites/marker-side-covered-by-a-later-password", "v", "Q", "SYNTHPANC3", "Q=//SYNTHPANC3"},
	} {
		echo := "=//" + c.user + ":" + c.short + "=//" + c.token
		in := pfx + encodeTimes("http://w:", 2) + encodeTimes("=//"+c.user+":"+c.short, 1) + "=//" + c.token +
			"@h1.invalid failed; then https://k:" + c.cover + "@h2.invalid/ failed; saw " + echo + " end"
		got := privacy.RedactCredentials(in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(in)
		for side, out := range map[string]string{"privacy": got, "models": want} {
			if strings.Contains(out, "SYNTH") || strings.Contains(out, "saw =//") || strings.Contains(out, c.user+":") || strings.Contains(out, c.cover) {
				t.Errorf("%s: %s LEAK", c.id, side)
			}
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}
