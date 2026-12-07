package futureagi

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// unreachableTransport fails every request before any response, as a refused
// connection or a failed TLS handshake does.
type unreachableTransport struct{}

func (unreachableTransport) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New("synthetic connection failure")
}

// A transport error names the request URL. The check's error and message,
// which the gateway logs, keep its scheme, host and path only: user info and
// a query can carry a credential.
func TestEvaluationTransportErrorNamesNoURLCredential(t *testing.T) {
	for _, baseURL := range []string{
		"https://synthetic-user:synthetic-password@synthetic-host.example.test",
		"https://synthetic-host.example.test/?sig=synthetic-signature",
	} {
		g := New("check", map[string]interface{}{
			"base_url": baseURL, "api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15",
		})
		g.client.Transport = unreachableTransport{}
		result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
		if result.Err == nil {
			t.Fatalf("%s: want a failure", baseURL)
		}
		for _, text := range []string{result.Err.Error(), result.Message} {
			for _, secret := range []string{"synthetic-user", "synthetic-password", "synthetic-signature"} {
				if strings.Contains(text, secret) {
					t.Fatalf("error text %q names %q", text, secret)
				}
			}
			if !strings.Contains(text, "synthetic-host.example.test") {
				t.Fatalf("error text %q lost the host", text)
			}
		}
	}
}

// A negative retry count leaves no attempt: Check returns a configuration
// failure with nothing sent, not an outage fail_open could admit. A request
// with no text still passes first.
func TestEvaluationNegativeRetryIsMisconfigured(t *testing.T) {
	g := New("check", map[string]interface{}{
		"base_url": "https://synthetic-host.example.test", "api_key": "synthetic-key",
		"secret_key": "synthetic-secret", "eval_id": "15", "retry": -1,
	})
	g.client.Transport = unreachableTransport{}
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
	}
	if empty := g.Check(context.Background(), makeInput(nil)); !empty.Pass || empty.Err != nil {
		t.Fatalf("a request with no text got %+v, want a pass", empty)
	}
}

// A check with no keys, no eval_id, a repeated eval_id, an unusable base_url
// or a negative retry count is known before any call never to run; a complete
// one is not.
func TestEvaluationConfigurationProblem(t *testing.T) {
	complete := func() map[string]interface{} {
		return map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15", "base_url": "https://synthetic-host.example.test"}
	}
	for _, tc := range []struct {
		name   string
		change func(map[string]interface{})
		want   bool
	}{
		{"complete", func(map[string]interface{}) {}, false},
		{"no api_key", func(c map[string]interface{}) { delete(c, "api_key") }, true},
		{"no secret_key", func(c map[string]interface{}) { c["secret_key"] = "" }, true},
		{"no eval_id", func(c map[string]interface{}) { delete(c, "eval_id") }, true},
		{"repeated eval_id", func(c map[string]interface{}) { c["eval_ids"] = []interface{}{"15", "15"} }, true},
		{"base_url without scheme", func(c map[string]interface{}) { c["base_url"] = "synthetic-host.example.test" }, true},
		{"base_url not http", func(c map[string]interface{}) { c["base_url"] = "ftp://synthetic-host.example.test" }, true},
		{"negative retry", func(c map[string]interface{}) { c["retry"] = -1 }, true},
		{"no retry", func(c map[string]interface{}) { c["retry"] = 0 }, false},
	} {
		cfg := complete()
		tc.change(cfg)
		// Read through the gateway's interface, as the gateway reads it.
		c, ok := guardrails.Guardrail(NewForOrg("check", cfg, false)).(guardrails.ConfigurationProblemCheck)
		if got := ok && c.ConfigurationProblem(); got != tc.want {
			t.Errorf("%s: ConfigurationProblem=%v, want %v", tc.name, got, tc.want)
		}
	}
}
