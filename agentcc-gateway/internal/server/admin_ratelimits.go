package server

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func (h *Handlers) admitProviderRateLimit(ctx context.Context, rc *models.RequestContext, providerID string) (*ratelimitplugin.ProviderHold, *models.APIError) {
	if h == nil || h.rateLimiter == nil {
		return nil, nil
	}
	return h.rateLimiter.AdmitProviderCapacity(ctx, rc, providerID)
}

func (h *Handlers) recordProviderRateLimitFallback(providerID string, err error) {
	if h == nil || h.rateLimiter == nil || providerID == "" {
		return
	}
	h.rateLimiter.RecordProviderFallback(providerID, ratelimitplugin.RefusalDimension(err))
}

func (h *Handlers) recordProviderRateLimitRejection(rc *models.RequestContext, err error) {
	if h == nil || h.rateLimiter == nil || err == nil {
		return
	}
	h.rateLimiter.RecordProviderRejection(rc, err)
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
	defer func() {
		for _, hold := range holds {
			hold.Rollback()
		}
	}()

	orgBreakers := fo.CircuitBreakers()
	scoped := fo.WithTargetAdmission(func(callCtx context.Context, targetID, _ string) (*routing.ProbeLease, error) {
		if err := callCtx.Err(); err != nil {
			return nil, err
		}
		providerID := of.recorded(targetID)
		var lease *routing.ProbeLease
		if orgBreakers.IsEnabled() {
			var allowed bool
			lease, allowed = orgBreakers.Get(targetID).Acquire()
			if !allowed {
				return nil, routing.CircuitOpenError()
			}
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, providerID)
		if rlErr != nil {
			lease.Abandon()
			h.recordProviderRateLimitFallback(providerID, rlErr)
			return nil, routing.ExcludeTarget(rlErr)
		}
		if hold != nil {
			holds[targetID] = hold
		}
		return lease, nil
	})

	invoke := func(callCtx context.Context, targetID, modelOverride string) error {
		err := call(callCtx, targetID, modelOverride)
		if hold := holds[targetID]; hold != nil {
			delete(holds, targetID)
			if err != nil {
				hold.Rollback()
			} else {
				hold.Attach(rc)
			}
		}
		return err
	}

	res, err := scoped.Execute(ctx, key, invoke)
	if err != nil && ratelimitplugin.RefusalDimension(err) != "" {
		h.recordProviderRateLimitRejection(rc, err)
	}
	return res, err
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
