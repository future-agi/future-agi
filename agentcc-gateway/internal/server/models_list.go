package server

import (
	"cmp"
	"encoding/json"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ListModels handles GET /v1/models. A key limited to its org's providers
// (orgProvidersOnly: every customer key) lists only what it can call
// (orgModelObjects); any other caller (an internal key, a
// license-authorized request, a gateway without keys) lists every configured
// model, as before.
func (h *Handlers) ListModels(w http.ResponseWriter, r *http.Request) {
	if tuiKey := authpkg.BundleTUIPrincipal(r.Context()); tuiKey != nil {
		if !tuiKey.IsActive() {
			models.WriteError(w, models.ErrUnauthorized("TUI session is inactive, expired, or revoked"))
			return
		}
		list, apiErr := h.bundleTUIModelObjects(tuiKey)
		if apiErr != nil {
			models.WriteError(w, apiErr)
			return
		}
		writeModelList(w, list)
		return
	}
	if key, orgCfg, scoped := h.modelsScope(r); scoped {
		writeModelList(w, h.filterActiveModels(orgCfg, h.mergeAccountPoolModels(r, h.orgModelObjects(key, orgCfg), key)))
		return
	}

	if catParam := r.URL.Query().Get("catalog"); catParam == "frontier" || catParam == "canonical" {
		frontier := modeldb.FrontierCatalog()
		out := make([]models.EnrichedModelObject, 0, len(frontier))
		for _, info := range frontier {
			em := models.EnrichedModelObject{
				ID:      info.ID,
				Object:  "model",
				OwnedBy: info.Provider,
			}
			enrichModelObject(&em, info)
			out = append(out, em)
		}
		writeModelList(w, out)
		return
	}

	key := h.lookupHeaderKey(r)
	orgCfg := h.orgConfigForKey(key)
	enriched := h.unscopedModelObjects(r)

	enriched = append(enriched, h.extraModelObjects(r, enriched)...)
	enriched = h.filterActiveModels(orgCfg, h.mergeAccountPoolModels(r, enriched, key))
	writeModelList(w, enriched)
}

func (h *Handlers) orgConfigForKey(key *authpkg.APIKey) *tenant.OrgConfig {
	if key == nil || h.tenantStore == nil {
		return nil
	}
	orgID := key.Metadata["org_id"]
	if orgID == "" {
		return nil
	}
	return h.tenantStore.Get(orgID)
}

func (h *Handlers) deprecationNow() time.Time {
	if h.catalog != nil {
		return h.catalog.Now()
	}
	return time.Now()
}

func (h *Handlers) isModelShutDown(orgCfg *tenant.OrgConfig, providerID, model string) bool {
	_, gone := h.endedModel(orgCfg, providerID, model)
	return gone
}

func (h *Handlers) filterActiveModels(orgCfg *tenant.OrgConfig, list []models.EnrichedModelObject) []models.EnrichedModelObject {
	if h.deprecations == nil || len(list) == 0 {
		return list
	}
	out := make([]models.EnrichedModelObject, 0, len(list))
	for _, m := range list {
		if h.isModelShutDown(orgCfg, m.OwnedBy, m.ID) {
			continue
		}
		out = append(out, m)
	}
	return out
}

func writeModelList(w http.ResponseWriter, data []models.EnrichedModelObject) {
	resp := models.EnrichedModelListResponse{
		Object: "list",
		Data:   data,
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

// enrichModelObject fills em's mode, limits, prices and capabilities from
// info.
func enrichModelObject(em *models.EnrichedModelObject, info *modeldb.ModelInfo) {
	em.Mode = string(info.Mode)
	em.MaxInputTokens = info.MaxInputTokens
	em.MaxOutputTokens = info.MaxOutputTokens
	if info.DeprecationDate != "" {
		em.Deprecated = true
	}
	if info.Pricing.HasPricing() {
		em.Pricing = &models.ModelPricingAPI{
			InputPerMTokens:       info.Pricing.InputPerMTok(),
			OutputPerMTokens:      info.Pricing.OutputPerMTok(),
			CachedInputPerMTokens: info.Pricing.CachedInputPerMTok(),
		}
	}
	em.Capabilities = &models.ModelCapsAPI{
		Vision:          info.Capabilities.Vision,
		FunctionCalling: info.Capabilities.FunctionCalling,
		Streaming:       info.Capabilities.Streaming,
		ResponseSchema:  info.Capabilities.ResponseSchema,
		PromptCaching:   info.Capabilities.PromptCaching,
		Reasoning:       info.Capabilities.Reasoning,
	}
	if len(info.FallbackProviders) > 0 {
		em.FallbackProviders = append([]string(nil), info.FallbackProviders...)
	}
}

// enrichStatedFreePricing sets explicit $0 pricing on em when em has no
// monetary pricing yet and db records the model as stated-free for
// (model, provider, table).
func enrichStatedFreePricing(em *models.EnrichedModelObject, db *modeldb.ModelDB, model, provider, table string) {
	if em.Pricing != nil || db == nil {
		return
	}
	if db.StatedFree(model, provider, table) {
		em.Pricing = &models.ModelPricingAPI{}
	}
}

// modelsScope reports whether the request's key is limited to its org's
// providers, as the request path decides it (orgProvidersOnly, the same
// decision capabilityRoutes.reachable makes), with the key and its org's
// config.
func (h *Handlers) modelsScope(r *http.Request) (*authpkg.APIKey, *tenant.OrgConfig, bool) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	key := h.lookupHeaderKey(r)
	if key != nil {
		rc.Metadata["key_type"] = key.KeyType
	}
	if !h.orgProvidersOnly(r.Context(), rc) {
		return key, nil, false
	}
	var orgCfg *tenant.OrgConfig
	if key != nil && h.tenantStore != nil {
		orgCfg = h.tenantStore.Get(key.Metadata["org_id"])
	}
	return key, orgCfg, true
}

// orgModelObjects is what a key limited to its org's providers can call:
// the models of the org's own providers that hold credentials and
// that the key's provider and model ACLs allow, described as the org sees
// them (its Model Database overrides and Cost Tracking prices on top of the
// model database, orgdb.Info); "auto"; and the managed catalog when the org
// has opted in to managed models. No operator (global) provider's model is
// listed: chat refuses them to this key.
// unscopedModelObjects returns enriched models from the global registry, merged
// with org-scoped provider models when the request carries a tenant key.
func (h *Handlers) unscopedModelObjects(r *http.Request) []models.EnrichedModelObject {
	allModels := h.registry.ListAllModels()
	db := h.ModelDB()
	quote := h.discoveryQuote(r)

	var orgCfg *tenant.OrgConfig
	if r != nil {
		orgCfg = h.orgConfigForKey(h.lookupHeaderKey(r))
		if scopedModels, ok := h.orgScopedModels(r, allModels); ok {
			allModels = mergeModelObjects(allModels, scopedModels)
		}
	}

	enriched := make([]models.EnrichedModelObject, 0, len(allModels))
	for _, m := range allModels {
		if h.isModelShutDown(orgCfg, m.OwnedBy, m.ID) {
			// Another provider of the name can go on.
			others := h.registry.ProvidersFor(m.ID)
			i := slices.IndexFunc(others, func(id string) bool { return !h.isModelShutDown(orgCfg, id, m.ID) })
			if i < 0 {
				continue
			}
			m.OwnedBy = others[i]
		}
		em := models.EnrichedModelObject{
			ID:      m.ID,
			Object:  m.Object,
			Created: m.Created,
			OwnedBy: m.OwnedBy,
		}
		if db != nil {
			table := quote(m)
			key := db.PriceKey(m.ID, m.OwnedBy, table)
			if info, ok := db.Get(key); ok {
				info = db.WithSourcedPricing(info, key, m.ID, m.OwnedBy, table)
				enrichModelObject(&em, db.OnTable(table).ConnectionPriced(info, m.OwnedBy, m.ID))
			}
			enrichStatedFreePricing(&em, db, m.ID, m.OwnedBy, table)
		}
		enriched = append(enriched, em)
	}
	return enriched
}

// OrgModelObjectsForOrg returns enriched models visible to orgID for admin reads.
// In multi-tenant deployments it inspects orgCfg with strict tenant isolation;
// in single-tenant deployments without tenantStore it falls back to the unscoped registry.
func (h *Handlers) OrgModelObjectsForOrg(r *http.Request, orgID string) []models.EnrichedModelObject {
	if h.tenantStore == nil {
		return h.unscopedModelObjects(r)
	}
	orgCfg := h.tenantStore.Get(orgID)
	if orgCfg == nil {
		return []models.EnrichedModelObject{}
	}
	return h.orgModelObjectsForID(orgID, nil, orgCfg)
}

func (h *Handlers) orgModelObjects(key *authpkg.APIKey, orgCfg *tenant.OrgConfig) []models.EnrichedModelObject {
	orgID := ""
	if key != nil {
		orgID = key.Metadata["org_id"]
	}
	return h.orgModelObjectsForID(orgID, key, orgCfg)
}

func (h *Handlers) orgModelObjectsForID(orgID string, key *authpkg.APIKey, orgCfg *tenant.OrgConfig) []models.EnrichedModelObject {
	var out []models.EnrichedModelObject
	seen := map[string]bool{}
	if orgCfg != nil {
		servable, unservable := orgProviderIDs(orgCfg)
		// Filter servable by key provider ACL.
		allowedServable := make([]string, 0, len(servable))
		for _, id := range servable {
			if keyAllowsProvider(key, id) {
				allowedServable = append(allowedServable, id)
			}
		}
		allIDs := append(append([]string(nil), servable...), unservable...)
		db := h.ModelDB()
		for _, providerID := range allIDs {
			if !keyAllowsProvider(key, providerID) {
				continue
			}
			pc := orgCfg.Providers[providerID]
			providerModels := []string(nil)
			if pc != nil {
				providerModels = pc.Models
			}
			// Vercel's public catalog is the bounded fallback for an org key
			// saved without explicit model IDs. Normal org providers still
			// require their pushed Models list; we do not assume arbitrary
			// unlisted IDs are routable.
			var vercel *catalog.Snapshot
			if config.IsVercel(providerID) && h.catalog != nil {
				vercel = vercelCatalog(h.catalog.Load(), providerID)
			}
			if len(providerModels) == 0 && pc != nil && pc.HasCredentials() && vercel != nil {
				for _, model := range vercel.Sorted() {
					providerModels = append(providerModels, model.ID)
				}
			}
			for _, m := range providerModels {
				if m == "" {
					continue
				}
				displayID, allowed := resolveAllowedModelID(key, providerID, m)
				if !allowed {
					continue
				}
				if seen[displayID] {
					continue
				}
				owner := providerID
				// A prefixed model like "anthropic/claude-sonnet-5-5" routes to
				// the servable org provider whose prefix matches and lists it.
				if displayID == m {
					if prefix, bare, ok := strings.Cut(m, "/"); ok && prefix != "" && bare != "" {
						for _, sid := range allowedServable {
							if sid == prefix {
								for _, sm := range orgCfg.Providers[sid].Models {
									if orgModelMatches(sm, m, sid) {
										owner = sid
										break
									}
								}
								break
							}
						}
					}
				}
				if h.isModelShutDown(orgCfg, owner, m) {
					continue
				}
				seen[displayID] = true
				em := models.EnrichedModelObject{ID: displayID, Object: "model", OwnedBy: owner}
				var base *modeldb.ModelInfo
				var table string
				if db != nil {
					lookupOrgID := orgID
					if lookupOrgID == "" && key != nil {
						lookupOrgID = key.Metadata["org_id"]
					}
					table = h.priceTableName(lookupOrgID, owner)
					priceKey := db.PriceKey(m, owner, table)
					if table != "" {
						base, _ = db.Get(priceKey)
					}
					if base == nil {
						priceKey = db.PriceKey(m, owner, "")
						base, _ = db.ForProvider(owner, m)
					}
					base = db.WithSourcedPricing(base, priceKey, m, owner, table)
					base = db.OnTable(table).ConnectionPriced(base, owner, m)
				}
				if info, _ := orgdb.Info(orgCfg, owner, m, base, true); info != nil {
					enrichModelObject(&em, info)
				}
				// Vercel states the kind of each of its models. On its own rows that
				// wins over the price table, which can file the model as another kind.
				if vercel != nil && (owner == providerID || em.Mode == "") {
					listed := vercel.Models[m]
					if listed == nil {
						listed = vercel.Models[strings.TrimPrefix(m, providerID+"/")]
					}
					if listed != nil && listed.Mode != "" {
						em.Mode = string(listed.Mode)
					}
				}
				enrichStatedFreePricing(&em, db, m, owner, table)
				out = append(out, em)
			}
		}
	}
	if auto := routing.AutoModelNames[0]; !seen[auto] && (key == nil || key.CanAccessModel(auto)) {
		seen[auto] = true
		out = append(out, models.EnrichedModelObject{ID: auto, Object: "model", OwnedBy: "agentcc", Mode: "chat"})
	}
	if h.catalog != nil && orgCfg.ManagedModelsEnabled() {
		for _, entry := range h.managedModelEntries(orgCfg) {
			m := entry.model
			if !keyAllowsProvider(key, entry.providerID) {
				continue
			}
			displayID, allowed := resolveAllowedModelID(key, entry.providerID, m.ID)
			if !allowed || seen[displayID] {
				continue
			}
			seen[displayID] = true
			ov := orgdb.Override(orgCfg, entry.providerID, m.ID)
			m.ID = displayID
			applyOrgLimitsAndSwitches(&m, ov)
			out = append(out, m)
		}
	}
	return out
}

// vercelCatalog is Vercel's catalog: the one kept for providerID, else the one kept under
// another name, and nil without one.
func vercelCatalog(cat *catalog.Catalog, providerID string) *catalog.Snapshot {
	if cat == nil {
		return nil
	}
	var found *catalog.Snapshot
	for _, snap := range cat.Snapshots() {
		if strings.EqualFold(snap.ProviderID, providerID) {
			found = snap
			break
		}
		if found == nil && (config.IsVercel(snap.ProviderID) || snap.CatalogSource == catalog.SourceVercel) {
			found = snap
		}
	}
	return found
}

// vercelKeyServing is the org's usable Vercel key that has no model list of its own and
// whose catalog has model, by its id or behind the "<provider>/" prefix: the key's ID (the
// smallest of several that excluded does not name) and the catalog's id of the model. Such
// a key is listed with that catalog (orgModelObjectsForID), so a call of a listed model
// runs on it.
func (h *Handlers) vercelKeyServing(orgCfg *tenant.OrgConfig, model string, excluded map[string]bool) (string, string) {
	if orgCfg == nil || h.catalog == nil {
		return "", ""
	}
	var bestID, bestModel string
	for providerID, pcfg := range orgCfg.Providers {
		if !config.IsVercel(providerID) || excluded[providerID] || (bestID != "" && providerID >= bestID) ||
			!orgProviderUsable(pcfg) || len(pcfg.Models) > 0 {
			continue
		}
		snap := vercelCatalog(h.catalog.Load(), providerID)
		if snap == nil {
			continue
		}
		if m := snap.Models[model]; m != nil {
			bestID, bestModel = providerID, m.ID
			continue
		}
		if prefix, bare, ok := strings.Cut(model, "/"); ok && strings.EqualFold(prefix, providerID) {
			if m := snap.Models[bare]; m != nil {
				bestID, bestModel = providerID, m.ID
			}
		}
	}
	return bestID, bestModel
}

// applyOrgLimitsAndSwitches puts ov's token limits and capability switches on
// a managed model's listing: the validation plugin holds the org's managed
// calls to them. Its prices are left alone: a managed call is billed at
// FutureAGI's catalog price.
func applyOrgLimitsAndSwitches(em *models.EnrichedModelObject, ov *tenant.ModelOverrideOrgConfig) {
	if ov == nil {
		return
	}
	if n := orgdb.MaxInputTokens(ov); n > 0 {
		em.MaxInputTokens = n
	}
	if n := orgdb.MaxOutputTokens(ov); n > 0 {
		em.MaxOutputTokens = n
	}
	c := ov.Capabilities
	if c == nil || em.Capabilities == nil {
		return
	}
	caps := *em.Capabilities // the listing's own copy
	for _, s := range []struct {
		from *bool
		to   *bool
	}{
		{c.Vision, &caps.Vision}, {c.FunctionCalling, &caps.FunctionCalling}, {c.Streaming, &caps.Streaming},
		{c.ResponseSchema, &caps.ResponseSchema}, {c.PromptCaching, &caps.PromptCaching}, {c.Reasoning, &caps.Reasoning},
	} {
		if s.from != nil {
			*s.to = *s.from
		}
	}
	em.Capabilities = &caps
}

func (h *Handlers) orgScopedModels(r *http.Request, global ...[]models.ModelObject) ([]models.ModelObject, bool) {
	if h.tenantStore == nil || h.keyStore == nil {
		return nil, false
	}
	rawKey := ""
	if authHeader := r.Header.Get("Authorization"); strings.HasPrefix(authHeader, "Bearer ") {
		rawKey = strings.TrimPrefix(authHeader, "Bearer ")
	} else if apiKey := r.Header.Get("x-api-key"); apiKey != "" {
		rawKey = apiKey
	}
	if rawKey == "" {
		return nil, false
	}
	ki := h.keyStore.Snapshot(h.keyStore.Lookup(rawKey))
	if ki == nil {
		return nil, false
	}
	orgID := ki.Metadata["org_id"]
	if orgID == "" {
		return nil, false
	}
	orgCfg := h.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Providers == nil {
		return nil, false
	}

	globalIDs := make(map[string]bool)
	if len(global) > 0 {
		for _, m := range global[0] {
			globalIDs[m.ID] = true
		}
	}
	servable, unservable := orgProviderIDs(orgCfg)
	seen := make(map[string]bool)
	result := make([]models.ModelObject, 0)
	for _, providerName := range append(servable, unservable...) {
		pc := orgCfg.Providers[providerName]
		for _, modelID := range pc.Models {
			if seen[modelID] {
				continue
			}
			if !pc.HasCredentials() && globalIDs[modelID] {
				continue
			}
			seen[modelID] = true
			result = append(result, models.ModelObject{
				ID:      modelID,
				Object:  "model",
				OwnedBy: providerName,
			})
		}
	}
	if len(result) == 0 {
		return nil, false
	}
	return result, true
}

// GetModel handles GET /v1/models/{model...}.
func (h *Handlers) GetModel(w http.ResponseWriter, r *http.Request) {
	modelID := r.URL.Query().Get("model")
	if modelID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model ID is required"))
		return
	}

	if tuiKey := authpkg.BundleTUIPrincipal(r.Context()); tuiKey != nil {
		if !tuiKey.IsActive() {
			models.WriteError(w, models.ErrUnauthorized("TUI session is inactive, expired, or revoked"))
			return
		}
		list, apiErr := h.bundleTUIModelObjects(tuiKey)
		if apiErr != nil {
			models.WriteError(w, apiErr)
			return
		}
		for _, m := range list {
			if m.ID == modelID || (m.OwnedBy != "" && m.OwnedBy+"/"+m.ID == modelID) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				json.NewEncoder(w).Encode(m)
				return
			}
		}
		models.WriteError(w, models.ErrNotFound("model_not_found", "Model '"+modelID+"' not found"))
		return
	}

	if key, orgCfg, scoped := h.modelsScope(r); scoped {
		orgModels := h.filterActiveModels(orgCfg, h.mergeAccountPoolModels(r, h.orgModelObjects(key, orgCfg), key))
		for _, m := range orgModels {
			if m.ID == modelID {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				json.NewEncoder(w).Encode(m)
				return
			}
		}
		for _, m := range orgModels {
			if m.OwnedBy != "" && m.OwnedBy+"/"+m.ID == modelID {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				json.NewEncoder(w).Encode(m)
				return
			}
		}
		models.WriteError(w, models.ErrNotFound("model_not_found", "Model '"+modelID+"' not found"))
		return
	}

	orgCfg := h.orgConfigForKey(h.lookupHeaderKey(r))
	allModels := h.registry.ListAllModels()
	if scopedModels, ok := h.orgScopedModels(r, allModels); ok {
		allModels = mergeModelObjects(allModels, scopedModels)
	}
	if h.deprecations != nil {
		active := make([]models.ModelObject, 0, len(allModels))
		for _, m := range allModels {
			if !h.isModelShutDown(orgCfg, m.OwnedBy, m.ID) {
				active = append(active, m)
			}
		}
		allModels = active
	}
	db := h.ModelDB()
	quote := h.discoveryQuote(r)
	enrich := func(m models.ModelObject) models.EnrichedModelObject {
		em := models.EnrichedModelObject{
			ID:      m.ID,
			Object:  m.Object,
			Created: m.Created,
			OwnedBy: m.OwnedBy,
		}
		if db != nil {
			table := quote(m)
			key := db.PriceKey(m.ID, m.OwnedBy, table)
			if info, ok := db.Get(key); ok {
				info = db.WithSourcedPricing(info, key, m.ID, m.OwnedBy, table)
				enrichModelObject(&em, db.OnTable(table).ConnectionPriced(info, m.OwnedBy, m.ID))
			}
			enrichStatedFreePricing(&em, db, m.ID, m.OwnedBy, table)
		}
		return em
	}

	for _, m := range allModels {
		if m.ID == modelID {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(enrich(m))
			return
		}
	}
	for _, m := range allModels {
		if m.OwnedBy != "" && m.OwnedBy+"/"+m.ID == modelID {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(enrich(m))
			return
		}
	}

	models.WriteError(w, models.ErrNotFound("model_not_found", "Model '"+modelID+"' not found"))
}

