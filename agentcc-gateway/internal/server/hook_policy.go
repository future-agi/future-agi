package server

import (
	"context"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// headerModelDeprecated tells the caller the model it was served expires on
// the date it carries (eligibility rule 4).
const headerModelDeprecated = "x-agentcc-model-deprecated"

// codeModelNotPermitted is the error code of an explicit model eligibility
// refuses, with the rule's code in metadata.reason.
const codeModelNotPermitted = "model_not_permitted"

// Verdict is why a model on a provider is not eligible for a request. A nil
// *Verdict means eligible.
type Verdict struct {
	// Code is the rejection code: an auto rejection's reason, and
	// metadata.reason of a refused explicit route.
	Code    string
	Message string
	// Status is the HTTP status of a refused explicit route; 0 means 403.
	Status int
}

// apiError is the response to an explicit route the verdict refuses: 403
// model_not_permitted with the rule's code in metadata.reason, except an
// expired model (410 model_expired), a provider filter nothing matches (404
// no_provider_matches), and a routing preference or server tool the route
// cannot honour (400), which keep their own codes.
func (v *Verdict) apiError() *models.APIError {
	status := v.Status
	if status == 0 {
		status = http.StatusForbidden
	}
	errType, code := models.ErrTypePermission, codeModelNotPermitted
	switch status {
	case http.StatusNotFound, http.StatusGone:
		errType, code = models.ErrTypeNotFound, v.Code
	case http.StatusBadRequest:
		// A routing preference or a server tool the route cannot honour.
		errType, code = models.ErrTypeInvalidRequest, v.Code
	}
	return &models.APIError{Status: status, Type: errType, Code: code, Message: v.Message,
		Metadata: map[string]string{"reason": v.Code}}
}

// checkEligibility is part of call-order step 11: whether model on
// providerID may serve the request, by the eligibility engine (the key ACL,
// the org's provider and managed allow and deny lists, model state, data
// policy, request constraints). resolveRoute checks the route with it,
// explicit or auto-chosen, AnthropicMessages every routed /v1/messages
// request, and buildAutoPool every auto candidate (checkAutoCandidate).
// A route it allows takes the verdict's endpoint set,
// effective data policy and deprecation header. A request still naming the
// literal auto here (a provider lock skips auto routing) is judged as an
// auto candidate and takes nothing. The org's provider lock and data policy
// leave the provider of a platform run as it is (platformRunServedBy). Keep
// observeHookAt as its first call.
func (h *Handlers) checkEligibility(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, selected ...providers.Provider) *Verdict {
	h.observeHookAt(hookCheckEligibility, rc, providerID, model)
	auto := routing.IsAutoModel(rc.Model)
	aclModel := model
	if !auto {
		aclModel = rc.Model // the explicit route: the model the caller asked for
	}
	judged := orgCfg
	if h.platformRunServedBy(rc, orgCfg, providerID) {
		judged = orgCfg.WithoutProviderRules()
	}
	v := h.judge(rc, judged, providerID, model, aclModel, auto, selected...)
	if !v.OK {
		return refusal(&v)
	}
	if !auto {
		h.applyVerdict(rc, &v)
	}
	h.noteEndedModel(rc, orgCfg, providerID, model)
	return nil
}

// checkManagedModalityEligibility enforces the same eligibility verdict and
// endpoint-set/data-policy pinning as checkEligibility for single-shot non-chat
// modalities (embeddings, images, audio, rerank) that do not run a model
// fallback chain.
func (h *Handlers) checkManagedModalityEligibility(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, selected ...providers.Provider) *Verdict {
	h.observeHookAt(hookCheckEligibility, rc, providerID, model)
	judged := orgCfg
	if h.platformRunServedBy(rc, orgCfg, providerID) {
		judged = orgCfg.WithoutProviderRules()
	}
	v := h.judge(rc, judged, providerID, model, rc.Model, false, selected...)
	if !v.OK {
		return refusal(&v)
	}
	h.applyVerdict(rc, &v)
	h.noteEndedModel(rc, orgCfg, providerID, model)
	return nil
}

// checkAutoCandidate is checkEligibility for one auto candidate, which takes
// nothing from the verdict, since it may not be chosen. model is the model
// the candidate is sent upstream as, on which every rule but the key's model
// ACL is judged; aclModel is the candidate's own id, which auto answers with
// and rc.Model becomes, on which the key's model ACL is judged, as on an
// explicit route. They differ for a listed provider-prefixed managed model
// ("openrouter/x-ai/grok-5", sent as "x-ai/grok-5"). Keep observeHookAt as
// its first call.
func (h *Handlers) checkAutoCandidate(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model, aclModel string) *Verdict {
	h.observeHookAt(hookCheckEligibility, rc, providerID, model)
	if v := h.judge(rc, orgCfg, providerID, model, aclModel, true); !v.OK {
		return refusal(&v)
	}
	return nil
}

// refusal is the Verdict of an engine verdict that refuses the candidate.
func refusal(v *eligibility.Verdict) *Verdict {
	return &Verdict{Code: v.Code, Message: v.Reason, Status: eligibility.StatusFor(v.Code)}
}

// fallbackHopAllowed is part of call-order step 14: whether the request may
// move on to model on providerID after an attempt failed. The hop is judged
// by the same engine as the route it falls back from, and an allowed hop
// takes its own endpoint set and data policy. A refused hop is never
// dispatched: failoverHops.next records it as a skipped attempt (reason
// policy). Keep observeHookAt as its first call.
//
// After a provider_busy refusal (rc.Billing.BusyCredential) only a hop in the
// same billing mode is allowed: a busy entry is the gateway's own admission,
// and must never move the request onto credentials billed another way.
func (h *Handlers) fallbackHopAllowed(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, selected ...providers.Provider) bool {
	h.observeHookAt(hookFallbackHopAllowed, rc, providerID, model)
	if rc.ProviderLocked && rc.LockedProvider != "" && providerID != rc.LockedProvider {
		return false
	}
	if h.busyHopChangesMode(rc, providerID) {
		return false
	}
	v := h.judge(rc, orgCfg, providerID, model, model, false, selected...)
	if !v.OK {
		return false
	}
	h.applyVerdict(rc, &v)
	h.noteEndedModel(rc, orgCfg, providerID, model)
	return true
}

// busyHopChangesMode reports whether a hop to providerID, with the billing
// mode rc carries now (resolveFallbackProvider sets a model fallback's), would
// use another credential type than the attempt that ended provider_busy.
func (h *Handlers) busyHopChangesMode(rc *models.RequestContext, providerID string) bool {
	busy := rc.Billing.BusyCredential
	return busy != "" && h.attemptCredential(orgCredentials(rc), providerID, credentialType(rc)) != busy
}

// judge runs the eligibility engine for model on providerID. The key's
// model ACL is judged on aclModel: on an explicit route the model the caller
// asked for (rc.Model after alias resolution, as the auth plugin judges it),
// else the candidate's or the hop's model. Everything else is judged on the
// model sent upstream.
func (h *Handlers) judge(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model, aclModel string, auto bool, selected ...providers.Provider) eligibility.Verdict {
	snapshot := h.computerUseSnapshot(rc)
	bindings := h.computerUseCandidates(snapshot, rc, orgCfg, providerID, model, auto)
	return h.judgeForComputerUseBindings(rc, orgCfg, providerID, model, aclModel, auto, bindings, computerUseCapabilities(snapshot), selected...)
}

func (h *Handlers) judgeForComputerUseBindings(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model, aclModel string, auto bool, bindings []models.NativeRouteBinding, source *modeldb.ComputerUseCapabilities, selected ...providers.Provider) eligibility.Verdict {
	managed := h.managedCandidate(rc, orgCfg, providerID, auto)
	cat := h.catalog.Load()
	p := h.policyProvider(rc, orgCfg, providerID, model, aclModel, auto, selected...)
	in := h.orgPolicyInput(rc, orgCfg, cat, providerID, model, managed, p)
	in.Aggregator = h.aggregatorProviderFrom(rc, providerID, p)
	in.SupportsThoughtSignatureFallback = providers.SupportsThoughtSignatureFallback(p)
	in.ComputerUse = rc.Routing.ComputerUse
	in.ComputerUseBindings = append([]models.NativeRouteBinding(nil), bindings...)
	in.ComputerUseSource = source
	in.ACLModel = aclModel
	in.Auto = auto
	in.Key = eligibility.KeyACL{
		AllowedModels:    rc.Metadata[metaKeyAllowedModels],
		AllowedProviders: rc.Metadata[metaKeyAllowedProviders],
		Internal:         rc.Metadata["key_type"] == "internal",
	}
	in.Request = rc.Request
	in.ModeRestriction = rc.Billing.ModeRestriction
	// As the operator set it; nil keeps the engine's rule.
	in.ThoughtSignatureModels = h.thoughtSignatureModels
	// The calendar, looked up by the serving provider's host in it.
	in.Shutdowns = h.deprecations
	in.Host = h.deprecationHost(orgCfg, providerID)
	if groups := rc.Metadata["key_access_groups"]; groups != "" && h.accessGroupChecker.IsEnabled() {
		in.Key.Groups, in.Key.GroupCheck = splitCSV(groups), h.accessGroupChecker
	}
	// Judge expiry on the catalog's clock, the one the listing used
	// (managedOffer), so a request is admitted for what the catalog lists.
	// The catalog's clock is the wall clock unless it was configured with
	// one; without a catalog, Now stays unset and Check uses time.Now.
	if h.catalog != nil {
		in.Now = h.catalog.Now()
	}
	v := eligibility.Check(&in)
	if v.OK && managed {
		card, ok := cat.PriceCard(providerID, model, "")
		if !cat.ServesManaged(providerID, model) || !ok || !card.BillableForEndpoint(rc.EndpointType) {
			return eligibility.Verdict{Code: eligibility.CodeManagedModelNotAllowed, Reason: "model " + model + " has no supported price"}
		}
		if h.mixedCatalogueHop(rc, &card) {
			return eligibility.Verdict{Code: eligibility.CodeManagedModelNotAllowed, Reason: "mixed catalogue/token chains are disabled"}
		}
		v.Price = &card
	}
	if v.OK && h.mixedCataloguePlan(rc, orgCfg, v.Price) {
		return eligibility.Verdict{Code: eligibility.CodeManagedModelNotAllowed, Reason: "mixed catalogue/token chains are disabled"}
	}
	return v
}

// orgPolicyInput is the part of the engine's input that the org's own
// provider rules read (eligibility.CheckOrgPolicy), without Aggregator, which
// each caller sets for the instance it judges.
//
// An organization's ZDRAttested and DataRegion attestations describe its own
// contract with the provider and apply only when the call uses the
// organization's credentials (providers.IsOrgInstance). A call served on the
// operator's credentials is judged by the operator's own values from
// config.yaml.
func (h *Handlers) orgPolicyInput(rc *models.RequestContext, orgCfg *tenant.OrgConfig, cat *catalog.Catalog, providerID, model string, managed bool, p providers.Provider) eligibility.Input {
	entry, _ := cat.Get(providerID, model)
	in := eligibility.Input{
		Model:      model,
		ProviderID: providerID,
		Org:        orgCfg,
		Managed:    managed,
		Entry:      entry,
		Prefs:      rc.Routing.Provider,
		Env:        rc.Agent.Env,
	}
	if !managed {
		switch {
		case p != nil && providers.IsOrgInstance(p, rc.Metadata["org_id"]):
			if pc := orgProviderConfig(orgCfg, providerID); pc != nil {
				in.ZDRAttested = pc.ZDRAttested
				in.DataRegion = pc.DataRegion
				if in.DataRegion == "" {
					in.DataRegion = pc.AWSRegion
				}
			}
		case p != nil:
			if h.isOperatorInstance(providerID, p) {
				if op, ok := h.operatorPolicies[providerID]; ok {
					in.ZDRAttested = op.zdrAttested
					in.DataRegion = op.dataRegion
				}
			}
		default:
			if pc := orgProviderConfig(orgCfg, providerID); pc != nil && rc.Metadata["key_type"] != "internal" {
				in.ZDRAttested = pc.ZDRAttested
				in.DataRegion = pc.DataRegion
				if in.DataRegion == "" {
					in.DataRegion = pc.AWSRegion
				}
			} else if op, ok := h.operatorPolicies[providerID]; ok {
				in.ZDRAttested = op.zdrAttested
				in.DataRegion = op.dataRegion
			}
		}
	}
	return in
}

// orgRulesReach reports whether the org's provider lock and data policy hold on
// rc's call: on chat completions and Messages, and on every other endpoint when
// the org extends them (routing.provider_rules_all_endpoints). The callers that
// send a copy of a request (mirror_guard.go), run a queued chat job, which its
// submit judged (server.go), run a scheduled job's failover
// (orgRulesHoldOnFailover), or serve a platform run (platformRunServedBy) ask
// for the wider reach themselves.
func orgRulesReach(rc *models.RequestContext, orgCfg *tenant.OrgConfig) bool {
	if orgCfg.ProviderRulesOnAllEndpoints() {
		return true
	}
	switch rc.EndpointType {
	case "chat", "anthropic_messages", "anthropic_count_tokens":
		return true
	}
	return false
}

// platformRunOutsideOrgRules reports whether rc is an evaluation or a prompt
// run, which the platform sends as a chat call with its own key for the org,
// of an org whose provider rules hold on chat completions and Messages only.
func platformRunOutsideOrgRules(rc *models.RequestContext, orgCfg *tenant.OrgConfig) bool {
	return rc.Metadata[platformByokMetadata] == "true" && !orgCfg.ProviderRulesOnAllEndpoints()
}

// platformRunServedBy reports whether rc is such a run (platformRunOutsideOrgRules)
// and providerID the provider of the org that it was routed to, which serves
// it whatever the org's provider rules say. The rules hold on every other step
// of the run: the choice among the providers of its model, an auto candidate, a
// failover target, a model fallback and a managed provider. The org's other
// limits hold on all of it.
func (h *Handlers) platformRunServedBy(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID string) bool {
	return platformRunOutsideOrgRules(rc, orgCfg) && providerID == rc.Provider && !h.managedCandidate(rc, orgCfg, providerID, false)
}

// orgRulesHoldOnFailover reports whether the org's provider rules hold on the
// targets of a failover that runs on ctx. A scheduled job's failover is judged
// only when the org extends them to every endpoint.
func orgRulesHoldOnFailover(ctx context.Context, orgCfg *tenant.OrgConfig) bool {
	return orgCfg.ProviderRulesOnAllEndpoints() || !isScheduledReplay(ctx)
}

type operatorProviderPolicy struct {
	zdrAttested bool
	dataRegion  string
}

func operatorPoliciesFor(cfg *config.Config) map[string]operatorProviderPolicy {
	if cfg == nil || len(cfg.Providers) == 0 {
		return nil
	}
	policies := make(map[string]operatorProviderPolicy, len(cfg.Providers))
	for id, pc := range cfg.Providers {
		region := pc.DataRegion
		if region == "" {
			region = pc.AWSRegion
		}
		if pc.ZDRAttested || region != "" {
			policies[id] = operatorProviderPolicy{
				zdrAttested: pc.ZDRAttested,
				dataRegion:  region,
			}
		}
	}
	return policies
}

func (h *Handlers) isOperatorInstance(providerID string, p providers.Provider) bool {
	if p == nil || h.registry == nil {
		return false
	}
	gp, ok := h.registry.GetProvider(providerID)
	return ok && gp == p
}

// orgPolicyRefusal holds a call to the org's provider lock and data policy
// where the eligibility engine does not run: an endpoint that is not routed,
// and a failover target. p is the instance that would be called, on
// providerID with model. The refusal is the one an explicit chat route gets.
// It changes nothing on rc: what the engine's verdict sets there
// (applyVerdict) is how a chat attempt is held and paid. An org with neither
// rule ends here at once, and so does a call the rules do not reach
// (orgRulesReach) and one that only removes an object or stops a run
// (onlyRemoves).
func (h *Handlers) orgPolicyRefusal(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, p providers.Provider) *models.APIError {
	if !orgCfg.RestrictsProviders() || !orgRulesReach(rc, orgCfg) || onlyRemoves(rc) {
		return nil
	}
	in := h.orgPolicyInput(rc, orgCfg, h.catalog.Load(), providerID, model, h.managedCandidate(rc, orgCfg, providerID, false), p)
	in.Aggregator = h.aggregatorProviderFrom(rc, providerID, p)
	in.UnpinnedNativePassThrough = rc != nil && rc.Request == nil && rc.EndpointType != "" && rc.EndpointType != "chat" && rc.EndpointType != "anthropic_messages"
	if code, reason := eligibility.CheckOrgPolicy(&in); code != "" {
		return (&Verdict{Code: code, Message: reason}).apiError()
	}
	return nil
}

// ownKeyPolicyRefusal is orgPolicyRefusal for a call that goes out on a
// provider key whatever the request was billed as so far: a mirror copy, or a
// pick among the org's own providers.
func (h *Handlers) ownKeyPolicyRefusal(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, p providers.Provider) *models.APIError {
	if !orgCfg.RestrictsProviders() {
		return nil
	}
	if mode := rc.Metadata["billing_mode"]; mode == billingManaged {
		rc.Metadata["billing_mode"] = billingBYOK
		defer func() { rc.Metadata["billing_mode"] = mode }()
	}
	return h.orgPolicyRefusal(rc, orgCfg, providerID, model, p)
}

// deprecationHost is providerID's host in the model shutdown calendar:
// OpenAI's own API by its name, any other provider by its type, never by its
// gateway ID (providers.DeprecationHost). An
// org's own provider is judged by its own config when it names a base URL or
// a service account, or no configured provider has its ID (as
// OrgProviderCache builds it); otherwise the configured provider's host,
// set at wiring. "" when unknown, so Lookup falls back to the model prefix.
func (h *Handlers) deprecationHost(orgCfg *tenant.OrgConfig, providerID string) string {
	host, configured := h.providerHosts[providerID]
	if pc := orgProviderConfig(orgCfg, providerID); pc != nil && (!configured || pc.BaseURL != "" || pc.ServiceAccountJSON != "") {
		format := providers.EffectiveAPIFormat(providerID, pc.APIFormat, pc.BaseURL)
		return providers.DeprecationHost(providerID, format, pc.BaseURL)
	}
	return host
}

// providerHostsFor is each configured provider's calendar host, from its
// api_format and base URL for a config provider, from its type and the address
// of its model list for a managed one.
func providerHostsFor(cfg *config.Config, registry *providers.Registry) map[string]string {
	hosts := make(map[string]string, len(cfg.Providers))
	for id, pc := range cfg.Providers {
		hosts[id] = providers.DeprecationHost(id, pc.APIFormat, pc.BaseURL)
	}
	if registry != nil {
		for _, mp := range registry.ManagedProviders() {
			if _, ok := hosts[mp.ID]; !ok {
				hosts[mp.ID] = providers.DeprecationHost(mp.ID, mp.Type, mp.CatalogURL)
			}
		}
	}
	return hosts
}

// endedModel is model's entry in the shutdown calendar when it is past its day at
// providerID's host, whether the gateway refuses a call for it or not.
func (h *Handlers) endedModel(orgCfg *tenant.OrgConfig, providerID, model string) (modeldb.Deprecation, bool) {
	if h.deprecations == nil || model == "" {
		return modeldb.Deprecation{}, false
	}
	return h.deprecations.Ended(h.deprecationHost(orgCfg, providerID), strings.TrimPrefix(model, providerID+"/"), h.deprecationNow())
}

// noteEndedModel keeps for providerFailure what the client is told when providerID,
// the attempt's provider, answers that model is gone.
func (h *Handlers) noteEndedModel(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string) {
	rc.Ended = models.EndedModel{}
	d, ended := h.endedModel(orgCfg, providerID, model)
	if ended {
		rc.Ended.Reason = d.Reason()
	}
	if ended || h.endedAtOpenAI(model) {
		rc.Ended.Provider, rc.Ended.At = providerID, goneAt(rc, orgCfg, providerID, model)
	}
}

// shutDownModel is the 410 model_expired answer for model on providerID when
// the calendar says the serving host shut it down, nil otherwise. It is for a
// handler that runs no eligibility (images); routed chat requests get the same
// refusal from eligibility rule 4.
func (h *Handlers) shutDownModel(orgCfg *tenant.OrgConfig, providerID, model string) *models.APIError {
	model = strings.TrimPrefix(model, providerID+"/")
	d, gone := h.deprecations.ShutDown(h.deprecationHost(orgCfg, providerID), model, time.Now())
	if !gone {
		return nil
	}
	return (&Verdict{Code: eligibility.CodeModelExpired, Message: d.Reason(), Status: http.StatusGone}).apiError()
}

// catalogEntry is providerID's catalog entry for model, or nil.
func (h *Handlers) catalogEntry(providerID, model string) *catalog.Model {
	m, _ := h.catalog.Load().Get(providerID, model)
	return m
}

// managedCandidate reports whether an attempt on providerID would be billed
// to the org as managed. A routed request knows (resolution set its billing
// mode); an auto candidate is judged as resolution would judge it: a
// customer key on a managed provider the org holds no credentials for.
// Admission probes ask the same org-scoped managed question without caller
// identity, including when ordinary key auth (and its store) is disabled.
func (h *Handlers) managedCandidate(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID string, auto bool) bool {
	if !auto {
		return rc.Metadata["billing_mode"] == billingManaged
	}
	return (h.keyStore != nil || rc.Metadata["auth_type"] == "internal_service" || rc.Flags.AdmissionDryRun != nil) && rc.Metadata["key_type"] != "internal" &&
		h.registry.IsManaged(providerID) && !orgHasCredentials(orgCfg, providerID)
}

// policyProvider resolves the provider instance that will serve model on
// providerID so data-policy and aggregator checks inspect the actual
// credentials/adapter rather than assuming an enabled org config was chosen.
func (h *Handlers) policyProvider(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model, aclModel string, auto bool, selected ...providers.Provider) providers.Provider {
	var p providers.Provider
	if len(selected) > 0 {
		// A model fallback may deliberately select a different instance under
		// the primary's provider ID. Its resolved pointer wins over markers.
		p = selected[0]
	} else if !auto && rc.Provider == providerID && (rc.Request == nil || rc.Request.Model == model) {
		if pc := orgProviderConfig(orgCfg, providerID); pc != nil {
			p, _ = h.servingProvider(rc)
			if p == nil && rc.Flags.AdmissionDryRun != nil && h.orgProviderCache != nil && rc.Metadata["org_id"] != "" {
				p, _ = h.orgProviderCache.GetOrCreateWithTenantConfig(rc.Metadata["org_id"], providerID, pc.APIKey, pc, true)
			}
		} else if h.registry != nil {
			// A stale cache entry for a now-disabled org provider was not
			// selected by applyOrgProviderOverride.
			p, _ = h.registry.GetProvider(providerID)
		}
	} else {
		// A candidate has not been dispatched. Resolve the same instance its
		// org-model route or provider override would build, including inherited
		// global configuration. Never classify a raw org URL independently of
		// the adapter that will encode the request.
		pc := orgProviderConfig(orgCfg, providerID)
		useOrg := rc.Metadata["key_type"] != "internal"
		if pc != nil {
			_, listed := orgProviderListing(pc, providerID, model)
			mapped, _, mappedOK := orgMappedRoute(orgCfg, aclModel)
			useOrg = useOrg || listed || (mappedOK && mapped == providerID)
		}
		if auto && rc.Metadata["key_type"] == "internal" && h.registry != nil && h.registry.IsManaged(providerID) && managedEndpoint(rc) && h.catalogHas(providerID, model) {
			// autoManagedProvider binds internal keys to the global instance.
			useOrg = false
		}
		if pc != nil && useOrg && h.orgProviderCache != nil && rc.Metadata["org_id"] != "" {
			p, _ = h.orgProviderCache.GetOrCreateWithTenantConfig(rc.Metadata["org_id"], providerID, pc.APIKey, pc, rc.Flags.AdmissionDryRun != nil)
		}
		if p == nil && h.registry != nil {
			p, _ = h.registry.GetProvider(providerID)
		}
	}
	return p
}

// aggregatorProvider asks the serving instance about its wire format. An
// enabled same-ID org config is not evidence that the org instance was chosen:
// an internal key may have resolved the global instance instead.
func (h *Handlers) aggregatorProvider(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model, aclModel string, auto bool, selected ...providers.Provider) bool {
	p := h.policyProvider(rc, orgCfg, providerID, model, aclModel, auto, selected...)
	return h.aggregatorProviderFrom(rc, providerID, p)
}

func (h *Handlers) aggregatorProviderFrom(rc *models.RequestContext, providerID string, p providers.Provider) bool {
	if upstream, ok := p.(interface{ UsesOpenRouter() bool }); ok {
		return upstream.UsesOpenRouter()
	}
	// A real native adapter is authoritative even when a managed descriptor
	// has the same ID. Descriptor-only test/registry seams retain their type.
	if p != nil {
		if _, native := p.(providers.UpstreamModelNamer); native {
			return false
		}
		if providers.IsOrgInstance(p, rc.Metadata["org_id"]) {
			return false
		}
	}
	if h.registry != nil && h.registry.IsManaged(providerID) {
		for _, mp := range h.registry.ManagedProviders() {
			if mp.ID == providerID {
				return mp.Type == openRouterType
			}
		}
	}
	return false
}

// orgProviderConfig is the org's own enabled, credentialed config for
// providerID, or nil.
func orgProviderConfig(orgCfg *tenant.OrgConfig, providerID string) *tenant.ProviderConfig {
	if !orgHasCredentials(orgCfg, providerID) {
		return nil
	}
	return orgCfg.Providers[providerID]
}

// applyVerdict gives an allowed route the verdict's data policy, its
// endpoint set (a managed candidate's ranked eligible endpoints, which the
// aggregator is pinned to and the credit hold is reserved at; none
// otherwise) and, for a deprecated model, the header naming its expiration
// date.
func (h *Handlers) applyVerdict(rc *models.RequestContext, v *eligibility.Verdict) {
	rc.Routing.Effective = v.Effective
	rc.Billing.ReservePrice = v.Price
	// A token primary can reach an inclusive fallback later. Ownership must
	// precede its first I/O, not wait for that fallback's reservation. Keep it
	// sticky across catalogue refreshes and BYOK bridges for this request.
	rc.Billing.OwnedRequired = rc.Billing.OwnedRequired || h.catalog.Load().OwnsManagedAttempts()
	if v.Price != nil {
		rc.Evidence.CatalogSnapshotID = v.Price.SnapshotID
	}
	if v.Deprecated != "" {
		rc.SetResponseHeader(headerModelDeprecated, v.Deprecated)
	}
	set := v.EndpointSet(eligibility.MaxEndpointSet)
	rc.Billing.EndpointMaxOutput, rc.Billing.EndpointContext = eligibility.LowestLimits(set)
	if len(set) == 0 {
		rc.Billing.EndpointSet, rc.Billing.EndpointID, rc.Billing.UpstreamProvider = nil, "", ""
		return
	}
	snapshotID := h.catalog.Load().ID()
	refs := make([]models.EndpointRef, len(set))
	for i, e := range set {
		card := eligibility.PriceCard(e, snapshotID)
		if v.Price != nil {
			card.SnapshotID = v.Price.SnapshotID
			card.Inclusive = v.Price.Inclusive
			card.ExplicitFree = v.Price.ExplicitFree && e.Prices == (catalog.Prices{})
		}
		refs[i] = models.EndpointRef{ID: e.ID, UpstreamProvider: e.UpstreamProvider, ProviderName: e.ProviderName, Price: card}
	}
	rc.Billing.EndpointSet = refs
	rc.Billing.EndpointID, rc.Billing.UpstreamProvider = refs[0].ID, refs[0].UpstreamProvider
}
