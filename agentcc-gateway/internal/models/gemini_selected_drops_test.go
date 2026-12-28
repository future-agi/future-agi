package models

import (
	"encoding/json"
	"slices"
	"testing"
)

func TestGeminiMixedStrictWarningUsesSelectedFunctions(t *testing.T) {
	strict := true
	req := &ChatCompletionRequest{Tools: []Tool{
		{Type: "function", Function: ToolFunction{Name: "lookup", Strict: &strict, Parameters: json.RawMessage(`{"type":"object"}`)}},
		{Type: "function", Function: ToolFunction{Name: "calculate"}},
	}}
	params, names := GeminiToolPolicyWarning(req)
	if !slices.Equal(params, []string{"strict"}) || !slices.Equal(names, []string{"lookup"}) {
		t.Errorf("warning = %v for %v, want strict for lookup", params, names)
	}
	// The provider-native auto object reaches Gemini as AUTO too.
	req.ToolChoice = json.RawMessage(`{"type":"auto"}`)
	if params, names := GeminiToolPolicyWarning(req); !slices.Equal(params, []string{"strict"}) || !slices.Equal(names, []string{"lookup"}) {
		t.Errorf("native auto warning = %v for %v, want strict for lookup", params, names)
	}
	req.ToolChoice = json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"lookup"}]}}`)
	if params, names := GeminiToolPolicyWarning(req); len(params)+len(names) != 0 {
		t.Errorf("unexpected warning for strict subset: %v for %v", params, names)
	}
}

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

func TestGeminiOmittedParamsNamedChoiceExcludesUnselectedFunctions(t *testing.T) {
	tools := []Tool{
		{Type: "function", Function: ToolFunction{Name: "lookup"}},
		{Type: "function", Function: ToolFunction{Name: "calculate"}, AllowedCallers: []string{"code_execution"}},
	}
	for _, tc := range []struct {
		name   string
		choice string
		want   []string
	}{
		{"openai function lookup", `{"type":"function","function":{"name":"lookup"}}`, nil},
		{"openai flat function lookup", `{"type":"function","name":"lookup"}`, nil},
		{"anthropic tool lookup", `{"type":"tool","name":"lookup"}`, nil},
		{"openai function calculate", `{"type":"function","function":{"name":"calculate"}}`, []string{"allowed_callers"}},
		{"anthropic tool calculate", `{"type":"tool","name":"calculate"}`, []string{"allowed_callers"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{
				Tools:      tools,
				ToolChoice: json.RawMessage(tc.choice),
			}
			if got := GeminiOmittedParams(req); !slices.Equal(got, tc.want) {
				t.Fatalf("GeminiOmittedParams() = %v, want %v", got, tc.want)
			}
		})
	}
}
