package server

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// admitProvider uses a traversal's registry snapshot and canonical configured ID.
// Adapter identity chooses credentials; it never becomes a scope key.
func (h *Handlers) admitProvider(ctx context.Context, registry *routing.CircuitBreakerRegistry, rc *models.RequestContext, id string, p providers.Provider) (*routing.ProbeLease, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	// Enforce the accepted identity at dispatch as well as during selection,
	// before acquiring a breaker lease or contacting either credential scope.
	if !providerAllowedByLock(rc, id) {
		return nil, routing.ProvidersUnavailableError("provider does not match the accepted provider lock")
	}
	var cb *routing.CircuitBreaker
	if registry.IsEnabled() {
		if global, ok := h.registry.GetProvider(id); ok && global == p {
			cb = registry.Get(id)
		} else if orgID := rc.Metadata["org_id"]; orgID != "" {
			cb = registry.GetScoped(orgID, id)
		}
	}
	lease, allowed := cb.Acquire()
	if !allowed {
		return nil, routing.CircuitOpenError()
	}
	return lease, nil
}

// Direct calls still check context, accepted identity, and provider rate limits
// without a breaker. Only configurations opting in acquire a lease or
// contribute direct breaker results. The returned ProviderHold is NOT attached
// yet; callers roll it back on upstream error or attach it to rc once the call
// succeeds, preventing retry self-deadlocks and stale holds on model fallback.
func (h *Handlers) admitDirectProvider(ctx context.Context, registry *routing.CircuitBreakerRegistry, rc *models.RequestContext, id string, p providers.Provider) (*ratelimitplugin.ProviderHold, *routing.ProbeLease, error) {
	orgOwned := h.isOrgOwnedProvider(rc, id, p)
	if !registry.GatesDirectCalls() {
		if !providerAllowedByLock(rc, id) {
			return nil, nil, routing.ProvidersUnavailableError("provider does not match the accepted provider lock")
		}
		hold, rlErr := h.admitProviderRateLimit(ctx, rc, id, orgOwned)
		if rlErr != nil {
			return nil, nil, rlErr
		}
		return hold, nil, nil
	}
	lease, err := h.admitProvider(ctx, registry, rc, id, p)
	if err != nil {
		return nil, nil, err
	}
	hold, rlErr := h.admitProviderRateLimit(ctx, rc, id, orgOwned)
	if rlErr != nil {
		lease.Abandon()
		return nil, nil, rlErr
	}
	return hold, lease, nil
}

func (h *Handlers) callProvider(ctx context.Context, registry *routing.CircuitBreakerRegistry, rc *models.RequestContext, p providers.Provider, call func() error) error {
	hold, lease, err := h.admitDirectProvider(ctx, registry, rc, rc.Provider, p)
	if err != nil {
		return err
	}
	defer lease.Abandon()
	err = call()
	if err != nil {
		hold.Rollback()
		// A shutdown keeps a failure that the provider had already answered.
		if errors.Is(ctx.Err(), context.Canceled) && !(isServerShutdown(ctx) && models.ProviderFailureAnswer(err)) {
			markCallEnd(rc, callEndAfter(err, ctx))
			err = context.Canceled
		}
		lease.Complete(ctx, err)
		return err
	}
	hold.Attach(rc)
	lease.Complete(ctx, nil)
	return nil
}

// isGatewayToolRequestError reports a 400 the gateway raised itself, before any
// upstream call, because it cannot carry the request's tool settings (see
// routing.IsGatewayToolRefusal: an error built by models.ErrToolRefusal, matched
// by its marker, never by code or message text). Another model would not make
// the request valid, and a provider that ignores the setting would answer 200 and
// hide the refusal. An upstream's own 400 is not marked and keeps its policy, and one
// that another provider would not make (routing.LacksTool) lets the request move on.
func isGatewayToolRequestError(err error) bool {
	return routing.IsGatewayToolRefusal(err) && !routing.LacksTool(err)
}

// isProviderPrefixedModel reports whether upstream is simply model with its
// matching "<provider>/" prefix stripped, rather than an alias to another model.
func isProviderPrefixedModel(model, providerID, upstream string) bool {
	prefix, bare, ok := strings.Cut(model, "/")
	return ok && strings.EqualFold(prefix, providerID) && bare == upstream
}

