package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A message calls a function in tool_calls or in the legacy function_call.
// A check that reads one form reads the other, also when a message has both
// and only one of them holds what the check looks for.

// callForms are the ways an assistant message can make call; a message with
// both forms makes a harmless call in the other one.
var callForms = []struct {
	name    string
	message func(call models.FunctionCall) models.Message
}{
	{"tool_calls", func(call models.FunctionCall) models.Message {
		return models.Message{Role: "assistant", ToolCalls: asToolCalls(call)}
	}},
	{"function_call", func(call models.FunctionCall) models.Message {
		return models.Message{Role: "assistant", FunctionCall: &call}
	}},
	{"both, in tool_calls", func(call models.FunctionCall) models.Message {
		return models.Message{Role: "assistant", ToolCalls: asToolCalls(call), FunctionCall: &models.FunctionCall{Name: "lookup", Arguments: "{}"}}
	}},
	{"both, in function_call", func(call models.FunctionCall) models.Message {
		return models.Message{Role: "assistant", ToolCalls: asToolCalls(models.FunctionCall{Name: "lookup", Arguments: "{}"}), FunctionCall: &call}
	}},
}

func asToolCalls(call models.FunctionCall) []models.ToolCall {
	return []models.ToolCall{{ID: "call_1", Type: "function", Function: call}}
}

func requestWith(m models.Message) *guardrails.CheckInput {
	return &guardrails.CheckInput{Metadata: map[string]string{}, Request: &models.ChatCompletionRequest{Model: "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Look it up."`)}, m}}}
}

func answerWith(m models.Message) *guardrails.CheckInput {
	return &guardrails.CheckInput{Metadata: map[string]string{}, Response: &models.ChatCompletionResponse{Model: "gpt-4o",
		Choices: []models.Choice{{Message: m}}}}
}

func TestChecks_ReadACallInEitherForm(t *testing.T) {
	type probe struct {
		name  string
		check guardrails.Guardrail
		input func(models.Message) *guardrails.CheckInput
		call  models.FunctionCall
	}
	var probes []probe
	for _, c := range contentChecks() {
		probes = append(probes, probe{c.name + " on a request", c.check, requestWith,
			models.FunctionCall{Name: "lookup", Arguments: fmt.Sprintf(`{"query":%q}`, c.match)}})
	}
	blocked := mcpsec.New("mcp", map[string]interface{}{"blocked_tools": []interface{}{"delete_all"}})
	arguments := mcpsec.New("mcp", map[string]interface{}{"validate_inputs": true, "validate_outputs": true,
		"custom_patterns": []interface{}{"bluebird"}})
	forbidden := models.FunctionCall{Name: "delete_all", Arguments: "{}"}
	custom := models.FunctionCall{Name: "lookup", Arguments: `{"q":"bluebird"}`}
	probes = append(probes,
		probe{"secret-detection on an answer", secrets.New(nil), answerWith, models.FunctionCall{Name: "lookup", Arguments: `{"key":"AKIAABCDEFGHIJKLMNOP"}`}},
		probe{"tool permissions on an answer", toolperm.New("tools", map[string]interface{}{"mode": "denylist", "apply_to": "response", "tools": []interface{}{"delete_all"}}), answerWith, forbidden},
		probe{"a tool allowlist on an answer", toolperm.New("tools", map[string]interface{}{"mode": "allowlist", "apply_to": "response", "tools": []interface{}{"lookup"}}), answerWith, forbidden},
		probe{"a blocked tool in a request", blocked, requestWith, forbidden},
		probe{"a blocked tool in an answer", blocked, answerWith, forbidden},
		probe{"a custom pattern in a request's arguments", arguments, requestWith, custom},
		probe{"a custom pattern in an answer's arguments", arguments, answerWith, custom},
	)
	for _, p := range probes {
		for _, form := range callForms {
			t.Run(p.name+" / "+form.name, func(t *testing.T) {
				if r := p.check.Check(context.Background(), p.input(form.message(p.call))); r == nil || r.Pass {
					t.Errorf("passed %+v in %s: the check did not read it", p.call, form.name)
				}
				if r := p.check.Check(context.Background(), p.input(form.message(models.FunctionCall{Name: "lookup", Arguments: `{"q":"weather"}`}))); r == nil || !r.Pass {
					t.Errorf("refused a harmless call in %s: %+v", form.name, r)
				}
			})
		}
	}
}

func TestMCPSecurity_CountsCallsInBothForms(t *testing.T) {
	check := mcpsec.New("mcp", map[string]interface{}{"max_calls_per_request": 1})
	for _, form := range callForms {
		r := check.Check(context.Background(), requestWith(form.message(models.FunctionCall{Name: "other", Arguments: "{}"})))
		if both := strings.HasPrefix(form.name, "both"); r.Pass == both {
			t.Errorf("%s: pass %v with a limit of one call (%s)", form.name, r.Pass, r.Message)
		}
	}
}

func TestPII_RewritesACallInEitherForm(t *testing.T) {
	check := pii.New(map[string]interface{}{"remediation": "mask"})
	for _, form := range callForms {
		t.Run(form.name, func(t *testing.T) {
			in := requestWith(form.message(models.FunctionCall{Name: "send", Arguments: `{"ssn":"123-45-6789","note":"file it"}`}))
			check.Check(context.Background(), in)
			out, _ := json.Marshal(in.Request)
			if strings.Contains(string(out), "123-45-6789") || !strings.Contains(string(out), `{\"ssn\":\"***\",\"note\":\"file it\"}`) {
				t.Errorf("request %s, want the number masked and the rest as sent", out)
			}
		})
	}
}

