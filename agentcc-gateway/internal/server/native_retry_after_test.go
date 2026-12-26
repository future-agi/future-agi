package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// How long a provider asks to wait reaches the client of a call that the gateway
// passes on as it came, whole and streamed, with a chain and without: the official
// SDKs wait as long as the header says.
func TestNativeRefusalsTellHowLongToWait(t *testing.T) {
	for _, tc := range []struct {
		name, format, model, path, body, sent, want string
		chain                                       bool
	}{
		{"Messages", "anthropic", "claude-x", "/v1/messages", `{"model":"claude-x","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`, "12", "12", false},
		{"Messages stream", "anthropic", "claude-x", "/v1/messages", `{"model":"claude-x","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, "12", "12", false},
		{"Messages, a request that a chain passes on", "anthropic", "claude-x", "/v1/messages", strings.NewReplacer("%q", `"claude-x"`, "%v", "false").Replace(claudeCodeBody), "12", "12", true},
		{"count_tokens", "anthropic", "claude-x", "/v1/messages/count_tokens", `{"model":"claude-x","messages":[{"role":"user","content":"hi"}]}`, "12", "12", false},
		{"Gemini", "gemini", "gemini-x", "/v1beta/models/gemini-x:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, "Wed, 21 Oct 2115 07:28:00 GMT", "Wed, 21 Oct 2115 07:28:00 GMT", false},
		{"Gemini stream", "gemini", "gemini-x", "/v1beta/models/gemini-x:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, "7", "7", false},
		{"no header", "anthropic", "claude-x", "/v1/messages", `{"model":"claude-x","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`, "", "", false},
		{"no time", "anthropic", "claude-x", "/v1/messages", `{"model":"claude-x","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`, "soon", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					_, _ = io.WriteString(w, `{"data":[]}`)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				if tc.sent != "" {
					w.Header().Set("Retry-After", tc.sent)
				}
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = io.WriteString(w, `{"type":"error","error":{"type":"rate_limit_error","message":"slow down","code":429,"status":"RESOURCE_EXHAUSTED"}}`)
			}))
			t.Cleanup(upstream.Close)
			cfg := config.DefaultConfig()
			cfg.Providers["alpha"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: tc.format, Models: []string{tc.model}}
			if tc.chain {
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{tc.model: {{Provider: "alpha", Weight: 1}}}
			}
			_, gateway := adaptiveServer(t, cfg)
			resp, err := gateway.Client().Post(gateway.URL+tc.path, "application/json", strings.NewReader(tc.body))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, _ := io.ReadAll(resp.Body)
			if resp.StatusCode != http.StatusTooManyRequests || resp.Header.Get("Retry-After") != tc.want {
				t.Errorf("status %d, Retry-After %q, want 429 and %q: %s", resp.StatusCode, resp.Header.Get("Retry-After"), tc.want, body)
			}
		})
	}
}
