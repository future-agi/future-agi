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

// callModelFallbacks skips only locally refused candidates. The caller explicitly
// supplies the entry point's ordinary-error policy, independently of admission.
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
	originalProvider := rc.Provider
	originalMatch := rc.Metadata["org_provider_model_match"]
	originalOverride := rc.Flags.UpstreamOverride
	for _, model := range h.modelFallbackChain(rc) {
		excluded := make(map[string]bool)
		for ctx.Err() == nil {
			p, id, resolvedModel, ok := h.resolveFallbackProviderExcluding(ctx, rc.Metadata["org_id"], orgCfg, rc, model, excluded)
			if !ok || ctx.Err() != nil {
				break
			}
			// Check the candidate against the key as it is now, before anything
			// is put on the request or sent; an ungranted one is skipped and the
			// next provider or model tried. A key that is gone, changed or
			// inactive ends the run with nothing sent.
			refusal, stop := scheduledCandidateRefusal(ctx, model, resolvedModel, id)
			if stop {
				return refusal // as a dispatch rejection of the primary is returned above
			}
			if refusal != nil {
				excluded[id] = true
				continue
			}
			rc.Provider, rc.Request.Model = id, resolvedModel
			// The upstream name serves the candidate's own logical model, which
			// the key was just checked against.
			rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: model, Upstream: resolvedModel}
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
			if !routing.IsCircuitOpen(err) {
				break
			}
			excluded[id] = true
		}
	}
	rc.Request.Model, rc.Provider = originalModel, originalProvider
	rc.Metadata["org_provider_model_match"] = originalMatch
	rc.Flags.UpstreamOverride = originalOverride
	return firstErr
}