// admitTargetModel applies the key's model list and the pipeline's model
// admission checks (role and team permissions, per-model budgets) to a target
// model selected by routing, conditional routes or failover.
func (h *Handlers) admitTargetModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError {
	if model == "" {
		return nil
	}
	if !middleware.IsLicenseAuthorized(ctx) {
		if key, refusal := scheduledCurrentKey(ctx); refusal != nil {
			return refusal
		} else if key != nil {
			if !key.CanAccessModel(model) {
				return models.ErrForbidden("API key does not have access to model: " + model)
			}
		} else if key := h.lookupRequestKey(rc); key != nil && !key.CanAccessModel(model) {
			return models.ErrForbidden("API key does not have access to model: " + model)
		}
	}
	return h.engine.AdmitModel(ctx, rc, model)
}

// fallbackModelAllowed applies to a fallback model the model checks the
// requested model passed: the key's model list and access groups, and the
// pipeline's model checks (role and team permissions, budgets). It is called
// after the pre-plugins have run, whose results those checks read.
func (h *Handlers) fallbackModelAllowed(ctx context.Context, rc *models.RequestContext, model string) bool {
	if err := h.keyModelAllowed(rc, model); err != nil {
		slog.Warn("fallback model refused",
			"error", rc.RedactForLog(err.Error()),
			"request_id", rc.RequestID,
		)
		return false
	}
	if err := h.engine.AdmitModel(ctx, rc, model); err != nil {
		slog.Warn("fallback model refused",
			"error", rc.RedactForLog(err.Message),
			"request_id", rc.RequestID,
		)
		return false
	}
	return true
}

// fallbackProviderAllowed applies to the provider a fallback model resolved to
// the provider checks a request is held to: the key's own provider list and
// the pipeline's provider checks (role permissions). It is called after the
// pre-plugins have run, whose results those checks read.
func (h *Handlers) fallbackProviderAllowed(ctx context.Context, rc *models.RequestContext, id string) bool {
	if !h.keyProviderAllowed(rc, id) {
		slog.Warn("fallback provider refused",
			"provider", id,
			"reason", "api key does not allow provider",
			"request_id", rc.RequestID,
		)
		return false
	}
	if err := h.engine.AdmitProvider(ctx, rc, id); err != nil {
		slog.Warn("fallback provider refused",
			"provider", id,
			"error", rc.RedactForLog(err.Message),
			"request_id", rc.RequestID,
		)
		return false
	}
	return true
}

// keyProviderAllowed applies the key's own provider list to a provider. It
// reads the key store, so it also holds before the auth plugin has run.
func (h *Handlers) keyProviderAllowed(rc *models.RequestContext, id string) bool {
	key := h.lookupRequestKey(rc)
	return key == nil || key.CanAccessProvider(id)
}

// requestedKeyProviderAllowed is keyProviderAllowed for a provider serving the
// requested model itself, whether resolved or chosen by failover. Internal
// keys with an explicit provider list are held to it; unrestricted internal
// keys pass because CanAccessProvider allows all providers when the list is empty.
func (h *Handlers) requestedKeyProviderAllowed(rc *models.RequestContext, id string) bool {
	return h.keyProviderAllowed(rc, id)
}

// fallbackCandidates lists the fallback models after the one chosen while the
// provider was resolved that the key's model limits allow, for Engine.Process
// to put in its place if a plugin refuses it.
func (h *Handlers) fallbackCandidates(rc *models.RequestContext) []string {
	if rc.FallbackModel == "" {
		return nil
	}
	route := rc.FallbackRoute()
	if !route.Routed() {
		route = h.provisionalFallbackRoute(rc, rc.Model)
	}
	chain := h.effectiveFallbackPlan(rc, route)
	at := slices.Index(chain, rc.FallbackModel)
	if at < 0 {
		return nil
	}
	var candidates []string
	for _, model := range chain[at+1:] {
		if h.keyModelAllowed(rc, model) == nil {
			candidates = append(candidates, model)
		}
	}
	return candidates
}

// resolvedFallbackRefused reports whether the pipeline refused the fallback
// model the provider was resolved for, bound, or that provider, and put
// another candidate in its place. The provider bound for it must then not be
// called directly, even when a later candidate names the bound model again.
func resolvedFallbackRefused(rc *models.RequestContext, bound string) bool {
	return bound != "" && rc.FallbackUnbound
}

// refusedFallbackError is the error a request whose resolved fallback was
// refused starts the fallback walk with, and fails with if no other fallback
// serves it: the requested model's own resolution error.
func refusedFallbackError(rc *models.RequestContext) error {
	if rc.FallbackRefusal != nil {
		return rc.FallbackRefusal
	}
	return models.ErrProvidersUnavailable(fmt.Sprintf("all providers for model %q are unavailable", rc.Model))
}

