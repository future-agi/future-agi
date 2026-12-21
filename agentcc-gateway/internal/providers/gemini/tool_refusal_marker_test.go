package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// unenforceableStrictTools declares one strict function whose schema uses
// const, which Gemini cannot enforce. With no tool_choice it is sent VALIDATED.
func unenforceableStrictTools(name string) []models.Tool {
	strict := true
	return []models.Tool{{Type: "function", Function: models.ToolFunction{
		Name: name, Strict: &strict, Parameters: json.RawMessage(`{"type":"object","properties":{"n":{"type":"integer","const":7}},"required":["n"]}`),
	}}}
}

// Each refusal the Gemini adapter raises is marked as the gateway's own, so
// failover and retry skip it.
func TestGeminiToolRefusalsAreMarkedAtOrigin(t *testing.T) {
	declared := []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
	cases := []struct {
		name     string
		err      error
		wantCode string
	}{
		{"malformed allowed_tools", validateToolPolicy(&models.ChatCompletionRequest{ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"tools":"bad"}}`)}), "invalid_tool_choice"},
		{"allowed_tools names an undeclared tool", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"missing"}]}}`)}), "invalid_tool_choice"},
		{"non-direct caller policy on a server tool", validateToolPolicy(&models.ChatCompletionRequest{Tools: []models.Tool{{Type: "web_search_20250305", AllowedCallers: []string{"code_execution"}}}}), "unsupported_tool_policy"},
		{"unrecognised tool_choice shape", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`{"type":"bogus"}`)}), "invalid_tool_choice"},
		{"unrecognised tool_choice string", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`"always"`)}), "invalid_tool_choice"},
		{"tool Gemini cannot serve", RejectUnsupportedTools([]models.Tool{{Type: "computer_use"}}), "unsupported_tool"},
		{"strict schema Gemini cannot enforce", validateToolPolicy(&models.ChatCompletionRequest{Tools: unenforceableStrictTools("f")}), "unsupported_tool_schema"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var apiErr *models.APIError
			if !errors.As(tc.err, &apiErr) {
				t.Fatalf("want an APIError, got %v", tc.err)
			}
			if apiErr.Code != tc.wantCode || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(tc.err) || apiErr.Status != 400 {
				t.Errorf("got %d %q marked=%v, want a marked 400 %q", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), tc.wantCode)
			}
		})
	}
}

// The refusal for a tool Gemini cannot serve never names the entry's type or
// key: the caller chose them, and the gateway logs the error (its Error text)
// although no upstream call was made.
func TestGeminiUnsupportedToolRefusalDoesNotEchoTheEntry(t *testing.T) {
	const marker = "zq9-private-integration-7f3"
	var keyed models.Tool
	if err := json.Unmarshal([]byte(`{"`+marker+`":{}}`), &keyed); err != nil {
		t.Fatal(err)
	}
	for name, tools := range map[string][]models.Tool{
		"type": {{Type: marker}},
		"key":  {keyed},
	} {
		t.Run(name, func(t *testing.T) {
			apiErr := RejectUnsupportedTools(tools)
			if apiErr == nil || apiErr.Code != "unsupported_tool" || !apiErr.IsToolRefusal() {
				t.Fatalf("got %v, want a marked unsupported_tool refusal", apiErr)
			}
			if strings.Contains(apiErr.Message, marker) || strings.Contains(apiErr.Error(), marker) {
				t.Errorf("refusal echoes the caller's tool entry: %q", apiErr.Message)
			}
		})
	}
}

// The refusal for a strict schema Gemini cannot enforce is marked and names no
// function on both entry points, and no upstream call is made.
func TestGeminiStrictSchemaRefusalOnBothPaths(t *testing.T) {
	const marker = "zq9-private-function-4c1"
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer server.Close()
	p := newTestProvider(t, server.URL)

	req := basicRequest()
	req.Tools = unenforceableStrictTools(marker)
	_, err := p.ChatCompletion(context.Background(), req)
	chunks, errs := p.StreamChatCompletion(context.Background(), req)
	for range chunks {
		t.Fatal("unexpected streaming chunk")
	}
	for path, got := range map[string]error{"non-stream": err, "stream": <-errs} {
		var apiErr *models.APIError
		if !errors.As(got, &apiErr) {
			t.Errorf("%s: want an APIError, got %v", path, got)
			continue
		}
		if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_schema" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(got) {
			t.Errorf("%s: got %d %q marked=%v, want a marked 400 unsupported_tool_schema", path, apiErr.Status, apiErr.Code, apiErr.IsToolRefusal())
		}
		if strings.Contains(apiErr.Message, marker) || strings.Contains(got.Error(), marker) {
			t.Errorf("%s: refusal names the function: %q", path, apiErr.Message)
		}
	}
	if calls.Load() != 0 {
		t.Fatalf("sent %d requests despite the refusal", calls.Load())
	}
}
