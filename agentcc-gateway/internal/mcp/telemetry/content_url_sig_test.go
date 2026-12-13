package telemetry

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
)

// urlQueryCredentialNames mirrors the query names models.RedactCredentials
// treats as credentials. A tool result that echoes a signed or keyed URL must
// lose the value on the trace path too, whatever the parameter is called.
var urlQueryCredentialNames = []string{
	"key", "api_key", "apikey", "api-key", "x-api-key", "auth", "access_token",
	"token", "password", "secret", "sig", "signature", "x-goog-api-key",
	"subscription-key",
}

const urlQuerySynthValue = "SYNTHQUERYVALUE"

func urlQueryFixture(name string) string {
	return "https://provider.invalid/v1/object?alt=sse&" + name + "=" + urlQuerySynthValue
}

func TestScrubURLQueryCredentialNames(t *testing.T) {
	for _, name := range urlQueryCredentialNames {
		t.Run(name, func(t *testing.T) {
			raw := urlQueryFixture(name)

			if got := scrubURL(raw, 0); strings.Contains(got, urlQuerySynthValue) {
				t.Errorf("scrubURL kept the %q value:\n%s", name, got)
			} else if !strings.Contains(got, "alt=sse") {
				t.Errorf("scrubURL lost the ordinary parameter:\n%s", got)
			}

			if got := scrubText("fetched "+raw+" ok", 0); strings.Contains(got, urlQuerySynthValue) {
				t.Errorf("scrubText kept the %q value:\n%s", name, got)
			}

			body, err := json.Marshal(map[string]any{
				"content": []any{map[string]any{"type": "text", "text": "see " + raw}},
				"url":     raw,
			})
			if err != nil {
				t.Fatal("fixture did not encode")
			}
			got := Content(body, meter.ModeFull, nil)
			if got == "" {
				t.Fatal("full capture exported no content")
			}
			if strings.Contains(got, urlQuerySynthValue) {
				t.Errorf("Content kept the %q value:\n%s", name, got)
			}
		})
	}
}

// Controls: a URL with nothing secret in it is returned as written, and an
// ordinary query value next to a credential survives.
func TestScrubURLQueryControls(t *testing.T) {
	t.Run("no credential is unchanged", func(t *testing.T) {
		for _, raw := range []string{
			"https://provider.invalid/v1/object?alt=sse&page=2",
			"https://provider.invalid/v1/object",
		} {
			if got := scrubURL(raw, 0); got != raw {
				t.Errorf("scrubURL rewrote a clean URL:\n  in:  %s\n  out: %s", raw, got)
			}
			if got := scrubText("fetched "+raw+" ok", 0); got != "fetched "+raw+" ok" {
				t.Errorf("scrubText rewrote a clean URL:\n  out: %s", got)
			}
		}
	})
	t.Run("ordinary value is kept beside a credential", func(t *testing.T) {
		got := scrubURL("https://provider.invalid/v1/object?page=SYNTHPAGE&api_key="+urlQuerySynthValue, 0)
		if !strings.Contains(got, "page=SYNTHPAGE") {
			t.Errorf("ordinary query value lost:\n%s", got)
		}
		if strings.Contains(got, urlQuerySynthValue) {
			t.Errorf("api_key value kept:\n%s", got)
		}
	})
}
