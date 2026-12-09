package routing

import (
	"errors"
	"net/url"
	"strings"
	"testing"
)

// RecordError keeps an upstream error as the provider's last_error, which
// GET /-/health/providers serves. A transport error is a *url.Error carrying
// the URL it tried, so a base_url with a credential in it must not reach
// last_error; the host, path and dial error must.
func TestHealthMonitorRecordErrorRedactsURLCredentials(t *testing.T) {
	for _, tc := range []struct{ name, url, keep string }{
		{"user and password", "https://svc:SYNTHPASS@provider.invalid/v1/chat/completions", "provider.invalid/v1/chat/completions"},
		{"user-only token", "https://SYNTHTOKEN@provider.invalid/v1/chat/completions", "provider.invalid/v1/chat/completions"},
		{"key in the query", "https://provider.invalid/v1/chat/completions?key=SYNTHKEY", "provider.invalid/v1/chat/completions"},
		{"sig beside a harmless param", "https://provider.invalid/v1/chat/completions?alt=sse&sig=SYNTHSIG", "alt=sse"},
		{"api_key in the query", "https://provider.invalid/v1/chat/completions?api_key=SYNTHAPIKEY", "provider.invalid/v1/chat/completions"},
		{"access_token in the query", "https://provider.invalid/v1/chat/completions?access_token=SYNTHACCESSTOKEN", "provider.invalid/v1/chat/completions"},
		{"a bad escape in the query", "https://provider.invalid/v1/chat/completions?key=SYNTHKEY%zz", "provider.invalid/v1/chat/completions"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hm := NewHealthMonitor(nil, nil)
			hm.RecordError("p", &url.Error{Op: "Post", URL: tc.url, Err: errors.New("dial tcp: lookup provider.invalid: no such host")})
			got := hm.GetHealth("p").LastError
			if strings.Contains(got, "SYNTH") {
				t.Errorf("last_error carries a credential: %s", got)
			}
			for _, keep := range []string{tc.keep, "no such host"} {
				if !strings.Contains(got, keep) {
					t.Errorf("last_error lost %q, which is diagnostic, not secret: %s", keep, got)
				}
			}
			for _, h := range hm.GetAllHealth() {
				if strings.Contains(h.LastError, "SYNTH") {
					t.Errorf("GetAllHealth last_error carries a credential: %s", h.LastError)
				}
			}
		})
	}
}

// Control: an error with no credential in it is kept as it was.
func TestHealthMonitorRecordErrorKeepsPlainError(t *testing.T) {
	for _, msg := range []string{
		"provider error (HTTP 429): rate limit reached, retry in 30s",
		`Post "https://provider.invalid/v1/chat/completions": dial tcp: lookup provider.invalid: no such host`,
	} {
		hm := NewHealthMonitor(nil, nil)
		hm.RecordError("p", errors.New(msg))
		if got := hm.GetHealth("p").LastError; got != msg {
			t.Errorf("last_error was rewritten:\n  recorded: %s\n  kept:     %s", msg, got)
		}
	}
}