// managedProviderLabel is the white-labeled external owner/provider identifier
// exposed to callers for managed catalog models and managed upstream errors so
// internal managed vendor names never leak.
const managedProviderLabel = "future_agi"

type managedModelEntry struct {
	providerID string
	model      models.EnrichedModelObject
}

// managedModelObjects lists the managed catalog for /v1/models, priced as the
// org pays for it. Only callable listings with supported current model and
// endpoint prices are offered (catalog.ServesManaged).
func (h *Handlers) managedModelObjects(orgs ...*tenant.OrgConfig) []models.EnrichedModelObject {
	entries := h.managedModelEntries(orgs...)
	out := make([]models.EnrichedModelObject, len(entries))
	for i, entry := range entries {
		out[i] = entry.model
	}
	return out
}

func (h *Handlers) managedModelEntries(orgs ...*tenant.OrgConfig) []managedModelEntry {
	var org *tenant.OrgConfig
	if len(orgs) > 0 {
		org = orgs[0]
	}
	cat := h.catalog.Load()
	if cat == nil {
		return nil
	}
	factor := 1 + h.managedMarkupPercent/100
	var out []managedModelEntry
	for _, snap := range cat.Snapshots() {
		for _, m := range snap.Sorted() {
			listing := catalog.Listing{ProviderID: snap.ProviderID, Source: snap.CatalogSource, Model: m}
			verdict, ok := managedOffer(listing, org, h.catalog.Now(), len(orgs) == 0, h)
			if !ok || h.isModelShutDown(org, snap.ProviderID, m.ID) {
				continue
			}
			price := cheapestOfferPrices(offerEndpoints(listing, &verdict))
			if price == nil {
				continue
			}
			em := models.EnrichedModelObject{
				ID:              m.ID,
				Object:          "model",
				Created:         m.Created,
				OwnedBy:         managedProviderLabel,
				Mode:            string(cmp.Or(m.Mode, modeldb.ModeChat)),
				MaxInputTokens:  m.ContextLength,
				MaxOutputTokens: m.MaxOutputTokens,
			}
			info := m.ModelInfo(m.ID, snap.ProviderID)
			var cachedPtr *float64
			if price.CacheRead > 0 {
				v := roundPrice(price.CacheRead * 1e6 * factor)
				cachedPtr = &v
			}
			em.Pricing = &models.ModelPricingAPI{
				InputPerMTokens:       roundPrice(price.Prompt * 1e6 * factor),
				OutputPerMTokens:      roundPrice(price.Completion * 1e6 * factor),
				CachedInputPerMTokens: cachedPtr,
			}
			em.GenerationPricing = generationPrice(m, snap.CatalogSource)
			if q := m.InclusivePrice(snap.CatalogSource); q != nil && (q.Generation != "" || q.RouterUniverse != "") {
				em.Pricing = nil
			}
			em.Capabilities = &models.ModelCapsAPI{
				Vision:          info.Capabilities.Vision,
				FunctionCalling: info.Capabilities.FunctionCalling,
				Streaming:       true,
				ResponseSchema:  info.Capabilities.ResponseSchema,
				PromptCaching:   info.Capabilities.PromptCaching,
				Reasoning:       info.Capabilities.Reasoning,
			}
			out = append(out, managedModelEntry{providerID: snap.ProviderID, model: em})
		}
	}
	return out
}

