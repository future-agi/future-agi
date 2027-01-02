// Package policy implements the MCP Tool Policy v2 evaluator (Deps.ToolPolicy):
// declarative allow/approve/deny rules with glob matchers and safe "when"
// argument predicates, 2-tool run combo detection, and annotation-based
// default risk tiers.
package policy

import (
	"log/slog"
	"slices"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const maxCompiledExprCache = 1024

// Evaluator evaluates an org's tenant.MCPPolicyConfig against each MCP tool
// call and implements mcp.ToolPolicy.
type Evaluator struct {
	history RunHistoryStore

	exprMu    sync.RWMutex
	exprCache map[string]*CompiledExpr
}

var _ mcp.ToolPolicy = (*Evaluator)(nil)

// NewEvaluator creates an MCP policy evaluator backed by history (defaults to
// an in-memory store when nil).
func NewEvaluator(history RunHistoryStore) *Evaluator {
	if history == nil {
		history = NewMemoryRunHistoryStore(defaultHistoryTTL, nil)
	}
	return &Evaluator{
		history:   history,
		exprCache: make(map[string]*CompiledExpr),
	}
}

type policyEvidence struct {
	Effect        mcp.PolicyEffect `json:"effect"`
	RuleID        string           `json:"rule_id,omitempty"`
	Source        string           `json:"source,omitempty"`
	ShadowMatches []string         `json:"shadow_matches,omitempty"`
}

// Evaluate applies MCPPolicyConfig rules, 2-tool combos, and default risk tiers.
// When mcp.policy is unset, it returns PolicyAllow immediately with zero overhead.
func (e *Evaluator) Evaluate(cc *mcp.CallContext) mcp.PolicyDecision {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Policy == nil {
		return mcp.PolicyDecision{Effect: mcp.PolicyAllow}
	}
	cfg := cc.OrgConfig.MCP.Policy
	if len(cfg.Rules) == 0 && len(cfg.Combos) == 0 && cfg.DefaultTier == nil {
		return mcp.PolicyDecision{Effect: mcp.PolicyAllow}
	}

	candidates := toolCandidates(cc)
	var shadowMatches []string
	var decided mcp.PolicyDecision
	decidedSource := ""
	hasRuleDecision := false

	var argsMap map[string]any
	argsDecoded := false
	getEvalCtx := func() EvalContext {
		if !argsDecoded {
			argsMap = decodeArgsForEval(cc.Args)
			argsDecoded = true
		}
		return EvalContext{
			Args:          argsMap,
			Tool:          cc.Tool.ExposedName,
			UpstreamTool:  cc.Tool.UpstreamName,
			Server:        cc.Upstream.ServerID,
			Agent:         cc.Agent.AgentID,
			Step:          string(cc.Agent.Step),
			Env:           effectiveEnv(cc),
			OrgID:         cc.Principal.OrgID,
			VirtualServer: cc.VirtualServer,
			RunID:         effectiveRunID(cc),
		}
	}

	// 1. Evaluate ordered policy rules.
	for _, rule := range cfg.Rules {
		if rule == nil || rule.Match == nil {
			continue
		}
		if !ruleMatches(rule.Match, cc, candidates) {
			continue
		}
		action := parsePolicyAction(rule.Action)
		if strings.TrimSpace(rule.When) != "" {
			matched, err := e.evalWhen(rule.When, getEvalCtx())
			if err != nil {
				slog.Warn("mcp policy when expression failed", "rule_id", rule.ID, "org_id", cc.Principal.OrgID, "error", err)
				// Fail-closed: a malformed restrictive rule matches; a malformed allow rule never widens.
				if action == mcp.PolicyAllow {
					continue
				}
			} else if !matched {
				continue
			}
		}
		if rule.Shadow != nil && *rule.Shadow {
			shadowMatches = append(shadowMatches, rule.ID)
			cc.Guardrail.AddShadow("policy:" + rule.ID)
			continue
		}
		decided = mcp.PolicyDecision{Effect: action, RuleID: rule.ID}
		decidedSource = "rule"
		hasRuleDecision = true
		break
	}

	// 2. Evaluate 2-tool sequence combos within a run (unless already denied).
	runID := effectiveRunID(cc)
	if len(cfg.Combos) > 0 && decided.Effect != mcp.PolicyDeny && runID != "" {
		if comboDec, matched := e.evaluateCombos(cc, cfg.Combos, candidates, runID); matched {
			if !hasRuleDecision || effectRank(comboDec.Effect) > effectRank(decided.Effect) {
				decided = comboDec
				decidedSource = "combo"
				hasRuleDecision = true
			}
		}
	}

	// 3. Fall back to default risk tier if configured and no rule/combo matched.
	if !hasRuleDecision && cfg.DefaultTier != nil {
		decided = evaluateDefaultTier(cc)
		decidedSource = "default_tier"
		hasRuleDecision = true
	}

	if !hasRuleDecision {
		decided = mcp.PolicyDecision{Effect: mcp.PolicyAllow}
		decidedSource = "allow_default"
	}

	// Record non-denied tool calls into per-run history for combo tracking.
	if decided.Effect != mcp.PolicyDeny && len(cfg.Combos) > 0 && runID != "" {
		if err := e.history.Record(cc.Context(), cc.Principal.OrgID, runID, candidates); err != nil {
			slog.Warn("mcp policy failed to record run tool history",
				"org_id", cc.Principal.OrgID, "run_id", runID, "error", err)
		}
	}

	cc.SetEvidence("policy", policyEvidence{
		Effect:        decided.Effect,
		RuleID:        decided.RuleID,
		Source:        decidedSource,
		ShadowMatches: shadowMatches,
	})
	return decided
}

func (e *Evaluator) evalWhen(expr string, ctx EvalContext) (bool, error) {
	compiled, err := e.compileCached(expr)
	if err != nil {
		return false, err
	}
	return compiled.Eval(ctx)
}

func (e *Evaluator) compileCached(expr string) (*CompiledExpr, error) {
	e.exprMu.RLock()
	if c, ok := e.exprCache[expr]; ok {
		e.exprMu.RUnlock()
		return c, nil
	}
	e.exprMu.RUnlock()

	c, err := CompileExpr(expr)
	if err != nil {
		return nil, err
	}

	e.exprMu.Lock()
	if len(e.exprCache) >= maxCompiledExprCache {
		e.exprCache = make(map[string]*CompiledExpr)
	}
	e.exprCache[expr] = c
	e.exprMu.Unlock()
	return c, nil
}

func (e *Evaluator) evaluateCombos(
	cc *mcp.CallContext,
	combos []*tenant.MCPPolicyCombo,
	candidates []string,
	runID string,
) (mcp.PolicyDecision, bool) {
	var triggered []*tenant.MCPPolicyCombo
	for _, combo := range combos {
		if combo == nil || len(combo.Sequence) != 2 {
			continue
		}
		if anyMatch([]string{combo.Sequence[1]}, candidates) {
			triggered = append(triggered, combo)
		}
	}
	if len(triggered) == 0 {
		return mcp.PolicyDecision{}, false
	}

	seen, err := e.history.Seen(cc.Context(), cc.Principal.OrgID, runID)
	if err != nil {
		slog.Warn("mcp policy run history unavailable; failing closed on combo check",
			"org_id", cc.Principal.OrgID, "run_id", runID, "error", err)
		best := triggered[0]
		for _, c := range triggered[1:] {
			if effectRank(parseComboAction(c.Action)) > effectRank(parseComboAction(best.Action)) {
				best = c
			}
		}
		return mcp.PolicyDecision{Effect: parseComboAction(best.Action), RuleID: best.ID}, true
	}

	var bestDec mcp.PolicyDecision
	matched := false
	for _, combo := range triggered {
		if anyMatch([]string{combo.Sequence[0]}, seen) {
			eff := parseComboAction(combo.Action)
			if !matched || effectRank(eff) > effectRank(bestDec.Effect) {
				bestDec = mcp.PolicyDecision{Effect: eff, RuleID: combo.ID}
				matched = true
			}
		}
	}
	return bestDec, matched
}

func evaluateDefaultTier(cc *mcp.CallContext) mcp.PolicyDecision {
	tier := cc.OrgConfig.MCPPolicyDefaultTier()
	a := cc.Tool.Annotations
	if a != nil && a.DestructiveHint != nil && *a.DestructiveHint {
		if isProdEnv(cc) {
			return mcp.PolicyDecision{
				Effect: parsePolicyAction(tier.DestructiveProd),
				RuleID: "default_tier:destructive_prod",
			}
		}
		return mcp.PolicyDecision{
			Effect: parsePolicyAction(tier.Destructive),
			RuleID: "default_tier:destructive",
		}
	}
	if a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
		return mcp.PolicyDecision{
			Effect: parsePolicyAction(tier.ReadOnly),
			RuleID: "default_tier:read_only",
		}
	}
	return mcp.PolicyDecision{
		Effect: parsePolicyAction(tier.Undeclared),
		RuleID: "default_tier:undeclared",
	}
}

