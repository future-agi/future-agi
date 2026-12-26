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
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// A web search that Anthropic runs, asked of a model that is not served over the Messages
// API: beside other tools it is left out and named, and alone it is refused before anybody
// is asked. Claude over the Messages API gets it as it was written.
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
			ask := func(tools, before string) *httptest.ResponseRecorder {
				req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(`{"model":"`+tc.model+`","max_tokens":20,"tools":[`+tools+`],"messages":[`+before+`{"role":"user","content":"weather?"}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("anthropic-version", "2023-06-01")
				req.Header.Set("Authorization", "Bearer "+cachedBridgeKey)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}

			w := ask(search+","+look, "")
			if w.Code != http.StatusOK || len(sent) != 1 || !strings.Contains(sent[0], `"look"`) || strings.Contains(sent[0], "web_search") != tc.native {
				t.Fatalf("beside a function: status %d, sent %s: %s", w.Code, sent, w.Body)
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); (drops == "web_search_unsupported") == tc.native {
				t.Errorf("named %q", drops)
			}

			// A conversation that Claude has searched for goes on with another model.
			w = ask(search, `{"role":"user","content":"Paris?"},{"role":"assistant","content":[{"type":"server_tool_use","id":"srvtoolu_1","name":"web_search","input":{"query":"Paris"}},{"type":"web_search_tool_result","tool_use_id":"srvtoolu_1","content":[]},{"type":"text","text":"It is sunny."}]},`)
			if w.Code != http.StatusOK || len(sent) != 2 || !strings.Contains(sent[1], "It is sunny.") || strings.Contains(sent[1], "web_search") != tc.native || strings.Contains(sent[1], `"tools"`) != tc.native {
				t.Fatalf("with results before: status %d, sent %s: %s", w.Code, sent, w.Body)
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); (drops == "web_search_unsupported") == tc.native {
				t.Errorf("with results before: named %q", drops)
			}
			sent = sent[:1]

			w = ask(search, "")
			if tc.native {
				if w.Code != http.StatusOK || len(sent) != 2 || !strings.Contains(sent[1], search) {
					t.Errorf("alone, to Claude: status %d, sent %s: %s", w.Code, sent, w.Body)
				}
				return
			}
			if w.Code != http.StatusBadRequest || len(sent) != 1 || !strings.Contains(w.Body.String(), "server_tool_unsupported") || !strings.Contains(w.Body.String(), "The tool web_search runs at Anthropic") {
				t.Errorf("alone: status %d after %d calls: %s", w.Code, len(sent), w.Body)
			}
		})
	}
}

const chatCompletionAnswer = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
