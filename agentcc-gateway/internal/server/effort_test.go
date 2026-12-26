package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A chat client's reasoning_effort reaches Claude as its effort, on the models
// that have one, and is named in the answer otherwise. Two efforts are two
// questions for the cache.
func TestEffortReachesClaude(t *testing.T) {
	direct := func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }
	amazon := func(c config.ProviderConfig) (providers.Provider, error) {
		c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
		return bedrock.New("bedrock", c)
	}
	const schema = `,"response_format":{"type":"json_schema","json_schema":{"name":"a","schema":{"type":"object","properties":{"a":{"type":"string"}}}}}`
	for _, tc := range []struct {
		name, model, more, answer, want, drops string
		open                                   func(config.ProviderConfig) (providers.Provider, error)
	}{
		{"Claude", "claude-opus-5-5", "", messagesAnswer, `"output_config":{"effort":"low"}`, "", direct},
		{"Claude with a schema", "claude-opus-5-5", schema, messagesAnswer, `"effort":"low"}`, "", direct},
		{"Claude without effort", "claude-haiku-4-5", "", messagesAnswer, "", "reasoning_effort_unsupported", direct},
		{"Bedrock", "anthropic.claude-opus-5-5-v1:0", "", messagesAnswer, `"output_config":{"effort":"low"}`, "", amazon},
		{"Bedrock Converse", "us.anthropic.claude-opus-5-5-v1:0", "", converseAnswer, `"additionalModelRequestFields":{"output_config":{"effort":"low"}}`, "", amazon},
		{"Bedrock Converse with a schema", "us.anthropic.claude-opus-5-5-v1:0", schema, converseAnswer, "", "reasoning_effort_unsupported", amazon},
		{"another model on Converse", "us.amazon.nova-pro-v1:0", "", converseAnswer, "", "reasoning_effort_unsupported", amazon},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent []string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = append(sent, string(body))
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, tc.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := tc.open(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider("effort", p, []string{tc.model})
			ask := func(effort string) *httptest.ResponseRecorder {
				return postCachedBridge(t, srv, "/v1/chat/completions", `{"model":"`+tc.model+`","messages":[{"role":"user","content":"hello"}],"reasoning_effort":"`+effort+`"`+tc.more+`}`)
			}
			for range 2 { // from the provider, then from the cache
				if got := ask("low").Header().Get("x-agentcc-translation-drops"); got != tc.drops {
					t.Errorf("named %q, want %q", got, tc.drops)
				}
			}
			ask("medium")
			if len(sent) != 2 {
				t.Fatalf("%d requests, want one for each effort: %s", len(sent), sent)
			}
			if tc.want == "" && strings.Contains(sent[0], "effort") || !strings.Contains(sent[0], tc.want) {
				t.Errorf("sent %s, want %q", sent[0], tc.want)
			}
			if tc.want != "" && !strings.Contains(sent[1], `"effort":"medium"`) {
				t.Errorf("sent %s, want medium", sent[1])
			}
		})
	}
}

// The next try after a limit asks with the same effort, so it reads the conversation from
// Claude's cache. Without a next try the caller gets the limit, as before.
func TestATryAfterALimitHasTheSameEffort(t *testing.T) {
	for _, status := range []int{429, 503, 529} {
		for _, tries := range []int{0, 1} {
			var sent []string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = append(sent, string(body))
				w.Header().Set("Content-Type", "application/json")
				if len(sent) == 1 {
					w.WriteHeader(status)
					_, _ = io.WriteString(w, `{"type":"error","error":{"type":"overloaded_error","message":"busy"}}`)
					return
				}
				_, _ = io.WriteString(w, messagesAnswer)
			}))
			t.Cleanup(upstream.Close)
			p, err := anthropic.New("anthropic", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv := newSchemaBridge(t)
			srv.registry.RegisterProvider(p.ID(), p, []string{"claude-sonnet-5"})
			srv.handlers.tenantStore.Set("org-cache", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{
				Enabled: tries > 0, MaxRetries: tries, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{429, 503, 529}}}})
			w := askBridge(srv, "/v1/chat/completions", `{"model":"claude-sonnet-5","messages":[{"role":"user","content":"hello"}],"reasoning_effort":"low"}`)
			if len(sent) != 1+tries || (w.Code == http.StatusOK) != (tries > 0) {
				t.Fatalf("%d, %d retries: status %d after %d calls: %s", status, tries, w.Code, len(sent), w.Body)
			}
			for _, body := range sent {
				if !strings.Contains(body, `"effort":"low"`) {
					t.Errorf("%d: sent without the effort: %s", status, body)
				}
			}
		}
	}
}
