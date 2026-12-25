package mcp

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"sort"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ToolLimits enforces explicitly configured, non-dollar virtual-server limits.
// No configured limits means no access to the counts. Configured limits fail
// closed when the counts cannot be read. The counts are shared over Redis; only
// a gateway configured as the only one may count in its own memory.
type ToolLimits struct {
	store redisstate.ToolCallCounts
}

func NewToolLimits(store redisstate.ToolCallCounts) *ToolLimits {
	if store == nil {
		store = (*redisstate.ToolCallBudgetStore)(nil) // Answers every read with ErrToolCallsNeedRedis.
	}
	return &ToolLimits{store}
}

func callLimits(cc *CallContext) tenant.MCPVirtualServerBudgets {
	if v := callViewOf(cc); v != nil {
		return v.vs.Budgets
	}
	if vs, ok := cc.OrgConfig.MCPVirtualServer(cc.VirtualServer); ok {
		return vs.Budgets
	}
	return tenant.MCPVirtualServerBudgets{}
}
func matchingLimits(cc *CallContext, cfg tenant.MCPVirtualServerBudgets) []string {
	names := []string{cc.Upstream.ServerID + "/" + cc.Tool.UpstreamName}
	if view := callViewOf(cc); view != nil && view.tools != nil {
		if entry, ok := view.tools.Lookup(cc.Tool.ExposedName); ok {
			names = view.names(entry).all
		}
	}
	patterns := []string{}
	for pattern, rule := range cfg.PerTool {
		if rule != nil && vserver.Any([]string{pattern}, names...) {
			patterns = append(patterns, pattern)
		}
	}
	sort.Strings(patterns)
	return patterns
}
func limitUnavailable() *Denial {
	return &Denial{Type: models.ErrTypeServer, Code: "policy_unavailable", Message: "Tool limits could not be checked. No tool call was sent."}
}

// limitsNeedRedis tells the operator what to set: a retry cannot succeed on a
// gateway that has nothing to count on.
const limitsNeedRedis = "This gateway has a tool-call limit to check and no Redis to count on. No tool call was sent. " +
	"The gateway's operator can set AGENTCC_REDIS_ADDRESS or, when this is the only gateway, AGENTCC_MCP_LOCAL_LIMITS=true."

// limitCheckFailed is the refusal for counts that could not be read.
func limitCheckFailed(cc *CallContext, err error) *Denial {
	slog.Warn("mcp tool limits: the counts could not be read; tool call refused",
		"request_id", cc.RequestID, "org_id", cc.Principal.OrgID, "error", err)
	d := limitUnavailable()
	if errors.Is(err, redisstate.ErrToolCallsNeedRedis) {
		d.Message = limitsNeedRedis
	}
	return d
}

// limitBlocked refuses a call whose rate limit is configured as zero. Zero is
// a block, not a window: no retry can succeed until an admin changes the
// rule, so the refusal is tool_denied with no retry hint, and it reads or
// writes no shared state.
func limitBlocked(cc *CallContext, rule string) *Denial {
	d := toolDenied(cc, rule)
	d.Message = fmt.Sprintf("Tool %q was refused: the virtual server's rate limit (%s) is set to 0 calls per minute. No tool call was sent. "+
		"An Owner or Admin can allow this tool in Gateway > MCP > Virtual servers by raising the limit under Tool call limits.", cc.Tool.ExposedName, rule)
	if meta, ok := d.Metadata.(map[string]any); ok {
		meta["reason"] = "rate_limit_zero"
	}
	return d
}

// scopeTTL is the run scope's TTL, routing.agents.budget_scope_ttl_seconds
// (86400 by default), which the REST capability counters and the agent run
// scopes slide to as well.
func scopeTTL(cc *CallContext) time.Duration {
	if s := cc.OrgConfig.AgentsConfig().BudgetScopeTTLSeconds; s > 0 {
		return time.Duration(s) * time.Second
	}
	return 24 * time.Hour
}
func limitDigest(parts ...string) string {
	// Length framing avoids ambiguous identities containing delimiters.
	text := ""
	for _, part := range parts {
		text += fmt.Sprintf("%d:%s", len(part), part)
	}
	return approvalHash([]byte(text))
}

