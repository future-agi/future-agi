package server

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Decision models run BYOK-first: an organization's own saved provider key
// always wins and never silently falls back to Future AGI credits if invalid
// or misconfigured. Native Jev System One models (jev-latest, jev-1.13.0,
// jev-1.14.0) may additionally run managed on Future AGI's managed Vercel AI
// Gateway or managed TypeSafe provider when the organization has opted in to
// managed models (and on trusted internal service calls). Non-Jev decision
// models (OpenAI Decisions, Perplexity Decider, explicit OpenRouter models)
// remain strictly BYOK-only.

// decisionTarget is where one decision call goes.
type decisionTarget struct {
	providerID    string
	provider      providers.Provider
	upstreamModel string
	managed       bool
	send          func(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error)
}

// managedNativeJevModels are the canonical native Jev models eligible for
// managed System One routing, paired as (Vercel catalog ID, native TypeSafe ID).
var managedNativeJevModels = []struct {
	vercelID string
	nativeID string
}{
	{vercelID: "typesafe-ai/jev", nativeID: "jev-latest"},
	{vercelID: "typesafe-ai/jev-1.13.0", nativeID: "jev-1.13.0"},
	{vercelID: "typesafe-ai/jev-1.14.0", nativeID: "jev-1.14.0"},
}

// canonicalNativeJev maps any accepted native Jev model identifier to its
// canonical Vercel catalog ID and native TypeSafe ID. Non-Jev models, explicit
// OpenRouter Jev paths ("openrouter/typesafe/..."), and unknown Jev versions
// return ok=false so they stay strictly BYOK-only.
func canonicalNativeJev(model string) (vercelID, nativeID string, ok bool) {
	switch strings.TrimSpace(model) {
	case "jev", "jev-latest", "typesafe/jev", "typesafe/jev-latest", "typesafe-ai/jev", "vercel/typesafe-ai/jev":
		return "typesafe-ai/jev", "jev-latest", true
	case "jev-1.13.0", "typesafe/jev-1.13.0", "typesafe-ai/jev-1.13.0", "vercel/typesafe-ai/jev-1.13.0":
		return "typesafe-ai/jev-1.13.0", "jev-1.13.0", true
	case "jev-1.14.0", "typesafe/jev-1.14.0", "typesafe-ai/jev-1.14.0", "vercel/typesafe-ai/jev-1.14.0":
		return "typesafe-ai/jev-1.14.0", "jev-1.14.0", true
	default:
		return "", "", false
	}
}

type systemOneDialectProvider interface {
	Dialect() systemone.Dialect
}

// decisionCandidate is a provider that lists the requested model.
type decisionCandidate struct {
	id       string
	provider providers.Provider
	// format is the decision format the provider speaks, or "" for none.
	format string
	// apiFormat is the api_format it was saved with, for the error that
	// explains why it cannot serve a decision. "" when not known.
	apiFormat string
}

// resolveDecision picks the provider and key for a decision call. In order:
//
//  1. A licence token is refused: self-hosted EE license tokens never call
//     decisions on operator credentials.
//  2. A trusted internal service call (dedicated internal listener) runs
//     strictly managed native Jev System One only, never touching org BYOK
//     providers and never accepting x-agentcc-provider-key.
//  3. With auth off (a self-host with no keystore) only an exact registry match
//     is used; config.yaml's key there is the operator's, who is the customer.
//  4. An internal key must carry the caller's own key in x-agentcc-provider-key
//     and name the vendor as the model prefix. That key is used for this one
//     call; config.yaml's key for the same vendor never is.
//  5. Any other key resolves BYOK-first to its org's own providers (and may not
//     send x-agentcc-provider-key). Only when the org holds no BYOK provider
//     for the model, the request is a native Jev System One call, and the org
//     has enabled managed models, it falls back to a managed decision provider.
func (h *Handlers) resolveDecision(ctx context.Context, header http.Header, rc *models.RequestContext, req *models.DecisionRequest, providerKey string, hasProviderKey bool, orgID string, orgCfg *tenant.OrgConfig) (*decisionTarget, error) {
	if middleware.IsLicenseAuthorized(ctx) || rc.Metadata["auth_type"] == "license" {
		return nil, errBYOKRequired("Decision models run only on your own provider key; a managed service token cannot call them.")
	}
	if middleware.IsInternalService(ctx) {
		if hasProviderKey {
			return nil, errProviderKeyHeaderNotAllowed()
		}
		return h.managedDecisionTarget(rc, header, req, orgCfg, true)
	}
	if h.keyStore == nil {
		if hasProviderKey {
			return nil, errProviderKeyHeaderNotAllowed()
		}
		return h.registryDecisionTarget(rc, header, req)
	}

	key := h.lookupRequestKey(rc)
	if key == nil {
		return nil, models.ErrUnauthorized("Invalid or missing API key")
	}
	if key.KeyType == "internal" {
		if !hasProviderKey || providerKey == "" {
			return nil, errBYOKRequired("Decision models run only on the customer's own provider key. " +
				"An internal caller must send that key in " + models.ProviderKeyHeader + ".")
		}
		return h.internalDecisionTarget(req, providerKey)
	}
	if hasProviderKey {
		return nil, errProviderKeyHeaderNotAllowed()
	}
	target, noOrgProvider, err := h.orgDecisionTargetDetailed(rc, header, req, orgID, orgCfg)
	if err == nil {
		return target, nil
	}
	if noOrgProvider && req.Format == models.DecisionFormatSystemOne && orgCfg.ManagedModelsEnabled() && !onOrgKeyOnly(rc) {
		if _, _, isJev := canonicalNativeJev(req.Model); isJev {
			mTarget, mErr := h.managedDecisionTarget(rc, header, req, orgCfg, false)
			if mErr != nil {
				return nil, mErr
			}
			if mTarget != nil {
				return mTarget, nil
			}
		}
	}
	return nil, err
}

