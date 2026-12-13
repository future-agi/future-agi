package server

// An upstream's error message that echoes a URL whose query holds a byte that
// ends a URL (< > " \) before a sensitive pair reaches the client of POST
// /v1/chat/completions as error.message and metadata.provider_message. The
// pair's value must not reach the client; status, type and code stay, and a
// URL with no sensitive pair after the byte is relayed exactly as it was.

import (
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func TestRedactFixFwd_UpstreamMessageTerminatorInQuery(t *testing.T) {
	for _, tc := range []struct {
		name, url string
		secret    bool
	}{
		{"less_than", "https://storage.provider.invalid/o?alt=media<x&key=SYNTHRFT01&b=2", true},
		{"greater_than", "https://storage.provider.invalid/o?alt=media>x&key=SYNTHRFT02", true},
		{"quote", `https://storage.provider.invalid/o?alt=media"x&access_token=SYNTHRFT03`, true},
		{"backslash", `https://storage.provider.invalid/o?alt=media\x&token=SYNTHRFT04`, true},
		{"word_matched_name", "https://provider.invalid/cb?a=<x&clientSecret=SYNTHRFT05", true},
		{"control/less_than_no_secret", "https://storage.provider.invalid/o?alt=media<x&page=2", false},
		{"control/quote_no_secret", `https://storage.provider.invalid/o?alt=media"x&max_tokens=5`, false},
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
			e := rfDecodeError(t, got)
			if e.Type != "invalid_request_error" || e.Code != "invalid_value" {
				t.Errorf("type or code changed: %+v", e)
			}
			if !tc.secret && !strings.HasSuffix(e.Message, ": "+msg) {
				t.Errorf("a URL with no credential was not relayed as it was: %s", got)
			}
			if tc.secret && !strings.Contains(got, "REDACTED") {
				t.Errorf("the credential was not replaced where it stood: %s", got)
			}
		})
	}
}