// rateLimits are the limits a minute that hold for the call, with the scope a
// refusal names and the rule each comes from.
func rateLimits(cc *CallContext) (limits []redisstate.ToolCallLimit, scopes, rules []string) {
	cfg := callLimits(cc)
	prefix := "mrl:{" + cc.Principal.OrgID + "}:"
	if cfg.RPMPerKey != nil {
		who := cc.Principal.KeyID
		if who == "" {
			who = approvalOwner(cc.Principal)
		}
		limits = append(limits, redisstate.ToolCallLimit{Key: prefix + limitDigest("key", cc.VirtualServer, who), Limit: int64(*cfg.RPMPerKey)})
		scopes, rules = append(scopes, "key:"+who), append(rules, "budgets.rpm_per_key")
	}
	for _, p := range matchingLimits(cc, cfg) {
		if rpm := cfg.PerTool[p].RPM; rpm != nil {
			limits = append(limits, redisstate.ToolCallLimit{Key: prefix + limitDigest("tool", cc.VirtualServer, approvalOwner(cc.Principal), cc.Upstream.ServerID, cc.Tool.UpstreamName, p), Limit: int64(*rpm)})
			scopes, rules = append(scopes, "tool:"+cc.Upstream.ServerID+"/"+cc.Tool.UpstreamName), append(rules, "budgets.per_tool."+p+".rpm")
		}
	}
	return limits, scopes, rules
}

// Admit counts the call in the minute of its limits. What it returns takes the count
// back when the call reached no tool.
func (l *ToolLimits) Admit(cc *CallContext) (func(), *Denial) {
	limits, scopes, rules := rateLimits(cc)
	if len(limits) == 0 {
		return func() {}, nil
	}
	for i, rule := range limits {
		if rule.Limit < 0 {
			return nil, limitUnavailable()
		}
		if rule.Limit == 0 {
			return nil, limitBlocked(cc, rules[i])
		}
	}
	if isTestRun(cc) {
		return func() {}, nil
	}
	if !validApprovalPrincipal(cc.Principal) || cc.VirtualServer == "" {
		logUnchecked(cc, "limits", missingIdentity(cc))
		return nil, limitUnavailable()
	}
	index, retry, err := l.store.Rate(cc.Context(), limits)
	if err != nil {
		return nil, limitCheckFailed(cc, err)
	}
	if index >= 0 {
		return nil, &Denial{Type: models.ErrTypeRateLimit, Code: "tool_rate_limited", Message: fmt.Sprintf("Tool rate limit reached. Try again in ~%ds", retry), Metadata: map[string]any{"scope": scopes[index], "limit": limits[index].Limit, "window_s": 60, "retry_after_s": retry}}
	}
	return func() {
		if !cc.reachedTool() {
			l.giveBack(cc, limits)
		}
	}, nil
}

// giveBack takes back what Admit counted, in the minute it was counted in. A count
// that cannot be reached stays, and ends with its minute. A caller that hung up
// gets its count back too: neither store asks whether the caller is still there.
func (l *ToolLimits) giveBack(cc *CallContext, limits []redisstate.ToolCallLimit) {
	if err := l.store.GiveBack(cc.Context(), limits); err != nil {
		slog.Debug("mcp tool limits: a call that reached no tool stays counted", "request_id", cc.RequestID, "error", err)
	}
}