// internalDecisionTarget serves an internal caller with the key it brought.
// The vendor is the model's prefix; its upstream is the dialect's own, or the
// base_url of a config.yaml provider of that dialect. Nothing else of that
// provider is used: not its api_key, headers or prefix.
func (h *Handlers) internalDecisionTarget(req *models.DecisionRequest, providerKey string) (*decisionTarget, error) {
	prefix, upstream, ok := strings.Cut(req.Model, "/")
	dialect := strings.ToLower(strings.TrimSpace(prefix))
	format, known := providers.DecisionDialectFormat(dialect)
	if !ok || upstream == "" || !known {
		return nil, models.ErrBadRequest("decision_model_prefix_required",
			"model must name its connection: typesafe/<model>, perplexity/<model> or openrouter/<author>/<model> for System One, openai/<model> for OpenAI Decisions")
	}
	if format != req.Format {
		return nil, errFormatMismatch(req.Model, dialect, format)
	}
	p, err := h.keyedDecisionProviders.get(dialect, h.decisionBaseURLs[dialect], providerKey)
	if err != nil {
		// The error names the dialect and never the key.
		slog.Warn("could not build decision provider for internal caller", "dialect", dialect, "error", err)
		return nil, models.ErrInternal("could not set up the decision provider")
	}
	return newDecisionTarget(dialect, upstream, p, format), nil
}

// orgDecisionProviderEnabled allows keyless endpoints only for Generic System
// One with an explicit, valid org URL. Known vendors still require BYOK.
func (h *Handlers) orgDecisionProviderEnabled(id string, cfg *tenant.ProviderConfig) bool {
	if cfg == nil || !cfg.Enabled {
		return false
	}
	if cfg.HasCredentials() {
		return true
	}
	if cfg.BaseURL == "" || h.orgProviderCache == nil {
		return false
	}
	format, ok := h.orgProviderCache.APIFormat(id, cfg)
	if !ok || !providers.IsSystemOneFormat(format) {
		return false
	}
	dialect, err := systemone.DialectFor(id, cfg.BaseURL)
	return err == nil && !dialect.KeyRequired
}

// orgDecisionTarget serves a byok or managed key from its org's own providers.
func (h *Handlers) orgDecisionTarget(rc *models.RequestContext, header http.Header, req *models.DecisionRequest, orgID string, orgCfg *tenant.OrgConfig) (*decisionTarget, error) {
	target, _, err := h.orgDecisionTargetDetailed(rc, header, req, orgID, orgCfg)
	return target, err
}

// orgDecisionTargetDetailed serves a byok or managed key from its org's own providers:
// those enabled with credentials (or keyless Generic endpoints) that list the
// model, in provider ID order. One that the org's provider lock or data policy
// refuses is passed over while another one can serve the call, unless the
// request names it.
// When none does but one holds the model's vendor key, the refusal says to add
// the model to it, not to add a key the org already has.
//
// noOrgProvider is true ONLY when the org has no enabled provider holding the
// vendor's key or listing the model (never when a BYOK provider exists, fails
// to build, omits the model from its list, or has the wrong format). Only when
// noOrgProvider is true may resolveDecision consider managed native Jev.
func (h *Handlers) orgDecisionTargetDetailed(rc *models.RequestContext, header http.Header, req *models.DecisionRequest, orgID string, orgCfg *tenant.OrgConfig) (target *decisionTarget, noOrgProvider bool, err error) {
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, false, err
	}
	if orgID == "" || orgCfg == nil || h.orgProviderCache == nil {
		return nil, true, errDecisionNotConfigured(req.Model)
	}
	ids := make([]string, 0, len(orgCfg.Providers))
	for id := range orgCfg.Providers {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	only, err := h.decisionNarrowing(rc, header, req.Model, ids, orgCfg)
	if err != nil {
		// Allow an explicit provider lock naming a managed provider to reach
		// managedDecisionTarget when the org holds no provider with that ID.
		var apiErr *models.APIError
		if errors.As(err, &apiErr) && apiErr.Code == "provider_lock_not_allowed" &&
			req.Format == models.DecisionFormatSystemOne && orgCfg.ManagedModelsEnabled() && h.registry != nil {
			if lock, lerr := h.requestedProviderLock(rc, header, orgCfg); lerr == nil && lock != "" && h.registry.IsManaged(lock) {
				if _, _, isJev := canonicalNativeJev(req.Model); isJev {
					return nil, true, err
				}
			}
		}
		return nil, false, err
	}

	var candidates, allowed []decisionCandidate
	var failedID, unlistedID string
	var buildErr error
	vendor := decisionVendor(req.Model)
	for _, id := range ids {
		pcfg := orgCfg.Providers[id]
		if (only != "" && id != only) || !h.orgDecisionProviderEnabled(id, pcfg) {
			continue
		}
		if !listsModel(pcfg.Models, req.Model, id) {
			// The request names this provider, or it holds the model's vendor key.
			if unlistedID == "" && (only != "" || orgProviderVendor(id, pcfg.BaseURL) == vendor) {
				unlistedID = id
			}
			continue
		}
		p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, id, pcfg.APIKey, pcfg)
		if err != nil {
			slog.Warn("failed to create org decision provider", "org_id", orgID, "provider", id, "error", err)
			if buildErr == nil {
				failedID, buildErr = id, err
			}
			continue
		}
		apiFormat := pcfg.APIFormat
		if apiFormat == "" {
			apiFormat = "unset"
		}
		candidates = append(candidates, decisionCandidate{
			id: id, provider: p, apiFormat: apiFormat,
			format: decisionFormatOf(p, id, pcfg.BaseURL),
		})
		if h.ownKeyPolicyRefusal(rc, orgCfg, id, req.Model, p) == nil {
			allowed = append(allowed, candidates[len(candidates)-1])
		}
	}
	if len(allowed) > 0 {
		if target, err := chooseDecisionCandidate(req, allowed); err == nil {
			return target, false, nil
		}
	}
	if len(candidates) == 0 {
		if buildErr != nil {
			return nil, false, orgProviderError(req.Model, failedID, buildErr)
		}
		if unlistedID != "" {
			return nil, false, errDecisionModelNotListed(req.Model, unlistedID, orgProviderVendor(unlistedID, orgCfg.Providers[unlistedID].BaseURL))
		}
		return nil, true, errDecisionNotConfigured(req.Model)
	}
	target, err = chooseDecisionCandidate(req, candidates)
	return target, false, err
}

