package server

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgTargetOverride resolves org credentials lazily. An unhealthy operator target
// is eligible only when we can dispatch that *same* independent adapter. Cache
// failed resolutions too so a retry cannot change the credential decision.
type orgTargetOverride func(string) providers.Provider

func (h *Handlers) targetOverrides(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig) orgTargetOverride {
	if rc.Metadata["key_type"] == "internal" || orgID == "" || orgCfg == nil || len(orgCfg.Providers) == 0 || h.orgProviderCache == nil {
		return nil
	}
	cache := make(map[string]providers.Provider)
	return func(id string) providers.Provider {
		if ctx.Err() != nil || !providerAllowedByLock(rc, id) {
			return nil
		}
		if p, ok := cache[id]; ok {
			return p
		}
		p := h.applyOrgProviderOverride(orgID, orgCfg, id, nil)
		cache[id] = p
		return p
	}
}

func (o orgTargetOverride) apply(id string, base providers.Provider) providers.Provider {
	if o != nil {
		if p := o(id); p != nil {
			return p
		}
	}
	return base
}

func (o orgTargetOverride) healthException() func(string) bool {
	if o == nil {
		return nil
	}
	return func(id string) bool { return o(id) != nil }
}

// executeProviderFailover resolves each canonical target once. Admission and
// sequential retries use that adapter and the traversal's registry snapshot.
// A stream receiver takes ownership only after successful startup.
func (h *Handlers) executeProviderFailover(ctx context.Context, rc *models.RequestContext, fo *routing.Failover, orgCfg *tenant.OrgConfig, call func(ctx context.Context, providerID string, p providers.Provider, modelOverride string) error, stream ...**routing.ProbeLease) (*routing.FailoverResult, error) {
	resolved := make(map[string]providers.Provider)
	registry := fo.CircuitBreakers()
	overrides := h.targetOverrides(ctx, rc, rc.Metadata["org_id"], orgCfg)
	// Honor sticky prompt_cache_key affinity on the primary attempt so
	// repeated turns hit the warm prompt-cache backend while still failing
	// over automatically if that provider fails or its circuit opens.
	if preferred := h.stickyPromptCacheProvider(rc, rc.Model); preferred != "" {
		ctx = routing.WithPreferredProvider(ctx, preferred)
	}
	scoped := fo.WithIndependentHealth(overrides.healthException()).WithTargetAdmission(func(callCtx context.Context, id, modelOverride string) (*routing.ProbeLease, error) {
		if err := callCtx.Err(); err != nil {
			return nil, err
		}
		if !providerAllowedByLock(rc, id) {
			return nil, routing.ExcludeTarget(routing.ProvidersUnavailableError("provider does not match the accepted provider lock"))
		}
		if err := scheduledTargetAdmission(callCtx, rc.Model, id, modelOverride); err != nil {
			return nil, err
		}
		// A target the key's provider list or the role's provider
		// permissions do not cover is skipped the same way, without naming it.
		if !h.requestedKeyProviderAllowed(rc, id) {
			slog.Warn("failover target provider refused",
				"provider", id,
				"reason", "api key does not allow provider",
				"request_id", rc.RequestID,
			)
			return nil, routing.ExcludeTarget(routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model)))
		}
		if providerErr := h.engine.AdmitProvider(callCtx, rc, id); providerErr != nil {
			slog.Warn("failover target provider refused",
				"provider", id,
				"error", rc.RedactForLog(providerErr.Message),
				"request_id", rc.RequestID,
			)
			return nil, routing.ExcludeTarget(routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model)))
		}
		base, ok := h.registry.GetProvider(id)
		if !ok {
			return nil, models.ErrUpstreamProvider(http.StatusBadGateway, fmt.Sprintf("provider %q not found", id))
		}
		p := overrides.apply(id, base)
		if h.orgProvidersOnly(callCtx, rc) && p == base && (rc.Metadata["provider_locked"] != "true" || h.configuredProvidersBarred(callCtx, rc)) {
			return nil, routing.ExcludeTarget(h.unavailableModelError(rc, orgCfg, rc.Model))
		}
		// A failover target that overrides the requested model must pass the
		// key's and pipeline's model permissions, failing with the direct
		// denial when not permitted.
		if modelOverride != "" && modelOverride != rc.Model {
			if err := h.admitTargetModel(callCtx, rc, modelOverride); err != nil {
				slog.Warn("failover target model refused",
					"provider", id,
					"error", rc.RedactForLog(err.Message),
					"request_id", rc.RequestID,
				)
				return nil, routing.RejectDispatch(err)
			}
		}
		resolved[id] = p
		return h.admitProvider(callCtx, registry, rc, id, p)
	})
	invoke := func(callCtx context.Context, id, model string) error {
		return call(callCtx, id, resolved[id], model)
	}
	var res *routing.FailoverResult
	var err error
	if len(stream) > 0 {
		var lease *routing.ProbeLease
		res, lease, err = scoped.ExecuteStream(ctx, rc.Model, invoke)
		if err == nil {
			*stream[0] = lease
		}
	} else {
		res, err = scoped.Execute(ctx, rc.Model, invoke)
	}
	if err == nil && res != nil && res.ProviderID != "" {
		h.pinPromptCacheProvider(rc, rc.Model, res.ProviderID)
	}
	return res, err
}
