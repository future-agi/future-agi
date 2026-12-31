package server

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func (h *Handlers) admitProviderRateLimit(ctx context.Context, rc *models.RequestContext, providerID string, orgOwned bool) (*ratelimitplugin.ProviderHold, *models.APIError) {
	if h == nil || h.rateLimiter == nil {
		return nil, nil
	}
	return h.rateLimiter.AdmitProviderCapacity(ctx, rc, providerID, orgOwned)
}

// isOrgOwnedProvider reports whether adapter p is a customer BYOK / pooled
// provider rather than the gateway operator's global provider instance for
// providerID, so BYOK traffic never consumes or hits operator provider limits.
// When p is non-nil, ownership is decided strictly by comparing p against the
// operator registry instance so a failed pooled primary's stale account_pool_id
// metadata never bypasses operator limits on a managed model fallback.
func (h *Handlers) isOrgOwnedProvider(rc *models.RequestContext, providerID string, p any) bool {
	if h != nil && h.registry != nil && providerID != "" && p != nil {
		global, ok := h.registry.GetProvider(providerID)
		return !ok || any(global) != p
	}
	if rc != nil && rc.Metadata != nil {
		if rc.Metadata["account_pool_id"] != "" || rc.Metadata["org_provider"] == "true" {
			return true
		}
	}
	return false
}

func (h *Handlers) recordProviderRateLimitFallback(providerID string, err error, orgOwned bool) {
	if h == nil || h.rateLimiter == nil || providerID == "" {
		return
	}
	h.rateLimiter.RecordProviderFallback(providerID, ratelimitplugin.RefusalDimension(err), orgOwned)
}

func (h *Handlers) recordProviderRateLimitRejection(rc *models.RequestContext, err error) {
	if h == nil || h.rateLimiter == nil || err == nil {
		return
	}
	h.rateLimiter.RecordProviderRejection(rc, err)
}

func (h *Handlers) isProviderRateLimitErr(err error) bool {
	return ratelimitplugin.RefusalDimension(err) != ""
}

// executeOrgFailover runs a customer key's failover over its org providers with
// provider-level rate-limit admission, excluding saturated providers so
// failover routes to another candidate and returning 429 only when every
// candidate is at capacity.
func (h *Handlers) executeOrgFailover(
	ctx context.Context,
	rc *models.RequestContext,
	fo *routing.Failover,
	of *orgFailover,
	key string,
	call func(ctx context.Context, targetID, modelOverride string) error,
) (*routing.FailoverResult, error) {
	holds := make(map[string]*ratelimitplugin.ProviderHold)
	rollbackPendingHolds := func() {
		for id, hold := range holds {
			hold.Rollback()
			delete(holds, id)
		}
	}
	defer rollbackPendingHolds()

	type capacityExclusion struct {
		providerID string
		err        error
	}
	var capacityExclusions []capacityExclusion
	dispatched := false

	sent := rc.Request.Model // the model a target without an override is sent
	orgBreakers := fo.CircuitBreakers()
	scoped := fo.WithTargetAdmission(func(callCtx context.Context, targetID, modelOverride string) (*routing.ProbeLease, error) {
		rollbackPendingHolds()
		if err := callCtx.Err(); err != nil {
			return nil, err
		}
		model := sent
		if modelOverride != "" {
			model = modelOverride
		}
		if !h.requestedKeyProviderAllowed(rc, of.recorded(targetID)) || h.orgTargetRefused(callCtx, rc, of, targetID, model) {
			kind := models.AttemptPrimary
			if dispatched {
				kind = models.AttemptFailover
			}
			h.recordSkippedHop(rc, kind, models.ReasonPolicy, of.recorded(targetID), model)
			// The provider routing judged is a target too, and the key and the
			// rules allow it: when no target runs, it is down for now.
			return nil, routing.ExcludeTarget(routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model)))
		}
		if p, _, err := of.target(h, targetID, model); err == nil {
			if over := passesOver(ctx, p, rc.Model); over != nil {
				return nil, over
			}
		}
		targetModel := key
		if modelOverride != "" {
			targetModel = modelOverride
		}
		if orgBreakers.IsEnabled() {
			if orgBreakers.Refuses(targetID, targetModel) {
				return nil, routing.CircuitOpenError()
			}
			provLease, allowed := orgBreakers.Get(targetID).Acquire()
			if !allowed {
				return nil, routing.CircuitOpenError()
			}
			// Match failover's unadmitted path: provider-level breaker gates
			// admission, while failover's per-model extraModelLease records
			// failures so one failing model never opens another model's circuit.
			provLease.Abandon()
		}
		providerID := of.recorded(targetID)
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, providerID, true)
		if rlErr != nil {
			capacityExclusions = append(capacityExclusions, capacityExclusion{providerID: providerID, err: rlErr})
			return nil, routing.ExcludeTarget(rlErr)
		}
		if hold != nil {
			holds[targetID] = hold
		}
		return nil, nil
	})

	invoke := func(callCtx context.Context, targetID, modelOverride string) error {
		// Keep holds[targetID] alive across same-target retries.
		dispatched = true
		return call(callCtx, targetID, modelOverride)
	}

	res, err := scoped.Execute(ctx, key, invoke)
	if dispatched {
		for _, ex := range capacityExclusions {
			h.recordProviderRateLimitFallback(ex.providerID, ex.err, true)
		}
	}
	if err == nil && res != nil {
		if hold := holds[res.ProviderID]; hold != nil {
			delete(holds, res.ProviderID)
			hold.Attach(rc)
		}
	}
	return res, err
}

// orgTargetRefused reports whether the org's provider lock or data policy
// refuses model on the org failover's target. A target whose instance cannot
// be built passes: its attempt fails with that error. So does the provider of a
// platform run (platformRunServedBy).
func (h *Handlers) orgTargetRefused(ctx context.Context, rc *models.RequestContext, of *orgFailover, targetID, model string) bool {
	if !of.cfg.RestrictsProviders() || !orgRulesHoldOnFailover(ctx, of.cfg) {
		return false
	}
	p, providerID, err := of.target(h, targetID, model)
	return err == nil && !h.platformRunServedBy(rc, of.cfg, providerID) && h.orgPolicyRefusal(rc, of.cfg, providerID, model, p) != nil
}

// adminOrgRateLimitUsage serves GET /-/orgs/{org_id}/ratelimits/usage.
// Protected by the gateway admin token, it returns bounded live counter and
// active concurrency lease counts alongside configured limits for one org.
func (s *Server) adminOrgRateLimitUsage(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := strings.TrimSpace(r.URL.Query().Get("org_id"))
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id path parameter is required"))
		return
	}
	if s.rateLimiter == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(&ratelimitplugin.OrgRateLimitUsage{
			OrgID:   orgID,
			Enabled: false,
			Backend: "disabled",
		})
		return
	}
	snap, err := s.rateLimiter.UsageSnapshot(r.Context(), orgID)
	if err != nil {
		slog.Warn("failed to read rate-limit usage", "org_id", orgID, "error", err)
		models.WriteError(w, models.ErrInternal("failed to read rate-limit usage"))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(snap)
}
