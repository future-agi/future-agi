package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func toolChoiceRequest(choice string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model:      "gemini-1.5-pro",
		Messages:   []models.Message{{Role: "user", Content: mustJSON("Hi")}},
		Tools:      []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup_order"}}},
		ToolChoice: json.RawMessage(choice),
	}
}

// validateToolPolicy is the refusal prepareToolRequest raises for req, or nil.
func validateToolPolicy(req *models.ChatCompletionRequest) error {
	_, err := prepareToolRequest(req)
	return err
}

func TestTranslateRequest_ToolChoiceShapes(t *testing.T) {
	cases := []struct {
		name      string
		choice    string
		wantMode  string
		wantNames []string
	}{
		{"openai none", `"none"`, "NONE", nil},
		{"openai auto", `"auto"`, "AUTO", nil},
		{"openai required", `"required"`, "ANY", nil},
		{"openai function", `{"type":"function","function":{"name":"lookup_order"}}`, "ANY", []string{"lookup_order"}},
		{"responses-style flat function", `{"type":"function","name":"lookup_order"}`, "ANY", []string{"lookup_order"}},
		{"native any is required", `{"type":"any"}`, "ANY", nil},
		{"native tool names a function", `{"type":"tool","name":"lookup_order"}`, "ANY", []string{"lookup_order"}},
		{"native auto", `{"type":"auto"}`, "AUTO", nil},
		{"native none", `{"type":"none"}`, "NONE", nil},
		{"flat and nested names that agree", `{"type":"function","name":"lookup_order","function":{"name":"lookup_order"}}`, "ANY", []string{"lookup_order"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := toolChoiceRequest(tc.choice)
			if err := validateToolPolicy(req); err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			gr, _, _ := translateRequest(req)
			if gr.ToolConfig == nil || gr.ToolConfig.FunctionCallingConfig == nil {
				t.Fatal("tool_choice was dropped")
			}
			fc := gr.ToolConfig.FunctionCallingConfig
			if fc.Mode != tc.wantMode || !reflect.DeepEqual(fc.AllowedFunctionNames, tc.wantNames) {
				t.Errorf("functionCallingConfig = %+v, want mode %s names %v", fc, tc.wantMode, tc.wantNames)
			}
		})
	}
	t.Run("native any with disable_parallel_tool_use is refused 400", func(t *testing.T) {
		req := toolChoiceRequest(`{"type":"any","disable_parallel_tool_use":true}`)
		err := validateToolPolicy(req)
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" {
			t.Fatalf("expected 400 unsupported_tool_policy, got %v", err)
		}
	})
}

func TestToolChoice_UnsetAndNullSendNoConfig(t *testing.T) {
	for _, choice := range []string{``, `null`} {
		req := toolChoiceRequest(choice)
		if err := validateToolPolicy(req); err != nil {
			t.Fatalf("%q: %v", choice, err)
		}
		if gr, _, _ := translateRequest(req); gr.ToolConfig != nil {
			t.Errorf("%q: toolConfig = %+v, want none", choice, gr.ToolConfig)
		}
	}
}

func TestToolChoice_UnknownShapeIsRefused(t *testing.T) {
	const marker = "zq9-unique-marker-7f3"
	for _, choice := range []string{
		`{"type":"sometimes"}`,
		`{"type":"tool"}`,
		`{"type":"function","function":{}}`,
		`{}`,
		`"always"`,
		`42`,
		`[]`,
		`"` + marker + `"`,
		`{"type":"` + marker + `"}`,
		`{"` + marker + `":1}`,
		// Flat and nested names that disagree select no function.
		`{"type":"function","name":"lookup_order","function":{"name":"` + marker + `"}}`,
		// A single-call flag that is not a boolean is invalid, not absent.
		`{"type":"any","disable_parallel_tool_use":"true"}`,
		`{"type":"any","disable_parallel_tool_use":null}`,
		`{"type":"auto","disable_parallel_tool_use":"` + marker + `"}`,
	} {
		t.Run(choice, func(t *testing.T) {
			err := validateToolPolicy(toolChoiceRequest(choice))
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("want an APIError, got %v", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" {
				t.Errorf("got %d %q, want 400 invalid_tool_choice", apiErr.Status, apiErr.Code)
			}
			if !apiErr.IsToolRefusal() {
				t.Error("the refusal is not marked as the gateway's own, so failover and retry would not skip it")
			}
			if strings.Contains(apiErr.Message, marker) || strings.Contains(err.Error(), marker) {
				t.Errorf("error reflects request content: %q", apiErr.Message)
			}
		})
	}
}

// Both entry points refuse before any upstream call.
func TestToolChoice_UnknownShapeReachesNoUpstream(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer server.Close()
	p := newTestProvider(t, server.URL)

	req := basicRequest()
	req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup_order"}}}
	req.ToolChoice = json.RawMessage(`{"type":"sometimes"}`)
	_, err := p.ChatCompletion(context.Background(), req)
	chunks, errs := p.StreamChatCompletion(context.Background(), req)
	for range chunks {
		t.Fatal("unexpected streaming chunk")
	}
	for _, got := range []error{err, <-errs} {
		if apiErr, ok := got.(*models.APIError); !ok || apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" || !apiErr.IsToolRefusal() {
			t.Errorf("error = %v, want 400 invalid_tool_choice", got)
		}
	}
	if calls.Load() != 0 {
		t.Fatalf("sent %d requests despite the refusal", calls.Load())
	}
}
