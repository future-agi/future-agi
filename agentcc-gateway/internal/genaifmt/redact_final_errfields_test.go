package genaifmt

// An error leaves in Google's format with its code as the reason of an
// ErrorInfo detail: a provider's code for a provider-attributed error, the
// error's own code otherwise, in a response body and in a stream's error
// event alike. A URL credential a provider put in that code must not be
// written; every other byte is written as before, and an ordinary code
// exactly as it was.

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
		efCase{"control/rpc_status", "FAILED_PRECONDITION", "failed_precondition", false},
		efCase{"control/numeric_code", "rate_limit_error", "429", false},
		efCase{"control/url_without_credential", "see https://provider.invalid/docs/errors?lang=en", "https://provider.invalid/v1/chat", false},
	)
}

// efWriters are the ways an error leaves in Google's format.
var efWriters = []struct {
	name  string
	error func(errType, code string) *models.APIError
	write func(e *models.APIError) (status int, contentType, body string)
}{
	{"provider_attributed", efProviderError, efWriteAPIError},
	{"gateway_code", efCodedError, efWriteAPIError},
	{"stream_event", efCodedError, func(e *models.APIError) (int, string, string) {
		return 0, "", string(StreamErrorEvent(e))
	}},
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

// efCodedError is an error with a code and no provider attribution.
func efCodedError(errType, code string) *models.APIError {
	return &models.APIError{Status: http.StatusBadRequest, Type: errType, Code: code, Message: "the request was rejected"}
}

func efWriteAPIError(e *models.APIError) (int, string, string) {
	w := httptest.NewRecorder()
	WriteAPIError(w, e)
	return w.Code, w.Header().Get("Content-Type"), w.Body.String()
}

func TestRedactFinalErrFieldsGenAIReason(t *testing.T) {
	for _, writer := range efWriters {
		for _, tc := range efCases() {
			t.Run(writer.name+"/"+tc.name, func(t *testing.T) {
				redType, redCode := models.RedactCredentials(tc.errType), models.RedactCredentials(tc.code)
				if !tc.secret && (redType != tc.errType || redCode != tc.code) {
					t.Fatalf("control (%q, %q) is changed by the rule set itself", tc.errType, tc.code)
				}
				status, contentType, body := writer.write(writer.error(tc.errType, tc.code))
				// The same error with only its credentials removed.
				wantStatus, wantContentType, want := writer.write(writer.error(redType, redCode))

				if strings.Contains(body, "SYNTH") {
					t.Errorf("the credential was written:\n%s", body)
				}
				if status != wantStatus || contentType != wantContentType {
					t.Errorf("status %d %q, want %d %q", status, contentType, wantStatus, wantContentType)
				}
				if body != want {
					t.Errorf("body changed beyond the credential:\n got: %s\nwant: %s", body, want)
				}
				if tc.secret {
					if strings.Contains(tc.code, "provider.invalid") && !strings.Contains(body, "provider.invalid") {
						t.Errorf("lost the host, which is diagnostic, not secret:\n%s", body)
					}
					return
				}
				data := strings.TrimSuffix(strings.TrimPrefix(body, "data: "), "\n\n")
				var resp struct {
					Error struct {
						Details []struct {
							Reason string `json:"reason"`
						} `json:"details"`
					} `json:"error"`
				}
				if err := json.Unmarshal([]byte(data), &resp); err != nil {
					t.Fatalf("%v: %s", err, body)
				}
				if len(resp.Error.Details) != 1 || resp.Error.Details[0].Reason != tc.code {
					t.Errorf("an ordinary code changed: %s", body)
				}
			})
		}
	}
}
