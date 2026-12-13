package models

// An APIError built from a provider's error answer carries the provider's
// error type and code, as Type and Code and as metadata.provider_type and
// metadata.provider_code. A URL credential the provider put in them must not
// leave through WriteError; every other byte is written as before, and an
// ordinary type or code is written exactly as it was.

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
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

// efProviderError is a provider's 400 as the gateway answers it: its type and
// code, and the provider attribution in metadata.
func efProviderError(errType, code string) *APIError {
	return &APIError{
		Status:  http.StatusBadRequest,
		Type:    errType,
		Code:    code,
		Message: `Provider "openai" returned HTTP 400: the request was rejected`,
		Metadata: map[string]any{
			"provider": "openai", "provider_status": 400, "provider_message": "the request was rejected",
			"provider_type": errType, "provider_code": code,
		},
		UpstreamStatus: http.StatusBadRequest, UpstreamStatusVisible: true,
	}
}

func efWrite(e *APIError) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	WriteError(w, e)
	return w
}

func TestRedactFinalErrFieldsWriteError(t *testing.T) {
	for _, tc := range efCases() {
		t.Run(tc.name, func(t *testing.T) {
			redType, redCode := RedactCredentials(tc.errType), RedactCredentials(tc.code)
			if !tc.secret && (redType != tc.errType || redCode != tc.code) {
				t.Fatalf("control (%q, %q) is changed by the rule set itself", tc.errType, tc.code)
			}
			got := efWrite(efProviderError(tc.errType, tc.code))
			// The same error with only its credentials removed.
			want := efWrite(efProviderError(redType, redCode))

			body := got.Body.String()
			if strings.Contains(body, "SYNTH") {
				t.Errorf("the credential was written:\n%s", body)
			}
			if got.Code != want.Code {
				t.Errorf("status = %d, want %d", got.Code, want.Code)
			}
			for _, h := range []string{"Content-Type", "x-agentcc-upstream-status", "WWW-Authenticate", "Retry-After"} {
				if got.Header().Get(h) != want.Header().Get(h) {
					t.Errorf("header %s = %q, want %q", h, got.Header().Get(h), want.Header().Get(h))
				}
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
			var resp ErrorResponse
			if err := json.Unmarshal([]byte(body), &resp); err != nil {
				t.Fatal(err)
			}
			meta, _ := resp.Error.Metadata.(map[string]any)
			if resp.Error.Type != tc.errType || resp.Error.Code != tc.code ||
				meta["provider_type"] != tc.errType || meta["provider_code"] != tc.code {
				t.Errorf("an ordinary type and code changed: %s", body)
			}
		})
	}
}

// The provider's code a gateway code displaced (ReserveGatewayCode) is the
// provider's text too.
func TestRedactFinalErrFieldsWriteErrorReservedCode(t *testing.T) {
	for _, c := range efCredentialURLs {
		t.Run(c.name, func(t *testing.T) {
			reserved := func(code string) *APIError {
				e := &APIError{Status: http.StatusBadRequest, Type: ErrTypeInvalidRequest, Code: code, Message: "rejected"}
				ReserveGatewayCode(e)
				return e
			}
			code := "agent_" + c.url
			if !IsGatewayCode(code) {
				t.Fatalf("%q is not a gateway code", code)
			}
			body := efWrite(reserved(code)).Body.String()
			want := efWrite(reserved(RedactCredentials(code))).Body.String()
			if strings.Contains(body, "SYNTH") {
				t.Errorf("the credential was written:\n%s", body)
			}
			if body != want {
				t.Errorf("body changed beyond the credential:\n got: %s\nwant: %s", body, want)
			}
		})
	}
}
