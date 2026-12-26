package providers_test

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/testutil/policystream"
)

// OpenAI and Azure get a custom tool, and a call of one in the history, as the
// caller wrote them. The providers that have no such thing refuse the request before
// it is sent, and say so. Before, the tool or the call was left out.
func TestCustomToolsAreSentOrRefused(t *testing.T) {
	const (
		tool     = `{"type":"custom","custom":{"name":"run_code","description":"Runs code.","format":{"type":"text"}}}`
		function = `{"type":"function","function":{"name":"lookup","parameters":{"type":"object","properties":{}}}}`
		call     = `{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(1)\n"}}`
		history  = `{"role":"assistant","content":null,"tool_calls":[` + call + `]},{"role":"tool","tool_call_id":"c1","content":"1"},`
	)
	for name, p := range map[string]struct {
		model  string
		sends  bool
		create func(string, config.ProviderConfig) (providers.Provider, error)
	}{
		"openai":            {"gpt-5.2", true, func(id string, c config.ProviderConfig) (providers.Provider, error) { return openai.New(id, c) }},
		"azure":             {"gpt-5.2", true, func(id string, c config.ProviderConfig) (providers.Provider, error) { return azure.New(id, c) }},
		"anthropic":         {"claude-sonnet-5", false, func(id string, c config.ProviderConfig) (providers.Provider, error) { return anthropic.New(id, c) }},
		"gemini":            {"gemini-3-flash", false, func(id string, c config.ProviderConfig) (providers.Provider, error) { return gemini.New(id, c) }},
		"cohere":            {"command-a-03-2025", false, func(id string, c config.ProviderConfig) (providers.Provider, error) { return cohere.New(id, c) }},
		"bedrock":           {"anthropic.claude-sonnet-5-v1:0", false, func(id string, c config.ProviderConfig) (providers.Provider, error) { return bedrock.New(id, c) }},
		"bedrock, Converse": {"us.amazon.nova-pro-v1:0", false, func(id string, c config.ProviderConfig) (providers.Provider, error) { return bedrock.New(id, c) }},
	} {
		for what, request := range map[string]struct{ messages, tools string }{
			"the tool":                    {"", tool},
			"the tool beside a function":  {"", function + "," + tool},
			"a call in the history":       {history, tool},
			"a call, and only a function": {history, function},
		} {
			for _, stream := range []bool{false, true} {
				t.Run(name+"/"+what+map[bool]string{true: "/stream"}[stream], func(t *testing.T) {
					var sent []string
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						body, _ := io.ReadAll(r.Body)
						sent = append(sent, string(body))
						if stream {
							policystream.Reply(w, "openai", false)
							return
						}
						w.Header().Set("Content-Type", "application/json")
						_, _ = io.WriteString(w, `{"id":"synthetic","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
					}))
					defer upstream.Close()
					provider, err := p.create("synthetic", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic-key", DefaultTimeout: 5 * time.Second, AWSRegion: "us-east-1", AWSAccessKeyID: "synthetic", AWSSecretAccessKey: "synthetic"})
					if err != nil {
						t.Fatal(err)
					}
					defer func() { _ = provider.Close() }()
					req := &models.ChatCompletionRequest{}
					if err := json.Unmarshal([]byte(`{"model":"`+p.model+`","messages":[`+request.messages+`{"role":"user","content":"go"}],"tools":[`+request.tools+`]}`), req); err != nil {
						t.Fatal(err)
					}
					if stream {
						_, err = policystream.Collect(provider.StreamChatCompletion(context.Background(), req))
					} else {
						_, err = provider.ChatCompletion(context.Background(), req)
					}
					if p.sends {
						if err != nil || len(sent) != 1 || !strings.Contains(sent[0], `"tools":[`+request.tools+`]`) || request.messages != "" && !strings.Contains(sent[0], call) {
							t.Errorf("%v, sent %q; want the request as it was written", err, sent)
						}
						return
					}
					var refusal *models.APIError
					if !errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_tool" || !refusal.IsToolRefusal() || len(sent) != 0 {
						t.Errorf("%v, sent %q; want a refusal that names the tool", err, sent)
					}
				})
			}
		}
	}
}

// Gemini runs some tools itself. A tool of the application with such a name is not one.
func TestACustomToolIsNotGeminisOwn(t *testing.T) {
	req := &models.ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(`{"model":"gemini-3-flash","messages":[],"tools":[{"type":"custom","name":"google_search","input_schema":{"type":"object"}}]}`), req); err != nil {
		t.Fatal(err)
	}
	if err := gemini.RejectUnsupportedTools(req.Tools); err == nil || err.Code != "unsupported_tool" {
		t.Errorf("%v; want the tool refused", err)
	}
}