// managedDecisionTarget resolves a native Jev System One request to Future
// AGI's managed Vercel AI Gateway or managed TypeSafe provider, enforcing
// org managed opt-in and the full eligibility engine. When strict is true
// (internal service calls and managed eligibility probes), any non-Jev or
// unoffered request returns a refusal error; when strict is false (customer
// key fallback), unoffered models return (nil, nil) so the caller falls back
// to errDecisionNotConfigured.
func (h *Handlers) managedDecisionTarget(rc *models.RequestContext, header http.Header, req *models.DecisionRequest, orgCfg *tenant.OrgConfig, strict bool) (*decisionTarget, error) {
	vercelID, nativeID, isJev := canonicalNativeJev(req.Model)
	if !isJev {
		if strict {
			return nil, errBYOKRequired("Managed decision routing supports only native Jev models (jev-latest, jev-1.13.0, jev-1.14.0).")
		}
		return nil, nil
	}
	if req.Format != models.DecisionFormatSystemOne {
		if strict {
			return nil, errFormatMismatch(req.Model, "typesafe", models.DecisionFormatSystemOne)
		}
		return nil, nil
	}
	if !orgCfg.ManagedModelsEnabled() {
		return nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    eligibility.CodeManagedNotEnabled,
			Message: "Managed models are not enabled for your organization.",
		}
	}
	if onOrgKeyOnly(rc) || h.registry == nil {
		if strict {
			return nil, errManagedDecisionNotOffered(req.Model)
		}
		return nil, nil
	}
	lock, lockErr := h.requestedProviderLock(rc, header, orgCfg)
	if lockErr != nil {
		return nil, lockErr
	}
	explicitVercel := strings.HasPrefix(strings.TrimSpace(req.Model), "vercel/")

	var firstRefusal *models.APIError
	var matchedLock bool
	for _, mp := range h.registry.ManagedProviders() {
		if lock != "" && mp.ID != lock {
			continue
		}
		if explicitVercel && !strings.EqualFold(mp.ID, "vercel") {
			continue
		}
		p, ok := h.registry.GetProvider(mp.ID)
		if !ok {
			continue
		}

		// 1. Managed Vercel AI Gateway (POST {base_url}/typesafe/v1/systemone).
		if vp, isVercel := p.(providers.VercelSystemOneProvider); isVercel && vp.IsVercelAPI() {
			if h.catalog == nil || !h.managedServes(mp.ID, vercelID) {
				continue
			}
			matchedLock = true
			prevMode, hadMode := rc.Metadata["billing_mode"]
			rc.Metadata["billing_mode"] = billingManaged
			v := h.judge(rc, orgCfg, mp.ID, vercelID, req.Model, false, p)
			if !v.OK {
				restoreBillingMode(rc, prevMode, hadMode)
				if firstRefusal == nil {
					firstRefusal = sanitizeManagedDecisionError(refusal(&v).apiError(), mp.ID)
				}
				continue
			}
			h.applyVerdict(rc, &v)
			rc.Provider = mp.ID
			return &decisionTarget{
				providerID:    mp.ID,
				provider:      p,
				upstreamModel: vercelID,
				managed:       true,
				send:          vp.VercelSystemOne,
			}, nil
		}

		// 2. Managed direct TypeSafe System One provider (api_format: "systemone", managed: true).
		if sp, isSysOne := p.(providers.SystemOneProvider); isSysOne {
			dp, ok := p.(systemOneDialectProvider)
			if !ok || dp.Dialect().Name != systemone.TypeSafe.Name {
				continue
			}
			inCatalog := h.catalog != nil && h.managedServes(mp.ID, nativeID)
			listed := slices.Contains(h.registry.ProvidersFor(nativeID), mp.ID) ||
				slices.Contains(h.registry.ProvidersFor(vercelID), mp.ID)
			if !inCatalog && !listed {
				continue
			}
			matchedLock = true
			prevMode, hadMode := rc.Metadata["billing_mode"]
			rc.Metadata["billing_mode"] = billingManaged
			var v eligibility.Verdict
			if inCatalog {
				v = h.judge(rc, orgCfg, mp.ID, nativeID, req.Model, false, p)
			} else {
				db := h.ModelDB()
				if db == nil {
					restoreBillingMode(rc, prevMode, hadMode)
					continue
				}
				pricing, priced := db.DecisionPricingAny(nativeID, mp.ID+"/"+nativeID)
				if !priced || pricing == nil || !pricing.HasPricing() {
					restoreBillingMode(rc, prevMode, hadMode)
					continue
				}
				v = h.judgeManagedDirectDecision(rc, orgCfg, mp.ID, nativeID, req.Model, p, pricing)
			}
			if !v.OK {
				restoreBillingMode(rc, prevMode, hadMode)
				if firstRefusal == nil {
					firstRefusal = sanitizeManagedDecisionError(refusal(&v).apiError(), mp.ID)
				}
				continue
			}
			h.applyVerdict(rc, &v)
			rc.Provider = mp.ID
			return &decisionTarget{
				providerID:    mp.ID,
				provider:      p,
				upstreamModel: nativeID,
				managed:       true,
				send:          managedSystemOneSend(sp),
			}, nil
		}
	}

	if firstRefusal != nil {
		return nil, firstRefusal
	}
	if lock != "" && !matchedLock {
		return nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "provider_lock_not_allowed",
			Message: fmt.Sprintf("Provider lock %q names a provider this API key cannot use for decisions.", lock),
		}
	}
	if strict {
		return nil, errManagedDecisionNotOffered(req.Model)
	}
	return nil, nil
}

