package server

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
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
	orgOwned := make(map[string]bool) // by provider, whether resolved is the org's own instance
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
		orgOwned   bool
	}
	var capacityExclusions []capacityExclusion
	dispatched := false
	permitted := make(map[string]bool) // by provider, the targets judged so far
	managedVerdicts := make(map[string]eligibility.Verdict)
	appliedProvider, appliedModel := rc.Provider, ""
	var lastRefusal *models.APIError
	// refuseTarget excludes target id, which may not serve model. When no
	// target may, the caller is answered with the last refusal, which gives
	// the permission as the reason.
	refuseTarget := func(id, model string, refusal *models.APIError) error {
		lastRefusal = refusal
		slog.Warn("failover target model refused",
			"provider", id,
			"error", rc.RedactForLog(refusal.Message),
			"request_id", rc.RequestID,
		)
		// Chat keeps its attempts in the request log, a refused target as a
		// skipped one. The native routes keep none.
		if rc.Request != nil {
			kind := models.AttemptPrimary
			if dispatched {
				kind = models.AttemptFailover
			}
			h.recordSkippedHop(rc, kind, models.ReasonPolicy, id, model)
		}
		return routing.ExcludeTarget(refusal)
	}
	// modelFor is the model a target is sent: its override, else the request's
	// model as routing left it, which chat's attempts then rewrite.
	sent := rc.Model
	if rc.Request != nil {
		sent = rc.Request.Model
	} else if m := rc.Metadata["managed_model"]; m != "" {
		sent = m
	}
	modelFor := func(modelOverride string) string {
		if modelOverride != "" {
			return modelOverride
		}
		return sent
	}
	appliedModel = sent
	registry := fo.CircuitBreakers()
	overrides := h.targetOverrides(ctx, rc, rc.Metadata["org_id"], orgCfg)
	// Honor sticky prompt_cache_key affinity on the primary attempt so
	// repeated turns hit the warm prompt-cache backend while still failing
	// over automatically if that provider fails or its circuit opens.
	// Skip when OSSRoutingController already ordered the bundle OSS target chain
	// (it applies sticky affinity within each priority tier so a serverless pin
	// never overrides a live flip to dedicated hybrid mode).
	if len(bundleOSSTargetsFromContext(ctx)) == 0 {
		if preferred := h.stickyPromptCacheProvider(rc, rc.Model); preferred != "" {
			ctx = routing.WithPreferredProvider(ctx, preferred)
		}
	}
	// permit judges whether the request may use a target at all, whatever its
	// health or capacity. It returns the instance to call, the refusal of the
	// target's model, or the error that excludes the target or ends the run.
	permit := func(callCtx context.Context, id, modelOverride string) (providers.Provider, *models.APIError, error) {
		if !providerAllowedByLock(rc, id) {
			return nil, nil, routing.ExcludeTarget(routing.ProvidersUnavailableError("provider does not match the accepted provider lock"))
		}
		effectiveModel := rc.Model
		if modelOverride != "" {
			effectiveModel = modelOverride
		}
		if isoErr := h.enforceOSSFailoverIsolation(rc, id, effectiveModel); isoErr != nil {
			return nil, nil, routing.ExcludeTarget(isoErr)
		}
		if err := scheduledTargetAdmission(callCtx, rc.Model, id, modelOverride); err != nil {
			return nil, nil, err
		}
		// A target the key's provider list or the role's provider
		// permissions do not cover is skipped the same way, without naming it.
		if !h.requestedKeyProviderAllowed(rc, id) {
			slog.Warn("failover target provider refused",
				"provider", id,
				"reason", "api key does not allow provider",
				"request_id", rc.RequestID,
			)
			return nil, nil, routing.ExcludeTarget(routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model)))
		}
		if providerErr := h.engine.AdmitProvider(callCtx, rc, id); providerErr != nil {
			slog.Warn("failover target provider refused",
				"provider", id,
				"error", rc.RedactForLog(providerErr.Message),
				"request_id", rc.RequestID,
			)
			return nil, nil, routing.ExcludeTarget(routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model)))
		}
		base, ok := h.registry.GetProvider(id)
		if !ok {
			return nil, nil, models.ErrUpstreamProvider(http.StatusBadGateway, fmt.Sprintf("provider %q not found", id))
		}
		p := overrides.apply(id, base)
		orgOwned[id] = p != base
		if over := passesOver(ctx, p, rc.Model); over != nil {
			return nil, nil, over
		}
		delete(managedVerdicts, id)
		managedTarget := rc.Metadata["billing_mode"] == billingManaged &&
			orgCfg.ManagedModelsEnabled() &&
			h.registry.IsManaged(id) &&
			managedEndpoint(rc) &&
			!onOrgKeyOnly(rc) &&
			h.managedServesFor(rc, id, modelFor(modelOverride)) &&
			h.managedCreditAvailable(rc.Metadata["org_id"])
		bundleAdmitted := (len(bundleOSSTargetsFromContext(callCtx)) > 0 && routing.IsBundleOSSFunding(rc.Metadata[metaBundleFundingSource])) ||
			(rc.Flags.AdmissionDryRun == nil && models.BundleFunded(rc) && rc.Metadata[metaBundleModel] != "")
		if !bundleAdmitted && !managedTarget && h.orgProvidersOnly(callCtx, rc) && p == base && (rc.Metadata["provider_locked"] != "true" || h.configuredProvidersBarred(callCtx, rc)) {
			return nil, nil, routing.ExcludeTarget(h.unavailableModelError(rc, orgCfg, rc.Model))
		}
		// A failover target that overrides the requested model must pass the
		// key's and pipeline's model permissions, failing with the direct
		// denial when not permitted.
		if modelOverride != "" && modelOverride != rc.Model {
			// A scheduled replay is held to the key's access groups on the
			// requested model (scheduledTargetAdmission), not on the target's.
			// The key's groups and model list judged a target that sends the
			// requested model under its other name, bare or with the
			// provider's prefix, with the request: only role permissions and
			// budgets are left.
			replay := isScheduledReplay(callCtx)
			if !replay && hopRouted(rc, id, modelOverride, "") == "" {
				if err := h.engine.CheckHop(callCtx, rc, "", modelOverride); err != nil {
					return nil, err, nil
				}
			} else {
				if !replay {
					if err := h.routedModelACLFor(rc, modelOverride); err != nil {
						return nil, err, nil
					}
				}
				if err := h.admitTargetModel(callCtx, rc, modelOverride); err != nil {
					return nil, err, nil
				}
			}
		}
		if managedTarget && p == base {
			aclModel := rc.Model
			if modelOverride != "" {
				aclModel = modelOverride
			}
			v := h.judge(rc, orgCfg, id, modelFor(modelOverride), aclModel, false, p)
			if !v.OK {
				return nil, refusal(&v).apiError(), nil
			}
			managedVerdicts[id] = v
			return p, nil, nil
		}
		if !orgRulesHoldOnFailover(callCtx, orgCfg) {
			return p, nil, nil
		}
		// The org's provider lock and data policy hold on every target.
		return p, h.orgPolicyRefusal(rc, orgCfg, id, modelFor(modelOverride), p), nil
	}
	scoped := fo.WithIndependentHealth(overrides.healthException()).WithTargetAdmission(func(callCtx context.Context, id, modelOverride string) (*routing.ProbeLease, error) {
		// Release any hold from a previously failed or model-circuit-skipped
		// candidate before admitting the next target.
		rollbackPendingHolds()
		if err := callCtx.Err(); err != nil {
			return nil, err
		}
		p, refusal, err := permit(callCtx, id, modelOverride)
		permitted[id] = refusal == nil && err == nil
		if refusal != nil {
			return nil, refuseTarget(id, modelFor(modelOverride), refusal)
		}
		if err != nil {
			return nil, err
		}
		resolved[id] = p
		lease, admitErr := h.admitProvider(callCtx, registry, rc, id, p)
		if admitErr != nil {
			return nil, admitErr
		}
		targetModel := rc.Model
		if modelOverride != "" {
			targetModel = modelOverride
		}
		if registry.IsEnabled() && registry.Refuses(id, targetModel) {
			lease.Abandon()
			return nil, routing.CircuitOpenError()
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, id, orgOwned[id])
		if rlErr != nil {
			lease.Abandon()
			capacityExclusions = append(capacityExclusions, capacityExclusion{providerID: id, err: rlErr, orgOwned: orgOwned[id]})
			return nil, routing.ExcludeTarget(rlErr)
		}
		if hold != nil {
			holds[id] = hold
		}
		if v, ok := managedVerdicts[id]; ok {
			hopModel := modelFor(modelOverride)
			if id != appliedProvider || hopModel != appliedModel {
				h.applyVerdict(rc, &v)
				h.noteEndedModel(rc, orgCfg, id, hopModel)
				appliedProvider, appliedModel = id, hopModel
			}
		}
		return lease, nil
	})
	invoke := func(callCtx context.Context, id, model string) error {
		// Keep holds[id] alive across retries on the same target; only roll
		// back when failover moves to another candidate or exits with an error.
		dispatched = true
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
	if dispatched {
		for _, ex := range capacityExclusions {
			h.recordProviderRateLimitFallback(ex.providerID, ex.err, ex.orgOwned)
		}
	}
	// A run that called no target ends with the reason of the last one it
	// excluded, which hides an earlier refusal.
	refused := lastRefusal != nil && (errors.Is(err, lastRefusal) || !dispatched && routing.IsAdmissionRefusal(err))
	if router := h.registry.Router(); router != nil && refused {
		// The refusal is the reason only when no target may serve the
		// request. One that may, and is down for now, can serve the next
		// try. The run does not judge every target: selection passes over
		// an open circuit or an unhealthy provider.
		unavailable := err
		if errors.Is(err, lastRefusal) {
			unavailable = routing.ProvidersUnavailableError(fmt.Sprintf("all providers for model %q are unavailable", rc.Model))
		}
		err = lastRefusal
		for _, target := range router.Snapshot(rc.Model).Targets() {
			id := target.ProviderID
			if _, judged := permitted[id]; !judged {
				_, refusal, excluded := permit(ctx, id, target.ModelOverride)
				permitted[id] = refusal == nil && excluded == nil
			}
			if permitted[id] {
				err = unavailable
				break
			}
		}
	}
	if err != nil && routing.IsBundleOSSFunding(rc.Metadata[metaBundleFundingSource]) {
		return nil, ossPoolUnavailableError(err)
	}
	if err == nil && res != nil {
		if hold := holds[res.ProviderID]; hold != nil {
			delete(holds, res.ProviderID)
			hold.Attach(rc)
		}
		if res.ProviderID != "" {
			h.pinPromptCacheProvider(rc, rc.Model, res.ProviderID)
		}
	}
	return res, err
}
