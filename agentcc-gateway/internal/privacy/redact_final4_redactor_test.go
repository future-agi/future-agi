package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The privacy scrubber agrees with models on a soft terminator in a path,
// a parameter name no exact list holds, a nested URL encoded twice, and a
// token holding a "/" that Go took for the host.
func TestRedactFinal4_PrivacyMatchesModelsOnCloseVariants(t *testing.T) {
	for _, in := range []string{
		`could not fetch https://storage.provider.invalid/o/a,b.png?key=SYNTHP4PATH01 for image_url`,
		`could not fetch https://provider.invalid/cb?accessToken=SYNTHP4CAMEL02&alt=media`,
		`could not fetch https://provider.invalid/cb?next=https%253A%252F%252Fu%253ASYNTHP4NEST03%2540h.invalid%252F`,
		`Post "https://SYNTHP4TOK04/x@provider.invalid/v1/chat/completions": dial tcp: lookup SYNTHP4TOK04: no such host`,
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
