package models

import (
	"encoding/json"
	"slices"
	"testing"
)

// A provider-native tool_choice object that disables parallel tool use is reported
// as a drop exactly as parallel_tool_calls=false is; a "none" choice satisfies the
// restriction in either spelling.
func TestGeminiOmittedParamsParallelRestriction(t *testing.T) {
	tools := []Tool{{Type: "function", Function: ToolFunction{Name: "lookup"}}}
	off := false
	for _, tc := range []struct {
		name     string
		choice   string
		parallel *bool
		want     []string
	}{
		{"parallel_tool_calls=false", ``, &off, []string{"parallel_tool_calls"}},
		{"native any with disable_parallel_tool_use", `{"type":"any","disable_parallel_tool_use":true}`, nil, []string{"parallel_tool_calls"}},
		{"native tool with disable_parallel_tool_use", `{"type":"tool","name":"lookup","disable_parallel_tool_use":true}`, nil, []string{"parallel_tool_calls"}},
		{"native auto with disable_parallel_tool_use", `{"type":"auto","disable_parallel_tool_use":true}`, nil, []string{"parallel_tool_calls"}},
		{"native any without the flag", `{"type":"any"}`, nil, nil},
		{"native any with the flag false", `{"type":"any","disable_parallel_tool_use":false}`, nil, nil},
		{"none string with parallel_tool_calls=false", `"none"`, &off, nil},
		{"native none with parallel_tool_calls=false", `{"type":"none"}`, &off, nil},
		{"native none with the flag", `{"type":"none","disable_parallel_tool_use":true}`, nil, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{Tools: tools, ParallelToolCalls: tc.parallel}
			if tc.choice != "" {
				req.ToolChoice = json.RawMessage(tc.choice)
			}
			if got := GeminiOmittedParams(req); !slices.Equal(got, tc.want) {
				t.Fatalf("GeminiOmittedParams() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestGeminiOmittedParamsUsesSelectedTools(t *testing.T) {
	tools := []Tool{
		{Type: "function", Function: ToolFunction{Name: "lookup"}},
		{Type: "function", Function: ToolFunction{Name: "calculate"}, AllowedCallers: []string{"code_execution"}},
	}
	for _, tc := range []struct {
		name string
		want []string
	}{
		{"lookup", nil},
		{"calculate", []string{"allowed_callers"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{
				Tools:      tools,
				ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"` + tc.name + `"}]}}`),
			}
			if got := GeminiOmittedParams(req); !slices.Equal(got, tc.want) {
				t.Fatalf("GeminiOmittedParams() = %v, want %v", got, tc.want)
			}
		})
	}
}
