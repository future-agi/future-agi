package webhook

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// unreachableTransport fails every request before any response, as a refused
// connection or a failed TLS handshake does.
type unreachableTransport struct{}

func (unreachableTransport) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New("synthetic connection failure")
}

// A transport error names the request URL. The check's error and message,
// which the gateway logs, keep its scheme, host and path only: user info, a
// query and a fragment can carry a credential.
func TestWebhookTransportErrorNamesNoURLCredential(t *testing.T) {
	g := New("test-hook", map[string]interface{}{
		"url": "https://synthetic-user:synthetic-password@synthetic-host.example.test/check?sig=synthetic-signature#synthetic-fragment",
	})
	g.client.Transport = unreachableTransport{}
	result := g.Check(context.Background(), makeInput("Test"))
	if result.Err == nil {
		t.Fatal("want a failure")
	}
	for _, text := range []string{result.Err.Error(), result.Message} {
		for _, secret := range []string{"synthetic-user", "synthetic-password", "synthetic-signature", "synthetic-fragment"} {
			if strings.Contains(text, secret) {
				t.Fatalf("error text %q names %q", text, secret)
			}
		}
		if !strings.Contains(text, "synthetic-host.example.test") {
			t.Fatalf("error text %q lost the host", text)
		}
	}
}

// A url that can never be called is known as such before any call; one that
// can is not.
func TestWebhookConfigurationProblem(t *testing.T) {
	for _, tc := range []struct {
		url  string
		want bool
	}{
		{"", true},
		{"synthetic-host.example.test/check", true},
		{"ftp://synthetic-host.example.test", true},
		{"http:///check", true},
		{"https://synthetic-host.example.test/check", false},
	} {
		if got := knownProblem(New("test-hook", map[string]interface{}{"url": tc.url})); got != tc.want {
			t.Errorf("url %q: ConfigurationProblem=%v, want %v", tc.url, got, tc.want)
		}
	}
	if !knownProblem(New("test-hook", nil)) {
		t.Error("a webhook with no config has a usable url")
	}
}

// knownProblem reads ConfigurationProblem through the gateway's interface, as
// the gateway reads it.
func knownProblem(g guardrails.Guardrail) bool {
	c, ok := g.(guardrails.ConfigurationProblemCheck)
	return ok && c.ConfigurationProblem()
}
