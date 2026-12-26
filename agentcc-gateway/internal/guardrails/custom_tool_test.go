package guardrails_test

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/validation"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Each check that reads tools or their calls reads custom ones: the name and the
// text of the tool that a request offers, and the free text of a call.
func TestTheChecksReadCustomTools(t *testing.T) {
	const secret = "AKIA" + "QYLPMN5HFIQR7BBC"
	security := func(cfg map[string]any) guardrails.Guardrail { return mcpsec.New("mcp-security", cfg) }
	for name, tc := range map[string]struct {
		check           guardrails.Guardrail
		tool, call      string // JSON; "" for none
		cleanTool, okay string
	}{
		"tool permissions, the tool":  {check: toolperm.New("p", map[string]any{"mode": "denylist", "tools": "run_*"}), tool: `{"name":"run_code"}`, cleanTool: `{"name":"lookup"}`},
		"tool permissions, all tools": {check: toolperm.New("p", map[string]any{"mode": "denylist", "tools": "custom"}), tool: `{"name":"run_code"}`},
		"tool security, the tool":     {check: security(map[string]any{"blocked_tools": "run_code"}), tool: `{"name":"run_code"}`, cleanTool: `{"name":"lookup"}`},
		"tool security, the call":     {check: security(map[string]any{"blocked_tools": "run_code"}), call: `{"name":"run_code","input":"x"}`, okay: `{"name":"lookup","input":"x"}`},
		"tool security, the input": {check: security(map[string]any{"validate_inputs": true}), call: `{"name":"run_code","input":"x'; DROP ` + `TABLE users; --"}`,
			okay: `{"name":"run_code","input":"print(1)"}`},
		"secrets, the tool's text": {check: secrets.New(nil), tool: `{"name":"run_code","description":"Use ` + secret + `."}`, cleanTool: `{"name":"run_code","description":"Runs code."}`},
		"secrets, the tool's grammar": {check: secrets.New(nil), tool: `{"name":"run_code","format":{"type":"grammar","grammar":{"syntax":"regex","definition":"` + secret + `"}}}`,
			cleanTool: `{"name":"run_code","format":{"type":"grammar","grammar":{"syntax":"regex","definition":"[a-z]+"}}}`},
		"secrets, the input":         {check: secrets.New(nil), call: `{"name":"run_code","input":"client(\"` + secret + `\")"}`, okay: `{"name":"run_code","input":"client()"}`},
		"personal data, the input":   {check: pii.New(nil), call: `{"name":"run_code","input":"find(\"123-45-6789\")"}`, okay: `{"name":"run_code","input":"find(7)"}`},
		"forbidden words, the input": {check: validation.New(map[string]any{"deny_patterns": []any{"rm -rf"}}), call: `{"name":"run_code","input":"rm -rf data"}`, okay: `{"name":"run_code","input":"ls data"}`},
	} {
		request := func(tool, call string) *guardrails.CheckInput {
			body := `{"model":"m","messages":[{"role":"user","content":"go"}`
			if call != "" {
				body += `,{"role":"assistant","tool_calls":[{"id":"c1","type":"custom","custom":` + call + `}]}`
			}
			body += `]`
			if tool != "" {
				body += `,"tools":[{"type":"custom","custom":` + tool + `}]`
			}
			req := &models.ChatCompletionRequest{}
			if err := json.Unmarshal([]byte(body+`}`), req); err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			return &guardrails.CheckInput{Request: req}
		}
		if result := tc.check.Check(context.Background(), request(tc.tool, tc.call)); result.Pass {
			t.Errorf("%s: the check passed it", name)
		}
		if result := tc.check.Check(context.Background(), request(tc.cleanTool, tc.okay)); !result.Pass {
			t.Errorf("%s: the check refused a harmless one: %s", name, result.Message)
		}
	}
}
