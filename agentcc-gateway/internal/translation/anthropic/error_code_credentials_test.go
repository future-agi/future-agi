package anthropic_test

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// An error answered in Anthropic's dialect on a translated request carries
// the gateway's error code as error.code. That code can be an upstream's own
// text, so a credential in a URL inside it is removed before the body is
// written, as every other dialect's error writer removes it. A code with no
// credential in it is sent unchanged.

// codeSecretBody is the distinctive part of the synthetic credentials below:
// it must not reach the client in any form.
const codeSecretBody = "codeSecret7Q4wXv9"

// credentialCodeForms are the shapes of a credential in an error code: a
// password in a URL's userinfo and a key in its query string.
func credentialCodeForms() map[string]string {
	key := "sk-test-" + codeSecretBody
	return map[string]string{
		"userinfo-password": "https://user:" + key + "@example.invalid/v1/chat",
		"query-api-key":     "https://example.invalid/v1/chat?api_key=" + key,
	}
}

// leaksCodeSecret reports whether body holds the secret raw, JSON-escaped or
// percent-encoded.
func leaksCodeSecret(body string) bool {
	escaped, _ := json.Marshal(codeSecretBody)
	forms := []string{
		codeSecretBody,
		strings.Trim(string(escaped), `"`),
		url.QueryEscape(codeSecretBody),
		url.PathEscape(codeSecretBody),
	}
	for _, f := range forms {
		if strings.Contains(body, f) {
			return true
		}
	}
	return false
}

// clientError is the body as an Anthropic client decodes it.
type clientError struct {
	Type  string `json:"type"`
	Error struct {
		Type    string `json:"type"`
		Message string `json:"message"`
		Code    string `json:"code"`
	} `json:"error"`
}

func TestErrorFromCanonicalRemovesACredentialFromTheCode(t *testing.T) {
	tr := anthropic.New()
	type tc struct {
		id     string
		apiErr *models.APIError
	}
	var cases []tc
	for shape, code := range credentialCodeForms() {
		cases = append(cases,
			tc{"credential-url-in-code/" + shape, &models.APIError{
				Status: http.StatusBadGateway, Type: models.ErrTypeServer,
				Code: code, Message: "upstream failed",
			}},
			// The message already went through the redactor and holds its
			// placeholder; the code still holds a credential of its own.
			tc{"redacted-message-plus-credential-code/" + shape, &models.APIError{
				Status: http.StatusBadGateway, Type: models.ErrTypeServer,
				Code:    code,
				Message: "upstream failed at https://user:REDACTED@example.invalid/v1/chat",
			}},
		)
	}
	for _, c := range cases {
		t.Run(c.id, func(t *testing.T) {
			status, body, ct := tr.ErrorFromCanonical(c.apiErr)
			if status != http.StatusBadGateway || ct != "application/json" {
				t.Errorf("%s: unexpected status or content type", c.id)
			}
			var got clientError
			if err := json.Unmarshal(body, &got); err != nil || got.Type != "error" {
				t.Fatalf("%s: not an Anthropic error body", c.id)
			}
			if leaksCodeSecret(string(body)) || leaksCodeSecret(got.Error.Code) || leaksCodeSecret(got.Error.Message) {
				t.Errorf("%s: LEAK", c.id)
			} else {
				t.Logf("%s: OK", c.id)
			}
			// The code still says where the failure came from, with only the
			// credential replaced.
			if !strings.Contains(got.Error.Code, "example.invalid") {
				t.Errorf("%s: the code lost more than its credential", c.id)
			}
		})
	}
}

// A code with no credential in it, the gateway's own or a provider's, is
// sent as it was.
func TestErrorFromCanonicalKeepsACodeWithNoCredential(t *testing.T) {
	tr := anthropic.New()
	for _, code := range []string{"provider_502", "gateway_timeout", "content_blocked"} {
		id := "plain-code/" + code
		_, body, _ := tr.ErrorFromCanonical(&models.APIError{
			Status: http.StatusBadGateway, Type: models.ErrTypeServer, Code: code, Message: "upstream failed",
		})
		var got clientError
		if err := json.Unmarshal(body, &got); err != nil {
			t.Fatalf("%s: not an Anthropic error body", id)
		}
		if got.Error.Code != code || got.Error.Message != "upstream failed" {
			t.Errorf("%s: changed", id)
		}
	}
}