// extraModelObjects adds to /v1/models what the gateway serves beyond its
// configured models: "auto", and the managed catalog for a key whose org has
// opted in.
func (h *Handlers) extraModelObjects(r *http.Request, listed []models.EnrichedModelObject) []models.EnrichedModelObject {
	seen := make(map[string]bool, len(listed))
	for _, m := range listed {
		seen[m.ID] = true
	}
	var out []models.EnrichedModelObject
	key := h.lookupHeaderKey(r)
	if auto := routing.AutoModelNames[0]; !seen[auto] && (key == nil || key.CanAccessModel(auto)) {
		out = append(out, models.EnrichedModelObject{ID: auto, Object: "model", OwnedBy: "agentcc", Mode: "chat"})
	}
	if h.catalog == nil || !h.keyHasManagedModels(r) {
		return out
	}
	for _, m := range h.managedModelObjects() {
		if !seen[m.ID] {
			out = append(out, m)
		}
	}
	return out
}

// keyHasManagedModels reports whether the request's key belongs to an org
// that has opted in to managed models.
func (h *Handlers) keyHasManagedModels(r *http.Request) bool {
	if h.tenantStore == nil || h.keyStore == nil {
		return false
	}
	rawKey := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	if rawKey == "" {
		rawKey = r.Header.Get("x-api-key")
	}
	ki := h.keyStore.Snapshot(h.keyStore.Lookup(rawKey))
	if ki == nil || ki.Metadata["org_id"] == "" {
		return false
	}
	return h.tenantStore.Get(ki.Metadata["org_id"]).ManagedModelsEnabled()
}

