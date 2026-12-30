package server

import (
	"context"
	"crypto/subtle"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strings"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	batchOwnerHeader          = "X-Agentcc-Batch-Owner"
	batchIdempotencyKeyHeader = "Idempotency-Key"
)

// SetCatalogue gives the server the catalogue that config reloads rebuild
// from and the source endpoint reports on.
func (s *Server) SetCatalogue(c *modeldb.Catalogue) {
	s.catalogue = c
	if s.handlers != nil {
		s.handlers.catalogue = c
	}
}

// ServedPriceTableName is the name the price table keys the models of the
// provider that served rc under.
func (s *Server) ServedPriceTableName(rc *models.RequestContext) string {
	if rc == nil {
		return ""
	}
	if p, ok := rc.ServedBy.(providers.Provider); ok && p != nil {
		return providers.PriceTableName(p)
	}
	if s.handlers == nil {
		return ""
	}
	orgID := ""
	if rc.Metadata != nil {
		orgID = rc.Metadata[tenant.MetadataKeyOrgID]
	}
	return s.handlers.priceTableName(orgID, rc.Provider)
}

func (h *Handlers) priceTableName(orgID, providerID string) string {
	if orgID != "" && h.orgProviderCache != nil && h.tenantStore != nil {
		if cfg := h.tenantStore.Get(orgID); cfg != nil {
			if pc := cfg.Providers[providerID]; pc != nil && pc.Enabled {
				return h.orgProviderCache.PriceTableName(providerID, pc)
			}
		}
	}
	if h.registry == nil {
		return ""
	}
	p, _ := h.registry.GetProvider(providerID)
	return providers.PriceTableName(p)
}

func extractOrgID(r *http.Request, h *Handlers) string {
	if orgID, _ := models.InspectionFromContext(r.Context()).Principal(); orgID != "" {
		return orgID
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	setAuthMetadataFromRequest(rc, r)
	h.peekKeyOrgID(rc)
	return rc.Metadata[tenant.MetadataKeyOrgID]
}

// noteRouteDrops rebuilds the serving attempt's notes after routing and pre-plugins.
func noteRouteDrops(w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) {
	var drops []string
	rc.ChatRoute = ""
	var leftOut []string
	if sent := rc.Sent.Get(); sent != nil {
		req, leftOut = sent.Request, sent.LeftOut
	}
	if p, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	}); ok {
		rc.ChatRoute, drops = p.ChatRouteDrops(req)
	}
	joined := rc.SetRouteDrops(append(slices.Clone(leftOut), models.RouteNotes(req, drops)...))
	if w != nil {
		setDropsHeader(w.Header(), joined)
	}
}

// setDropsHeader names joined, the notes of the attempt that answers, in place of what
// an earlier attempt left there.
func setDropsHeader(h http.Header, joined string) {
	if joined == "" {
		h.Del("x-agentcc-translation-drops")
		return
	}
	h.Set("x-agentcc-translation-drops", joined)
}

type streamOutcome struct {
	err          error
	fromProvider bool
}

func closedStreamOutcome(ctx context.Context, errCh <-chan error) streamOutcome {
	if ctx.Err() != context.Canceled {
		if err := pendingStreamOutcome(errCh); err != nil {
			return streamOutcome{err: err, fromProvider: true}
		}
	}
	return streamOutcome{err: ctx.Err()}
}

func (o streamOutcome) apiError(ctx context.Context) *models.APIError {
	cause := ctx.Err()
	switch {
	case errors.Is(cause, context.Canceled):
		return nil
	case cause != nil:
		if o.fromProvider {
			var apiErr *models.APIError
			if errors.As(o.err, &apiErr) {
				return apiErr
			}
			return models.ErrUpstreamProvider(0, o.err.Error())
		}
		return models.ErrGatewayTimeout("request timed out before the stream finished")
	}
	var apiErr *models.APIError
	if errors.As(o.err, &apiErr) {
		return apiErr
	}
	return common.ReadError(o.err, 0, "stream read")
}

func pendingStreamOutcome(errCh <-chan error) error {
	if errCh == nil {
		return nil
	}
	select {
	case err := <-errCh:
		return err
	default:
		return nil
	}
}

func (h *Handlers) queuedOrgProvider(ctx context.Context, rc *models.RequestContext, model string) (providers.Provider, string, error) {
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if rc.Metadata["provider_locked"] == "true" {
		if rc.Model == "" {
			rc.Model = model
		}
		lockTarget := rc.Metadata["provider_lock_target"]
		p, err := h.resolveLockedProvider(ctx, rc, orgID, orgCfg, lockTarget)
		if err != nil {
			return nil, "", err
		}
		rc.Provider = lockTarget
		return p, model, nil
	}
	if match := rc.Metadata["org_provider_model_match"]; match != "" {
		model = match
	}
	if pinned := rc.Metadata[metaQueuedOrgProvider]; pinned != "" {
		return h.resolvePinnedQueuedOrgProvider(ctx, rc, orgID, orgCfg, pinned, model)
	}
	if cur, bound := authpkg.CurrentScheduledKey(ctx); bound {
		if cur == nil {
			return nil, "", models.ErrUnauthorized("Invalid or missing API key")
		}
		if len(cur.AllowedProviders) > 0 && rc.Metadata[metaKeyAllowedProviders] == "" {
			rc.Metadata[metaKeyAllowedProviders] = strings.Join(cur.AllowedProviders, ",")
		}
	}
	return h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, model)
}