// judgeManagedDirectDecision runs eligibility.Check for a managed direct
// TypeSafe provider backed by bundled/override decision pricing rather than
// a remote managed catalog.
func (h *Handlers) judgeManagedDirectDecision(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, upstreamModel, aclModel string, p providers.Provider, pricing *modeldb.PricingInfo) eligibility.Verdict {
	var cat *catalog.Catalog
	if h.catalog != nil {
		cat = h.catalog.Load()
	}
	in := h.orgPolicyInput(rc, orgCfg, cat, providerID, upstreamModel, true, p)
	in.ACLModel = aclModel
	in.Key = eligibility.KeyACL{
		AllowedModels:    rc.Metadata[metaKeyAllowedModels],
		AllowedProviders: rc.Metadata[metaKeyAllowedProviders],
		Internal:         rc.Metadata["key_type"] == "internal",
	}
	in.ModeRestriction = rc.Billing.ModeRestriction
	in.Shutdowns = h.deprecations
	in.Host = h.deprecationHost(orgCfg, providerID)
	if groups := rc.Metadata["key_access_groups"]; groups != "" && h.accessGroupChecker.IsEnabled() {
		in.Key.Groups, in.Key.GroupCheck = splitCSV(groups), h.accessGroupChecker
	}
	if h.catalog != nil {
		in.Now = h.catalog.Now()
	}
	v := eligibility.Check(&in)
	if !v.OK {
		return v
	}
	card := models.PriceCard{
		Prompt:     pricing.InputPerToken,
		Completion: pricing.OutputPerToken,
		Source:     models.PriceSourceModelDB,
	}
	if !card.Billable() {
		return eligibility.Verdict{Code: eligibility.CodeManagedModelNotAllowed, Reason: "model " + upstreamModel + " has no supported price"}
	}
	v.Price = &card
	return v
}

// managedSystemOneSend wraps a managed direct SystemOneProvider so upstream
// operator credential/billing failures (401/402/403) fail closed to 503
// managed_billing_unavailable with ProviderRejected=true, matching managed
// Vercel error semantics.
func managedSystemOneSend(sp providers.SystemOneProvider) func(context.Context, *models.DecisionRequest) (*models.DecisionResponse, error) {
	return func(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error) {
		resp, err := sp.SystemOne(ctx, req)
		if err == nil {
			return resp, nil
		}
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			switch apiErr.UpstreamStatus {
			case http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden:
				out := models.ErrLimit(
					http.StatusServiceUnavailable,
					models.ErrTypeServer,
					"managed_billing_unavailable",
					"Managed model service is temporarily unavailable. Retry shortly, or use your own provider keys.",
					models.PaymentMeta{
						Reason:        "upstream_billing_unavailable",
						RemedyHint:    "retry",
						RetryAfterSec: 30,
					},
				)
				out.UpstreamStatus = apiErr.UpstreamStatus
				out.ProviderRejected = true
				return nil, out
			}
			if apiErr.UpstreamStatus > 0 && apiErr.UpstreamStatus != http.StatusOK &&
				apiErr.UpstreamStatus != http.StatusRequestTimeout && apiErr.UpstreamStatus != http.StatusGatewayTimeout {
				cp := *apiErr
				cp.ProviderRejected = true
				return nil, &cp
			}
		}
		return nil, err
	}
}

