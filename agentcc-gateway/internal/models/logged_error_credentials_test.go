package models

import (
	"errors"
	"fmt"
	"net/url"
	"strings"
	"testing"
)

// LoggedError is what the failure log, the span and the audit record carry.
// A provider that cannot be reached fails with a *url.Error naming the URL it
// called, and a provider's parsed error body is an APIError built without a
// constructor: neither is redacted where it is made, so LoggedError must
// redact, on every endpoint.
func TestLoggedError_RedactsCredentials(t *testing.T) {
	keyed := "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=" + liveKey
	transport := &url.Error{Op: "Post", URL: keyed, Err: errors.New("dial tcp 192.0.2.1:443: connect: connection refused")}
	failures := map[string]error{
		"a transport error":         transport,
		"a wrapped transport error": fmt.Errorf("gemini: request failed: %w", transport),
		"a password in the URL":     &url.Error{Op: "Post", URL: "https://user:" + liveKey + "@llm.example.test/v1/chat/completions", Err: errors.New("EOF")},
		"an upstream error body":    &APIError{Status: 502, Type: ErrTypeUpstream, Code: "provider_error", Message: transport.Error()},
	}
	for _, endpoint := range []string{"chat", "decision", ""} {
		for name, failure := range failures {
			t.Run(endpoint+"/"+name, func(t *testing.T) {
				got := LoggedError(endpoint, failure)
				if strings.Contains(got, liveKey) {
					t.Errorf("the logged error carries the credential: %s", got)
				}
				if got == "" {
					t.Error("the logged error is empty")
				}
			})
		}
	}
}

// A decision call's API error is still its code and status, and any other
// error keeps the text that has no credential in it.
func TestLoggedError_KeepsWhatIsNotSecret(t *testing.T) {
	if got := LoggedError("decision", ErrUpstreamProvider(502, "PRIVATE-CANARY")); got != "provider_502: Bad Gateway" {
		t.Errorf("decision API error = %q", got)
	}
	if got := LoggedError("chat", errors.New("Post https://llm.example.test/v1?alt=sse&key="+liveKey+": EOF")); !strings.Contains(got, "llm.example.test/v1") || !strings.Contains(got, "alt=sse") || !strings.Contains(got, "EOF") {
		t.Errorf("chat error lost its diagnostic text: %q", got)
	}
	if got := LoggedError("chat", nil); got != "" {
		t.Errorf("nil error = %q", got)
	}
}
