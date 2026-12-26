package providers_test

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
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

// OpenAI and Azure get a custom tool, and a call of one in the history, as the caller
// wrote them. Bedrock, Cohere and Gemini have no such thing: the tool is left out, as
// before, and the answer names it, so an update refuses no request that was answered.
// What they or Anthropic refuse themselves is refused here in plain words: a custom tool
// at Anthropic, one without any other at Gemini, and a call of one.
func TestCustomToolsAreSentLeftOutOrRefused(t *testing.T) {
	const (
		tool     = `{"type":"custom","custom":{"name":"run_code","description":"Runs code.","format":{"type":"text"}}}`
		function = `{"type":"function","function":{"name":"lookup","parameters":{"type":"object","properties":{}}}}`
		call     = `{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(1)\n"}}`
		history  = `{"role":"assistant","content":null,"tool_calls":[` + call + `]},{"role":"tool","tool_call_id":"c1","content":"1"},`
	)
	for name, p := range map[string]struct {
		model  string
		way    string // what happens to a custom tool: sent, left out or refused
		create func(string, config.ProviderConfig) (providers.Provider, error)
	}{
		"openai":            {"gpt-5.2", "sent", func(id string, c config.ProviderConfig) (providers.Provider, error) { return openai.New(id, c) }},
		"azure":             {"gpt-5.2", "sent", func(id string, c config.ProviderConfig) (providers.Provider, error) { return azure.New(id, c) }},
		"anthropic":         {"claude-sonnet-5", "refused", func(id string, c config.ProviderConfig) (providers.Provider, error) { return anthropic.New(id, c) }},
		"gemini":            {"gemini-3-flash", "left out", func(id string, c config.ProviderConfig) (providers.Provider, error) { return gemini.New(id, c) }},
		"cohere":            {"command-a-03-2025", "left out", func(id string, c config.ProviderConfig) (providers.Provider, error) { return cohere.New(id, c) }},
		"bedrock":           {"anthropic.claude-sonnet-5-v1:0", "left out", func(id string, c config.ProviderConfig) (providers.Provider, error) { return bedrock.New(id, c) }},
		"bedrock, Converse": {"us.amazon.nova-pro-v1:0", "left out", func(id string, c config.ProviderConfig) (providers.Provider, error) { return bedrock.New(id, c) }},
	} {
		for what, request := range map[string]struct{ messages, tools, choice string }{
			"the tool":                     {"", tool, ""},
			"the tool beside a function":   {"", function + "," + tool, ""},
			"a call in the history":        {history, tool, ""},
			"a call, and only a function":  {history, function, ""},
			"only the function is allowed": {"", tool + "," + function, `,"tool_choice":{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"lookup"}}]}}`},
			"a tool is required":           {"", tool, `,"tool_choice":"required"`},
			"the choice names the tool":    {"", function + "," + tool, `,"tool_choice":{"type":"custom","custom":{"name":"run_code"}}`},
			"it names it as Anthropic":     {"", tool + "," + function, `,"tool_choice":{"type":"tool","name":"run_code"}`},
			"only the tool is allowed":     {"", function + "," + tool, `,"tool_choice":{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"custom","custom":{"name":"run_code"}}]}}`},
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
					if err := json.Unmarshal([]byte(`{"model":"`+p.model+`","messages":[`+request.messages+`{"role":"user","content":"go"}],"tools":[`+request.tools+`]`+request.choice+`}`), req); err != nil {
						t.Fatal(err)
					}
					if stream {
						_, err = policystream.Collect(provider.StreamChatCompletion(context.Background(), req))
					} else {
						_, err = provider.ChatCompletion(context.Background(), req)
					}
					way := p.way
					if what == "only the function is allowed" {
						body := strings.Join(sent, "")
						if err != nil && !(stream && strings.HasPrefix(name, "bedrock")) || len(sent) != 1 || strings.Contains(body, "Runs code.") || !strings.Contains(body, "lookup") {
							t.Errorf("%v, sent %q; want the request with the function alone", err, sent)
						}
						if way == "left out" {
							_, drops := provider.(interface {
								ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
							}).ChatRouteDrops(req)
							if !slices.Contains(drops, "custom_tools") {
								t.Errorf("the answer names %q", drops)
							}
						}
						return
					}
					switch {
					case way == "left out" && (request.messages != "" && name != "cohere" || request.choice != ""), name == "gemini" && !strings.Contains(request.tools, "lookup"):
						way = "refused"
					}
					if way == "left out" {
						body := strings.Join(sent, "")
						// Bedrock streams in a form of its own, which the stand-in does not have.
						if err != nil && !(stream && strings.HasPrefix(name, "bedrock")) || len(sent) != 1 || strings.Contains(body, "Runs code.") || strings.Contains(body, "lookup") != strings.Contains(request.tools, "lookup") ||
							request.messages != "" && !strings.Contains(body, `"function":{"name":"run_code","arguments":"print(1)\n"}`) {
							t.Errorf("%v, sent %q; want the request without the tool", err, sent)
						}
						_, drops := provider.(interface {
							ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
						}).ChatRouteDrops(req)
						if named := slices.Contains(drops, "custom_tools"); named != strings.Contains(request.tools, "run_code") {
							t.Errorf("the answer names %q", drops)
						}
						return
					}
					if lacks, ok := provider.(interface {
						LackedTool(*models.ChatCompletionRequest) error
					}); ok && (lacks.LackedTool(req) != nil) != (way == "refused") {
						t.Errorf("a chain hears %v", lacks.LackedTool(req))
					}
					if way == "sent" {
						if strings.Contains(request.choice, "allowed_tools") { // these two get only what is allowed
							request.tools = tool
						}
						if err != nil || len(sent) != 1 || !strings.Contains(sent[0], `"tools":[`+request.tools+`]`) || request.messages != "" && !strings.Contains(sent[0], call) {
							t.Errorf("%v, sent %q; want the request as it was written", err, sent)
						}
						return
					}
					var refusal *models.APIError
					if !errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_tool" || !refusal.LacksTool() || len(sent) != 0 {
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
