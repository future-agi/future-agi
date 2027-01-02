package mcp

import (
	"bytes"
	"encoding/json"
	"errors"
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
		if d.Code == "approval_required" && cc.PolicyApproval != "" {
			if cc.ApprovalGranted {
				// Already approved & bound to this call (e.g. async retry claimed at step 10).
			} else if cc.Principal.Kind == PrincipalAdmin {
				return adminApprovalRequired()
			} else if _, isNoop := s.Deps().Approvals.(noApprovals); !isNoop {
				if ad := s.checkApprovalWithElicitation(cc); ad != nil {
					return ad
				}
				// Flow approval granted — fall through to Scanner.ScanArgs.
			} else {
				return d
			}
		} else {
			return d
		}
	}

	origArgs := append([]byte(nil), cc.Args...)
	hadApproval := cc.ApprovalGranted
	approvedHash := cc.ApprovedArgsHash

	if d := s.Deps().Scanner.ScanArgs(cc); d != nil {
		return d
	}

	// P1-9: If pre-call scanning rewrote arguments (PII/secret masking or
	// webhook override_arguments), re-validate canonical form, base guardrails,
	// tool policy, and approval hash binding.
	if !bytes.Equal(origArgs, cc.Args) {
		canonical, err := CanonicalApprovalBytes(cc.Args)
		if errors.Is(err, ErrApprovalDuplicateKey) {
			return rpcDenial(ErrCodeInvalidParams, "invalid_arguments",
				"Rewritten arguments contain duplicate keys; the call was not made.")
		}
		if err != nil {
			return rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: rewritten arguments are not a valid JSON object")
		}
		if cc.legacy.tool != nil {
			if d := constInputRefusal(cc.legacy.tool.Tool.InputSchema, canonical); d != nil {
				return d
			}
		}
		if err := cc.SetArgs(canonical); err != nil {
			return rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: rewritten arguments could not be applied")
		}
		newHash := approvalHash(canonical)
		cc.ArgsHash = newHash

		// Re-run base mcpsec/org guardrails on rewritten arguments without
		// double-counting per-tool rate limits (P2-3).
		if d := (guardScanner{s: s}).scanRewrittenArgs(cc); d != nil {
			return d
		}
		// Re-evaluate ToolPolicy on rewritten arguments.
		switch dec := s.Deps().ToolPolicy.Evaluate(cc); dec.Effect {
		case PolicyDeny:
			return toolDenied(cc, "policy:"+dec.RuleID)
		case PolicyApprove:
			cc.PolicyApproval = dec.RuleID
		}
		// Any approved call whose rewritten args_hash diverges from the approved
		// hash must be refused (or freshly approved for the rewritten args).
		if (hadApproval && newHash != approvedHash) || (!hadApproval && cc.PolicyApproval != "") {
			cc.ApprovalGranted = false
			return approvalMismatch("", "Tool arguments were modified by a firewall check after approval; fresh approval is required for the rewritten arguments.")
		}
	}
	cc.Guardrail.MarkPreScanComplete()
	return nil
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

type preInputJudger interface {
	JudgePreInputs(toolName, serverID string, arguments map[string]interface{}) GuardVerdict
}

func (g guardScanner) ScanArgs(cc *CallContext) *Denial {
	return g.scanArgsWithOptions(cc, false)
}

func (g guardScanner) scanRewrittenArgs(cc *CallContext) *Denial {
	return g.scanArgsWithOptions(cc, true)
}

func (g guardScanner) scanArgsWithOptions(cc *CallContext, skipRateLimit bool) *Denial {
	if cc.legacy.tool == nil {
		return nil
	}
	// Enforce org-level MCP guardrails (allowed_servers, blocked_tools,
	// tool_rate_limits, validate_inputs) first, regardless of whether the
	// static operator YAML guard is enabled.
	if d := g.s.checkOrgGuardPreWithOptions(cc, skipRateLimit); d != nil {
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
	} else if skipRateLimit {
		if j, ok := g.s.guard.(preInputJudger); ok {
			errMsg = cc.Guardrail.add(j.JudgePreInputs(cc.Tool.ExposedName, cc.Upstream.ServerID, cc.legacy.arguments))
		} else {
			errMsg = cc.guardPre(g.s.guard)
		}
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
