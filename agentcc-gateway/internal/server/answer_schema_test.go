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
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// The schema that a Messages or a GenAI client wants its answer in reaches a
// provider with another API, in that provider's own field.
func TestAnswerSchemaOfMessagesAndGenAIClientsReachesTheProvider(t *testing.T) {
	const (
		schema   = `{"type":"object","properties":{"reason":{"type":"string"},"city":{"type":"string"}},"required":["reason","city"],"additionalProperties":false}`
		native   = `{"type":"OBJECT","properties":{"city":{"type":"STRING"},"reason":{"type":"STRING"}},"required":["reason","city"],"propertyOrdering":["reason","city"],"additionalProperties":false}`
		chat     = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"{}"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
		messages = `{"model":"MODEL","max_tokens":20,"messages":[{"role":"user","content":"where?"}],`
		contents = `{"contents":[{"role":"user","parts":[{"text":"where?"}]}],"generationConfig":{"responseMimeType":"application/json",`
	)
	open := map[string]struct {
		answer, want string
		new          func(config.ProviderConfig) (providers.Provider, error)
	}{
		"openai": {chat, `"response_format":{"type":"json_schema","json_schema":{"name":"response","schema":` + schema + `}}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }},
		"anthropic": {messagesAnswer, `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }},
		"cohere": {cohereAnswer, `"response_format":{"type":"json_object","json_schema":` + schema + `}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }},
		"gemini": {geminiAnswer, `"responseMimeType":"application/json","responseJsonSchema":` + schema,
			func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }},
	}
	for _, tc := range []struct{ name, provider, path, body string }{
		{"Messages to OpenAI", "openai", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"Messages with the earlier field to OpenAI", "openai", "/v1/messages", messages + `"output_format":{"type":"json_schema","schema":` + schema + `}}`},
		{"Messages to Cohere", "cohere", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"Messages to Gemini", "gemini", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"GenAI JSON Schema to OpenAI", "openai", "/v1beta/models/MODEL:generateContent", contents + `"responseJsonSchema":` + schema + `}}`},
		{"GenAI JSON Schema to Claude", "anthropic", "/v1beta/models/MODEL:generateContent", contents + `"response_json_schema":` + schema + `}}`},
		{"GenAI dialect to OpenAI", "openai", "/v1beta/models/MODEL:generateContent", contents + `"responseSchema":` + native + `}}`},
		{"GenAI dialect to Claude", "anthropic", "/v1beta/models/MODEL:generateContent", contents + `"responseSchema":` + native + `}}`},
		{"GenAI dialect to Cohere", "cohere", "/v1beta/models/MODEL:generateContent", contents + `"response_schema":` + native + `}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent []string
			provider := open[tc.provider]
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = append(sent, string(body))
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, provider.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := provider.new(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider(tc.provider, p, []string{"schema-model"})
			path, body := strings.Replace(tc.path, "MODEL", "schema-model", 1), strings.Replace(tc.body, "MODEL", "schema-model", 1)
			w := postCachedBridge(t, srv, path, body)
			if len(sent) != 1 || !strings.Contains(sent[0], provider.want) {
				t.Fatalf("sent %s\nwant %s", sent, provider.want)
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); drops != "" {
				t.Errorf("named as left out: %q", drops)
			}
			// The same question with another schema is another question.
			postCachedBridge(t, srv, path, strings.ReplaceAll(body, "city", "town"))
			if len(sent) != 2 || !strings.Contains(sent[1], strings.ReplaceAll(provider.want, "city", "town")) {
				t.Errorf("the second schema did not reach the provider: %s", sent)
			}
		})
	}
}