func ruleMatches(m *tenant.MCPPolicyMatch, cc *mcp.CallContext, candidates []string) bool {
	if len(m.Tools) == 0 || !anyMatch(m.Tools, candidates) {
		return false
	}
	if len(m.Servers) > 0 && !anyMatch(m.Servers, []string{cc.Upstream.ServerID}) {
		return false
	}
	if len(m.Agents) > 0 && !anyMatch(m.Agents, []string{cc.Agent.AgentID}) {
		return false
	}
	if len(m.Steps) > 0 && !matchCaseFold(m.Steps, string(cc.Agent.Step)) {
		return false
	}
	if len(m.Env) > 0 && !matchCaseFold(m.Env, effectiveEnv(cc)) {
		return false
	}
	return true
}

func toolCandidates(cc *mcp.CallContext) []string {
	out := make([]string, 0, 4)
	add := func(s string) {
		if s != "" && !slices.Contains(out, s) {
			out = append(out, s)
		}
	}
	add(cc.Tool.ExposedName)
	if cc.Upstream.ServerID != "" && cc.Tool.UpstreamName != "" {
		add(cc.Upstream.ServerID + "/" + cc.Tool.UpstreamName)
		add(cc.Upstream.ServerID + "__" + cc.Tool.UpstreamName)
	}
	add(cc.Tool.UpstreamName)
	return out
}

