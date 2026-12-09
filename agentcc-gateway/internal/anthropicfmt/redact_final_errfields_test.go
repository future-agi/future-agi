package anthropicfmt

// A provider-attributed error leaves in Anthropic's format with the
// provider's code in error.code and its type and code in metadata. A URL
// credential the provider put in them must not be written; every other byte
// is written as before, and an ordinary type or code exactly as it was.

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// efCredentialURLs are the synthetic credential forms an upstream's error
// type or code can carry.
var efCredentialURLs = []struct{ name, url string }{
	{"key", "https://provider.invalid/v1beta/models/m:generateContent?alt=sse&key=SYNTHEFKEY0001"},
	{"sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHEFSIG0002"},
	{"api_key", "https://provider.invalid/v1/chat?api_key=SYNTHEFAPIKEY0003"},
	{"access_token", "https://provider.invalid/v1/files?access_token=SYNTHEFACCESS0004"},
	{"user_pass", "https://svc-account:SYNTHEFPASS0005@provider.invalid/v1/chat"},
	{"user_only", "https://SYNTHEFUSERTOKEN0006@provider.invalid/v1/chat"},
	{"bad_percent_escape", "https://provider.invalid/v1/x?key=SYNTHEFBADESC0007&q=%zz"},
}

// efCase is one upstream error type and code.
type efCase struct {
	name, errType, code string
	secret              bool
}

func efCases() []efCase {
	var cases []efCase
	for _, c := range efCredentialURLs {
		cases = append(cases,
			efCase{"type/" + c.name, "invalid_request_error (see " + c.url + ")", "invalid_value", true},
			efCase{"code/" + c.name, "invalid_request_error", c.url, true},
			efCase{"both/" + c.name, c.url, "rejected: " + c.url, true},
		)
	}
	return append(cases,
		efCase{"control/enumerated", "invalid_request_error", "rate_limit_exceeded", false},
		efCase{"control/numeric_code", "rate_limit_error", "429", false},
		efCase{"control/url_without_credential", "see https://provider.invalid/docs/errors?lang=en", "https://provider.invalid/v1/chat", false},
	)
}

// efProviderError is a provider's 400 as the gateway answers it.
func efProviderError(errType, code string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusBadRequest,
		Type:    errType,
		Code:    code,
		Message: `Provider "openai" returned HTTP 400: the request was rejected`,
		Metadata: map[string]any{
			"provider": "openai", "provider_status": 400, "provider_message": "the request was rejected",
			"provider_type": errType, "provider_code": code,
		},
	}
}

func TestRedactFinalErrFieldsWriteAPIError(t *testing.T) {
	for _, tc := range efCases() {
		t.Run(tc.name, func(t *testing.T) {
			redType, redCode := models.RedactCredentials(tc.errType), models.RedactCredentials(tc.code)
			if !tc.secret && (redType != tc.errType || redCode != tc.code) {
				t.Fatalf("control (%q, %q) is changed by the rule set itself", tc.errType, tc.code)
			}
			got := httptest.NewRecorder()
			WriteAPIError(got, efProviderError(tc.errType, tc.code))
			// The same error with only its credentials removed.
			want := httptest.NewRecorder()
			WriteAPIError(want, efProviderError(redType, redCode))

			body := got.Body.String()
			if strings.Contains(body, "SYNTH") {
				t.Errorf("the credential was written:\n%s", body)
			}
			if got.Code != want.Code || got.Header().Get("Content-Type") != want.Header().Get("Content-Type") {
				t.Errorf("status %d %q, want %d %q", got.Code, got.Header().Get("Content-Type"), want.Code, want.Header().Get("Content-Type"))
			}
			if body != want.Body.String() {
				t.Errorf("body changed beyond the credential:\n got: %s\nwant: %s", body, want.Body.String())
			}
			if tc.secret {
				if !strings.Contains(body, "provider.invalid") {
					t.Errorf("lost the host, which is diagnostic, not secret:\n%s", body)
				}
				return
			}
			var resp struct {
				Error struct {
					Type     string         `json:"type"`
					Code     string         `json:"code"`
					Metadata map[string]any `json:"metadata"`
				} `json:"error"`
			}
			if err := json.Unmarshal([]byte(body), &resp); err != nil {
				t.Fatal(err)
			}
			if resp.Error.Type != "invalid_request_error" || resp.Error.Code != tc.code ||
				resp.Error.Metadata["provider_type"] != tc.errType || resp.Error.Metadata["provider_code"] != tc.code {
				t.Errorf("an ordinary type and code changed: %s", body)
			}
		})
	}
}
