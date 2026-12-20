package openai

import (
	"strings"
	"testing"
)

func TestSecurityRedTeam_ParseProviderErrorRedactsJSONErrorCredentials(t *testing.T) {
	secret := "redteam-openai-upstream-secret-77665544"
	body := []byte(`{"error":{"message":"upstream failure calling https://user:` + secret + `@upstream.vendor.test/v1?api_key=` + secret + `","type":"upstream_error","code":"bad_gateway"}}`)
	apiErr := parseProviderError(502, body)
	if apiErr == nil {
		t.Fatal("expected non-nil APIError")
	}
	if strings.Contains(apiErr.Message, secret) {
		t.Fatalf("expected credentials in parsed OpenAI JSON error to be redacted, got: %q", apiErr.Message)
	}
}
