package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The URLs net/url cannot parse and the JSON-escaped URLs are redacted by the
// one URL rule set, so the privacy scrubber and models agree on them and
// neither lets the credential through.
func TestRedactCredentials_PrivacyMatchesModelsOnUnparsableAndEscapedURLs(t *testing.T) {
	for _, tt := range []struct {
		name    string
		in      string
		secrets []string
	}{
		{name: "password with a bad escape", in: `parse "https://svc:SYNTHPW0301%zz@provider.invalid/v1": invalid URL escape "%zz"`,
			secrets: []string{"SYNTHPW0301"}},
		{name: "user-only token with a bare percent", in: `parse "https://SYNTHUT0302%@provider.invalid/v1": invalid URL escape "%"`,
			secrets: []string{"SYNTHUT0302"}},
		{name: "port that is not a number", in: `parse "https://svc:SYNTHPW0303@provider.invalid:abc/v1?sig=SYNTHSG0303": invalid port ":abc" after host`,
			secrets: []string{"SYNTHPW0303", "SYNTHSG0303"}},
		{name: "escaped slashes and a key", in: `{"error":{"message":"Post \"https:\/\/provider.invalid\/v1?key=SYNTHQK0304\": EOF"}}`,
			secrets: []string{"SYNTHQK0304"}},
		{name: "escaped slashes and a password", in: `{"message":"https:\/\/svc:SYNTHPW0305@provider.invalid\/v1"}`,
			secrets: []string{"SYNTHPW0305"}},
		{name: "escaped slashes and a user-only token", in: `{"message":"https:\/\/SYNTHUT0306@provider.invalid\/v1"}`,
			secrets: []string{"SYNTHUT0306"}},
		{name: "unicode-escaped slashes and access_token", in: `{"message":"https:\u002f\u002fprovider.invalid\u002fv1?access_token=SYNTHAT0307"}`,
			secrets: []string{"SYNTHAT0307"}},
		{name: "escaped ampersand before api_key", in: `{"message":"https:\/\/provider.invalid\/v1?alt=sse\u0026api_key=SYNTHAK0308"}`,
			secrets: []string{"SYNTHAK0308"}},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := privacy.RedactCredentials(tt.in, func(string) string { return "REDACTED" })
			want := models.RedactCredentials(tt.in)
			for _, secret := range tt.secrets {
				if strings.Contains(got, secret) {
					t.Errorf("privacy.RedactCredentials kept %q: %q", secret, got)
				}
				if strings.Contains(want, secret) {
					t.Errorf("models.RedactCredentials kept %q: %q", secret, want)
				}
			}
			if !strings.Contains(got, "provider") {
				t.Errorf("privacy.RedactCredentials dropped the host: %q", got)
			}
			if got != want {
				t.Errorf("privacy and models disagree:\n privacy: %q\n models:  %q", got, want)
			}
		})
	}
}
