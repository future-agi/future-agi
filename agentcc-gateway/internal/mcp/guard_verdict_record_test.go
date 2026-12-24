package mcp

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// namedGuard is a guard that names its checks, as mcpsec.ToolGuard does. It
// refuses arguments and results that hold EVIL.
type namedGuard struct{ m11Guard }

func (namedGuard) JudgePre(_, _ string, args map[string]interface{}) GuardVerdict {
	v := GuardVerdict{Checked: []string{CheckValidateInputs}}
	if raw, _ := json.Marshal(args); strings.Contains(string(raw), "EVIL") {
		v.Blocked, v.Reason = CheckValidateInputs, "blocked by the test guard"
	}
	return v
}

func (g namedGuard) JudgePost(tool, server string, r *ToolCallResult) GuardVerdict {
	v := GuardVerdict{Checked: []string{CheckValidateOutputs}, Reason: g.CheckPost(tool, server, r)}
	if v.Reason != "" {
		v.Blocked = CheckValidateOutputs
	}
	return v
}

func (namedGuard) BlocksUpstreamTool(_, tool string) bool { return tool == "fail" }

// attributeOrgGuardrails gives h's calls an org with these guardrail settings.
func attributeOrgGuardrails(t *testing.T, h *meterHarness, settings string) func(string, *CallContext) {
	h.s.virtualServersEnabled = true
	h.s.Registry().SetOrgSource(func(string) MemberSource { return h.s.Registry() })
	h.s.SetOrgGuardFactory(func(*tenant.MCPGuardrailOrgConfig, string) ToolCallGuard { return namedGuard{} })
	org := orgConfig(t, `{"mcp":{"virtual_servers":{"eng":{"id":"`+vsEng+`","members":["up"],"access":{"default_for_org":true}}},"guardrails":{"enabled":true,`+settings+`}}}`)
	org.Privacy = orgWithContentMode("none").Privacy
	attach := attribute("none")
	return func(hook string, cc *CallContext) {
		attach(hook, cc)
		if hook == hookResolveTenant {
			cc.OrgConfig = org
		}
	}
}

// The record of a call names the guardrail checks that ran and the one that
// blocked, on the arguments and on the result, and holds no text of the call.
func TestToolCallRecordNamesItsGuardrailChecks(t *testing.T) {
	evil := map[string]any{"q": "EVIL"}
	for _, tc := range []struct {
		name, org        string // org: its guardrail settings, "" for none
		operator         bool   // the operator's guard is on
		tool             string
		args             map[string]any
		result           string // replaces the tool's result after its first scan
		code             string
		checked, blocked []string
	}{
		{name: "no guardrail", tool: "up_ok", args: evil},
		{name: "a clean call", operator: true, tool: "up_ok", checked: []string{CheckValidateInputs, CheckValidateOutputs}},
		{name: "the operator's blocked tool", operator: true, tool: "up_fail", code: "tool_call_blocked",
			checked: []string{CheckBlockedTools}, blocked: []string{CheckBlockedTools}},
		{name: "the operator's scan of the arguments", operator: true, tool: "up_ok", args: evil, code: "tool_call_blocked",
			checked: []string{CheckValidateInputs}, blocked: []string{CheckValidateInputs}},
		{name: "the operator's scan of the sent result", operator: true, tool: "up_ok", code: "tool_result_blocked",
			result:  `{"content":[{"type":"text","text":"done"}],"structuredContent":{"note":"EVIL"}}`,
			checked: []string{CheckValidateInputs, CheckValidateOutputs}, blocked: []string{CheckValidateOutputs}},
		{name: "a server the org does not allow", org: `"allowed_servers":["other"]`, tool: "up__ok", code: "tool_call_blocked",
			checked: []string{CheckAllowedServers}, blocked: []string{CheckAllowedServers}},
		{name: "a tool the org blocks", org: `"allowed_servers":["up"],"blocked_tools":["ok"]`, tool: "up__ok", code: "tool_call_blocked",
			checked: []string{CheckAllowedServers, CheckBlockedTools}, blocked: []string{CheckBlockedTools}},
		{name: "the org's scan of the arguments", org: `"validate_inputs":true`, tool: "up__ok", args: evil, code: "tool_call_blocked",
			checked: []string{CheckValidateInputs}, blocked: []string{CheckValidateInputs}},
		{name: "the org's scan of the sent result", org: `"validate_outputs":true`, tool: "up__ok", code: "tool_result_blocked",
			result:  `{"content":[{"type":"text","text":"done"}],"structuredContent":{"note":"EVIL"}}`,
			checked: []string{CheckValidateOutputs}, blocked: []string{CheckValidateOutputs}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := newMeterHarness(t)
			if tc.operator {
				h.s.SetGuard(namedGuard{})
			}
			attach := attribute("none")
			if tc.org != "" {
				attach = attributeOrgGuardrails(t, h, tc.org)
			}
			h.onHook(func(hook string, cc *CallContext) {
				attach(hook, cc)
				if hook == hookScanResult && tc.result != "" {
					cc.Result = json.RawMessage(tc.result)
				}
			})
			h.call(t, tc.tool, tc.args)
			rec := h.sink.only(t)
			if rec.ErrorCode != tc.code {
				t.Fatalf("error_code=%q, want %q", rec.ErrorCode, tc.code)
			}
			if !slices.Equal(rec.Guardrail.Checked, tc.checked) || !slices.Equal(rec.Guardrail.Blocked, tc.blocked) {
				t.Errorf("guardrail checked=%v blocked=%v, want %v and %v", rec.Guardrail.Checked, rec.Guardrail.Blocked, tc.checked, tc.blocked)
			}
			assertGolden(t, rec)
		})
	}
}

// A per-tool rate limit is a limit: its refusal is in no list.
func TestToolCallRecordNamesNoCheckForARateLimit(t *testing.T) {
	h := newMeterHarness(t)
	h.onHook(attributeOrgGuardrails(t, h, `"tool_rate_limits":{"up__ok":1}`))
	h.call(t, "up__ok", nil)
	h.sink.reset()
	h.call(t, "up__ok", nil)
	rec := h.sink.only(t)
	if rec.DeniedBy != denialLayerRateLimit {
		t.Fatalf("denied_by=%q, want %q", rec.DeniedBy, denialLayerRateLimit)
	}
	if len(rec.Guardrail.Checked) != 0 || len(rec.Guardrail.Blocked) != 0 {
		t.Errorf("guardrail=%+v, want empty lists", rec.Guardrail)
	}
}
