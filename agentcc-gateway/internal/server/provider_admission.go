package server

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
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

// Direct calls still check context and accepted identity without a breaker. Only
// configurations opting in acquire a lease or contribute direct breaker results.
func (h *Handlers) admitDirectProvider(ctx context.Context, registry *routing.CircuitBreakerRegistry, rc *models.RequestContext, id string, p providers.Provider) (*routing.ProbeLease, error) {
	if !registry.GatesDirectCalls() {
		registry = nil
	}
	return h.admitProvider(ctx, registry, rc, id, p)
}

func (h *Handlers) callProvider(ctx context.Context, registry *routing.CircuitBreakerRegistry, rc *models.RequestContext, p providers.Provider, call func() error) error {
	lease, err := h.admitDirectProvider(ctx, registry, rc, rc.Provider, p)
	if err != nil {
		return err
	}
	defer lease.Abandon()
	err = call()
	lease.Complete(ctx, err)
	return err
}

func (h *Handlers) modelFallbackChain(rc *models.RequestContext) []string {
	if len(rc.OrgModelFallbacks) > 0 {
		return rc.OrgModelFallbacks[rc.Model]
	}
	if mf := h.modelFallbacks.Load(); mf != nil {
		return mf.GetChain(rc.Model)
	}
	return nil
}

// isGatewayToolRequestError reports a 400 the gateway raised itself, before any
// upstream call, because it cannot carry the request's tool settings (see
// routing.IsGatewayToolRefusal: an error built by models.ErrToolRefusal, matched
// by its marker, never by code or message text). Another model would not make
// the request valid, and a provider that ignores the setting would answer 200 and
// hide the refusal. An upstream's own 400 is not marked and keeps its policy.
func isGatewayToolRequestError(err error) bool {
	return routing.IsGatewayToolRefusal(err)
}

// callModelFallbacks skips only locally refused candidates. The caller explicitly
// supplies the entry point's ordinary-error policy, independently of admission.
// A fallback model's own tool refusal ends the chain: the next model would not
// make the request valid, and one that ignored the setting would answer 200.
func (h *Handlers) callModelFallbacks(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, originalModel string, firstErr error, ordinaryEligible bool, call func(providers.Provider) error) error {
	if rejected := routing.DispatchRejection(firstErr); rejected != nil {
		return rejected
	}
	if ctx.Err() != nil || (!routing.IsAdmissionRefusal(firstErr) && !ordinaryEligible) {
		return firstErr
	}
	originalProvider := rc.Provider
	originalMatch := rc.Metadata["org_provider_model_match"]
	for _, model := range h.modelFallbackChain(rc) {
		excluded := make(map[string]bool)
		for ctx.Err() == nil {
			p, id, resolvedModel, ok := h.resolveFallbackProviderExcluding(ctx, rc.Metadata["org_id"], orgCfg, rc, model, excluded)
			if !ok || ctx.Err() != nil {
				break
			}
			rc.Provider, rc.Request.Model = id, resolvedModel
			err := call(p)
			if err == nil {
				rc.Flags.FallbackUsed = true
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
	return firstErr
}
