package server

// An upstream's error message that echoes a URL reaches the client of POST
// /v1/chat/completions as error.message and metadata.provider_message. The
// credential in it must go however the URL is written: a comma or an
// apostrophe in its path, pairs that are not "name=" before the credential,
// a parameter name no exact list holds, a nested URL %-encoded twice or
// scheme-relative, a userinfo password holding a space, quote, backslash or
// line break, or a base_url whose token holds a "/". Every other byte stays.

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

// rf4UpstreamMessage is an OpenAI error body whose message is msg.
func rf4UpstreamMessage(t *testing.T, msg string) string {
	t.Helper()
	b, err := json.Marshal(map[string]any{"error": map[string]any{
		"message": msg, "type": "invalid_request_error", "code": "invalid_value", "param": nil,
	}})
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestRedactFinal4_UpstreamMessageURLVariants(t *testing.T) {
	for _, tc := range []struct {
		name, url string
		secret    bool
	}{
		{"comma_in_path", "https://storage.provider.invalid/o/a,b.png?key=SYNTHR4PATHCOMMA01", true},
		{"apostrophe_in_path", "https://provider.invalid/v1/it's?key=SYNTHR4PATHAPOS02", true},
		{"fragment_after_comma", "https://provider.invalid/p#a,b&access_token=SYNTHR4FRAG03", true},
		{"flag_after_comma", "https://storage.provider.invalid/o?alt=media&fields=id,name&download&key=SYNTHR4FLAG04", true},
		{"bracket_pair_after_comma", "https://provider.invalid/o?q=a,b&x[0]=1&key=SYNTHR4BRACKET05", true},
		{"long_value_after_comma", "https://provider.invalid/o?q=a," + strings.Repeat("x", 1100) + "&key=SYNTHR4LONG06", true},
		{"camel_case_name", "https://provider.invalid/cb?accessToken=SYNTHR4CAMEL07", true},
		{"camel_case_fragment", "https://provider.invalid/cb#accessToken=SYNTHR4CAMELF08", true},
		{"api_token", "https://provider.invalid/cb?api_token=SYNTHR4APITOK09", true},
		{"session_token", "https://provider.invalid/cb?session_token=SYNTHR4SESS10", true},
		{"client_secret_camel", "https://provider.invalid/cb?clientSecret=SYNTHR4CS11", true},
		{"amz_credential", "https://provider.invalid/o?X-Amz-Signature=SYNTHR4SIG12&X-Amz-Credential=SYNTHR4CRED12", true},
		{"array_name", "https://provider.invalid/o?key[]=SYNTHR4ARR13", true},
		{"nested_twice_encoded", "https://provider.invalid/cb?next=https%253A%252F%252Fu%253ASYNTHR4NEST14%2540h.invalid%252F", true},
		{"nested_scheme_relative", "https://provider.invalid/cb?next=//u:SYNTHR4REL15@h.invalid/", true},
		{"control/ordinary_names", "https://provider.invalid/o?alt=media&page=2&sv=2024-11-04&api-version=2024-01-01&model=gpt-4o&q=hi&max_tokens=5", false},
		{"control/comma_in_path", "https://provider.invalid/o/a,b.png?alt=media", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var script atomic.Pointer[string]
			msg := "rejected fetching " + tc.url + " for image_url"
			body := rf4UpstreamMessage(t, msg)
			script.Store(&body)
			srv := efGateway(t, &script)
			w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", efKey,
				`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, nil)
			got := w.Body.String()
			if w.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400: %s", w.Code, got)
			}
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential reached the client: %s", got)
			}
			if e := rfDecodeError(t, got); !tc.secret && !strings.HasSuffix(e.Message, ": "+msg) {
				t.Errorf("a URL with no credential was not relayed as it was: %s", got)
			}
			if tc.secret && !strings.Contains(got, "REDACTED") {
				t.Errorf("the credential was not replaced where it stood: %s", got)
			}
		})
	}
}

// A base_url whose token or password holds a "/" (an operator's unescaped
// secret): Go takes the front for the host and the error quotes it.
func TestRedactFinal4_BaseURLSlashInUserinfo(t *testing.T) {
	for _, baseURL := range []string{
		"https://SYNTHR4TOK21/x@provider.invalid",
		"https://svc:12345/SYNTHR4PWNUM22@provider.invalid",
	} {
		t.Run(baseURL, func(t *testing.T) {
			srv := rfGateway(t, baseURL)
			w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", rfKey,
				`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, nil)
			got := w.Body.String()
			if w.Code < 400 {
				t.Fatalf("status %d, want the call to fail on the base_url: %s", w.Code, got)
			}
			if strings.Contains(got, "SYNTH") || strings.Contains(got, "svc:12345") {
				t.Errorf("a credential reached the client: %s", got)
			}
			if strings.Contains(got, "provider.invalid") {
				t.Errorf("configured upstream host leaked into transport error: %s", got)
			}
			if e := rfDecodeError(t, got); !strings.Contains(e.Message, "provider request failed:") {
				t.Errorf("expected classified transport cause, got: %s", got)
			}
		})
	}
}
