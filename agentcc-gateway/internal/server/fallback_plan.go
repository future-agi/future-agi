package server

import (
	"context"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A request's model fallback plan is the ordered list of models it moves to
// when its routed model fails. This file is the only one in the package that
// touches a plan source; TestCAT2FallbackPlanSourceGuard enforces that, so
// admission and dispatch cannot disagree about which chain a request has.
//
// Every plan is resolved for the request's fallback route
// (models.FallbackRoute): the name the request is routed under, the model its
// first attempt is routed with, and its models[] less those two. Routing fixes
// the route once (fixFallbackRoute), when it has chosen the first attempt and
// just before admission judges it: in resolveRoute for chat, and in
// AnthropicMessages before each of its admissions. That is the request's
// entry into the plan: alias resolution, auto's choice and complexity routing
// have renamed it by then, and provider resolution has chosen the model its
// first attempt is sent. Each dispatch entry also fixes it first, before any
// attempt, which changes nothing for a routed request. Admission
// (mixedCataloguePlan) and every dispatch path pass that fixed route
// (rc.FallbackRoute()); the resolver reads no live request identity. A
// provider failover, or a fallback hop, rewrites rc.Request.Model before a
// dispatch path resolves its plan, and a plan read from it was rebuilt around
// the failover target's model and put the first hop back into it.
//
// Two resolutions run without a fixed route. Auto pool admission judges its
// candidates before auto has chosen one: the zero route, on which only the
// request's own models[], as it sent them, is judged. Resolution-time
// fallback (resolveProviderFor) walks a plan while provider resolution is
// still choosing the first attempt: a provisional route
// (provisionalFallbackRoute) for the model it could not resolve.
//
// The plan has exactly one source, the first that applies:
//  1. the request's own models[], less the route's two identities. It
//     replaces every configured chain, even when nothing is left of it;
//  2. none, while the requested name is an auto alias (a provider lock skips
//     auto's choice): an alias never identifies a dispatched hop. Auto
//     installs the chosen model's plan (installAutoFallbackPlan) before that
//     model is judged;
//  3. the org's chains, with any plan auto installed, when there are any;
//  4. the node's config.yaml routing.model_fallbacks.
//
// Within sources 3 and 4 the requested name wins by presence: an explicit
// empty entry means no chain. Only a missing requested entry inherits the
// chain of the route's inherited name (fallbackChainModel), and only when
// that is missing too, the chain of the model without its provider: a chain
// saved for "gpt-4o" also covers "openai/gpt-4o" (modelWithoutProvider), less
// the request's own name when it lists that. The provider in a chain's name
// counts in any letter case, as it does in a request's: "OpenAI/gpt-4o" is the
// chain of "openai/gpt-4o".
func (h *Handlers) effectiveFallbackPlan(rc *models.RequestContext, route models.FallbackRoute) []string {
	plan, _ := h.fallbackPlan(rc, route)
	return plan
}

// onlyPlainFallbackPlan reports whether route's plan is only the chain of the
// model without its provider, or with it in another letter case. Such a chain
// serves a request that failed. It is no reason to change or refuse one that its
// provider answers.
func (h *Handlers) onlyPlainFallbackPlan(rc *models.RequestContext, route models.FallbackRoute) bool {
	plan, onlyPlain := h.fallbackPlan(rc, route)
	return len(plan) > 0 && onlyPlain
}

// fallbackPlan is effectiveFallbackPlan, and whether it is saved under neither the
// requested nor the inherited name as they are written (onlyPlainFallbackPlan).
func (h *Handlers) fallbackPlan(rc *models.RequestContext, route models.FallbackRoute) (plan []string, onlyPlain bool) {
	// A delegated Console run calls only the models its grant names: no
	// source gives it a plan, so no hop can carry it to another model
	// (console_run_cap.go). Read inline: the resolver passes rc to nothing
	// outside this file.
	if rc.ModelCap.Capped {
		return nil, false
	}
	if !route.Routed() {
		return declaredPlanAsSent(rc), false
	}
	if route.Declares() {
		return route.Declared(), false
	}
	requested := route.Requested()
	if routing.IsAutoModel(requested) {
		return nil, false
	}
	// lookup finds the chain of a name as it is written, else with its provider
	// in another letter case, else that of the plain name. withProvider says that
	// a name has a provider: the first part of a model's own name is none.
	lookup := func(exact, ofProvider func(name string) ([]string, bool)) ([]string, bool) {
		names := [2]string{requested, route.Inherit()}
		for _, name := range names {
			if plan, present := exact(name); present && name != "" {
				return plan, false
			}
		}
		if route.Plain() == "" {
			return nil, false
		}
		plan, present := []string(nil), false
		for _, name := range names {
			if withProvider := strings.HasSuffix(name, "/"+route.Plain()); !present && withProvider {
				plan, present = ofProvider(name)
			}
		}
		if !present {
			plan, _ = exact(route.Plain())
		}
		return slices.DeleteFunc(slices.Clone(plan), func(m string) bool { return m == requested }), true
	}
	if chains := rc.OrgModelFallbacks; len(chains) > 0 {
		return lookup(
			func(name string) ([]string, bool) { plan, present := chains[name]; return plan, present },
			func(name string) ([]string, bool) { return routing.ChainOfProvider(chains, name) })
	}
	node := h.modelFallbacks.Load()
	return lookup(node.LookupChain, node.LookupChainOfProvider)
}

// applyConfigFallback applies the fallback section of x-agentcc-config to rc
// before routing suppresses disabled request fallbacks or fixes the fallback
// route. An explicit body models[] list wins over fallback.targets/models,
// while policy controls (enabled, on_status_codes, on_timeout) still apply.
func applyConfigFallback(ctx context.Context, rc *models.RequestContext) {
	reqCfg := models.RequestConfigFromContext(ctx)
	if reqCfg == nil || reqCfg.Fallback == nil {
		return
	}
	fb := reqCfg.Fallback
	if fb.Enabled != nil && !*fb.Enabled {
		rc.Routing.Models = nil
		rc.Routing.FallbackPolicy = &models.RequestFallbackPolicy{Disabled: true}
		return
	}
	if fb.StatusCodesSet || fb.OnTimeout != nil {
		rc.Routing.FallbackPolicy = &models.RequestFallbackPolicy{
			OnStatusCodes:  slices.Clone(fb.OnStatusCodes),
			StatusCodesSet: fb.StatusCodesSet,
			OnTimeout:      fb.OnTimeout,
		}
	}
	if len(rc.Routing.Models) > 0 || !fb.TargetsSet || len(fb.Targets) == 0 {
		return
	}
	baseModel := rc.Model
	if baseModel == "" && rc.Request != nil {
		baseModel = rc.Request.Model
	}
	targets := make([]string, 0, len(fb.Targets))
	for _, t := range fb.Targets {
		if s := formatConfigFallbackTarget(t, baseModel); s != "" {
			targets = append(targets, s)
		}
	}
	if len(targets) > 0 {
		rc.Routing.Models = targets
	}
}

func formatConfigFallbackTarget(t models.RequestFallbackTarget, baseModel string) string {
	if t.Provider == "" {
		return t.Model
	}
	m := t.Model
	if m == "" {
		m = baseModel
	}
	if m == "" {
		return ""
	}
	if len(m) > len(t.Provider) && m[len(t.Provider)] == '/' && strings.EqualFold(m[:len(t.Provider)], t.Provider) {
		return m
	}
	return t.Provider + "/" + m
}

// suppressDisabledRequestFallbacks applies the effective org switch before
// routing fixes the request identity. A disabled caller chain cannot replace
// configured plans or widen their failure statuses. A delegated Console run
// has no caller chain either: it calls only the models its grant names.
func suppressDisabledRequestFallbacks(rc *models.RequestContext, orgCfg *tenant.OrgConfig) {
	if !requestFallbacksEnabled(orgCfg) || rc.ModelCap.Capped {
		rc.Routing.Models = nil
		if rc.Routing.FallbackPolicy != nil && !rc.Routing.FallbackPolicy.Disabled {
			rc.Routing.FallbackPolicy = nil
		}
	}
}

// declaredPlanAsSent is the request's models[] as it sent them, nil when it
// sent none: the plan judged before routing has chosen a first attempt.
func declaredPlanAsSent(rc *models.RequestContext) []string {
	if rc.Routing.FallbackPolicy != nil && rc.Routing.FallbackPolicy.Disabled {
		return nil
	}
	return slices.Clone(rc.Routing.Models)
}

// fixFallbackRoute fixes rc's fallback route from the route routing chose:
// rc.Model, the name the request is routed under, and rc.Request.Model (rc.Model
// without a request), the model its first attempt is routed with. Routing
// calls it once that attempt is chosen and just before admission judges it;
// each dispatch entry (runNonStream, openRoutedStream) calls it first, before
// any attempt, which changes nothing for a routed request. A route is fixed
// once and never replaced (RequestContext.FixFallbackRoute).
func (h *Handlers) fixFallbackRoute(rc *models.RequestContext) {
	if rc.FallbackRoute().Routed() {
		return
	}
	hop := rc.Model
	if rc.Request != nil {
		hop = rc.Request.Model
	}
	rc.FixFallbackRoute(h.fallbackRouteFor(rc, rc.Model, hop))
}

// provisionalFallbackRoute is the route resolveProviderFor walks a plan on
// when no provider resolves model, the model the request's first attempt was
// to be routed with, while routing is still choosing it. rc.Model is final by
// then (resolveRoute renames it before provider resolution).
//
// A model with its routing suffix ("openai/gpt-4o:nitro") is not covered by the
// chain of the plain name here: resolution asks for it without the suffix next
// (resolveProviderOrgFirst), and the provider it names may serve that.
func (h *Handlers) provisionalFallbackRoute(rc *models.RequestContext, model string) models.FallbackRoute {
	route := h.fallbackRouteFor(rc, rc.Model, model)
	if _, _, suffixed := stripModelVariantSuffix(model); suffixed {
		return route.WithoutPlain()
	}
	return route
}

// fallbackRouteFor is the route of a request routed under requested whose
// first attempt is routed with hop: its models[] less those two, and the names
// its configured chains are inherited under.
func (h *Handlers) fallbackRouteFor(rc *models.RequestContext, requested, hop string) models.FallbackRoute {
	inherit := fallbackChainModel(rc, hop)
	plain := h.fallbackPlainModel(rc, requested, inherit)
	if rc.Routing.FallbackPolicy != nil && rc.Routing.FallbackPolicy.Disabled {
		return models.NewFallbackRoute(requested, hop, inherit, plain, true, nil)
	}
	declares := len(rc.Routing.Models) > 0
	var declared []string
	if declares {
		declared = make([]string, 0, len(rc.Routing.Models))
		for _, m := range rc.Routing.Models {
			if m != requested && m != hop {
				declared = append(declared, m)
			}
		}
	}
	return models.NewFallbackRoute(requested, hop, inherit, plain, declares, declared)
}

// declaresFallbackPlan reports whether the request sent its own models[].
func declaresFallbackPlan(rc *models.RequestContext) bool {
	return len(rc.Routing.Models) > 0
}

// hasOuterFallbackPlan reports whether rc has any configured or caller-declared
// model fallback plan, using rc.FallbackRoute() once routing has fixed it and
// otherwise checking the pre-route model identity.
func (h *Handlers) hasOuterFallbackPlan(rc *models.RequestContext) bool {
	route := rc.FallbackRoute()
	if !route.Routed() {
		route = h.fallbackRouteFor(rc, rc.Model, rc.Model)
	}
	return len(h.effectiveFallbackPlan(rc, route)) > 0 || len(rc.CallerFallbacks) > 0
}

// fallbackChainModel is the model a chat request's model fallback chain is
// looked up under, given routed, the model its first attempt was sent. An org
// provider match sends the org's registered id rather than the model the
// request was routed with (resolveProviderOrgFirst), and the chain is keyed
// by the latter.
func fallbackChainModel(rc *models.RequestContext, routed string) string {
	if m := rc.Metadata["org_provider_model_match"]; m != "" {
		return m
	}
	return routed
}

// fallbackPlainModel is the first of names that names a provider, without it and
// without a routing suffix: "gpt-4o" for "openai/gpt-4o" and for
// "openai/gpt-4o:nitro", and "" when none does.
func (h *Handlers) fallbackPlainModel(rc *models.RequestContext, names ...string) string {
	for _, name := range names {
		if !strings.Contains(name, "/") {
			continue
		}
		var orgCfg *tenant.OrgConfig
		if h.tenantStore != nil {
			orgCfg = h.tenantStore.Get(rc.Metadata["org_id"])
		}
		base, _, _ := stripModelVariantSuffix(name)
		if plain := h.modelWithoutProvider(orgCfg, base); plain != "" {
			return plain
		}
	}
	return ""
}

// installOrgFallbackPlans makes the org's chains the request's org source
// (call-order step 4). An org that turned its chains off (fallback_enabled
// false) keeps them stored but never tried (FallbackOn).
func installOrgFallbackPlans(rc *models.RequestContext, r *tenant.RoutingConfig) {
	if len(r.ModelFallbacks) > 0 && r.FallbackOn() {
		rc.Metadata["org_has_fallbacks"] = "true"
		rc.OrgModelFallbacks = r.ModelFallbacks
	}
}

// installAutoFallbackPlan makes plan the chain of model, the model auto
// chose, over any org chain under that name. The org's chains map is shared
// with other requests, so it is copied. An empty plan stays installed: an
// inherited org or node chain must not restore a runner-up auto removed.
func installAutoFallbackPlan(rc *models.RequestContext, model string, plan []string) {
	chains := make(map[string][]string, len(rc.OrgModelFallbacks)+1)
	for k, v := range rc.OrgModelFallbacks {
		chains[k] = v
	}
	chains[model] = plan
	rc.OrgModelFallbacks = chains
}

// nodeFallbackPlans is the node's config.yaml chains, nil when it has none.
func nodeFallbackPlans(r *config.RoutingConfig) *routing.ModelFallbacks {
	if len(r.ModelFallbacks) == 0 {
		return nil
	}
	return routing.NewModelFallbacks(r.ModelFallbacks)
}

// nodeFallbackCount is how many models the node's config.yaml gives a chain.
func nodeFallbackCount(r *config.RoutingConfig) int {
	return len(r.ModelFallbacks)
}

// setNodeFallbackPlans swaps in the node's chains (nil for none).
func (h *Handlers) setNodeFallbackPlans(mf *routing.ModelFallbacks) {
	h.modelFallbacks.Store(mf)
}

// hasConfiguredModelFallbacks reports whether rc or its effective routing
// config declares any model fallback chain for rc.Model before routing fixes
// the fallback route.
func (h *Handlers) hasConfiguredModelFallbacks(rc *models.RequestContext, orgCfg *tenant.OrgConfig) bool {
	if rc == nil {
		return false
	}
	if len(rc.CallerFallbacks) > 0 {
		return true
	}
	if orgCfg != nil && orgCfg.Routing != nil && orgCfg.Routing.FallbackEnabled && len(orgCfg.Routing.ModelFallbacks[rc.Model]) > 0 {
		return true
	}
	if mf := h.modelFallbacks.Load(); mf != nil && mf.HasFallbacks(rc.Model) {
		return true
	}
	return false
}