func mergeModelObjects(globalModels, orgModels []models.ModelObject) []models.ModelObject {
	if len(orgModels) == 0 {
		return globalModels
	}
	merged := append([]models.ModelObject{}, globalModels...)
	indexByID := make(map[string]int, len(merged))
	for i, model := range merged {
		indexByID[model.ID] = i
	}
	for _, model := range orgModels {
		if idx, ok := indexByID[model.ID]; ok {
			merged[idx] = model
			continue
		}
		indexByID[model.ID] = len(merged)
		merged = append(merged, model)
	}
	return merged
}

func (h *Handlers) discoveryQuote(r *http.Request) func(models.ModelObject) string {
	var orgID, keyType string
	var cfg *tenant.OrgConfig
	if key := h.lookupHeaderKey(r); key != nil && h.tenantStore != nil {
		orgID, keyType = key.Metadata["org_id"], key.KeyType
		cfg = h.tenantStore.Get(orgID)
	}
	orgOnly := h.orgProvidersOnlyForKeyType(r.Context(), keyType)
	type instance struct{ org, provider string }
	tables := make(map[instance]string)
	return func(m models.ModelObject) string {
		id := instance{provider: m.OwnedBy}
		if cfg != nil {
			pc := cfg.Providers[m.OwnedBy]
			if pc != nil && pc.Enabled && (orgOnly || pc.HasCredentials() && (keyType != "internal" || orgProviderListsModel(pc, m.ID))) {
				id.org = orgID
			}
		}
		if table, ok := tables[id]; ok {
			return table
		}
		tables[id] = h.priceTableName(id.org, id.provider)
		return tables[id]
	}
}

