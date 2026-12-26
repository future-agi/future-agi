package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// A web search that Anthropic runs, asked of a model that is not served over the Messages
// API, is left out and named, beside other tools and alone, also when it is asked for.
// Claude over the Messages API gets it as it was written.
func TestAWebSearchOfAnthropicsOnAnotherAPI(t *testing.T) {
	const search, look = `{"type":"web_search_20250305","name":"web_search","max_uses":8}`, `{"name":"look","input_schema":{"type":"object"}}`
	for _, tc := range []struct {
		name, model, answer string
		open                func(url string) (providers.Provider, error)
		native              bool
	}{
		{"OpenAI", "gpt-4o", chatCompletionAnswer, func(url string) (providers.Provider, error) {
			return openaiprov.New("openai", config.ProviderConfig{BaseURL: url, APIKey: "test-key"})
		}, false},
		{"Claude on Bedrock", "anthropic.claude-haiku-4-5-20251001-v1:0", messagesAnswer, func(url string) (providers.Provider, error) {
			return bedrock.New("aws", config.ProviderConfig{BaseURL: url, AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
		}, false},
		{"Claude", "claude-haiku-4-5", messagesAnswer, func(url string) (providers.Provider, error) {
			return anthropic.New("anthropic", config.ProviderConfig{BaseURL: url, APIKey: "test-key"})
		}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent []string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				raw, _ := io.ReadAll(r.Body)
				sent = append(sent, string(raw))
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, tc.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := tc.open(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider(p.ID(), p, []string{tc.model})
			for i, more := range []string{
				`"tools":[` + search + `,` + look + `]`,
				`"tools":[` + search + `,` + look + `],"tool_choice":{"type":"tool","name":"web_search"}`,
				`"tools":[` + search + `]`,
				`"tools":[` + search + `],"tool_choice":{"type":"tool","name":"web_search"}`,
			} {
				req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(`{"model":"`+tc.model+`","max_tokens":20,`+more+`,"messages":[{"role":"user","content":"weather? `+strconv.Itoa(i)+`"}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("anthropic-version", "2023-06-01")
				req.Header.Set("Authorization", "Bearer "+cachedBridgeKey)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				if w.Code != http.StatusOK || len(sent) != i+1 {
					t.Fatalf("%s: status %d after %d calls: %s", more, w.Code, len(sent), w.Body)
				}
				if native := strings.Contains(sent[i], more); native != tc.native || !native && strings.Contains(sent[i], "web_search") {
					t.Errorf("%s: sent %s", more, sent[i])
				}
				if !tc.native && (strings.Contains(sent[i], `"look"`) != strings.Contains(more, "look") || strings.Contains(sent[i], "tool_choice")) {
					t.Errorf("%s: sent %s", more, sent[i])
				}
				if drops := w.Header().Get("x-agentcc-translation-drops"); (drops == "web_search_unsupported") == tc.native {
					t.Errorf("%s: named %q", more, drops)
				}
			}
		})
	}
}

const chatCompletionAnswer = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
