package mcp

import (
	"fmt"
	"log/slog"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OrgGuardFactory builds a ToolCallGuard for an organization's MCP guardrail
// configuration (wired by internal/server using mcpsec.NewToolGuard so
// internal/mcp avoids importing internal/guardrails/mcpsec).
type OrgGuardFactory func(cfg *tenant.MCPGuardrailOrgConfig, separator string) ToolCallGuard

type orgToolRateCounter struct {
	count  atomic.Int64
	bucket atomic.Int64 // unix minute
}

// orgGuardrails returns the active per-org MCP guardrail config when enabled,
// or nil when unset or disabled.
func orgGuardrails(cc *CallContext) *tenant.MCPGuardrailOrgConfig {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil {
		return nil
	}
	g := cc.OrgConfig.MCP.Guardrails
	if g == nil || !g.Enabled {
		return nil
	}
	return g
}

func (s *Server) toolSeparator() string {
	if s != nil && s.separator != "" {
		return s.separator
	}
	return "_"
}

// orgAllowsServer reports whether serverID is allowed by g.AllowedServers.
// An empty allowlist admits all servers.
func orgAllowsServer(g *tenant.MCPGuardrailOrgConfig, serverID string) bool {
	if g == nil || len(g.AllowedServers) == 0 {
		return true
	}
	target := strings.TrimSpace(serverID)
	if target == "" {
		return false
	}
	for _, allowed := range g.AllowedServers {
		if strings.TrimSpace(allowed) == target {
			return true
		}
	}
	return false
}

// orgBlocksTool reports whether g.BlockedTools blocks a tool given its exposed
// name, upstream server ID, and upstream tool name. Matches exact exposed name,
// bare upstream tool name, <server><sep><tool>, <server>__<tool>, and
// <server>/<tool>, as well as account-qualified exposed forms. Never matches
// an arbitrary bare suffix.
func orgBlocksTool(g *tenant.MCPGuardrailOrgConfig, sep, exposedName, serverID, upstreamName string) bool {
	if g == nil || len(g.BlockedTools) == 0 {
		return false
	}
	if sep == "" {
		sep = "_"
	}
	candidates := make([]string, 0, 8)
	add := func(v string) {
		if v != "" {
			candidates = append(candidates, v)
		}
	}
	add(exposedName)
	if serverID != "" {
		if upstreamName != "" {
			add(upstreamName)
			add(serverID + sep + upstreamName)
			add(serverID + "__" + upstreamName)
			add(serverID + "/" + upstreamName)
		}
		for _, s := range []string{"__", sep, "/"} {
			if tool, ok := strings.CutPrefix(exposedName, serverID+s); ok && tool != "" {
				add(tool)
				add(serverID + sep + tool)
				add(serverID + "__" + tool)
				add(serverID + "/" + tool)
			}
		}
		if rest, ok := strings.CutPrefix(exposedName, serverID+"_"); ok && !strings.HasPrefix(rest, "_") {
			if _, tool, ok := strings.Cut(rest, "__"); ok && tool != "" {
				add(tool)
				add(serverID + sep + tool)
				add(serverID + "__" + tool)
				add(serverID + "/" + tool)
			}
		}
	}
	for _, raw := range g.BlockedTools {
		blocked := strings.TrimSpace(raw)
		if blocked == "" {
			continue
		}
		for _, cand := range candidates {
			if blocked == cand {
				return true
			}
		}
	}
	return false
}

// checkOrgToolRateLimit enforces per-org per-tool calls/minute caps from
// g.ToolRateLimits. Returns true when the call is rate-limited.
func (s *Server) checkOrgToolRateLimit(orgID string, g *tenant.MCPGuardrailOrgConfig, exposedName, serverID, upstreamName string) bool {
	if g == nil || len(g.ToolRateLimits) == 0 {
		return false
	}
	sep := s.toolSeparator()
	candidates := []string{exposedName}
	if serverID != "" && upstreamName != "" {
		candidates = append(candidates,
			serverID+"__"+upstreamName,
			serverID+sep+upstreamName,
			serverID+"/"+upstreamName,
			upstreamName,
		)
	}
	matchedKey := ""
	strictestLimit := 0
	for _, cand := range candidates {
		if cand == "" {
			continue
		}
		if limit, ok := g.ToolRateLimits[cand]; ok && limit > 0 {
			if strictestLimit == 0 || limit < strictestLimit {
				strictestLimit = limit
				matchedKey = cand
			}
		}
	}
	if strictestLimit <= 0 {
		return false
	}

	now := time.Now()
	if s != nil {
		now = s.Deps().Clock()
	}
	currentMinute := now.Unix() / 60
	counterKey := orgID + "\x00" + matchedKey
	val, _ := s.orgRateCounters.LoadOrStore(counterKey, &orgToolRateCounter{})
	counter := val.(*orgToolRateCounter)

	if counter.bucket.Load() != currentMinute {
		counter.count.Store(1)
		counter.bucket.Store(currentMinute)
		return false
	}
	newCount := counter.count.Add(1)
	return newCount > int64(strictestLimit)
}

// checkOrgGuardPre enforces the caller's org-level MCP guardrails before
// upstream dispatch: allowed_servers, blocked_tools, tool_rate_limits, and
// (when validate_inputs is true and orgGuardFactory is wired) input scanning.
func (s *Server) checkOrgGuardPre(cc *CallContext) *Denial {
	return s.checkOrgGuardPreWithOptions(cc, false)
}

func (s *Server) checkOrgGuardPreWithOptions(cc *CallContext, skipRateLimit bool) *Denial {
	og := orgGuardrails(cc)
	if og == nil || cc.legacy.tool == nil {
		return nil
	}
	serverID := cc.Upstream.ServerID
	exposed := cc.Tool.ExposedName
	upstream := cc.Tool.UpstreamName
	if len(og.AllowedServers) > 0 {
		cc.Guardrail.add(GuardVerdict{Checked: []string{CheckAllowedServers}})
	}
	if !orgAllowsServer(og, serverID) {
		reason := cc.Guardrail.add(GuardVerdict{Blocked: CheckAllowedServers, Reason: fmt.Sprintf("server %q not in allowed list", serverID)})
		slog.Warn("mcp tool call blocked by org guardrails (allowed_servers)",
			"tool", exposed,
			"server", serverID,
			"org_id", cc.Principal.OrgID,
		)
		return rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: "+reason)
	}
	if len(og.BlockedTools) > 0 {
		cc.Guardrail.add(GuardVerdict{Checked: []string{CheckBlockedTools}})
	}
	if orgBlocksTool(og, s.toolSeparator(), exposed, serverID, upstream) {
		reason := cc.Guardrail.add(GuardVerdict{Blocked: CheckBlockedTools, Reason: fmt.Sprintf("tool %q is blocked", exposed)})
		slog.Warn("mcp tool call blocked by org guardrails (blocked_tools)",
			"tool", exposed,
			"server", serverID,
			"org_id", cc.Principal.OrgID,
		)
		return rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: "+reason)
	}
	if !skipRateLimit && s.checkOrgToolRateLimit(cc.Principal.OrgID, og, exposed, serverID, upstream) {
		reason := fmt.Sprintf("rate limit exceeded for tool %q", exposed)
		slog.Warn("mcp tool call blocked by org guardrails (tool_rate_limits)",
			"tool", exposed,
			"server", serverID,
			"org_id", cc.Principal.OrgID,
		)
		d := rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: "+reason)
		d.telemetryCode, d.Layer = "tool_rate_limited", denialLayerRateLimit
		return d
	}
	if og.ValidateInputs && s.orgGuardFactory != nil && len(cc.legacy.arguments) > 0 {
		guard := s.orgGuardFactory(og, s.toolSeparator())
		if guard != nil {
			if errMsg := cc.guardPre(guard); errMsg != "" {
				slog.Warn("mcp tool call blocked by org guardrails (validate_inputs)",
					"tool", exposed,
					"server", serverID,
					"org_id", cc.Principal.OrgID,
					"reason", errMsg,
				)
				return rpcDenial(ErrCodeInvalidRequest, "tool_call_blocked", "guardrail: "+errMsg)
			}
		}
	}
	return nil
}

// checkOrgGuardPost enforces org-level validate_outputs scanning on tool results.
func (s *Server) checkOrgGuardPost(cc *CallContext, result *ToolCallResult) *Denial {
	og := orgGuardrails(cc)
	if og == nil || !og.ValidateOutputs || s.orgGuardFactory == nil || result == nil {
		return nil
	}
	guard := s.orgGuardFactory(og, s.toolSeparator())
	if guard == nil {
		return nil
	}
	if errMsg := cc.guardPost(guard, result); errMsg != "" {
		slog.Warn("mcp tool call blocked by org guardrails (validate_outputs)",
			"tool", cc.Tool.ExposedName,
			"server", cc.Upstream.ServerID,
			"org_id", cc.Principal.OrgID,
			"reason", errMsg,
		)
		return rpcDenial(ErrCodeInvalidRequest, "tool_result_blocked", "guardrail: "+errMsg)
	}
	return nil
}

// orgGuardAllowsListTool reports whether a tool should remain visible in
// tools/list under the caller's org-level MCP guardrails.
func (s *Server) orgGuardAllowsListTool(cc *CallContext, exposedName, serverID, upstreamName string) bool {
	og := orgGuardrails(cc)
	if og == nil {
		return true
	}
	if !orgAllowsServer(og, serverID) {
		return false
	}
	if orgBlocksTool(og, s.toolSeparator(), exposedName, serverID, upstreamName) {
		return false
	}
	return true
}
