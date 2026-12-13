package gemini_test

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// The synthetic key models.RedactCredentials' own tests use.
const syntheticKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// A translated GenAI error carries no credential in a URL into the caller's
// body. The handlers hand this translator raw err.Error() text, which for a
// provider that could not be reached is the whole URL it called, key and all.
func TestErrorFromCanonical_RedactsEveryCredentialForm(t *testing.T) {
	for _, message := range []string{
		`gemini: request failed: Post https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=` + syntheticKey + `: http2: server sent GOAWAY and closed the connection; LastStreamID=77, ErrCode=NO_ERROR, debug="server_shutting_down"`,
		`Post https://host/v1?key=` + syntheticKey + `: boom`,
		`GET https://host/v1?api_key=` + syntheticKey,
		`GET https://host/v1?access_token=` + syntheticKey,
		`Post https://user:` + syntheticKey + `@host/v1: boom`,
		`Post "https://host/v1?key=` + syntheticKey + `": boom`,
		`tried https://a/v1?key=` + syntheticKey + ` then https://b/v1?key=` + syntheticKey,
	} {
		apiErr := &models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeServer, Code: "provider_502", Message: message}
		status, body, ct := gemini.New().ErrorFromCanonical(apiErr)

		if strings.Contains(string(body), syntheticKey) {
			t.Errorf("the credential reached the translated body:\n%s", body)
		}
		// Only the message changes.
		if status != http.StatusBadGateway || ct != "application/json" {
			t.Errorf("status=%d content-type=%q, want 502 application/json", status, ct)
		}
		var resp struct {
			Error struct {
				Code    int              `json:"code"`
				Message string           `json:"message"`
				Status  string           `json:"status"`
				Details []map[string]any `json:"details"`
			} `json:"error"`
		}
		if err := json.Unmarshal(body, &resp); err != nil {
			t.Fatalf("body is not JSON: %v\n%s", err, body)
		}
		if resp.Error.Code != http.StatusBadGateway || resp.Error.Status != "INTERNAL" || len(resp.Error.Details) != 1 || resp.Error.Details[0]["reason"] != "provider_502" {
			t.Errorf("error = %+v, want code 502, status INTERNAL, reason provider_502", resp.Error)
		}
		if want := models.RedactCredentials(message); resp.Error.Message != want {
			t.Errorf("message = %q, want %q", resp.Error.Message, want)
		}
	}
}

// A message with no credential in it comes back exactly as it was.
func TestErrorFromCanonical_LeavesOrdinaryMessagesUnredacted(t *testing.T) {
	for _, message := range []string{
		"provider error (HTTP 429): rate limit reached, retry in 30s",
		`Post https://generativelanguage.googleapis.com/v1beta/models/x:generateContent: connection refused`,
	} {
		_, body, _ := gemini.New().ErrorFromCanonical(&models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeServer, Message: message})
		var resp struct {
			Error struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if err := json.Unmarshal(body, &resp); err != nil {
			t.Fatal(err)
		}
		if resp.Error.Message != message {
			t.Errorf("message was rewritten:\n  in:  %s\n  out: %s", message, resp.Error.Message)
		}
	}
}
