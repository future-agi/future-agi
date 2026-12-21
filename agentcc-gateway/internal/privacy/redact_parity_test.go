package privacy_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// privacy.RedactCredentials and models.RedactCredentials both scrub the same
// upstream error text, so they must agree on every URL. The privacy regex
// has no userinfo rule and no rule for a query it cannot unescape, so a
// password, a user-only token or a key behind a bad %-escape goes out as
// written through every caller of the privacy scrubber.
func TestRedactCredentials_PrivacyMatchesModels(t *testing.T) {
	const dial = `": dial tcp 10.0.0.1:443: connect: connection refused`
	for _, tt := range []struct {
		name    string
		in      string
		secrets []string
		// unchanged inputs carry no credential and must come out as written.
		unchanged bool
	}{
		{name: "query key", in: `Post "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001` + dial,
			secrets: []string{"SYNTHQK0001"}},
		{name: "access token query", in: `Post "https://provider.invalid/v1/chat?access_token=SYNTHAT0002` + dial,
			secrets: []string{"SYNTHAT0002"}},
		{name: "userinfo user and password", in: `Post "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat` + dial,
			secrets: []string{"SYNTHPW0003"}},
		{name: "userinfo user-only token", in: `Post "https://SYNTHUT0004@provider.invalid/v1/chat` + dial,
			secrets: []string{"SYNTHUT0004"}},
		{name: "bad percent escape", in: `Post "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz` + dial,
			secrets: []string{"SYNTHBE0005"}},
		{name: "key with bad percent escape", in: `Post "https://provider.invalid/v1?key=SYNTHBK0006%zz` + dial,
			secrets: []string{"SYNTHBK0006"}},
		{name: "two URLs in one message",
			in:      `Post "https://provider.invalid/v1/chat?key=SYNTHQK0001": EOF; retried Post "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat` + dial,
			secrets: []string{"SYNTHQK0001", "SYNTHPW0003"}},
		{name: "user and password with query", in: `Get "https://admin:SYNTHPW0007@provider.invalid/v1?alt=sse` + dial,
			secrets: []string{"SYNTHPW0007"}},
		{name: "plain provider text", in: "provider error (HTTP 429): rate limit reached, retry in 30s", unchanged: true},
		{name: "URL without credentials", in: `Post "https://provider.invalid/v1/chat": EOF`, unchanged: true},
		{name: "URL with plain query", in: "https://provider.invalid/v1?alt=sse", unchanged: true},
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
			if strings.Contains(tt.in, "provider.invalid") && !strings.Contains(got, "provider.invalid") {
				t.Errorf("privacy.RedactCredentials dropped the host: %q", got)
			}
			if got != want {
				t.Errorf("privacy and models disagree:\n privacy: %q\n models:  %q", got, want)
			}
			if tt.unchanged && got != tt.in {
				t.Errorf("text without a credential changed:\n got:  %q\n want: %q", got, tt.in)
			}
		})
	}
}