// callModelFallbacks skips only locally refused candidates, including fallback
// models the request may not use. The caller explicitly supplies the entry
// point's ordinary-error policy, independently of admission. A fallback
// model's own tool refusal ends the chain: the next model would not make the
// request valid, and one that ignored the setting would answer 200.
//
// A scheduled job's key, read again as it is now, is checked against every
// candidate before it is dispatched: one whose provider, or whose model (both
// the logical name and the name to be sent), the key does not grant is skipped.
// Skipping a candidate is not a refusal of the job: when no granted candidate
// serves it, the primary's own error is returned, so a transient primary
// failure stays retryable. Only a primary the key does not grant is refused,
// and that arrives here already as a dispatch rejection; a key that is gone,
// changed or inactive by the time a candidate is checked refuses the job too.
func (h *Handlers) callModelFallbacks(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, originalModel string, firstErr error, ordinaryEligible bool, call func(providers.Provider) error) error {
	if rejected := routing.DispatchRejection(firstErr); rejected != nil {
		return rejected
	}
	if ctx.Err() != nil || (!routing.IsAdmissionRefusal(firstErr) && !ordinaryEligible) {
		return firstErr
	}
	route := rc.FallbackRoute()
	if !route.Routed() {
		route = h.provisionalFallbackRoute(rc, rc.Model)
	}
	chain := h.effectiveFallbackPlan(rc, route)
	if len(chain) == 0 {
		return firstErr
	}
	if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
		return refusal
	}
	originalProvider := rc.Provider
	originalMatch := rc.Metadata["org_provider_model_match"]
	originalOverride := rc.Flags.UpstreamOverride
	originalGroupModel := rc.Flags.FallbackAccessGroupModel
	originalFallback := rc.FallbackModel
	for _, model := range chain {
		if !h.fallbackModelAllowed(ctx, rc, model) {
			continue
		}
		excluded := make(map[string]bool)
		// A provider the pipeline refused in this request is not called
		// for any fallback model.
		if rc.RefusedFallbackProvider != "" {
			excluded[rc.RefusedFallbackProvider] = true
		}
		for ctx.Err() == nil {
			p, id, resolvedModel, ok := h.resolveFallbackProviderExcluding(ctx, rc.Metadata["org_id"], orgCfg, rc, model, excluded)
			if !ok || ctx.Err() != nil {
				break
			}
			// Check the candidate against the key as it is now, before anything
			// is put on the request or sent; an ungranted one is skipped and the
			// next provider or model tried. A key that is gone, changed or
			// inactive ends the run with nothing sent.
			refusal, stop := h.scheduledCandidateRefusal(ctx, rc, model, resolvedModel, id)
			if stop {
				return refusal // as a dispatch rejection of the primary is returned above
			}
			if refusal != nil {
				excluded[id] = true
				continue
			}
			// A provider the request may not use is skipped like an open
			// circuit, so another provider for the same model can serve it.
			if !h.fallbackProviderAllowed(ctx, rc, id) {
				excluded[id] = true
				continue
			}
			// A fallback target that overrides the candidate to another model
			// must pass the same model permissions before it is dispatched.
			if resolvedModel != model && !isProviderPrefixedModel(model, id, resolvedModel) && !h.fallbackModelAllowed(ctx, rc, resolvedModel) {
				excluded[id] = true
				continue
			}
			rc.Provider, rc.Request.Model = id, resolvedModel
			// The upstream name serves the candidate's own logical model, which
			// the key was just checked against.
			rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: model, Upstream: resolvedModel}
			rc.Flags.FallbackAccessGroupModel = model
			err := call(p)
			if err == nil {
				rc.Flags.FallbackUsed = true
				// Spend is charged to the model that served the request.
				rc.FallbackModel = model
				rc.Metadata["original_model"] = originalModel
				rc.Metadata["fallback_model"] = resolvedModel
				return nil
			}
			if rejected := routing.DispatchRejection(err); rejected != nil {
				return rejected
			}
			if isGatewayToolRequestError(err) {
				return err
			}
			if !routing.IsCircuitOpen(err) {
				break
			}
			excluded[id] = true
		}
	}
	rc.Request.Model, rc.Provider = originalModel, originalProvider
	rc.Metadata["org_provider_model_match"] = originalMatch
	rc.Flags.UpstreamOverride = originalOverride
	rc.Flags.FallbackAccessGroupModel = originalGroupModel
	rc.FallbackModel = originalFallback
	return firstErr
}
