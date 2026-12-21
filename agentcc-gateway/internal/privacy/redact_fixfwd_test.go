package privacy_test

import (
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The privacy scrubber agrees with models on a nested URL deeper than the
// nesting bound and on a byte that ends a URL inside its query before a
// sensitive pair, and neither lets the credential through.
func TestRedactFixFwd_PrivacyMatchesModels(t *testing.T) {
	enc := "https://u:SYNTHPFD01@h.invalid/"
	for i := 0; i < 4; i++ {
		enc = url.QueryEscape(enc)
	}
	for _, in := range []string{
		`could not fetch https://provider.invalid/cb?next=` + enc + ` for image_url`,
		`could not fetch https://provider.invalid/cb?n=https://h.invalid/?n=https://h.invalid/?n=https://h.invalid/?n=https://u:SYNTHPFD02@h.invalid/ for image_url`,
		`could not fetch https://provider.invalid/o?alt=media<x&key=SYNTHPFT03&b=2 for image_url`,
		`could not fetch https://provider.invalid/o?alt=media"x&access_token=SYNTHPFT04 for image_url`,
		`could not fetch https://provider.invalid/o?alt=media>x&clientSecret=SYNTHPFT05 for image_url`,
		`could not fetch https://provider.invalid/o?alt=media\x&token=SYNTHPFT06 for image_url`,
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
