package mcp

import "slices"

// The guardrail checks a tool-call record can name, each by the setting that
// switches it on (mcp.guardrails). A per-tool rate limit is a limit, not a
// check: its refusal is denied_by rate_limit and it is in no list.
const (
	CheckAllowedServers  = "allowed_servers"
	CheckBlockedTools    = "blocked_tools"
	CheckValidateInputs  = "validate_inputs"
	CheckValidateOutputs = "validate_outputs"
	CheckCustomPatterns  = "custom_patterns"
)

// GuardVerdict is a guard's judgement of a call: the names of the checks that
// ran, and for a refusal its reason and the check that blocked. Blocked is ""
// on a rate limit refusal.
type GuardVerdict struct {
	Checked []string
	Blocked string
	Reason  string
}

// VerdictGuard is the part of a guard that names its checks
// (mcpsec.ToolGuard). A guard without it is run by CheckPre and CheckPost, and
// the record names no check.
type VerdictGuard interface {
	JudgePre(toolName, serverID string, arguments map[string]interface{}) GuardVerdict
	JudgePost(toolName, serverID string, result *ToolCallResult) GuardVerdict
}

// guardPre runs g on the call's arguments, keeps the names of its checks for
// the record, and returns the reason of a refusal, or "".
func (cc *CallContext) guardPre(g ToolCallGuard) string {
	vg, ok := g.(VerdictGuard)
	if !ok {
		return g.CheckPre(cc.Tool.ExposedName, cc.Upstream.ServerID, cc.legacy.arguments)
	}
	return cc.Guardrail.add(vg.JudgePre(cc.Tool.ExposedName, cc.Upstream.ServerID, cc.legacy.arguments))
}

// guardPost is guardPre for the call's result.
func (cc *CallContext) guardPost(g ToolCallGuard, result *ToolCallResult) string {
	vg, ok := g.(VerdictGuard)
	if !ok {
		return g.CheckPost(cc.Tool.ExposedName, cc.Upstream.ServerID, result)
	}
	return cc.Guardrail.add(vg.JudgePost(cc.Tool.ExposedName, cc.Upstream.ServerID, result))
}

// add records v's checks and returns its reason. A name is listed once: the
// org's guard and the operator's have the same checks, and a result is
// scanned twice (scanResult, guardSentResult).
func (g *GuardrailState) add(v GuardVerdict) string {
	for _, name := range v.Checked {
		if !slices.Contains(g.Checked, name) {
			g.Checked = append(g.Checked, name)
		}
	}
	if v.Blocked != "" {
		g.recordResultHit(v.Blocked)
		if !slices.Contains(g.Blocked, v.Blocked) {
			g.Blocked = append(g.Blocked, v.Blocked)
		}
	}
	return v.Reason
}

// AddChecked records a guardrail check that ran on the call.
func (g *GuardrailState) AddChecked(name string) {
	if g == nil || name == "" || slices.Contains(g.Checked, name) {
		return
	}
	g.Checked = append(g.Checked, name)
}

// AddBlocked records a guardrail check that blocked the call.
func (g *GuardrailState) AddBlocked(name string) {
	if g == nil || name == "" {
		return
	}
	g.AddChecked(name)
	g.recordResultHit(name)
	if !slices.Contains(g.Blocked, name) {
		g.Blocked = append(g.Blocked, name)
	}
}

// AddMasked records a guardrail check that redacted, masked or overrode content.
func (g *GuardrailState) AddMasked(name string) {
	if g == nil || name == "" {
		return
	}
	g.AddChecked(name)
	g.recordResultHit(name)
	if !slices.Contains(g.Masked, name) {
		g.Masked = append(g.Masked, name)
	}
}

// AddShadow records a guardrail check that matched in shadow mode.
func (g *GuardrailState) AddShadow(name string) {
	if g == nil || name == "" {
		return
	}
	g.AddChecked(name)
	g.recordResultHit(name)
	if !slices.Contains(g.Shadow, name) {
		g.Shadow = append(g.Shadow, name)
	}
}
