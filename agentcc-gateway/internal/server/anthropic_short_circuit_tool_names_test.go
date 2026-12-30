package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// callsEveryToolItself answers a request in place of the provider, with a call of each tool
// under the name that the provider would get.
type callsEveryToolItself struct{}

func (callsEveryToolItself) Name() string  { return "calls-every-tool-itself" }
func (callsEveryToolItself) Priority() int { return 45 }
func (callsEveryToolItself) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	message := models.Message{Role: "assistant"}
	for i, tool := range rc.Request.Tools {
		if len(tool.Function.Name) > 64 {
			return pipeline.ResultError(models.ErrBadRequest("long_name", "a tool name was not shortened"))
		}
		call := models.ToolCall{ID: fmt.Sprintf("call_%d", i), Type: "function", Function: models.FunctionCall{Name: tool.Function.Name, Arguments: "{}"}}
		message.ToolCalls = append(message.ToolCalls, call)
	}
	return pipeline.ResultShortCircuit(&models.ChatCompletionResponse{ID: "c", Model: "m", Choices: []models.Choice{{Message: message, FinishReason: "tool_calls"}}})
}
func (callsEveryToolItself) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// A plugin can answer a translated request, also one for a stream. The client gets its own
// tool names in that answer as in one of the provider.
func TestAPluginsAnswerHasTheToolNamesOfAMessagesClient(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/completions") {
			t.Error("the provider was called")
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(upstream.Close)
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{"own": {BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"m"}}}
	_, gateway := adaptiveServer(t, cfg, callsEveryToolItself{})

	start := strings.Repeat("documents_", 7)
	for _, names := range [][]string{
		{start + "search", start + "delete", strings.Repeat("docs.v1:é ", 7), "look"},
		{"look"},
	} {
		tools := make([]map[string]any, 0, len(names))
		for _, name := range names {
			tools = append(tools, map[string]any{"name": name, "input_schema": map[string]any{"type": "object"}})
		}
		for _, stream := range []bool{true, false} {
			body, err := json.Marshal(map[string]any{"model": "m", "max_tokens": 20, "stream": stream, "tools": tools, "messages": []any{map[string]any{"role": "user", "content": "go"}}})
			if err != nil {
				t.Fatal(err)
			}
			resp, err := gateway.Client().Post(gateway.URL+"/v1/messages", "application/json", strings.NewReader(string(body)))
			if err != nil {
				t.Fatal(err)
			}
			answer, err := io.ReadAll(resp.Body)
			resp.Body.Close()
			if err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("stream %t: status %d, %v: %s", stream, resp.StatusCode, err, answer)
			}
			var message struct {
				Content []struct {
					Type string `json:"type"`
					Name string `json:"name"`
				} `json:"content"`
			}
			if err := json.Unmarshal(answer, &message); err != nil {
				t.Fatalf("stream %t: %v: %s", stream, err, answer)
			}
			var got []string
			for _, block := range message.Content {
				if block.Type == "tool_use" {
					got = append(got, block.Name)
				}
			}
			if !slices.Equal(got, names) {
				t.Errorf("stream %t: the calls have the names %q, want %q", stream, got, names)
			}
		}
	}
}