func restoreBillingMode(rc *models.RequestContext, prev string, had bool) {
	if had {
		rc.Metadata["billing_mode"] = prev
	} else {
		delete(rc.Metadata, "billing_mode")
	}
}

func errManagedDecisionNotOffered(model string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusForbidden,
		Type:    models.ErrTypePermission,
		Code:    managedModelNotOffered,
		Message: fmt.Sprintf("Model %q is not offered through managed decision routing.", model),
	}
}

// sanitizeManagedDecisionError replaces internal managed provider IDs (such as
// "vercel") in eligibility refusal messages with managedDecisionProviderLabel
// so callers never see the underlying gateway vendor while model IDs such as
// "typesafe-ai/jev" remain untouched.
func sanitizeManagedDecisionError(err *models.APIError, providerID string) *models.APIError {
	if err == nil || providerID == "" || providerID == managedDecisionProviderLabel {
		return err
	}
	msg := err.Message
	for _, pair := range [][2]string{
		{"provider: " + providerID, "provider: " + managedDecisionProviderLabel},
		{"provider " + providerID + "'s", "provider " + managedDecisionProviderLabel + "'s"},
		{"provider " + providerID + " ", "provider " + managedDecisionProviderLabel + " "},
	} {
		msg = strings.ReplaceAll(msg, pair[0], pair[1])
	}
	if strings.HasSuffix(msg, "provider "+providerID) {
		msg = strings.TrimSuffix(msg, "provider "+providerID) + "provider " + managedDecisionProviderLabel
	}
	if msg == err.Message {
		return err
	}
	cp := *err
	cp.Message = msg
	return &cp
}

// managedDecisionModels returns the native Jev System One models eligible for
// orgCfg through Future AGI's managed Vercel or managed TypeSafe providers.
func (h *Handlers) managedDecisionModels(orgCfg *tenant.OrgConfig) []decisionModel {
	if !orgCfg.ManagedModelsEnabled() || h.registry == nil {
		return nil
	}
	now := time.Now()
	var cat *catalog.Catalog
	if h.catalog != nil {
		now = h.catalog.Now()
		cat = h.catalog.Load()
	}
	factor := 1 + h.managedMarkupPercent/100
	perMTok := func(perToken float64) float64 {
		return math.Round(perToken*factor*1_000_000*1e9) / 1e9
	}

	var entries []decisionModel
	seen := make(map[string]bool)
	for _, mp := range h.registry.ManagedProviders() {
		p, ok := h.registry.GetProvider(mp.ID)
		if !ok {
			continue
		}
		if vp, isVercel := p.(providers.VercelSystemOneProvider); isVercel && vp.IsVercelAPI() {
			if cat == nil {
				continue
			}
			for _, m := range managedNativeJevModels {
				if seen[m.vercelID] || !cat.ServesManaged(mp.ID, m.vercelID) {
					continue
				}
				entryModel, ok := cat.Get(mp.ID, m.vercelID)
				if !ok {
					continue
				}
				in := eligibility.Input{
					Model:      m.vercelID,
					ProviderID: mp.ID,
					Org:        orgCfg,
					Managed:    true,
					Entry:      entryModel,
					Shutdowns:  h.deprecations,
					Host:       h.deprecationHost(orgCfg, mp.ID),
					Now:        now,
				}
				if !eligibility.Check(&in).OK {
					continue
				}
				card, hasCard := cat.PriceCard(mp.ID, m.vercelID, "")
				if !hasCard || !card.Billable() {
					continue
				}
				seen[m.vercelID] = true
				entries = append(entries, decisionModel{
					ID:       m.vercelID,
					Object:   "model",
					Provider: managedDecisionProviderLabel,
					Format:   models.DecisionFormatSystemOne,
					Pricing: &decisionModelPricing{
						InputPerMTok:  perMTok(card.Prompt),
						OutputPerMTok: perMTok(card.Completion),
					},
					CredentialMode: billingManaged,
					Payer:          "future_agi_credits",
					aclProvider:    mp.ID,
				})
			}
			continue
		}
		if _, isSysOne := p.(providers.SystemOneProvider); isSysOne {
			dp, ok := p.(systemOneDialectProvider)
			if !ok || dp.Dialect().Name != systemone.TypeSafe.Name {
				continue
			}
			db := h.ModelDB()
			for _, m := range managedNativeJevModels {
				id := mp.ID + "/" + m.nativeID
				if seen[id] {
					continue
				}
				inCatalog := cat != nil && cat.ServesManaged(mp.ID, m.nativeID)
				listed := slices.Contains(h.registry.ProvidersFor(m.nativeID), mp.ID) ||
					slices.Contains(h.registry.ProvidersFor(m.vercelID), mp.ID)
				if !inCatalog && !listed {
					continue
				}
				var prompt, completion float64
				var entryModel *catalog.Model
				if inCatalog {
					entryModel, _ = cat.Get(mp.ID, m.nativeID)
					card, hasCard := cat.PriceCard(mp.ID, m.nativeID, "")
					if !hasCard || !card.Billable() {
						continue
					}
					prompt, completion = card.Prompt, card.Completion
				} else if db != nil {
					pricing, priced := db.DecisionPricingAny(m.nativeID, id)
					if !priced || pricing == nil || !pricing.HasPricing() {
						continue
					}
					prompt, completion = pricing.InputPerToken, pricing.OutputPerToken
				} else {
					continue
				}
				in := eligibility.Input{
					Model:      m.nativeID,
					ProviderID: mp.ID,
					Org:        orgCfg,
					Managed:    true,
					Entry:      entryModel,
					Shutdowns:  h.deprecations,
					Host:       h.deprecationHost(orgCfg, mp.ID),
					Now:        now,
				}
				if !eligibility.Check(&in).OK {
					continue
				}
				seen[id] = true
				entries = append(entries, decisionModel{
					ID:       id,
					Object:   "model",
					Provider: managedDecisionProviderLabel,
					Format:   models.DecisionFormatSystemOne,
					Pricing: &decisionModelPricing{
						InputPerMTok:  perMTok(prompt),
						OutputPerMTok: perMTok(completion),
					},
					CredentialMode: billingManaged,
					Payer:          "future_agi_credits",
					aclProvider:    mp.ID,
				})
			}
		}
	}
	return entries
}

