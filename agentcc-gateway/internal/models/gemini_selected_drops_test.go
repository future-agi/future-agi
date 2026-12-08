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
	req.ToolChoice = json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"lookup"}]}}`)
	if params, names := GeminiToolPolicyWarning(req); len(params)+len(names) != 0 {
		t.Errorf("unexpected warning for strict subset: %v for %v", params, names)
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
