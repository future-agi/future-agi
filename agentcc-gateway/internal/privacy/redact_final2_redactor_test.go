package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The URL shapes the one URL rule set missed (a password that ends the
// authority net/url reads, a doubly escaped URL, a query going on past a
// comma, a fragment, a nested URL, a signed URL's names) are redacted alike
// by the privacy scrubber and models, and neither lets the credential out.
func TestRedactFinal2_PrivacyMatchesModels(t *testing.T) {
	for _, tt := range []struct {
		name    string
		in      string
		secrets []string
	}{
		{name: "slash in the password", in: `parse "https://svc:SYNTHPW2801/slash@provider.invalid/v1/responses": invalid port ":SYNTHPW2801" after host`,
			secrets: []string{"SYNTHPW2801", "slash"}},
		{name: "space in the password", in: `parse "https://svc:SYNTH PW2802@provider.invalid/v1": net/url: invalid userinfo`,
			secrets: []string{"PW2802"}},
		{name: "doubly escaped password", in: `{"error":"{\"message\":\"GET https:\\/\\/u:SYNTHPW2803@provider.invalid\\/ failed\"}"}`,
			secrets: []string{"SYNTHPW2803"}},
		{name: "comma before a sig", in: `Get "https://provider.invalid/o?fields=id,name&sig=SYNTHSG2804": EOF`,
			secrets: []string{"SYNTHSG2804"}},
		{name: "percent-encoded nested URL", in: `rejected https://gw.invalid/cb?next=https%3A%2F%2Fu%3ASYNTHPW2805%40provider.invalid%2F`,
			secrets: []string{"SYNTHPW2805"}},
		{name: "signature in a signed URL", in: `rejected https://provider.invalid/b/o?X-Amz-Signature=SYNTHSG2806&X-Goog-Signature=SYNTHGS2806 expired`,
			secrets: []string{"SYNTHSG2806", "SYNTHGS2806"}},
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
			if !strings.Contains(got, "provider.invalid") {
				t.Errorf("privacy.RedactCredentials dropped the host: %q", got)
			}
			if got != want {
				t.Errorf("privacy and models disagree:\n privacy: %q\n models:  %q", got, want)
			}
		})
	}
}