func (h *Handlers) resolvePinnedQueuedOrgProvider(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, pinned, model string) (providers.Provider, string, error) {
	if cur, bound := authpkg.CurrentScheduledKey(ctx); bound {
		if cur == nil {
			return nil, "", models.ErrUnauthorized("Invalid or missing API key")
		}
		if len(cur.AllowedProviders) > 0 && !cur.CanAccessProvider(pinned) {
			return nil, "", errKeyNoAllowedProvider()
		}
	}
	if allowedCSV := rc.Metadata[metaKeyAllowedProviders]; allowedCSV != "" && !eligibility.CSVContains(allowedCSV, pinned) {
		return nil, "", errKeyNoAllowedProvider()
	}
	if orgCfg == nil || h.orgProviderCache == nil {
		return nil, "", models.ErrNotFound("provider_not_found", "pinned provider is no longer available")
	}
	pcfg := orgCfg.Providers[pinned]
	if !orgProviderUsable(pcfg) {
		return nil, "", models.ErrNotFound("provider_not_found", "pinned provider is no longer available")
	}
	p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, pinned, pcfg.APIKey, pcfg, rc.Flags.AdmissionDryRun != nil)
	if err != nil {
		return nil, "", orgProviderError(model, pinned, err)
	}
	host, _ := orgProviderListing(pcfg, pinned, model)
	upstream := orgModelFor(p, model, host)
	rc.Provider = pinned
	rc.Metadata["org_provider_model_match"] = model
	rc.Metadata["billing_mode"] = billingBYOK
	noteOrgUpstreamModel(rc, model, host)
	if rc.Request != nil {
		rc.Request.Model = upstream
	}
	return p, upstream, nil
}

func (h *Handlers) resolveProviderForOrg(ctx context.Context, rc *models.RequestContext, model string, orgCfg *tenant.OrgConfig) (providers.Provider, string, error) {
	orgID := ""
	if rc != nil && rc.Metadata != nil {
		orgID = rc.Metadata[tenant.MetadataKeyOrgID]
	}
	return h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, model)
}

func (h *Handlers) dispatchChat(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, p providers.Provider) error {
	if refusal := h.scheduledDispatchRefusal(ctx, rc); refusal != nil {
		return routing.RejectDispatch(refusal)
	}
	markScheduledDispatch(ctx)
	resp, err := h.sendChat(ctx, rc, p, rc.Request, p.ChatCompletion)
	noteRouteDrops(w, rc, p, rc.Request)
	if err != nil {
		if routing.IsGatewayToolRefusal(err) {
			recordScheduledToolRefusal(ctx, err)
		}
		return scheduledUpstreamError(ctx, err)
	}
	recordServedBy(rc, p)
	rc.Response = resp
	rc.ResolvedModel = resp.Model
	return nil
}

type adminBearerCheck func(header string) (configured, authorized bool)

func (s *Server) matchAdminBearer(header string) (configured, authorized bool) {
	admin := s.currentConfig().Admin
	return compareAdminBearer(header, admin, subtle.ConstantTimeCompare)
}

func compareAdminBearer(header string, admin config.AdminConfig, compare func([]byte, []byte) int) (configured, authorized bool) {
	bearer := []byte(header)
	current := compare(bearer, []byte("Bearer "+admin.Token))
	previous := compare(bearer, []byte("Bearer "+admin.PreviousToken))
	if admin.PreviousToken == "" {
		previous = 0
	}
	configured = admin.Token != ""
	return configured, configured && current|previous == 1
}

func (h *Handlers) configuredProvidersBarred(ctx context.Context, rc *models.RequestContext) bool {
	return h.orgProvidersOnly(ctx, rc) && rc.Metadata["key_type"] != "managed"
}

func (h *Handlers) resolveLockedProvider(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, lockTarget string) (providers.Provider, error) {
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, err
	}
	if h.orgProvidersOnly(ctx, rc) {
		p, err := h.orgProviderOverride(orgID, orgCfg, lockTarget)
		if err != nil {
			slog.Warn("failed to create org provider for provider lock",
				"org_id", orgID,
				"provider", lockTarget,
				"model", rc.Model,
				"error", models.RedactSecrets(err.Error()),
			)
			return nil, orgProviderError(rc.Model, lockTarget, err)
		}
		if p != nil {
			return p, nil
		}
	}
	if h.configuredProvidersBarred(ctx, rc) {
		return nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "provider_lock_not_allowed",
			Message: fmt.Sprintf("Provider lock target %q is not configured for this organization.", lockTarget),
		}
	}
	if p, found := h.registry.GetProvider(lockTarget); found {
		return p, nil
	}
	return nil, models.ErrNotFound("provider_not_found", fmt.Sprintf("Locked provider %q not found", lockTarget))
}