// The legacy functions a request offers are held to the rules for its tools,
// and a list the gateway cannot read is refused by a check that enforces them.
func TestToolChecks_ReadTheOfferedFunctions(t *testing.T) {
	perm := func(mode string, tools ...interface{}) guardrails.Guardrail {
		return toolperm.New("tools", map[string]interface{}{"mode": mode, "apply_to": "request", "tools": tools})
	}
	deny := perm("denylist", "delete_*")
	allow := perm("allowlist", "lookup")
	audit := perm("audit", "delete_*")
	blocked := mcpsec.New("mcp", map[string]interface{}{"blocked_tools": []interface{}{"delete_all"}})
	noBlocked := mcpsec.New("mcp", map[string]interface{}{"max_calls_per_request": 5})
	for _, tc := range []struct {
		name, functions string
		check           guardrails.Guardrail
		pass            bool
	}{
		{"denylist, forbidden", `[{"name":"lookup"},{"name":"delete_all"}]`, deny, false},
		{"denylist, allowed", `[{"name":"lookup"}]`, deny, true},
		{"allowlist, forbidden", `[{"name":"lookup"},{"name":"delete_all"}]`, allow, false},
		{"allowlist, allowed", `[{"name":"lookup"}]`, allow, true},
		{"a forbidden name written second", `[{"name":"lookup","name":"delete_all"}]`, allow, false},
		{"denylist, unreadable", `[{"description":"no name"}]`, deny, false},
		{"allowlist, unreadable", `{"name":"lookup"}`, allow, false},
		{"audit, forbidden", `[{"name":"delete_all"}]`, audit, true},
		{"audit, unreadable", `[{}]`, audit, true},
		{"MCP security, forbidden", `[{"name":"delete_all"}]`, blocked, false},
		{"MCP security, allowed", `[{"name":"lookup"}]`, blocked, true},
		{"MCP security, unreadable", `[{}]`, blocked, false},
		{"MCP security without blocked tools, unreadable", `[{}]`, noBlocked, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := requestWith(models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)})
			in.Request.Extra = map[string]json.RawMessage{"functions": json.RawMessage(tc.functions)}
			if r := tc.check.Check(context.Background(), in); r.Pass != tc.pass {
				t.Errorf("pass %v, want %v: %s", r.Pass, tc.pass, r.Message)
			}
		})
	}
}