func orgProviderListsModel(pc *tenant.ProviderConfig, model string) bool {
	if pc == nil {
		return false
	}
	for _, m := range pc.Models {
		if m == model || strings.HasSuffix(model, "/"+m) {
			return true
		}
	}
	return false
}

func bundleModelOwner(spec catalog.BundleModelSpec) string {
	for _, alias := range spec.Aliases {
		if vendor, _, ok := strings.Cut(alias, "/"); ok && vendor != "" {
			return vendor
		}
	}
	return "agentcc"
}

func bundlePolicyAllowsModelListing(pol catalog.BundleTierPolicy, spec catalog.BundleModelSpec) bool {
	if !pol.AllowsModel(spec) {
		return false
	}
	if spec.Class == catalog.BundleClassFrontier {
		return pol.AllowsFrontier()
	}
	return pol.IsTasteTier || pol.MonthlyCapMicros(spec) > 0
}

func bundleAllowedModelIDs(pol catalog.BundleTierPolicy) []string {
	ids := []string{routing.AutoModelNames[0]}
	for _, spec := range catalog.BundleModels() {
		if bundlePolicyAllowsModelListing(pol, spec) {
			ids = append(ids, spec.CanonicalID)
		}
	}
	return ids
}

func (h *Handlers) bundleTUIModelObjects(tuiKey *authpkg.APIKey) ([]models.EnrichedModelObject, *models.APIError) {
	if h.bundlePolicies == nil {
		return nil, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_tier_unconfigured",
			Message: "Bundle tier policy catalog is not configured",
		}
	}
	md := tuiKey.Metadata
	tier := catalog.BundleTier(strings.TrimSpace(md[metaBundleTier]))
	isPromo := strings.EqualFold(strings.TrimSpace(md[metaBundlePromo]), "true") || strings.TrimSpace(md[metaBundlePromo]) == "1"
	ageDays, _ := strconv.Atoi(strings.TrimSpace(md["bundle_account_age_days"]))
	pol, err := h.bundlePolicies.Policy(tier, isPromo, ageDays)
	if err != nil {
		return nil, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_tier_unconfigured",
			Message: "Caller bundle tier is not configured on this gateway",
		}
	}
	db := h.ModelDB()
	out := []models.EnrichedModelObject{
		{ID: routing.AutoModelNames[0], Object: "model", OwnedBy: "agentcc", Mode: "chat"},
	}
	for _, spec := range catalog.BundleModels() {
		if !bundlePolicyAllowsModelListing(pol, spec) {
			continue
		}
		owner := bundleModelOwner(spec)
		em := models.EnrichedModelObject{
			ID:      spec.CanonicalID,
			Object:  "model",
			OwnedBy: owner,
			Mode:    "chat",
		}
		if db != nil {
			if info, ok := db.ForProvider(owner, spec.CanonicalID); ok && info != nil {
				enrichModelObject(&em, info)
			}
		}
		if em.Mode == "" {
			em.Mode = "chat"
		}
		if pol.MaxContextTokens > 0 && (em.MaxInputTokens == 0 || em.MaxInputTokens > pol.MaxContextTokens) {
			em.MaxInputTokens = pol.MaxContextTokens
		}
		if pol.MaxOutputTokens > 0 && (em.MaxOutputTokens == 0 || em.MaxOutputTokens > pol.MaxOutputTokens) {
			em.MaxOutputTokens = pol.MaxOutputTokens
		}
		out = append(out, em)
	}
	return out, nil
}

