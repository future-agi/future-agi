package anthropic

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func toolChoiceRequest(choice string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(choice),
	}
}

func TestTranslateRequest_NativeToolChoiceShapes(t *testing.T) {
	cases := []struct {
		name     string
		choice   string
		wantType string
		wantName string
	}{
		{"any is required", `{"type":"any"}`, "any", ""},
		{"tool names a function", `{"type":"tool","name":"lookup_order"}`, "tool", "lookup_order"},
		{"auto", `{"type":"auto"}`, "auto", ""},
		{"none", `{"type":"none"}`, "none", ""},
		{"responses-style flat function", `{"type":"function","name":"lookup_order"}`, "tool", "lookup_order"},
		{"openai required unchanged", `"required"`, "any", ""},
		{"openai function unchanged", `{"type":"function","function":{"name":"lookup_order"}}`, "tool", "lookup_order"},
		{"flat and nested names that agree", `{"type":"function","name":"lookup_order","function":{"name":"lookup_order"}}`, "tool", "lookup_order"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ar, err := translateRequest(toolChoiceRequest(tc.choice))
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if ar.ToolChoice == nil {
				t.Fatal("tool_choice was dropped")
			}
			if ar.ToolChoice.Type != tc.wantType || ar.ToolChoice.Name != tc.wantName {
				t.Errorf("tool_choice = %+v, want type %q name %q", ar.ToolChoice, tc.wantType, tc.wantName)
			}
		})
	}
}

func TestTranslateRequest_RejectionDoesNotEchoRequestContent(t *testing.T) {
	const marker = "zq9-unique-marker-7f3"
	for _, choice := range []string{
		`"` + marker + `"`,
		`{"type":"` + marker + `"}`,
		`{"` + marker + `":1}`,
		`{"type":"tool","name":"","extra":"` + marker + `"}`,
	} {
		_, err := translateRequest(toolChoiceRequest(choice))
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("%s: want an APIError, got %v", choice, err)
		}
		if strings.Contains(apiErr.Message, marker) || strings.Contains(err.Error(), marker) {
			t.Errorf("%s: error reflects request content: %q", choice, apiErr.Message)
		}
	}
}

func TestTranslateRequest_NativeDisableParallelToolUseIsKept(t *testing.T) {
	cases := []struct {
		choice   string
		wantType string
		want     bool
	}{
		{`{"type":"any","disable_parallel_tool_use":true}`, "any", true},
		{`{"type":"auto","disable_parallel_tool_use":true}`, "auto", true},
		{`{"type":"tool","name":"f","disable_parallel_tool_use":true}`, "tool", true},
		{`{"type":"any"}`, "any", false},
	}
	for _, tc := range cases {
		ar, err := translateRequest(toolChoiceRequest(tc.choice))
		if err != nil {
			t.Fatalf("%s: %v", tc.choice, err)
		}
		if ar.ToolChoice == nil || ar.ToolChoice.Type != tc.wantType || ar.ToolChoice.DisableParallelToolUse != tc.want {
			t.Errorf("%s: tool_choice = %+v, want type %q disable_parallel_tool_use %v", tc.choice, ar.ToolChoice, tc.wantType, tc.want)
		}
	}
}

// Each refusal the translator raises is marked as the gateway's own, so failover
// and retry skip it.
func TestTranslateRequest_RefusalsAreMarkedAtOrigin(t *testing.T) {
	undeclared := `{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"missing"}]}}`
	cases := []struct {
		name     string
		req      *models.ChatCompletionRequest
		wantCode string
	}{
		{"unknown tool_choice", toolChoiceRequest(`{"type":"bogus"}`), "invalid_tool_choice"},
		{"malformed allowed_tools", toolChoiceRequest(`{"type":"allowed_tools","allowed_tools":{"tools":"bad"}}`), "invalid_tool_choice"},
		{"allowed_tools names an undeclared tool", func() *models.ChatCompletionRequest {
			r := toolChoiceRequest(undeclared)
			r.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
			return r
		}(), "invalid_tool_choice"},
		{"empty allowed_callers", func() *models.ChatCompletionRequest {
			r := toolChoiceRequest(`"auto"`)
			r.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}, AllowedCallers: []string{}}}
			return r
		}(), "invalid_tool_policy"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := translateRequest(tc.req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("want an APIError, got %v", err)
			}
			if apiErr.Code != tc.wantCode || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) || apiErr.Status != http.StatusBadRequest {
				t.Errorf("got %d %q marked=%v, want a marked 400 %q", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), tc.wantCode)
			}
		})
	}
}

func TestTranslateRequest_UnknownToolChoiceIsRejected(t *testing.T) {
	for _, choice := range []string{
		`{"type":"sometimes"}`,
		`{"type":"tool"}`,
		`{"type":"function","function":{}}`,
		`{}`,
		`"always"`,
		`42`,
		`[]`,
		// Flat and nested names that disagree select no function.
		`{"type":"function","name":"lookup_order","function":{"name":"cancel_order"}}`,
		`{"type":"tool","name":"lookup_order","function":{"name":"cancel_order"}}`,
		// A non-boolean disable_parallel_tool_use is invalid, not absent.
		`{"type":"any","disable_parallel_tool_use":null}`,
		`{"type":"auto","disable_parallel_tool_use":"true"}`,
		`{"type":"tool","name":"lookup_order","disable_parallel_tool_use":1}`,
	} {
		t.Run(choice, func(t *testing.T) {
			ar, err := translateRequest(toolChoiceRequest(choice))
			if err == nil {
				t.Fatalf("expected an error, got tool_choice %+v", ar.ToolChoice)
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error %T is not an APIError", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" {
				t.Errorf("got %d %q, want 400 invalid_tool_choice", apiErr.Status, apiErr.Code)
			}
		})
	}
}
