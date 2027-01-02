// Package policy implements the MCP Tool Policy v2 evaluator (Deps.ToolPolicy):
// declarative allow/approve/deny rules with glob matchers and safe fail-closed
// "when" argument predicates, 2-tool run/session combo detection, and
// trusted-annotation default risk tiers.
package policy

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	maxCompiledExprCache = 1024
	maxDegradedScopes    = 4096
	comboRecordTimeout   = 2 * time.Second
)

// Evaluator evaluates an org's tenant.MCPPolicyConfig against each MCP tool
// call and implements mcp.ToolPolicy and mcp.PolicyRecorder.
type Evaluator struct {
	history RunHistoryStore

	exprMu    sync.RWMutex
	exprCache map[string]*CompiledExpr

	degradedMu     sync.RWMutex
	degradedScopes map[string]time.Time
	degradedOrgs   map[string]time.Time
	degradedTTL    time.Duration
	now            func() time.Time
}

var (
	_ mcp.ToolPolicy     = (*Evaluator)(nil)
	_ mcp.PolicyRecorder = (*Evaluator)(nil)
)

// NewEvaluator creates an MCP policy evaluator backed by history (defaults to
// an in-memory store when nil).
func NewEvaluator(history RunHistoryStore) *Evaluator {
	if history == nil {
		history = NewMemoryRunHistoryStore(defaultHistoryTTL, nil)
	}
	return &Evaluator{
		history:        history,
		exprCache:      make(map[string]*CompiledExpr),
		degradedScopes: make(map[string]time.Time),
		degradedOrgs:   make(map[string]time.Time),
		degradedTTL:    defaultHistoryTTL,
		now:            time.Now,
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
// Combo tool history is recorded only after execution via RecordExecuted so
// denied calls and stateless header lookups never pollute run history.
func (e *Evaluator) Evaluate(cc *mcp.CallContext) mcp.PolicyDecision {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Policy == nil {
		return mcp.PolicyDecision{Effect: mcp.PolicyAllow}
	}
	cfg := cc.OrgConfig.MCP.Policy
	if len(cfg.Rules) == 0 && len(cfg.Combos) == 0 && cfg.DefaultTier == nil {
		return mcp.PolicyDecision{Effect: mcp.PolicyAllow}
	}

	qualified := qualifiedToolCandidates(cc)
	all := allToolCandidates(cc)
	var shadowMatches []string
	var decided mcp.PolicyDecision
	decidedSource := ""
	hasRuleDecision := false

	var argsMap map[string]any
	argsDecoded := false
	effEnv := effectiveEnv(cc)
	srvEnvs := serverEnvs(cc)
	getEvalCtx := func(env string) EvalContext {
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
			Env:           env,
			OrgID:         cc.Principal.OrgID,
			VirtualServer: cc.VirtualServer,
			RunID:         primaryScopeID(cc),
		}
	}

	// 1. Evaluate ordered policy rules.
	for _, rule := range cfg.Rules {
		if rule == nil || rule.Match == nil {
			continue
		}
		action := parsePolicyAction(rule.Action)
		// P1-7: Allow rules match ONLY server-qualified tool names so a rogue
		// upstream server cannot spoof another server's tool name.
		cands := all
		if action == mcp.PolicyAllow {
			cands = qualified
		}
		if !ruleMatches(rule.Match, cc, cands, action) {
			continue
		}
		if strings.TrimSpace(rule.When) != "" {
			// P2-d: For restrictive deny/approve rules, evaluate against both
			// effectiveEnv(cc) and any distinct server env label so raising
			// X-Agentcc-Env to "prod" cannot evade "deny when env == 'staging'".
			envsToCheck := []string{effEnv}
			if action != mcp.PolicyAllow {
				for _, se := range srvEnvs {
					if se != effEnv {
						envsToCheck = append(envsToCheck, se)
					}
				}
			}
			ruleMatched := false
			for _, checkEnv := range envsToCheck {
				matched, err := e.evalWhen(rule.When, getEvalCtx(checkEnv))
				if err != nil {
					slog.Warn("mcp policy when expression failed", "rule_id", rule.ID, "org_id", cc.Principal.OrgID, "error", err)
					// Fail-closed: missing/incomparable fields, glob bound errors, or
					// syntax errors match restrictive rules (deny/approve) and NEVER widen allow rules.
					if action != mcp.PolicyAllow {
						ruleMatched = true
					}
					break
				}
				if matched {
					ruleMatched = true
					break
				}
			}
			if !ruleMatched {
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

	// 2. Evaluate 2-tool sequence combos across all active run/session/principal
	// scopes (unless already denied).
	if len(cfg.Combos) > 0 && decided.Effect != mcp.PolicyDeny {
		if comboDec, matched := e.evaluateCombos(cc, cfg.Combos, all); matched {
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

	cc.SetEvidence("policy", policyEvidence{
		Effect:        decided.Effect,
		RuleID:        decided.RuleID,
		Source:        decidedSource,
		ShadowMatches: shadowMatches,
	})
	return decided
}

// RecordExecuted records an executed tool call into the run/session/principal
// combo history (called from hook_scan_result.go after callUpstream completes).
// If recording fails for a call matching any configured combo's Sequence[0], it
// marks the scope/org degraded in a bounded local fallback map and returns a
// fail-closed CodePolicyUnavailable denial so the result is withheld and
// subsequent combo sinks fail closed.
func (e *Evaluator) RecordExecuted(cc *mcp.CallContext) *mcp.Denial {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Policy == nil {
		return nil
	}
	combos := cc.OrgConfig.MCP.Policy.Combos
	if len(combos) == 0 {
		return nil
	}
	cands := allToolCandidates(cc)
	if len(cands) == 0 || !matchesAnyComboSource(combos, cands) {
		return nil
	}
	// P2-b: Only combo-source tools consume history capacity, and detach from
	// client request cancellation with a bounded 2s write timeout so streaming
	// client disconnects cannot degrade a shared scope.
	recCtx, cancel := context.WithTimeout(context.WithoutCancel(cc.Context()), comboRecordTimeout)
	defer cancel()
	var recordErr error
	for _, scope := range historyScopes(cc) {
		if err := e.history.Record(recCtx, cc.Principal.OrgID, scope, cands); err != nil {
			slog.Warn("mcp policy failed to record executed tool history",
				"org_id", cc.Principal.OrgID, "scope", scope, "error", err)
			e.markDegraded(cc.Principal.OrgID, scope, errors.Is(err, errStoreCapacityExceeded))
			if recordErr == nil {
				recordErr = err
			}
		}
	}
	if recordErr != nil {
		return &mcp.Denial{
			Type:    models.ErrTypeServer,
			Code:    mcp.CodePolicyUnavailable,
			Message: "Tool policy combo history could not be persisted; the result was withheld.",
		}
	}
	return nil
}

func matchesAnyComboSource(combos []*tenant.MCPPolicyCombo, candidates []string) bool {
	for _, combo := range combos {
		if combo == nil || len(combo.Sequence) != 2 {
			continue
		}
		if anyMatch([]string{combo.Sequence[0]}, candidates) {
			return true
		}
	}
	return false
}

func (e *Evaluator) markDegraded(orgID, scope string, orgFull bool) {
	if orgID == "" {
		return
	}
	now := e.now()
	exp := now.Add(e.degradedTTL)
	e.degradedMu.Lock()
	defer e.degradedMu.Unlock()
	// P2-e: Prune expired entries from degradedOrgs on write so stale orgs are never retained.
	for k, t := range e.degradedOrgs {
		if now.After(t) {
			delete(e.degradedOrgs, k)
		}
	}
	if orgFull || scope == "" {
		e.degradedOrgs[orgID] = exp
		return
	}
	if len(e.degradedScopes) >= maxDegradedScopes {
		for k, t := range e.degradedScopes {
			if now.After(t) {
				delete(e.degradedScopes, k)
			}
		}
		if len(e.degradedScopes) >= maxDegradedScopes {
			e.degradedOrgs[orgID] = exp
			return
		}
	}
	e.degradedScopes[memRunKey(orgID, scope)] = exp
}

func (e *Evaluator) isDegraded(orgID string, scopes []string) bool {
	if orgID == "" {
		return false
	}
	now := e.now()
	e.degradedMu.RLock()
	defer e.degradedMu.RUnlock()
	if exp, ok := e.degradedOrgs[orgID]; ok && !now.After(exp) {
		return true
	}
	for _, scope := range scopes {
		if exp, ok := e.degradedScopes[memRunKey(orgID, scope)]; ok && !now.After(exp) {
			return true
		}
	}
	return false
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

func strictestComboDecision(triggered []*tenant.MCPPolicyCombo) mcp.PolicyDecision {
	best := triggered[0]
	for _, c := range triggered[1:] {
		if effectRank(parseComboAction(c.Action)) > effectRank(parseComboAction(best.Action)) {
			best = c
		}
	}
	return mcp.PolicyDecision{Effect: parseComboAction(best.Action), RuleID: best.ID}
}

func (e *Evaluator) evaluateCombos(
	cc *mcp.CallContext,
	combos []*tenant.MCPPolicyCombo,
	candidates []string,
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

	scopes := historyScopes(cc)
	// P1-C: If any active scope (or org at store capacity) previously failed to
	// persist combo history, fail closed on every triggered combo sink.
	if e.isDegraded(cc.Principal.OrgID, scopes) {
		slog.Warn("mcp policy combo history degraded; failing closed on combo sink",
			"org_id", cc.Principal.OrgID, "tool", cc.Tool.ExposedName)
		return strictestComboDecision(triggered), true
	}

	var allSeen []string
	for _, scope := range scopes {
		seen, err := e.history.Seen(cc.Context(), cc.Principal.OrgID, scope)
		if err != nil {
			slog.Warn("mcp policy run history unavailable; failing closed on combo check",
				"org_id", cc.Principal.OrgID, "scope", scope, "error", err)
			return strictestComboDecision(triggered), true
		}
		allSeen = append(allSeen, seen...)
	}

	var bestDec mcp.PolicyDecision
	matched := false
	for _, combo := range triggered {
		if anyMatch([]string{combo.Sequence[0]}, allSeen) {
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
	// P1-6: Trust readOnlyHint=true ONLY when the server has trusted_annotations=true.
	if hasTrustedReadOnlyHint(cc) {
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

func hasTrustedReadOnlyHint(cc *mcp.CallContext) bool {
	if cc == nil || cc.Tool.Annotations == nil || cc.Tool.Annotations.ReadOnlyHint == nil || !*cc.Tool.Annotations.ReadOnlyHint {
		return false
	}
	if cc.Tool.Annotations.DestructiveHint != nil && *cc.Tool.Annotations.DestructiveHint {
		return false
	}
	if pool := mcp.TenantPoolOf(cc); pool != nil && cc.Upstream.ServerID != "" {
		if resolved, ok := pool.Server(cc.Upstream.ServerID); ok {
			return resolved.TrustedAnnotations
		}
	}
	if cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); ok {
			return srv.TrustedAnnotations
		}
	}
	return false
}

func ruleMatches(m *tenant.MCPPolicyMatch, cc *mcp.CallContext, candidates []string, action mcp.PolicyEffect) bool {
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
	if len(m.Env) > 0 {
		if action == mcp.PolicyAllow {
			if !matchEnv(m.Env, effectiveEnv(cc)) {
				return false
			}
		} else {
			// P2-7: Deny/approve rules match EITHER the server's configured env OR
			// the caller's tightened effective env so raising X-Agentcc-Env to prod
			// can never evade a deny/approve rule scoped to staging/dev.
			envMatched := matchEnv(m.Env, effectiveEnv(cc))
			if !envMatched {
				for _, sEnv := range serverEnvs(cc) {
					if matchEnv(m.Env, sEnv) {
						envMatched = true
						break
					}
				}
			}
			if !envMatched {
				return false
			}
		}
	}
	return true
}

func qualifiedToolCandidates(cc *mcp.CallContext) []string {
	out := make([]string, 0, 3)
	add := func(s string) {
		if s != "" && !slices.Contains(out, s) {
			out = append(out, s)
		}
	}
	add(cc.Tool.ExposedName)
	if cc.Upstream.ServerID != "" && cc.Tool.UpstreamName != "" {
		add(cc.Upstream.ServerID + "/" + cc.Tool.UpstreamName)
		add(cc.Upstream.ServerID + "__" + cc.Tool.UpstreamName)
	} else if cc.Upstream.ServerID == "" {
		add(cc.Tool.UpstreamName)
	}
	return out
}

func allToolCandidates(cc *mcp.CallContext) []string {
	out := qualifiedToolCandidates(cc)
	if cc.Tool.UpstreamName != "" && !slices.Contains(out, cc.Tool.UpstreamName) {
		out = append(out, cc.Tool.UpstreamName)
	}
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

func matchEnv(allowed []string, env string) bool {
	norm := normalizeEnv(env)
	if norm == "" {
		return false
	}
	for _, item := range allowed {
		if normalizeEnv(item) == norm {
			return true
		}
	}
	return false
}

func normalizeEnv(raw string) string {
	s := strings.ToLower(strings.TrimSpace(raw))
	s = strings.TrimPrefix(s, "env:")
	s = strings.TrimPrefix(s, "env=")
	s = strings.TrimSpace(s)
	switch s {
	case "prod", "production":
		return "prod"
	case "staging", "stage":
		return "staging"
	case "dev", "development":
		return "dev"
	default:
		return s
	}
}

func envStrictnessRank(env string) int {
	switch normalizeEnv(env) {
	case "prod":
		return 3
	case "staging":
		return 2
	case "dev":
		return 1
	default:
		return 0
	}
}

func serverEnvs(cc *mcp.CallContext) []string {
	if cc == nil || cc.OrgConfig == nil || cc.Upstream.ServerID == "" {
		return nil
	}
	srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID)
	if !ok {
		return nil
	}
	var out []string
	for _, label := range srv.Labels {
		norm := normalizeEnv(label)
		if envStrictnessRank(norm) > 0 && !slices.Contains(out, norm) {
			out = append(out, norm)
		}
	}
	return out
}

// effectiveEnv returns the strictest environment between the server's
// configured labels and the caller's X-Agentcc-Env header (P1-6: caller
// headers may only tighten dev -> staging -> prod, never downgrade prod!).
func effectiveEnv(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	best := normalizeEnv(cc.Agent.Env)
	bestRank := envStrictnessRank(best)
	for _, norm := range serverEnvs(cc) {
		if r := envStrictnessRank(norm); r > bestRank {
			best = norm
			bestRank = r
		}
	}
	return best
}

func isProdEnv(cc *mcp.CallContext) bool {
	return effectiveEnv(cc) == "prod"
}

func primaryScopeID(cc *mcp.CallContext) string {
	scopes := historyScopes(cc)
	if len(scopes) == 0 {
		return ""
	}
	return scopes[0]
}

// historyScopes returns every scope key that tracks combo history for cc so
// empty or caller-rotated x-agentcc-run-id headers cannot evade 2-tool combos.
func historyScopes(cc *mcp.CallContext) []string {
	if cc == nil {
		return nil
	}
	var scopes []string
	if runID := strings.TrimSpace(cc.Agent.RunID); runID != "" {
		scopes = append(scopes, "run:"+runID)
	}
	if sessID := strings.TrimSpace(cc.SessionID); sessID != "" {
		scopes = append(scopes, "session:"+sessID)
	} else {
		scopes = append(scopes, "principal:"+principalFallbackKey(cc))
	}
	return scopes
}

// policyEndUser reads EndUserHeader (populated at step 2, before step 6
// Evaluate) with fallback to cc.EndUser so stateless step-6 Evaluate and
// step-18 RecordExecuted always compute the identical scope key (P1-B).
func policyEndUser(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if eu := strings.TrimSpace(cc.EndUserHeader); eu != "" {
		return eu
	}
	return strings.TrimSpace(cc.EndUser)
}

func principalFallbackKey(cc *mcp.CallContext) string {
	p := cc.Principal
	parts := []string{string(p.Kind), p.KeyID, p.UserID, p.ClientID, p.TokenID, policyEndUser(cc)}
	joined := strings.Join(parts, "|")
	if strings.Trim(joined, "|") == "" {
		return "anon"
	}
	return joined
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

func effectRank(eff mcp.PolicyEffect) int {
	switch eff {
	case mcp.PolicyAllow:
		return 1
	case mcp.PolicyApprove:
		return 2
	case mcp.PolicyDeny:
		return 3
	default:
		return 0
	}
}
