package server

import (
	"context"
	"log/slog"
	"maps"
	"math/rand"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Traffic mirror guard (MIXED-HOP-GUARD-1). The mirror (config.yaml
// routing.mirror) sends a copy of a served chat request to another provider,
// fire and forget, once the request has been answered. The copy is not an
// attempt: it never passes startAttempt, hop admission or a credit hold, and
// nothing bills it. It goes out on the target's global registry instance,
// whose credentials are the node operator's. So the mirror is the
// operator's own, self-hosted feature:
//
//   - It never reaches a managed provider, whose calls Future AGI pays for
//     and recovers only through credits: config load refuses a rule that
//     targets one (config.Validate), the mirror's provider lookup never
//     returns one (mirrorLookup), and dispatch refuses it before the lookup.
//   - It never copies a customer's request: a key limited to its org's
//     providers (orgProvidersOnly, every key but an internal one or a
//     license-authorized request) never resolves to a global provider, so
//     its request is never sent on the operator's credentials as a copy
//     either.
//   - A copy to any other provider is held to the request's billing mode as
//     every hop is (mixed_billing.go): a request billed to credits is not
//     copied onto a provider key unless the node allows mixed billing chains.
//     Credits are only ever billed to customer keys today, so the first two
//     rules already refuse every such copy; this one stays as a backstop.
//
// dispatchMirror applies the three, in that order, before the lookup, and then
// holds the copy to the org's provider rules (mirrorOrgRefusal).

// Why the guard refused a mirror copy, as its log says.
const (
	mirrorRefusedManagedTarget = "managed_target"
	mirrorRefusedCustomerKey   = "customer_key"
	mirrorRefusedCrossMode     = "cross_billing_mode"
	mirrorRefusedConsoleRun    = "console_run"
	mirrorRefusedOrgPolicy     = "org_policy"
)

// mirrorRefusal returns why rc's served request may not be copied to
// targetProvider, or "": never to a managed provider; never for a key
// limited to its org's providers; to another provider (whose calls are
// billed as byok) only when the request is byok too, or the node allows
// mixed billing chains.
func (h *Handlers) mirrorRefusal(ctx context.Context, rc *models.RequestContext, targetProvider string) string {
	// A delegated Console run calls only the models its grant names; a copy
	// goes to another model on another provider (console_run_cap.go).
	if isScheduledReplay(ctx) {
		return "scheduled_replay"
	}
	if rc.ModelCap.Capped {
		return mirrorRefusedConsoleRun
	}
	if h.registry == nil || h.registry.IsManaged(targetProvider) {
		return mirrorRefusedManagedTarget
	}
	if h.orgProvidersOnly(ctx, rc) {
		return mirrorRefusedCustomerKey
	}
	if !h.mixedBillingChains && requestBillingMode(rc) != models.CredentialBYOK {
		return mirrorRefusedCrossMode
	}
	return ""
}

// mirrorOrgRefusal holds a mirror copy to the org's provider lock and data
// policy (orgPolicyRefusal) on p, the instance on targetProvider that model is
// sent to. A copy always goes out on a provider key, so it is judged as one
// even when the request it copies was billed to credits.
func (h *Handlers) mirrorOrgRefusal(rc *models.RequestContext, orgCfg *tenant.OrgConfig, targetProvider, model string, p providers.Provider) *models.APIError {
	if mode := rc.Metadata["billing_mode"]; mode == billingManaged {
		rc.Metadata["billing_mode"] = billingBYOK
		defer func() { rc.Metadata["billing_mode"] = mode }()
	}
	return h.orgPolicyRefusal(rc, orgCfg, targetProvider, model, p)
}

// mirrorTargetCheck limits a mirrored request to the providers and models the
// calling key may use: the provider allow-list the auth plugin records, the
// key's own model allow-list and the key's model access groups.
func (h *Handlers) mirrorTargetCheck(rc *models.RequestContext) routing.MirrorTargetCheck {
	allowedCSV, limited := rc.Metadata["auth_allowed_providers"]
	allowedProviders := splitCSV(allowedCSV)
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	checker := h.accessGroupChecker
	key := h.lookupRequestKey(rc)
	return func(provider, model string) bool {
		if limited && !slices.Contains(allowedProviders, provider) {
			return false
		}
		if checker.IsEnabled() && len(keyGroups) > 0 {
			if _, ok := checker.Check(model, keyGroups); !ok {
				return false
			}
		}
		return key == nil || key.CanAccessModel(model)
	}
}

// requestBillingMode is the billing mode rc's attempts were held to: its
// chain mode, or, for a request that recorded none, the mode it was billed
// in.
func requestBillingMode(rc *models.RequestContext) models.CredentialType {
	if mode := rc.Billing.ChainMode; mode != "" {
		return mode
	}
	return credentialType(rc)
}

// dispatchChatMirror handles post-response mirroring for a served non-stream
// chat completion: x-agentcc-config's mirror section when present (disabling,
// modulating global sample_rate, or sending per-request mirror targets under
// the same managed/billing/ACL/tenant guards), otherwise the global mirror.
func (h *Handlers) dispatchChatMirror(ctx, reqCtx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig) {
	reqCfg := models.RequestConfigFromContext(reqCtx)
	var mirrorCfg *models.RequestMirrorConfig
	if reqCfg != nil {
		mirrorCfg = reqCfg.Mirror
	}
	if mirrorCfg == nil {
		if m := h.mirror.Load(); m != nil {
			h.dispatchMirror(ctx, m, rc, orgCfg)
		}
		return
	}
	if mirrorCfg.Enabled != nil && !*mirrorCfg.Enabled {
		return
	}
	if len(mirrorCfg.Rules) > 0 {
		h.dispatchRequestMirror(ctx, rc, orgCfg, mirrorCfg)
		return
	}
	m := h.mirror.Load()
	if m == nil {
		return
	}
	if mirrorCfg.SampleRateSet {
		h.dispatchMirrorWithSampleRate(ctx, m, rc, orgCfg, mirrorCfg.SampleRate)
		return
	}
	h.dispatchMirror(ctx, m, rc, orgCfg)
}

// dispatchMirror copies rc's served non-stream chat request to the target of
// the mirror rule m picks for it, if any, unless mirrorRefusal or the org's
// rules (mirrorOrgRefusal) refuse that target. A refusal is logged without
// the request's content or credentials: at debug level for a customer's
// request, which a node that mirrors its own traffic refuses on every sampled
// request by design, and for an org's rule, else at info.
func (h *Handlers) dispatchMirror(ctx context.Context, m *routing.Mirror, rc *models.RequestContext, orgCfg *tenant.OrgConfig) {
	if rc.Request == nil {
		return
	}
	rule, ok := m.ShouldMirror(rc.Request.Model)
	if !ok {
		return
	}
	h.dispatchMirrorRule(ctx, m, rule, rc, orgCfg)
}

func (h *Handlers) dispatchMirrorWithSampleRate(ctx context.Context, m *routing.Mirror, rc *models.RequestContext, orgCfg *tenant.OrgConfig, rate float64) {
	if rc.Request == nil || rate <= 0 {
		return
	}
	rule, ok := m.MatchRule(rc.Request.Model)
	if !ok {
		return
	}
	if rate < 1.0 && rand.Float64() >= rate {
		return
	}
	h.dispatchMirrorRule(ctx, m, rule, rc, orgCfg)
}

func (h *Handlers) dispatchMirrorRule(ctx context.Context, m *routing.Mirror, rule *routing.MirrorRule, rc *models.RequestContext, orgCfg *tenant.OrgConfig) {
	if !h.mirrorTargetCheck(rc)(rule.TargetProvider, rule.TargetModel) {
		return
	}
	if reason := h.mirrorRefusal(ctx, rc, rule.TargetProvider); reason != "" {
		level := slog.LevelInfo
		if reason == mirrorRefusedCustomerKey || reason == mirrorRefusedConsoleRun {
			level = slog.LevelDebug
		}
		slog.Log(ctx, level, "traffic mirror refused",
			"reason", reason, "request_id", rc.RequestID,
			"target_provider", rule.TargetProvider, "target_model", rule.TargetModel,
			"source_model", rc.Model, "billing_mode", string(requestBillingMode(rc)))
		return
	}
	if orgCfg.RestrictsProviders() {
		model := rule.TargetModel
		if model == "" {
			model = rc.Request.Model
		}
		p, _ := h.registry.GetProvider(rule.TargetProvider)
		if h.mirrorOrgRefusal(rc, orgCfg, rule.TargetProvider, model, p) != nil {
			slog.DebugContext(ctx, "traffic mirror refused",
				"reason", mirrorRefusedOrgPolicy, "request_id", rc.RequestID,
				"target_provider", rule.TargetProvider, "target_model", model,
				"source_model", rc.Model)
			return
		}
	}

	reqCopy := cloneMirrorChatRequest(rc.Request)
	m.ExecuteRuleAsyncWithSecrets(rule, &reqCopy, rc.Provider, rc.Model, mirrorProductionInfo(m.Store, rc), rc.LogSecrets()...)
}

// dispatchRequestMirror executes per-request mirror rules from
// x-agentcc-config. It enforces every MIXED-HOP-GUARD-1 and OME-1057 boundary:
// never on a Console run, never to a managed provider, never across billing
// modes unless mixedBillingChains is enabled, customer keys resolve strictly
// from orgCfg.Providers (never operator credentials), and every target must
// pass provider ACL, hopPolicyRefusal and the org's rules (mirrorOrgRefusal).
// Concurrency is bounded by the shared h.mirrorSlots pool.
func (h *Handlers) dispatchRequestMirror(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, mirrorCfg *models.RequestMirrorConfig) {
	if rc.Request == nil {
		return
	}
	if rc.ModelCap.Capped {
		slog.DebugContext(ctx, "traffic mirror refused",
			"reason", mirrorRefusedConsoleRun, "request_id", rc.RequestID,
			"source_model", rc.Model)
		return
	}
	if !h.mixedBillingChains && requestBillingMode(rc) != models.CredentialBYOK {
		slog.InfoContext(ctx, "traffic mirror refused",
			"reason", mirrorRefusedCrossMode, "request_id", rc.RequestID,
			"source_model", rc.Model, "billing_mode", string(requestBillingMode(rc)))
		return
	}

	globalMirror := h.mirror.Load()
	limit := globalMirror.Limit()
	var store *routing.ShadowStore
	if globalMirror != nil {
		store = globalMirror.Store
	}
	prod := mirrorProductionInfo(store, rc)

	for i := range mirrorCfg.Rules {
		rule := mirrorCfg.Rules[i]
		if rule.SourceModel != "*" && rule.SourceModel != rc.Model && rule.SourceModel != rc.Request.Model {
			continue
		}
		if rule.SampleRate <= 0 {
			continue
		}
		if rule.SampleRate < 1.0 && rand.Float64() >= rule.SampleRate {
			continue
		}
		p, targetProvider, targetModel, judgeModel, refusal := h.resolveRequestMirrorTarget(ctx, rc, orgCfg, rule)
		if refusal != "" {
			level := slog.LevelInfo
			if refusal == mirrorRefusedCustomerKey || refusal == mirrorRefusedConsoleRun {
				level = slog.LevelDebug
			}
			slog.Log(ctx, level, "traffic mirror refused",
				"reason", refusal, "request_id", rc.RequestID,
				"target_provider", targetProvider, "target_model", targetModel,
				"source_model", rc.Model, "billing_mode", string(requestBillingMode(rc)))
			continue
		}
		if p == nil || targetProvider == "" {
			continue
		}
		if allowedCSV, ok := rc.Metadata["auth_allowed_providers"]; ok && !slices.Contains(splitCSV(allowedCSV), targetProvider) {
			slog.DebugContext(ctx, "traffic mirror refused",
				"reason", "provider_acl", "request_id", rc.RequestID,
				"target_provider", targetProvider, "target_model", targetModel,
				"source_model", rc.Model)
			continue
		}
		if err := h.hopPolicyRefusal(rc, targetProvider, judgeModel, targetModel); err != nil {
			slog.DebugContext(ctx, "traffic mirror refused",
				"reason", "hop_policy", "request_id", rc.RequestID,
				"target_provider", targetProvider, "target_model", targetModel,
				"source_model", rc.Model)
			continue
		}
		if h.mirrorOrgRefusal(rc, orgCfg, targetProvider, targetModel, p) != nil {
			slog.DebugContext(ctx, "traffic mirror refused",
				"reason", mirrorRefusedOrgPolicy, "request_id", rc.RequestID,
				"target_provider", targetProvider, "target_model", targetModel,
				"source_model", rc.Model)
			continue
		}

		resolved := p
		resolvedID := targetProvider
		m := routing.NewMirror(config.MirrorConfig{
			Enabled:       true,
			MaxConcurrent: limit,
			Rules: []config.MirrorRule{{
				SourceModel:    rule.SourceModel,
				TargetProvider: targetProvider,
				TargetModel:    targetModel,
				SampleRate:     1.0,
				ExperimentID:   rule.ExperimentID,
			}},
		}, func(providerID string) (routing.MirrorProvider, bool) {
			if providerID != resolvedID || (h.registry != nil && h.registry.IsManaged(providerID)) {
				return nil, false
			}
			return resolved, true
		})
		m.ShareSlots(h.mirrorSlots)
		m.Store = store
		execRule := &routing.MirrorRule{
			SourceModel:    rule.SourceModel,
			TargetProvider: targetProvider,
			TargetModel:    targetModel,
			SampleRate:     1.0,
			ExperimentID:   rule.ExperimentID,
		}
		reqCopy := cloneMirrorChatRequest(rc.Request)
		m.ExecuteRuleAsyncWithSecrets(execRule, &reqCopy, rc.Provider, rc.Model, prod, rc.LogSecrets()...)
	}
}

func (h *Handlers) resolveRequestMirrorTarget(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, rule models.RequestMirrorRule) (p providers.Provider, targetProvider, targetModel, judgeModel, refusal string) {
	if h.orgProvidersOnly(ctx, rc) {
		orgID := rc.Metadata["org_id"]
		if orgID == "" || orgCfg == nil || h.orgProviderCache == nil {
			return nil, rule.TargetProvider, rule.TargetModel, "", mirrorRefusedCustomerKey
		}
		if rule.TargetProvider != "" {
			if h.registry != nil && h.registry.IsManaged(rule.TargetProvider) {
				return nil, rule.TargetProvider, rule.TargetModel, "", mirrorRefusedManagedTarget
			}
			pcfg := orgCfg.Providers[rule.TargetProvider]
			if !orgProviderUsable(pcfg) {
				return nil, rule.TargetProvider, rule.TargetModel, "", mirrorRefusedCustomerKey
			}
			m := rule.TargetModel
			if m == "" {
				m = rc.Model
			}
			host, listed := orgProviderListing(pcfg, rule.TargetProvider, m)
			if len(pcfg.Models) > 0 && !listed {
				return nil, rule.TargetProvider, m, "", ""
			}
			prov, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, rule.TargetProvider, pcfg.APIKey, pcfg)
			if err != nil || prov == nil {
				return nil, rule.TargetProvider, m, "", ""
			}
			return prov, rule.TargetProvider, orgModelFor(prov, m, host), m, ""
		}
		prov, pid, upstream, _, err := h.orgRouteFor(orgID, orgCfg, rule.TargetModel)
		if err != nil || prov == nil || pid == "" {
			return nil, "", rule.TargetModel, "", mirrorRefusedCustomerKey
		}
		if h.registry != nil && h.registry.IsManaged(pid) {
			return nil, pid, upstream, "", mirrorRefusedManagedTarget
		}
		return prov, pid, upstream, rule.TargetModel, ""
	}

	if h.registry == nil {
		return nil, rule.TargetProvider, rule.TargetModel, "", ""
	}
	if rule.TargetProvider != "" {
		if h.registry.IsManaged(rule.TargetProvider) {
			return nil, rule.TargetProvider, rule.TargetModel, "", mirrorRefusedManagedTarget
		}
		prov, ok := h.registry.GetProvider(rule.TargetProvider)
		if !ok || prov == nil {
			return nil, rule.TargetProvider, rule.TargetModel, "", ""
		}
		m := rule.TargetModel
		if m == "" {
			m = rc.Model
		}
		if h.keyStore != nil && !h.registry.KnowsModel(rule.TargetProvider, m, h.catalogueKnows) {
			return nil, rule.TargetProvider, m, "", ""
		}
		upstream := stripMirrorProviderPrefix(prov, rule.TargetProvider, m)
		return prov, rule.TargetProvider, upstream, m, ""
	}
	res, err := h.resolveRegistryModel(rule.TargetModel)
	if err != nil || res == nil || res.Provider == nil {
		return nil, "", rule.TargetModel, "", ""
	}
	pid := res.Provider.ID()
	if h.registry.IsManaged(pid) {
		return nil, pid, rule.TargetModel, "", mirrorRefusedManagedTarget
	}
	upstream := rule.TargetModel
	if res.ModelOverride != "" {
		upstream = res.ModelOverride
	}
	upstream = stripMirrorProviderPrefix(res.Provider, pid, upstream)
	return res.Provider, pid, upstream, rule.TargetModel, ""
}

func stripMirrorProviderPrefix(p providers.Provider, providerID, model string) string {
	prefix := providerID + "/"
	if len(model) > len(prefix) && strings.EqualFold(model[:len(prefix)], prefix) {
		return orgModelFor(p, model, model[len(prefix):])
	}
	return model
}

func cloneMirrorChatRequest(req *models.ChatCompletionRequest) models.ChatCompletionRequest {
	reqCopy := *req
	if req.Messages != nil {
		reqCopy.Messages = slices.Clone(req.Messages)
	}
	if req.Extra != nil {
		reqCopy.Extra = maps.Clone(req.Extra)
	}
	return reqCopy
}

func mirrorProductionInfo(store *routing.ShadowStore, rc *models.RequestContext) *routing.ProductionInfo {
	if store == nil {
		return nil
	}
	prodTokens := 0
	prodResponse := ""
	if rc.Response != nil {
		if rc.Response.Usage != nil {
			prodTokens = rc.Response.Usage.TotalTokens
		}
		prodResponse = routing.ExtractResponseText(rc.Response)
	}
	return &routing.ProductionInfo{
		RequestID:  rc.RequestID,
		AuthKeyID:  rc.Metadata["auth_key_id"],
		OrgID:      rc.Metadata["org_id"],
		KeyOrgID:   rc.Metadata["key_org_id"],
		Model:      rc.Model,
		Response:   prodResponse,
		LatencyMs:  time.Since(rc.StartTime).Milliseconds(),
		Tokens:     prodTokens,
		StatusCode: 200,
	}
}

// mirrorLookup is the traffic mirror's provider lookup: registry's
// providers, never a managed one, whoever asks.
func mirrorLookup(registry *providers.Registry) routing.MirrorProviderLookup {
	return func(providerID string) (routing.MirrorProvider, bool) {
		if registry.IsManaged(providerID) {
			slog.Error("traffic mirror refused a managed target provider", "target_provider", providerID)
			return nil, false
		}
		return registry.GetProvider(providerID)
	}
}