// orgHasEnabledTypeSafeBYOK reports whether orgCfg configures any enabled
// TypeSafe BYOK provider. When true, resolveDecision fails closed to BYOK for
// native Jev rather than falling back to managed providers, so decision model
// listings must not advertise managed Jev alongside it.
func (h *Handlers) orgHasEnabledTypeSafeBYOK(orgCfg *tenant.OrgConfig) bool {
	if orgCfg == nil {
		return false
	}
	for id, pcfg := range orgCfg.Providers {
		if h.orgDecisionProviderEnabled(id, pcfg) && orgProviderVendor(id, pcfg.BaseURL) == "TypeSafe" {
			return true
		}
	}
	return false
}

// orgAndManagedDecisionModels combines an org's own BYOK decision models with
// eligible managed native Jev models. When the org has an enabled TypeSafe
// BYOK provider, managed native Jev models are omitted so listings stay in
// lockstep with BYOK-first fail-closed dispatch in resolveDecision.
func (h *Handlers) orgAndManagedDecisionModels(orgCfg *tenant.OrgConfig) []decisionModel {
	entries := h.orgDecisionModels(orgCfg)
	if h.orgHasEnabledTypeSafeBYOK(orgCfg) {
		return entries
	}
	managed := h.managedDecisionModels(orgCfg)
	if len(managed) == 0 {
		return entries
	}
	seen := make(map[string]bool, len(entries))
	for _, e := range entries {
		seen[e.ID] = true
	}
	for _, e := range managed {
		if !seen[e.ID] {
			seen[e.ID] = true
			entries = append(entries, e)
		}
	}
	return entries
}

// registryDecisionTarget serves a gateway with auth off from config.yaml's
// providers that list the model exactly, or "<provider>/<model>".
func (h *Handlers) registryDecisionTarget(rc *models.RequestContext, header http.Header, req *models.DecisionRequest) (*decisionTarget, error) {
	ids := h.registry.ProviderIDs()
	sort.Strings(ids)
	only, err := h.decisionNarrowing(rc, header, req.Model, ids, nil)
	if err != nil {
		return nil, err
	}
	exact := h.registry.ProvidersFor(req.Model)
	var bare []string
	prefix, bareModel, hasPrefix := strings.Cut(req.Model, "/")
	if hasPrefix {
		bare = h.registry.ProvidersFor(bareModel)
	}

	var candidates []decisionCandidate
	for _, id := range ids {
		if only != "" && id != only {
			continue
		}
		if !slices.Contains(exact, id) && !(hasPrefix && strings.EqualFold(prefix, id) && slices.Contains(bare, id)) {
			continue
		}
		p, ok := h.registry.GetProvider(id)
		if !ok {
			continue
		}
		candidates = append(candidates, decisionCandidate{id: id, provider: p, format: decisionFormatOf(p, id, "")})
	}
	if len(candidates) == 0 {
		return nil, models.ErrNotFound("model_not_found",
			fmt.Sprintf("model %q is not listed by any decision provider in the gateway config", req.Model))
	}
	return chooseDecisionCandidate(req, candidates)
}

// decisionNarrowing returns the one provider a request is narrowed to, or ""
// for none: a provider lock (header or metadata) if there is one, else the
// provider a "<provider>/" model prefix names. A lock only filters the
// request's own providers; one naming any other provider is refused.
func (h *Handlers) decisionNarrowing(rc *models.RequestContext, header http.Header, model string, ids []string, orgCfg *tenant.OrgConfig) (string, error) {
	lock, lockErr := h.requestedProviderLock(rc, header, orgCfg)
	if lockErr != nil {
		return "", lockErr
	}
	if lock != "" {
		if !slices.Contains(ids, lock) {
			return "", &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "provider_lock_not_allowed",
				Message: fmt.Sprintf("Provider lock %q names a provider this API key cannot use for decisions; decisions run only on your organization's own providers.", lock),
			}
		}
		return lock, nil
	}
	if prefix, _, ok := strings.Cut(model, "/"); ok {
		for _, id := range ids {
			if strings.EqualFold(id, prefix) {
				return id, nil
			}
		}
	}
	return "", nil
}