func (h *Handlers) lookupHeaderKey(r *http.Request) *authpkg.APIKey {
	if h.keyStore == nil {
		return nil
	}
	rawKey := ""
	if authHeader := r.Header.Get("Authorization"); strings.HasPrefix(authHeader, "Bearer ") {
		rawKey = strings.TrimPrefix(authHeader, "Bearer ")
	} else if apiKey := r.Header.Get("x-api-key"); apiKey != "" {
		rawKey = apiKey
	}
	if rawKey == "" {
		return nil
	}
	return h.keyStore.Lookup(rawKey)
}

// keyAllowsProvider checks whether key permits provider using exact ACL matching
// consistent with request-time enforcement (APIKey.CanAccessProvider / CSVContains).
func keyAllowsProvider(key *authpkg.APIKey, provider string) bool {
	return key == nil || key.CanAccessProvider(provider)
}

// resolveAllowedModelID returns the externally visible model ID permitted by
// key's AllowedModels rules (supporting exact IDs, '*' wildcards, and leading
// '-' excludes across bare or provider-qualified forms).
func resolveAllowedModelID(key *authpkg.APIKey, providerID, modelID string) (string, bool) {
	if key == nil || len(key.AllowedModels) == 0 {
		return modelID, true
	}
	qualified := ""
	if providerID != "" && !strings.HasPrefix(modelID, providerID+"/") {
		qualified = providerID + "/" + modelID
	}
	if key.IsModelExcluded(modelID) || (qualified != "" && key.IsModelExcluded(qualified)) {
		return "", false
	}
	if key.CanAccessModel(modelID) {
		return modelID, true
	}
	if qualified != "" && key.CanAccessModel(qualified) {
		return qualified, true
	}
	return "", false
}