var toolCallID = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,256}$`)

func (l *ToolLimits) Hold(cc *CallContext, _ int64) (BudgetHold, *Denial) {
	cfg := callLimits(cc)
	patterns := matchingLimits(cc, cfg)
	limited := cfg.MaxToolCallsPerRun != nil
	for _, pattern := range patterns {
		limited = limited || cfg.PerTool[pattern].MaxCallsPerRun != nil
	}
	if isTestRun(cc) {
		return testRunHold(cfg, patterns)
	}
	// Once this virtual server has any run ceiling, unmatched tools in a
	// named run are activity too. An unmatched call outside a run still has
	// no ceiling to enforce and must not acquire a new scope requirement.
	active := limited
	for _, rule := range cfg.PerTool {
		active = active || (rule != nil && rule.MaxCallsPerRun != nil)
	}
	scope := cc.Agent.BudgetScope
	if scope == "" {
		scope = cc.Agent.RunID
	}
	if !active || (!limited && scope == "") {
		return noHold{}, nil
	}
	if !validApprovalPrincipal(cc.Principal) || !models.ValidAgentID(scope) || !toolCallID.MatchString(cc.ToolCallID) || cc.VirtualServer == "" {
		logUnchecked(cc, "limits", missingIdentity(cc))
		return nil, limitUnavailable()
	}
	cc.Budget.Scope = scope
	// The run counter is mtb:{<org>}:<scope>:calls with the raw scope,
	// exactly the key the REST capability calls count on, so one
	// free-tool call budget covers both. A canonical scope (ValidAgentID) is
	// also a valid capability-budget scope, and the org stays the Redis Cluster hash tag.
	// Holds and per-tool counters are fields in the run's :state hash, so
	// they share run expiry rather than each tool's last-call expiry. Their
	// digest identities remain unambiguous across scopes and tool patterns.
	run := "mtb:{" + cc.Principal.OrgID + "}:" + scope + ":calls"
	max := int64(-1)
	if cfg.MaxToolCallsPerRun != nil {
		max = int64(*cfg.MaxToolCallsPerRun)
		if max < 0 {
			return nil, limitUnavailable()
		}
	}
	limits := []redisstate.ToolCallLimit{{Key: run, Limit: max}}
	for _, p := range patterns {
		if cap := cfg.PerTool[p].MaxCallsPerRun; cap != nil {
			if *cap < 0 {
				return nil, limitUnavailable()
			}
			limits = append(limits, redisstate.ToolCallLimit{Key: run + ":tool:" + limitDigest(cc.VirtualServer, p), Limit: int64(*cap)})
		}
	}
	hold := run + ":hold:" + limitDigest(cc.ToolCallID)
	ttl := scopeTTL(cc)
	index, remaining, err := l.store.Reserve(cc.Context(), hold, limits, ttl)
	if err != nil {
		return nil, limitCheckFailed(cc, err)
	}
	if index == -2 {
		return nil, limitUnavailable()
	}
	meta := map[string]any{"scope": scope}
	cc.Budget.CallsRemaining = nil
	if remaining >= 0 {
		cc.Budget.CallsRemaining = &remaining
		meta["calls_remaining"] = remaining
	}
	cc.SetResponseMeta("io.futureagi/budget", meta)
	if index >= 0 {
		return nil, toolBudgetExhausted(scope)
	}
	return &toolCountHold{store: l.store, id: hold, limits: limits, ttl: ttl}, nil
}

// testRunHold is Hold for a test run, which is in no agent run: nothing is
// counted, and only a limit of 0 on the called tool, or one that cannot be
// read, refuses it.
func testRunHold(cfg tenant.MCPVirtualServerBudgets, patterns []string) (BudgetHold, *Denial) {
	ceilings, rules := []*int{cfg.MaxToolCallsPerRun}, []string{"budgets.max_tool_calls_per_run"}
	for _, p := range patterns {
		ceilings, rules = append(ceilings, cfg.PerTool[p].MaxCallsPerRun), append(rules, "budgets.per_tool."+p+".max_calls_per_run")
	}
	for i, ceiling := range ceilings {
		switch {
		case ceiling == nil:
		case *ceiling < 0:
			return nil, limitUnavailable()
		case *ceiling == 0:
			d := toolBudgetExhausted("")
			if meta, ok := d.Metadata.(map[string]any); ok {
				delete(meta, "scope") // there is no run to name
				meta["rule"] = rules[i]
			}
			return nil, d
		}
	}
	return noHold{}, nil
}

// toolBudgetExhausted is the refusal of a run that has used its tool-call
// count. The count has no window and no reset, so it is answered in band.
func toolBudgetExhausted(scope string) *Denial {
	return &Denial{Type: models.ErrTypePaymentRequired, Code: "tool_budget_exhausted", Message: "The run's tool call budget is exhausted. No tool call was sent.", Metadata: map[string]any{"limit_source": "agentcc_tool_budget", "remedy_hint": "Ask an administrator to increase this run's tool call limit.", "scope": "run:" + scope, "resets_at": nil, "kind": "calls", "remaining": 0}}
}

type toolCountHold struct {
	store  redisstate.ToolCallCounts
	id     string
	limits []redisstate.ToolCallLimit
	ttl    time.Duration
	once   sync.Once
}

func (h *toolCountHold) finish(executed bool) {
	h.once.Do(func() {
		// Cancellation of the incoming request must not cancel its finalization.
		// Failure conservatively leaves the reserved count in place.
		_ = h.store.Finish(context.Background(), h.id, h.limits, executed, h.ttl)
	})
}
func (h *toolCountHold) Settle(int64) { h.finish(true) }
func (h *toolCountHold) Void()        { h.finish(false) }