// chooseDecisionCandidate returns the first candidate that speaks the body's
// format. When none does, it says why: another format (the caller sent the
// body to the wrong route, and nothing translates) or no decision format at
// all (the provider was saved with the wrong api_format).
func chooseDecisionCandidate(req *models.DecisionRequest, candidates []decisionCandidate) (*decisionTarget, error) {
	for _, c := range candidates {
		if c.format == req.Format {
			return newDecisionTarget(c.id, stripProviderPrefix(req.Model, c.id), c.provider, c.format), nil
		}
	}
	for _, c := range candidates {
		if c.format != "" {
			return nil, errFormatMismatch(req.Model, c.id, c.format)
		}
	}
	return nil, errDecisionWrongFormat(candidates[0], req.Format)
}

func newDecisionTarget(id, upstreamModel string, p providers.Provider, format string) *decisionTarget {
	t := &decisionTarget{providerID: id, provider: p, upstreamModel: upstreamModel}
	if format == models.DecisionFormatOpenAI {
		t.send = p.(providers.DecisionsProvider).CreateDecision
	} else {
		t.send = p.(providers.SystemOneProvider).SystemOne
	}
	return t
}

// decisionFormatOf returns the decision format a built provider speaks. An
// OpenAI-format provider whose ID or base_url names a System One vendor is a
// System One credential saved with the wrong api_format, not an OpenAI one.
func decisionFormatOf(p providers.Provider, id, baseURL string) string {
	if _, ok := p.(providers.SystemOneProvider); ok {
		return models.DecisionFormatSystemOne
	}
	if _, ok := p.(providers.DecisionsProvider); ok && !systemone.IsVendor(id, baseURL) {
		return models.DecisionFormatOpenAI
	}
	return ""
}

// apiFormatDecisionFormat is decisionFormatOf for a provider not built yet:
// a System One api_format builds a System One provider, "openai" the only
// provider that serves OpenAI Decisions.
func apiFormatDecisionFormat(apiFormat, id, baseURL string) string {
	switch {
	case providers.IsSystemOneFormat(apiFormat):
		return models.DecisionFormatSystemOne
	case apiFormat == "openai" && !systemone.IsVendor(id, baseURL):
		return models.DecisionFormatOpenAI
	default:
		return ""
	}
}

// listsModel reports whether a provider's model list has the requested model,
// as written or without a leading "<providerID>/".
func listsModel(registered []string, model, providerID string) bool {
	bare := stripProviderPrefix(model, providerID)
	for _, m := range registered {
		if m == model || (bare != model && m == bare) {
			return true
		}
	}
	return false
}

// stripProviderPrefix removes a leading "<providerID>/" from model, matching
// the ID case-insensitively. Only that one prefix goes: a vendor whose own
// model IDs contain a slash keeps them.
func stripProviderPrefix(model, providerID string) string {
	if prefix, rest, ok := strings.Cut(model, "/"); ok && strings.EqualFold(prefix, providerID) {
		return rest
	}
	return model
}

// decisionVendor guesses whose key a model needs, for the message that tells
// the caller to add it.
func decisionVendor(model string) string {
	lower := strings.ToLower(model)
	prefix, bare, ok := strings.Cut(lower, "/")
	if !ok {
		prefix, bare = "", lower
	}
	switch {
	case prefix == "openrouter":
		return "OpenRouter"
	case strings.HasPrefix(prefix, "typesafe") || bare == "jev" || strings.HasPrefix(bare, "jev-"):
		return "TypeSafe"
	case strings.HasPrefix(prefix, "perplexity") || strings.HasPrefix(bare, "pplx-"):
		return "Perplexity"
	case prefix == "openai" || strings.HasPrefix(bare, "gpt-"):
		return "OpenAI"
	default:
		return "decision provider"
	}
}

// orgProviderVendor names whose key an org provider holds, as decisionVendor
// names a model's, from its ID or base_url; "" when they say nothing.
func orgProviderVendor(id, baseURL string) string {
	if d, err := systemone.DialectFor(id, baseURL); err == nil && d.Name != systemone.Generic.Name {
		return d.Vendor
	}
	if strings.EqualFold(id, providers.DecisionDialectOpenAI) {
		return "OpenAI"
	}
	return ""
}

func errBYOKRequired(message string) *models.APIError {
	return &models.APIError{Status: http.StatusForbidden, Type: models.ErrTypePermission, Code: models.CodeBYOKRequired, Message: message}
}

func errProviderKeyHeaderNotAllowed() *models.APIError {
	return models.ErrBadRequest(models.CodeProviderKeyHeaderNotAllowed,
		models.ProviderKeyHeader+" is accepted only from internal callers. Save your provider key under Gateway > Providers instead.")
}

func errDecisionNotConfigured(model string) *models.APIError {
	return &models.APIError{
		Status: http.StatusForbidden,
		Type:   models.ErrTypePermission,
		Code:   models.CodeDecisionProviderNotConfigured,
		Message: fmt.Sprintf("No provider in your organization serves %q. Add your %s key under Gateway > Providers.",
			model, decisionVendor(model)),
	}
}

// errDecisionModelNotListed refuses a model the org's provider holds the key
// for but leaves out of its model list. The code is the not-configured one:
// either way the fix is under Gateway > Providers.
func errDecisionModelNotListed(model, providerID, vendor string) *models.APIError {
	holds := "a key"
	if vendor != "" {
		holds = "your " + vendor + " key"
	}
	return &models.APIError{
		Status: http.StatusForbidden,
		Type:   models.ErrTypePermission,
		Code:   models.CodeDecisionProviderNotConfigured,
		Message: fmt.Sprintf("Provider %q has %s but does not list %q. Add the model to it under Gateway > Providers.",
			providerID, holds, stripProviderPrefix(model, providerID)),
	}
}

