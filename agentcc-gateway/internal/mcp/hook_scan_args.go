package mcp

import (
	"encoding/json"
	"fmt"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// hookScanArgs is step 16 of the tools/call chain (chain.go).
const hookScanArgs = "scanArgs"

// scanArgs runs the guardrails on the call's arguments before it is
// dispatched (Deps.Scanner), after Deps.FlowControl.Before once flow control is in.
//
// Default: today's guard pre-check. Refusal: tool_call_blocked.
// Keep observeHook as its first statement.
func scanArgs(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanArgs)
	if d := s.Deps().FlowControl.Before(cc); d != nil {
		if d.Code == "approval_required" && cc.PolicyApproval != "" && !cc.ApprovalGranted {
			if _, isNoop := s.Deps().Approvals.(noApprovals); !isNoop {
				return s.checkApprovalWithElicitation(cc)
			}
		}
		return d
	}
	return s.Deps().Scanner.ScanArgs(cc)
}

// DefaultScanner returns the server's built-in ToolCallGuard scanner (org and
// static mcpsec checks) so a composite Scanner installed via SetDeps can chain
// it ahead of MCP scanning rules.
func (s *Server) DefaultScanner() Scanner {
	return guardScanner{s: s}
}

// guardScanner is today's guard: the server's ToolCallGuard (SetGuard), read
// at call time, run before and after the upstream call. It does not scan
// listings.
type guardScanner struct{ s *Server }

// upstreamToolBlocker is the part of a guard that judges the upstream tool a
// call resolved to (mcpsec.ToolGuard.BlocksUpstreamTool). An exposed name an
// override chose, an account member's, a hash-capped or a normalized one
// cannot be read back to its tool, so the exposed name alone would let a
// blocked tool through.
type upstreamToolBlocker interface {
	BlocksUpstreamTool(serverID, tool string) bool
}

func (g guardScanner) ScanArgs(cc *CallContext) *Denial {
	if cc.legacy.tool == nil {
		return nil
	}
	// Enforce org-level MCP guardrails (allowed_servers, blocked_tools,
	// tool_rate_limits, validate_inputs) first, regardless of whether the
	// static operator YAML guard is enabled.
	if d := g.s.checkOrgGuardPre(cc); d != nil {
		return d
	}
	if g.s.guard == nil {
		return nil
	}
	// The resolved upstream tool first, so a blocked call is never counted
	// by the per-tool rate limit in CheckPre; then today's pre-check.
	var errMsg string
	if b, ok := g.s.guard.(upstreamToolBlocker); ok && b.BlocksUpstreamTool(cc.Upstream.ServerID, cc.Tool.UpstreamName) {
		errMsg = cc.Guardrail.add(GuardVerdict{Checked: []string{CheckBlockedTools}, Blocked: CheckBlockedTools,
			Reason: fmt.Sprintf("tool %q is blocked", cc.Tool.ExposedName)})
	} else {
		errMsg = cc.guardPre(g.s.guard)
	}
	if errMsg != "" {
		slog.Warn("mcp tool call blocked (pre)",
			"tool", cc.Tool.ExposedName,
			"server", cc.Upstream.ServerID,
			"reason", errMsg,
		)
		d := rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: "+errMsg)
		// CheckPre exposes the legacy limiter's verdict only as text. Keep
		// the JSON-RPC and admin responses unchanged.
		if errMsg == fmt.Sprintf("rate limit exceeded for tool %q", cc.Tool.ExposedName) {
			d.telemetryCode, d.Layer = "tool_rate_limited", denialLayerRateLimit
		}
		return d
	}
	return nil
}

func (g guardScanner) ScanResult(cc *CallContext) (d *Denial) {
	if cc.legacy.toolResult == nil || !g.s.guardsResults(cc) {
		return nil
	}
	answer.InTurn(cc.Context(), len(cc.Result), func() { d = g.scanResult(cc) })
	return d
}

func (g guardScanner) scanResult(cc *CallContext) *Denial {
	if d := g.s.checkOrgGuardPost(cc, cc.legacy.toolResult); d != nil {
		return d
	}
	if g.s.guard == nil {
		return nil
	}
	if errMsg := cc.guardPost(g.s.guard, cc.legacy.toolResult); errMsg != "" {
		slog.Warn("mcp tool call blocked (post)",
			"tool", cc.Tool.ExposedName,
			"server", cc.Upstream.ServerID,
			"reason", errMsg,
		)
		return rpcDenial(ErrCodeInvalidRequest, "tool_result_blocked", "guardrail: "+errMsg)
	}
	return nil
}

func (guardScanner) ScanList(_ *CallContext, tools []Tool) []Tool { return tools }

// noFlowControl is Deps.FlowControl's default: no flow tracking.
type noFlowControl struct{}

func (noFlowControl) Before(*CallContext) *Denial                 { return nil }
func (noFlowControl) After(*CallContext, json.RawMessage) *Denial { return nil }
