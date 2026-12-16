package gemini

import (
	"net/http"
	"strings"
	"testing"
)

// Confirm that a Gemini service-account access token echoed in a non-401
// upstream error body is withheld and never returned to the caller.
func TestGeminiParseErrorRedactsServiceAccountAccessToken(t *testing.T) {
	const saToken = "ya29.synthetic-service-account-token-918273645"
	p := &Provider{id: "vertex-gemini", vertexAI: true}
	body := []byte(`{"error":{"code":500,"message":"upstream failed with token ` + saToken + `","status":"INTERNAL"}}`)

	apiErr := p.parseError(http.StatusInternalServerError, body, saToken)
	if apiErr == nil {
		t.Fatal("expected *models.APIError")
	}
	if strings.Contains(apiErr.Message, saToken) {
		t.Errorf("parseError leaked Gemini service-account access token: %q", apiErr.Message)
	}
}
