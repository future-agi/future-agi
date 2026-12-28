package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	legacyCall      = `{"name":"weather","arguments":"{\"city\":\"Paris\"}"}`
	legacyFunctions = `"functions":[{"name":"weather","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}]`
)

// legacyFunctionServer is a gateway with one OpenAI-format provider that
// answers every call with respond, and the bodies that provider was sent.
func legacyFunctionServer(t *testing.T, contentType, respond string) (*Server, *[]string) {
	t.Helper()
	sent := &[]string{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method == http.MethodPost { // not the connectivity check
			*sent = append(*sent, string(body))
		}
		w.Header().Set("Content-Type", contentType)
		io.WriteString(w, respond)
	}))
	t.Cleanup(upstream.Close)
	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "app", Key: "sk-legacy-functions", Owner: "test", KeyType: "internal"}}
	cfg.Providers = map[string]config.ProviderConfig{"openai": {
		APIFormat: "openai", BaseURL: upstream.URL, APIKey: "made-up", Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = registry.Close() })
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, sent
}

func legacyFunctionChat(t *testing.T, srv *Server, body string) string {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer sk-legacy-functions")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body)
	}
	return w.Body.String()
}

type legacyMessage struct {
	Role         string `json:"role"`
	Name         string `json:"name"`
	FunctionCall *struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function_call"`
}

func TestLegacyFunctionCallReachesTheCaller(t *testing.T) {
	srv, _ := legacyFunctionServer(t, "application/json", `{"id":"c1","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":null,"function_call":`+legacyCall+`},"finish_reason":"function_call"}],"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11}}`)
	body := legacyFunctionChat(t, srv, `{"model":"gpt-4o","messages":[{"role":"user","content":"Weather in Paris?"}],`+legacyFunctions+`}`)
	var got struct {
		Choices []struct {
			Message legacyMessage `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal([]byte(body), &got); err != nil || len(got.Choices) != 1 {
		t.Fatalf("answer %s: %v", body, err)
	}
	if fc := got.Choices[0].Message.FunctionCall; fc == nil || fc.Name != "weather" || fc.Arguments != `{"city":"Paris"}` {
		t.Errorf("the function call is lost: %s", body)
	}
}

func TestLegacyFunctionCallReachesTheCallerInAStream(t *testing.T) {
	var sse strings.Builder
	for _, delta := range []string{
		`{"role":"assistant","content":null,"function_call":{"name":"weather","arguments":""}}`,
		`{"function_call":{"arguments":"{\"city\":"}}`,
		`{"function_call":{"arguments":"\"Paris\"}"}}`,
	} {
		sse.WriteString(`data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","choices":[{"index":0,"delta":` + delta + `,"finish_reason":null}]}` + "\n\n")
	}
	sse.WriteString(`data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"function_call"}]}` + "\n\ndata: [DONE]\n\n")
	srv, _ := legacyFunctionServer(t, "text/event-stream", sse.String())
	body := legacyFunctionChat(t, srv, `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"Weather in Paris?"}],`+legacyFunctions+`}`)
	var name, arguments string
	for _, line := range strings.Split(body, "\n") {
		data, ok := strings.CutPrefix(line, "data: ")
		if !ok || data == "[DONE]" {
			continue
		}
		var chunk struct {
			Choices []struct {
				Delta legacyMessage `json:"delta"`
			} `json:"choices"`
		}
		if err := json.Unmarshal([]byte(data), &chunk); err != nil {
			t.Fatalf("chunk %s: %v", data, err)
		}
		for _, c := range chunk.Choices {
			if fc := c.Delta.FunctionCall; fc != nil {
				name += fc.Name
				arguments += fc.Arguments
			}
		}
	}
	if name != "weather" || arguments != `{"city":"Paris"}` {
		t.Errorf("the function call is lost: name %q, arguments %q in\n%s", name, arguments, body)
	}
}

func TestLegacyFunctionCallInTheHistoryReachesTheProvider(t *testing.T) {
	srv, sent := legacyFunctionServer(t, "application/json", `{"id":"c1","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"Sunny"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11}}`)
	legacyFunctionChat(t, srv, `{"model":"gpt-4o","messages":[{"role":"user","content":"Weather in Paris?"},{"role":"assistant","content":null,"function_call":`+legacyCall+`},{"role":"function","name":"weather","content":"sunny"}],`+legacyFunctions+`}`)
	var got struct {
		Messages  []legacyMessage   `json:"messages"`
		Functions []json.RawMessage `json:"functions"`
	}
	if len(*sent) != 1 || json.Unmarshal([]byte((*sent)[0]), &got) != nil || len(got.Messages) != 3 {
		t.Fatalf("provider was sent %v", *sent)
	}
	if len(got.Functions) != 1 {
		t.Errorf("the functions are lost: %s", (*sent)[0])
	}
	if got.Messages[2].Role != "function" || got.Messages[2].Name != "weather" {
		t.Errorf("the function's result changed: %s", (*sent)[0])
	}
	if fc := got.Messages[1].FunctionCall; fc == nil || fc.Name != "weather" || fc.Arguments != `{"city":"Paris"}` {
		t.Errorf("the function call is lost: %s", (*sent)[0])
	}
}