func anyMatch(patterns, candidates []string) bool {
	for _, p := range patterns {
		pat := strings.TrimSpace(p)
		if pat == "" {
			continue
		}
		for _, c := range candidates {
			if c != "" && MatchGlob(pat, c) {
				return true
			}
		}
	}
	return false
}

func matchCaseFold(allowed []string, val string) bool {
	v := strings.TrimSpace(val)
	if v == "" {
		return false
	}
	for _, item := range allowed {
		if strings.EqualFold(strings.TrimSpace(item), v) {
			return true
		}
	}
	return false
}

func effectiveEnv(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if env := strings.TrimSpace(cc.Agent.Env); env != "" {
		return strings.ToLower(env)
	}
	if cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); ok {
			for _, label := range srv.Labels {
				switch strings.ToLower(strings.TrimSpace(label)) {
				case "prod", "production":
					return "prod"
				case "staging":
					return "staging"
				case "dev", "development":
					return "dev"
				}
			}
		}
	}
	return ""
}

func isProdEnv(cc *mcp.CallContext) bool {
	env := effectiveEnv(cc)
	return env == "prod" || env == "production"
}

func effectiveRunID(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if id := strings.TrimSpace(cc.Agent.RunID); id != "" {
		return id
	}
	return strings.TrimSpace(cc.SessionID)
}

func parsePolicyAction(action string) mcp.PolicyEffect {
	switch strings.ToLower(strings.TrimSpace(action)) {
	case "allow":
		return mcp.PolicyAllow
	case "approve":
		return mcp.PolicyApprove
	case "deny":
		return mcp.PolicyDeny
	default:
		return mcp.PolicyDeny
	}
}

func parseComboAction(action string) mcp.PolicyEffect {
	switch strings.ToLower(strings.TrimSpace(action)) {
	case "approve":
		return mcp.PolicyApprove
	default:
		return mcp.PolicyDeny
	}
}

func effectRank(e mcp.PolicyEffect) int {
	switch e {
	case mcp.PolicyDeny:
		return 3
	case mcp.PolicyApprove:
		return 2
	case mcp.PolicyAllow:
		return 1
	default:
		return 0
	}
}