func errDecisionWrongFormat(c decisionCandidate, want string) *models.APIError {
	saved := ""
	if c.apiFormat != "" {
		saved = fmt.Sprintf(" is saved with api_format %q, which", c.apiFormat)
	}
	var message string
	if want == models.DecisionFormatOpenAI {
		message = fmt.Sprintf("Provider %q%s does not serve OpenAI Decisions. OpenAI Decisions need an openai provider; System One models go to /v1/systemone.", c.id, saved)
	} else {
		message = fmt.Sprintf("Provider %q%s does not serve System One decisions. Edit it under Gateway > Providers and choose System One (api_format systemone).", c.id, saved)
	}
	return &models.APIError{Status: http.StatusForbidden, Type: models.ErrTypePermission, Code: models.CodeDecisionProviderWrongFormat, Message: message}
}

// errFormatMismatch refuses a body whose format the resolved provider does
// not speak. Nothing translates between the formats, so the hint names the
// route and shape the provider does take.
func errFormatMismatch(model, providerID, providerFormat string) *models.APIError {
	hint := "send questions as an object keyed by question id to /v1/systemone"
	name := "System One"
	if providerFormat == models.DecisionFormatOpenAI {
		hint = "send questions as an array to /v1/decisions"
		name = "OpenAI Decisions"
	}
	return &models.APIError{
		Status: http.StatusUnprocessableEntity,
		Type:   models.ErrTypeInvalidRequest,
		Code:   models.CodeFormatMismatch,
		Message: fmt.Sprintf("Model %q is served by provider %q in the %s format: %s. The gateway does not translate between decision formats.",
			model, providerID, name, hint),
	}
}

// keyedDecisionProviders holds the providers built for internal callers' own
// keys, so each call does not open a new connection pool. An entry is found by
// a SHA-256 of the dialect, base URL and key: the key is never a map key or a
// log field, and is kept only inside the provider that sends it.
type keyedDecisionProviders struct {
	mu        sync.Mutex
	providers map[[sha256.Size]byte]*keyedDecisionProvider
	// sweep drops idle entries when no call comes to do it; nil while the
	// cache is empty.
	sweep *time.Timer
	// now is time.Now, replaced in tests.
	now func() time.Time
}

type keyedDecisionProvider struct {
	provider providers.Provider
	lastUsed time.Time
}

// maxKeyedDecisionProviders bounds the cache; past it the least recently used
// entry is dropped. An entry idle for keyedDecisionIdleTTL is dropped too, by
// the next call or within another TTL by the sweep, so a key used for one call
// isn't kept in memory until 256 others push it out.
const (
	maxKeyedDecisionProviders = 256
	keyedDecisionIdleTTL      = 10 * time.Minute
)

func (c *keyedDecisionProviders) clock() time.Time {
	if c.now != nil {
		return c.now()
	}
	return time.Now()
}

func (c *keyedDecisionProviders) get(dialect, baseURL, apiKey string) (providers.Provider, error) {
	sum := sha256.Sum256([]byte(dialect + "\x00" + baseURL + "\x00" + apiKey))

	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.clock()
	c.dropIdle(now)
	if entry, ok := c.providers[sum]; ok {
		entry.lastUsed = now
		return entry.provider, nil
	}
	p, err := providers.NewKeyedDecisionProvider(dialect, baseURL, apiKey)
	if err != nil {
		return nil, err
	}
	if c.providers == nil {
		c.providers = make(map[[sha256.Size]byte]*keyedDecisionProvider)
	}
	if len(c.providers) >= maxKeyedDecisionProviders {
		var oldestKey [sha256.Size]byte
		var oldest *keyedDecisionProvider
		for key, entry := range c.providers {
			if oldest == nil || entry.lastUsed.Before(oldest.lastUsed) {
				oldestKey, oldest = key, entry
			}
		}
		oldest.provider.Close()
		delete(c.providers, oldestKey)
	}
	c.providers[sum] = &keyedDecisionProvider{provider: p, lastUsed: now}
	if c.sweep == nil {
		c.sweep = time.AfterFunc(keyedDecisionIdleTTL, c.sweepIdle)
	}
	return p, nil
}

// dropIdle drops the entries idle past the TTL. Closing only drops idle
// connections; a call in flight finishes. The caller holds c.mu.
func (c *keyedDecisionProviders) dropIdle(now time.Time) {
	for key, entry := range c.providers {
		if now.Sub(entry.lastUsed) > keyedDecisionIdleTTL {
			entry.provider.Close()
			delete(c.providers, key)
		}
	}
}

// sweepIdle drops idle entries when no call has, and runs again while any are
// left.
func (c *keyedDecisionProviders) sweepIdle() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.dropIdle(c.clock())
	if len(c.providers) == 0 {
		c.sweep = nil
	} else if c.sweep != nil {
		c.sweep.Reset(keyedDecisionIdleTTL)
	}
}

// size is how many providers the cache holds.
func (c *keyedDecisionProviders) size() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.providers)
}
