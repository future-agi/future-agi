package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

// maxSessionIDLen is the maximum allowed byte length for a session ID.
// Matches the VARCHAR(255) column in the backing store.
const maxSessionIDLen = 255

// Handlers holds dependencies for HTTP handlers.
// Routing fields use atomic.Pointer for hot-reload support.
type Handlers struct {
	registry       *providers.Registry
	engine         *pipeline.Engine
	runCharges     runChargeStore // assistants runs awaiting their charge
	healthMonitor  *routing.HealthMonitor
	maxBodySize    int64
	defaultTimeout time.Duration

	// maxTimeout is the ceiling resolveTimeout clamps to, the same one
	// middleware.Timeout puts on the request context. Zero means no clamp,
	// for a Handlers built without it.
	maxTimeout time.Duration

	// captureStreamContent reassembles streamed completions so post-plugins
	// see the text. Set when a sink is configured to record bodies.
	captureStreamContent bool

	// Streaming guardrail support.
	guardrailEngine    *guardrails.Engine
	policyStore        *policy.Store
	streamGuardrailCfg config.StreamingGuardrailConfig

	// Model metadata database (shared atomic pointer for hot-reload).
	modelDB *atomic.Pointer[modeldb.ModelDB]
	// catalogue owns the layers under modelDB; nil until SetCatalogue.
	catalogue *modeldb.Catalogue

	// Per-org multi-tenant support.
	tenantStore      *tenant.Store
	orgProviderCache *providers.OrgProviderCache

	// Key store for early org_id peek (before auth plugin runs).
	keyStore *authpkg.KeyStore

	// Decision calls by internal callers: the upstream for each dialect taken
	// from config.yaml (its base_url only), and the providers built for the
	// keys those callers bring.
	decisionBaseURLs       map[string]string
	keyedDecisionProviders keyedDecisionProviders

	// Async inference support.
	asyncStore  *async.Store
	asyncWorker *async.Worker
	// asyncKeyRequired is set by server wiring when license auth is enabled
	// without API-key auth: async jobs then have no anonymous owner.
	asyncKeyRequired bool
	// resultIPACL holds the global network rules applied when stored results
	// (async jobs, batches, admin video jobs) are read or changed.
	resultIPACL config.IPACLConfig

	// Responses API store.
	responsesStore *responses.Store

	// Files API store.
	fileStore *files.Store

	// trustedProxies is ip_acl.trusted_proxies: how many X-Forwarded-For hops
	// clientIP trusts.
	trustedProxies int

	// Video generation store.
	videoIPACL    config.IPACLConfig
	videoStore    video.Store
	videoService  *lifecycle.Service
	videoSyncWait time.Duration

	// Phase 12A: Advanced routing components.
	complexityAnalyzer   *routing.ComplexityAnalyzer
	raceExecutor         *routing.RaceExecutor
	providerLockResolver *routing.ProviderLockResolver
	accessGroupChecker   *routing.AccessGroupChecker
	routingStrategy      string // "fastest", "adaptive", etc.

	// Scheduled completions.
	scheduledStore         scheduled.Store
	scheduledRetryAttempts int
	scheduledMaxAhead      time.Duration

	// Atomic pointers for hot-reloadable routing components.
	failover          atomic.Pointer[routing.Failover]
	modelFallbacks    atomic.Pointer[routing.ModelFallbacks]
	conditionalRouter atomic.Pointer[routing.ConditionalRouter]
	modelTimeouts     atomic.Pointer[map[string]time.Duration]
	mirror            atomic.Pointer[routing.Mirror]

	// mirrorSlots counts in-flight mirror requests across reloads: the
	// requests a replaced mirror started still count against the new one.
	mirrorSlots *routing.MirrorSlots
}

// applyCacheHeaders copies the cache request headers into the metadata the
// cache plugin reads. Every route that runs the cache plugin calls it.
func applyCacheHeaders(rc *models.RequestContext, r *http.Request) {
	if v := r.Header.Get("x-agentcc-cache-ttl"); v != "" {
		rc.Metadata["cache_ttl"] = v
	}
	if v := r.Header.Get("x-agentcc-cache-namespace"); v != "" {
		rc.Metadata["cache_namespace"] = v
	}
	if r.Header.Get("x-agentcc-cache-force-refresh") == "true" {
		rc.Metadata["cache_force_refresh"] = "true"
	}
	if v := r.Header.Get("Cache-Control"); v != "" {
		rc.Metadata["cache_control"] = v
	}
}

func setAuthMetadataFromRequest(rc *models.RequestContext, r *http.Request) {
	if authHeader := r.Header.Get("Authorization"); authHeader != "" {
		rc.Metadata["authorization"] = authHeader
		return
	}
	if apiKey := r.Header.Get("x-api-key"); apiKey != "" {
		rc.Metadata["authorization"] = "Bearer " + apiKey
	}
}

func cloneRequestHeaders(r *http.Request) http.Header {
	headers := r.Header.Clone()
	// A caller's own provider key is for one decision call. Whatever route it
	// was sent to, the copy kept for logs, spans and plugins never carries it.
	headers.Del(models.ProviderKeyHeader)
	if headers.Get("Authorization") == "" {
		if apiKey := headers.Get("x-api-key"); apiKey != "" {
			headers.Set("Authorization", "Bearer "+apiKey)
		}
	}
	return headers
}

func shouldApplyOrgProviderOverride(rc *models.RequestContext) bool {
	if rc == nil {
		return false
	}
	if !allowsImplicitOrgOverride(rc.Metadata["key_type"]) {
		return false
	}
	if rc.Metadata["org_provider"] == "true" {
		return false
	}
	if rc.Metadata["org_provider_model_match"] != "" {
		return false
	}
	return true
}

// Internal keys keep the base provider unless the model explicitly selects an org provider.
func allowsImplicitOrgOverride(keyType string) bool { return keyType != "internal" }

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

func (h *Handlers) resolveProviderWithOrgFallback(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	provider, upstreamModel, err := h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, model)
	if err != nil {
		return nil, "", err
	}

	if shouldApplyOrgProviderOverride(rc) {
		provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
	}
	return provider, upstreamModel, nil
}

// resolveProviderOrgFirst resolves model to the org's own provider for it when
// there is one, and otherwise through resolveProvider. When the org's
// providers for the model all fail to build and the key may use only those,
// it reports that failure without trying them again.
func (h *Handlers) resolveProviderOrgFirst(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	if orgID != "" {
		p, providerID, upstreamModel, err := h.orgProviderFor(orgID, orgCfg, model)
		if p != nil {
			rc.Provider = providerID
			rc.Metadata["org_provider_model_match"] = model
			return p, upstreamModel, nil
		}
		if err != nil && h.orgProvidersOnly(ctx, rc) {
			return nil, "", orgProviderError(model, providerID, err)
		}
	}
	return h.resolveProviderForOrg(ctx, rc, model, orgCfg)
}

// SetCaptureStreamContent enables reassembly of streamed completions. Off by
// default: without a sink that records bodies, the assembly is wasted work.
func (h *Handlers) SetCaptureStreamContent(v bool) { h.captureStreamContent = v }

// NewHandlers creates a Handlers instance.
func NewHandlers(registry *providers.Registry, engine *pipeline.Engine, maxBodySize int64, defaultTimeout, maxTimeout time.Duration, failover *routing.Failover, modelFallbacks *routing.ModelFallbacks, conditionalRouter *routing.ConditionalRouter, healthMonitor *routing.HealthMonitor, modelTimeouts map[string]time.Duration, mirror *routing.Mirror, guardrailEngine *guardrails.Engine, policyStore *policy.Store, streamGuardrailCfg config.StreamingGuardrailConfig, mdbPtr *atomic.Pointer[modeldb.ModelDB], tenantStore *tenant.Store, orgProviderCache *providers.OrgProviderCache, keyStore *authpkg.KeyStore) *Handlers {
	h := &Handlers{
		registry:           registry,
		engine:             engine,
		healthMonitor:      healthMonitor,
		maxBodySize:        maxBodySize,
		defaultTimeout:     defaultTimeout,
		maxTimeout:         maxTimeout,
		guardrailEngine:    guardrailEngine,
		policyStore:        policyStore,
		streamGuardrailCfg: streamGuardrailCfg,
		modelDB:            mdbPtr,
		tenantStore:        tenantStore,
		orgProviderCache:   orgProviderCache,
		keyStore:           keyStore,
	}
	h.failover.Store(failover)
	h.modelFallbacks.Store(modelFallbacks)
	h.conditionalRouter.Store(conditionalRouter)
	if len(modelTimeouts) > 0 {
		h.modelTimeouts.Store(&modelTimeouts)
	}
	h.mirrorSlots = &routing.MirrorSlots{}
	mirror.ShareSlots(h.mirrorSlots)
	h.mirror.Store(mirror)
	return h
}

// ReloadRouting rebuilds all routing components from new config and atomically swaps them.
func (h *Handlers) ReloadRouting(cfg *config.Config, registry *providers.Registry) error {
	// Rebuild model database and update shared pointer. The catalogue keeps
	// the last fetched models; rebuilding from BundledModels would drop them.
	if h.catalogue != nil {
		h.catalogue.SetOverrides(ConvertModelOverrides(cfg.ModelDatabase.Overrides))
	} else if h.modelDB != nil {
		newDB := modeldb.New(modeldb.BundledModels, ConvertModelOverrides(cfg.ModelDatabase.Overrides))
		h.modelDB.Store(newDB)
	}

	// Rebuild router in registry.
	if err := registry.ReloadRouter(cfg.Routing, h.healthMonitor); err != nil {
		return fmt.Errorf("reload router: %w", err)
	}

	// Rebuild conditional router.
	if len(cfg.Routing.ConditionalRoutes) > 0 {
		cr, err := routing.NewConditionalRouter(cfg.Routing.ConditionalRoutes)
		if err != nil {
			return fmt.Errorf("reload conditional routes: %w", err)
		}
		h.conditionalRouter.Store(cr)
	} else {
		h.conditionalRouter.Store(nil)
	}

	// Rebuild model fallbacks.
	if len(cfg.Routing.ModelFallbacks) > 0 {
		mf := routing.NewModelFallbacks(cfg.Routing.ModelFallbacks)
		h.modelFallbacks.Store(mf)
	} else {
		h.modelFallbacks.Store(nil)
	}

	// Rebuild failover chain (retry → circuit breaker → failover).
	var retryer *routing.Retryer
	if cfg.Routing.Retry.Enabled {
		retryer = routing.NewRetryer(cfg.Routing.Retry)
	}

	var cbReg *routing.CircuitBreakerRegistry
	if cfg.Routing.CircuitBreaker.Enabled {
		var onChange func(string, bool)
		if router := registry.Router(); router != nil {
			onChange = router.SetHealthy
		}
		cbReg = routing.NewCircuitBreakerRegistry(cfg.Routing.CircuitBreaker, onChange)
	}
	// Observe the same breakers that the failover chain updates.
	h.healthMonitor.SetCircuitBreakerRegistry(cbReg)

	if registry.Router() != nil && cfg.Routing.Failover.Enabled {
		fo := routing.NewFailover(cfg.Routing.Failover, registry.Router(), retryer, cbReg)
		h.failover.Store(fo)
	} else {
		h.failover.Store(nil)
	}

	// Rebuild model timeouts.
	if len(cfg.Routing.ModelTimeouts) > 0 {
		mt := cfg.Routing.ModelTimeouts
		h.modelTimeouts.Store(&mt)
	} else {
		h.modelTimeouts.Store(nil)
	}

	// Rebuild mirror.
	if cfg.Routing.Mirror.Enabled && len(cfg.Routing.Mirror.Rules) > 0 {
		mirrorLookup := func(providerID string) (routing.MirrorProvider, bool) {
			return registry.GetProvider(providerID)
		}
		m := routing.NewMirror(cfg.Routing.Mirror, mirrorLookup)
		m.ShareSlots(h.mirrorSlots)
		h.mirror.Store(m)
	} else {
		h.mirror.Store(nil)
	}

	return nil
}

// resolveOrgConfig extracts the org config from the tenant store based on
// the API key's org_id metadata (set by the auth plugin). The org's provider
// credentials are recorded on rc, so that no log, span, audit event or
// request log written for the request carries them.
func (h *Handlers) resolveOrgConfig(rc *models.RequestContext) (string, *tenant.OrgConfig) {
	if h.tenantStore == nil {
		return "", nil
	}
	orgID, orgCfg := h.tenantStore.ResolveOrgConfig(rc.Metadata)
	rc.AddLogSecrets(orgCfg.ProviderSecrets()...)
	return orgID, orgCfg
}

// unbuiltOrgError refuses to resolve a provider for rc while its org's config
// is one the control plane could not build (tenant.OrgConfig.Unbuilt). Such an
// org has no providers, and the gateway's configured providers do not serve
// its requests in their place either, whatever the key type: the request is
// answered with a retryable 503 until a config that could be built arrives.
// orgCfg is the config the caller resolved, or nil; the store is read as well,
// for callers that resolved none. It returns nil for any other request.
func (h *Handlers) unbuiltOrgError(rc *models.RequestContext, orgCfg *tenant.OrgConfig) error {
	if !orgCfg.Unbuilt() {
		if h.tenantStore == nil {
			return nil
		}
		if _, current := h.tenantStore.ResolveOrgConfig(rc.Metadata); !current.Unbuilt() {
			return nil
		}
	}
	return models.ErrProvidersUnavailable("your organization's provider configuration is temporarily unavailable; retry shortly")
}

// lookupRequestKey returns the API key the request presented, or nil. It does
// not authenticate and writes nothing.
func (h *Handlers) lookupRequestKey(rc *models.RequestContext) *authpkg.APIKey {
	if h.keyStore == nil {
		return nil
	}
	authHeader := rc.Metadata["authorization"]
	if authHeader == "" || !strings.HasPrefix(authHeader, "Bearer ") {
		return nil
	}
	rawKey := strings.TrimPrefix(authHeader, "Bearer ")
	if rawKey == "" {
		return nil
	}
	return h.keyStore.Lookup(rawKey)
}

// peekKeyOrgID does a lightweight key lookup to extract org_id from the API key
// metadata BEFORE the auth plugin runs. This is needed because resolveOrgConfig
// depends on rc.Metadata["key_org_id"] which the auth plugin sets — but auth runs
// inside engine.Process, after org config resolution.
//
// The auth plugin still performs full validation (status, expiry, IP, model access).
// This peek is read-only and only copies the org_id; it does NOT authenticate.
func (h *Handlers) peekKeyOrgID(rc *models.RequestContext) {
	applyKeyRoutingMetadata(rc, h.lookupRequestKey(rc))
}

func applyKeyRoutingMetadata(rc *models.RequestContext, apiKey *authpkg.APIKey) {
	if apiKey == nil {
		return
	}
	if orgID, ok := apiKey.Metadata["org_id"]; ok && orgID != "" {
		rc.Metadata["key_org_id"] = orgID
	}
	// Also propagate key_type early so provider resolution can distinguish
	// internal service keys from user keys before the auth plugin runs.
	if apiKey.KeyType != "" {
		rc.Metadata["key_type"] = apiKey.KeyType
	}
	// Propagate access_groups early so alias resolution (Phase 12A) works
	// for static config keys before the auth plugin copies full metadata.
	if ag, ok := apiKey.Metadata["access_groups"]; ok && ag != "" {
		rc.Metadata["key_access_groups"] = ag
	}
}

// orgProviderOverride returns the org's own provider instance for providerID
// when the org has enabled credentials for it. It returns (nil, nil) when no
// enabled org credentials exist for providerID, or (nil, err) when they do but
// building the provider instance fails.
func (h *Handlers) orgProviderOverride(orgID string, orgCfg *tenant.OrgConfig, providerID string) (providers.Provider, error) {
	if orgCfg == nil || h.orgProviderCache == nil || orgID == "" {
		return nil, nil
	}

	// Check if the org has a custom config for this provider.
	provCfg, ok := orgCfg.Providers[providerID]
	if !ok || provCfg == nil || !provCfg.HasCredentials() {
		return nil, nil
	}

	// Check if the provider is enabled for this org.
	if !provCfg.Enabled {
		return nil, nil
	}

	// Get or create a cached provider instance with the org's API key.
	orgProvider, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, provCfg.APIKey, provCfg)
	if err != nil {
		return nil, err
	}

	slog.Debug("using per-org provider API key",
		"org_id", orgID,
		"provider", providerID,
	)
	return orgProvider, nil
}

// applyOrgProviderOverride checks if the org has a custom API key for the
// resolved provider and returns a provider instance with the org's key.
// If no override exists, returns the original provider unchanged.
func (h *Handlers) applyOrgProviderOverride(orgID string, orgCfg *tenant.OrgConfig, providerID string, provider providers.Provider) providers.Provider {
	orgProvider, err := h.orgProviderOverride(orgID, orgCfg, providerID)
	if err != nil {
		slog.Warn("failed to create org provider override, using base provider",
			"org_id", orgID,
			"provider", providerID,
			"error", err,
		)
		return provider
	}
	if orgProvider == nil {
		return provider
	}
	return orgProvider
}

// resolveOrgProvider tries to find a provider for the given model in the org's
// provider config. It checks each enabled provider's model list and creates a
// cached provider instance with the org's API key.
func (h *Handlers) resolveOrgProvider(orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string) {
	if p, providerID, _, _ := h.orgProviderFor(orgID, orgCfg, model); p != nil {
		return p, providerID
	}
	return nil, ""
}

// orgProviderIDs lists the org's enabled providers in the order inference
// tries them: sorted by ID, so a model several providers list always goes to
// the same one. servable are those with credentials, which inference may use;
// the rest are enabled but cannot serve.
func orgProviderIDs(orgCfg *tenant.OrgConfig) (servable, unservable []string) {
	for providerID, pcfg := range orgCfg.Providers {
		switch {
		case pcfg == nil || !pcfg.Enabled:
		case pcfg.HasCredentials():
			servable = append(servable, providerID)
		default:
			unservable = append(unservable, providerID)
		}
	}
	slices.Sort(servable)
	slices.Sort(unservable)
	return servable, unservable
}

// orgProviderFor returns the org's enabled provider for model that can be
// built, its ID, and the model name to send it.
//
// "<provider>/<model>" names the provider, and the provider is sent the name
// without its prefix. It wins over a provider that lists the whole name, so
// adding a provider whose model names carry a vendor prefix (Perplexity's
// "anthropic/claude-sonnet-5-5") does not take traffic from the org's own
// "anthropic" provider. Callers reach that provider as
// "perplexity/anthropic/claude-sonnet-5-5". Otherwise the provider that lists
// model exactly is used. Providers are tried in ID order, so a tie always
// resolves the same way.
//
// When every match fails to build, it returns the first failure and that
// provider's ID instead.
func (h *Handlers) orgProviderFor(orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, string, error) {
	return h.orgProviderForExcluding(orgID, orgCfg, model, nil)
}

func (h *Handlers) orgProviderForExcluding(orgID string, orgCfg *tenant.OrgConfig, model string, excluded map[string]bool) (providers.Provider, string, string, error) {
	if orgCfg == nil || h.orgProviderCache == nil {
		return nil, "", "", nil
	}
	ids, _ := orgProviderIDs(orgCfg)

	var failedID string
	var firstErr error
	for _, m := range orgModelMatches(orgCfg, ids, model) {
		if excluded[m.providerID] {
			continue
		}
		pcfg := orgCfg.Providers[m.providerID]
		p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, m.providerID, pcfg.APIKey, pcfg)
		if err != nil {
			slog.Warn("failed to create org provider for model",
				"org_id", orgID, "provider", m.providerID, "model", model, "error", err)
			if firstErr == nil {
				failedID, firstErr = m.providerID, err
			}
			continue
		}
		return p, m.providerID, m.upstreamModel, nil
	}
	return nil, failedID, "", firstErr
}

// orgModelMatch is one of the org's providers that can serve a model, and the
// model name to send it.
type orgModelMatch struct{ providerID, upstreamModel string }

// orgModelMatches lists, in the order inference tries them, the providers
// among ids that serve model: the provider a "<provider>/<model>" name
// names, then the providers that list the whole name, each in ID order. Model
// discovery uses the same list, so a model is shown with the price of the
// provider a request for it goes to.
func orgModelMatches(orgCfg *tenant.OrgConfig, ids []string, model string) []orgModelMatch {
	var matches []orgModelMatch
	if prefix, bare, ok := strings.Cut(model, "/"); ok {
		for _, providerID := range ids {
			if strings.EqualFold(prefix, providerID) && slices.Contains(orgCfg.Providers[providerID].Models, bare) {
				matches = append(matches, orgModelMatch{providerID, bare})
			}
		}
	}
	for _, providerID := range ids {
		named := slices.ContainsFunc(matches, func(m orgModelMatch) bool { return m.providerID == providerID })
		if !named && slices.Contains(orgCfg.Providers[providerID].Models, model) {
			matches = append(matches, orgModelMatch{providerID, model})
		}
	}
	return matches
}

func (h *Handlers) effectiveFailover(orgCfg *tenant.OrgConfig) *routing.Failover {
	if orgCfg != nil && orgCfg.Routing != nil && (orgCfg.Routing.FallbackEnabled || (orgCfg.Routing.Failover != nil && orgCfg.Routing.Failover.Enabled)) {
		foCfg := h.buildOrgFailoverConfig(orgCfg.Routing)
		var retryer *routing.Retryer
		if orgCfg.Routing.Retry != nil && orgCfg.Routing.Retry.Enabled {
			retryer = routing.NewRetryer(h.buildOrgRetryConfig(orgCfg.Routing.Retry))
		}
		return routing.NewFailover(foCfg, h.registry.Router(), retryer, h.healthMonitor.CircuitBreakerRegistry())
	}
	return h.failover.Load()
}

// providerAllowedByLock compares canonical routing IDs, not org adapter IDs.
// These result fields are server-owned: caller metadata cannot establish a lock.
func providerAllowedByLock(rc *models.RequestContext, id string) bool {
	return rc.Metadata["provider_locked"] != "true" ||
		(rc.Metadata["provider_lock_target"] != "" && id == rc.Metadata["provider_lock_target"])
}

func (h *Handlers) resolveFallbackProviderExcluding(ctx context.Context, orgID string, orgCfg *tenant.OrgConfig, rc *models.RequestContext, model string, excluded map[string]bool) (providers.Provider, string, string, bool) {
	if ctx.Err() != nil {
		return nil, "", model, false
	}
	if rc.Metadata["provider_locked"] == "true" {
		// Restrict candidates before selection so a competing mapping cannot hide
		// an eligible same-provider fallback. Preserve the caller's exclusions
		// and the registry's model-map, routing, alias and prefix semantics.
		lockedExcluded := make(map[string]bool, len(excluded))
		for id, skip := range excluded {
			lockedExcluded[id] = skip
		}
		for _, id := range h.registry.ProviderIDs() {
			if !providerAllowedByLock(rc, id) {
				lockedExcluded[id] = true
			}
		}
		if orgCfg != nil {
			for id := range orgCfg.Providers {
				if !providerAllowedByLock(rc, id) {
					lockedExcluded[id] = true
				}
			}
		}
		excluded = lockedExcluded
	}
	if p, id, upstream, _ := h.orgProviderForExcluding(orgID, orgCfg, model, excluded); p != nil && providerAllowedByLock(rc, id) {
		return p, id, upstream, true
	}
	// An accepted lock may reach a model only the gateway's routing serves, on
	// the locked provider alone. A key barred from configured providers is
	// still served only with the org's credentials for that provider; a managed
	// key may also be served by the configured provider itself.
	if (h.orgProvidersOnly(ctx, rc) && rc.Metadata["provider_locked"] != "true") || ctx.Err() != nil {
		return nil, "", model, false
	}
	overrides := h.targetOverrides(ctx, rc, orgID, orgCfg)
	result, err := h.registry.ResolveForScope(model, excluded, overrides.healthException())
	if err != nil || !providerAllowedByLock(rc, result.Provider.ID()) {
		return nil, "", model, false
	}
	p := overrides.apply(result.Provider.ID(), result.Provider)
	if p == result.Provider && h.configuredProvidersBarred(ctx, rc) {
		return nil, "", model, false
	}
	if result.ModelOverride != "" {
		model = result.ModelOverride
	}
	return p, result.Provider.ID(), model, true
}

// applyOrgRoutingOverrides applies per-org routing config to the request context.
// This includes default model mapping and routing strategy metadata.
func (h *Handlers) applyOrgRoutingOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.Routing == nil {
		return
	}

	routing := orgCfg.Routing

	// If the org has a default model and the request model isn't explicitly
	// mapped in the registry, use the org's default as a hint.
	if routing.DefaultModel != "" {
		rc.Metadata["org_default_model"] = routing.DefaultModel
	}

	// Record the org's preferred routing strategy for observability.
	if routing.Strategy != "" {
		rc.Metadata["org_routing_strategy"] = routing.Strategy
	}

	// Apply per-org model fallbacks: store in metadata for downstream use.
	if len(routing.ModelFallbacks) > 0 {
		rc.Metadata["org_has_fallbacks"] = "true"
		rc.OrgModelFallbacks = routing.ModelFallbacks
	}

	// Advanced routing: complexity routing override.
	if routing.Complexity != nil && routing.Complexity.Enabled {
		rc.Metadata["org_complexity_routing"] = "true"
	}

	// Advanced routing: fastest response / race mode.
	if routing.Fastest != nil && routing.Fastest.Enabled {
		rc.Metadata["org_fastest_response"] = "true"
	}

	// Advanced routing: adaptive routing.
	if routing.Adaptive != nil && routing.Adaptive.Enabled {
		rc.Metadata["org_adaptive_routing"] = "true"
	}

	// Advanced routing: provider lock.
	if routing.ProviderLock != nil && routing.ProviderLock.Enabled {
		rc.Metadata["org_provider_lock"] = "true"
	}

	// Reliability: circuit breaker.
	if routing.CircuitBreaker != nil && routing.CircuitBreaker.Enabled {
		rc.Metadata["org_circuit_breaker"] = "true"
	}

	// Reliability: retry.
	if routing.Retry != nil && routing.Retry.Enabled {
		rc.Metadata["org_retry"] = "true"
	}
}

func (h *Handlers) buildOrgFailoverConfig(r *tenant.RoutingConfig) config.FailoverConfig {
	cfg := config.FailoverConfig{
		Enabled:     true,
		MaxAttempts: 3,
		OnTimeout:   true,
	}

	if r.Failover != nil {
		if r.Failover.MaxAttempts > 0 {
			cfg.MaxAttempts = r.Failover.MaxAttempts
		}
		cfg.OnStatusCodes = r.Failover.OnStatusCodes
		cfg.OnTimeout = r.Failover.OnTimeout
		if r.Failover.PerAttemptTimeout != "" {
			if d, err := time.ParseDuration(r.Failover.PerAttemptTimeout); err == nil {
				cfg.PerAttemptTimeout = d
			}
		}
	}

	// Legacy flat fields as fallback.
	if len(cfg.OnStatusCodes) == 0 && len(r.FallbackStatusCodes) > 0 {
		cfg.OnStatusCodes = r.FallbackStatusCodes
	}
	if len(cfg.OnStatusCodes) == 0 {
		cfg.OnStatusCodes = routing.DefaultFailoverStatusCodes
	}

	return cfg
}

func (h *Handlers) buildOrgRetryConfig(r *tenant.RetryConfig) config.RetryConfig {
	cfg := config.RetryConfig{
		Enabled:    r.Enabled,
		MaxRetries: r.MaxRetries,
		Multiplier: r.Multiplier,
		OnTimeout:  r.OnTimeout,
	}
	if r.InitialDelay != "" {
		if d, err := time.ParseDuration(r.InitialDelay); err == nil {
			cfg.InitialDelay = d
		}
	}
	if r.MaxDelay != "" {
		if d, err := time.ParseDuration(r.MaxDelay); err == nil {
			cfg.MaxDelay = d
		}
	}
	if len(r.OnStatusCodes) > 0 {
		cfg.OnStatusCodes = r.OnStatusCodes
	}
	return cfg
}

// applyOrgCacheOverrides applies per-org cache config to the request context.
// Cache plugin reads these metadata keys to honor per-org cache settings.
func (h *Handlers) applyOrgCacheOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	// Cache is opt-in: if the org has no cache config or hasn't explicitly enabled it, disable.
	if orgCfg == nil || orgCfg.Cache == nil || !orgCfg.Cache.Enabled {
		rc.Metadata["org_cache_disabled"] = "true"
		return
	}

	cache := orgCfg.Cache

	// Per-org default TTL override (in seconds).
	if cache.DefaultTTL > 0 {
		rc.Metadata["org_cache_ttl"] = fmt.Sprintf("%ds", cache.DefaultTTL)
	}

	// Per-org cache backend info for observability.
	if cache.Backend != "" {
		rc.Metadata["org_cache_backend"] = cache.Backend
	}
}

// applyOrgRateLimitOverrides applies per-org rate limit config to the request context.
// Rate limiter plugin reads these metadata keys to apply per-org limits.
func (h *Handlers) applyOrgRateLimitOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.RateLimiting == nil {
		return
	}

	rl := orgCfg.RateLimiting
	if !rl.Enabled {
		return
	}

	if rl.GlobalRPM > 0 {
		rc.Metadata["org_rate_limit_rpm"] = fmt.Sprintf("%d", rl.GlobalRPM)
	}
	if rl.GlobalTPM > 0 {
		rc.Metadata["org_rate_limit_tpm"] = fmt.Sprintf("%d", rl.GlobalTPM)
	}
	if rl.PerKeyRPM > 0 {
		rc.Metadata["org_rate_limit_per_key_rpm"] = fmt.Sprintf("%d", rl.PerKeyRPM)
	}
	if rl.PerUserRPM > 0 {
		rc.Metadata["org_rate_limit_per_user_rpm"] = fmt.Sprintf("%d", rl.PerUserRPM)
	}
}

// applyOrgBudgetOverrides applies per-org budget config to the request context.
func (h *Handlers) applyOrgBudgetOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return
	}
	b := orgCfg.Budgets
	rc.Metadata["org_budget_enabled"] = "true"
	if b.OrgLimit > 0 {
		rc.Metadata["org_budget_limit"] = fmt.Sprintf("%.2f", b.OrgLimit)
	}
	if b.OrgPeriod != "" {
		rc.Metadata["org_budget_period"] = b.OrgPeriod
	} else if b.DefaultPeriod != "" {
		rc.Metadata["org_budget_period"] = b.DefaultPeriod
	}
	if b.WarnThreshold > 0 {
		rc.Metadata["org_budget_warn_threshold"] = fmt.Sprintf("%.2f", b.WarnThreshold)
	}
	if b.HardLimit {
		rc.Metadata["org_budget_hard"] = "true"
	}
}

// applyOrgCostTrackingOverrides applies per-org cost tracking config to the request context.
func (h *Handlers) applyOrgCostTrackingOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.CostTracking == nil || !orgCfg.CostTracking.Enabled {
		return
	}
	rc.Metadata["org_cost_tracking_enabled"] = "true"
	if len(orgCfg.CostTracking.CustomPricing) > 0 {
		rc.Metadata["org_has_custom_pricing"] = "true"
	}
}

// applyOrgIPACLOverrides applies per-org IP ACL config to the request context.
func (h *Handlers) applyOrgIPACLOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.IPACL == nil || !orgCfg.IPACL.Enabled {
		return
	}
	rc.Metadata["org_ipacl_enabled"] = "true"
	if len(orgCfg.IPACL.Allow) > 0 {
		rc.Metadata["org_ipacl_has_allow"] = "true"
	}
	if len(orgCfg.IPACL.Deny) > 0 {
		rc.Metadata["org_ipacl_has_deny"] = "true"
	}
}

// applyOrgAlertingOverrides applies per-org alerting config to the request context.
func (h *Handlers) applyOrgAlertingOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.Alerting == nil || !orgCfg.Alerting.Enabled {
		return
	}
	rc.Metadata["org_alerting_enabled"] = "true"
	if len(orgCfg.Alerting.Rules) > 0 {
		rc.Metadata["org_alerting_rules"] = fmt.Sprintf("%d", len(orgCfg.Alerting.Rules))
	}
}

// applyOrgPrivacyOverrides applies per-org privacy/redaction config to the request context.
func (h *Handlers) applyOrgPrivacyOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.Privacy == nil || !orgCfg.Privacy.Enabled {
		return
	}
	rc.Metadata["org_privacy_enabled"] = "true"
	if orgCfg.Privacy.Mode != "" {
		rc.Metadata["org_privacy_mode"] = orgCfg.Privacy.Mode
	}
}

// applyOrgToolPolicyOverrides applies per-org tool policy config to the request context.
func (h *Handlers) applyOrgToolPolicyOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.ToolPolicy == nil || !orgCfg.ToolPolicy.Enabled {
		return
	}
	rc.Metadata["org_tool_policy_enabled"] = "true"
	if orgCfg.ToolPolicy.DefaultAction != "" {
		rc.Metadata["org_tool_policy_action"] = orgCfg.ToolPolicy.DefaultAction
	}
	if orgCfg.ToolPolicy.MaxToolsPerRequest > 0 {
		rc.Metadata["org_tool_policy_max_tools"] = fmt.Sprintf("%d", orgCfg.ToolPolicy.MaxToolsPerRequest)
	}
}

// applyOrgMCPOverrides applies per-org MCP config to the request context.
func (h *Handlers) applyOrgMCPOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.MCP == nil || !orgCfg.MCP.Enabled {
		return
	}
	rc.Metadata["org_mcp_enabled"] = "true"
	if len(orgCfg.MCP.Servers) > 0 {
		rc.Metadata["org_mcp_servers"] = fmt.Sprintf("%d", len(orgCfg.MCP.Servers))
	}
	if orgCfg.MCP.Guardrails != nil && orgCfg.MCP.Guardrails.Enabled {
		rc.Metadata["org_mcp_guardrails_enabled"] = "true"
		if len(orgCfg.MCP.Guardrails.BlockedTools) > 0 {
			rc.Metadata["org_mcp_blocked_tools"] = fmt.Sprintf("%d", len(orgCfg.MCP.Guardrails.BlockedTools))
		}
		if len(orgCfg.MCP.Guardrails.AllowedServers) > 0 {
			rc.Metadata["org_mcp_allowed_servers"] = fmt.Sprintf("%d", len(orgCfg.MCP.Guardrails.AllowedServers))
		}
		if len(orgCfg.MCP.Guardrails.ToolRateLimits) > 0 {
			rc.Metadata["org_mcp_tool_rate_limits"] = fmt.Sprintf("%d", len(orgCfg.MCP.Guardrails.ToolRateLimits))
		}
	}
}

// applyOrgAuditOverrides applies per-org audit logging config to the request context.
func (h *Handlers) applyOrgAuditOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.Audit == nil || !orgCfg.Audit.Enabled {
		return
	}
	rc.Metadata["org_audit_enabled"] = "true"
	if orgCfg.Audit.MinSeverity != "" {
		rc.Metadata["org_audit_min_severity"] = orgCfg.Audit.MinSeverity
	}
	if len(orgCfg.Audit.Categories) > 0 {
		rc.Metadata["org_audit_categories"] = fmt.Sprintf("%d", len(orgCfg.Audit.Categories))
	}
	if len(orgCfg.Audit.Sinks) > 0 {
		rc.Metadata["org_audit_sinks"] = fmt.Sprintf("%d", len(orgCfg.Audit.Sinks))
	}
}

// applyOrgA2AOverrides applies per-org A2A config to the request context.
func (h *Handlers) applyOrgA2AOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.A2A == nil || !orgCfg.A2A.Enabled {
		return
	}
	rc.Metadata["org_a2a_enabled"] = "true"
	if len(orgCfg.A2A.Agents) > 0 {
		rc.Metadata["org_a2a_agents"] = fmt.Sprintf("%d", len(orgCfg.A2A.Agents))
	}
}

// applyOrgModelDatabaseOverrides applies per-org model database overrides to the request context.
func (h *Handlers) applyOrgModelDatabaseOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil || orgCfg.ModelDatabase == nil || len(orgCfg.ModelDatabase.Overrides) == 0 {
		return
	}
	rc.Metadata["org_model_database_enabled"] = "true"
	rc.Metadata["org_model_database_overrides"] = fmt.Sprintf("%d", len(orgCfg.ModelDatabase.Overrides))
}

// applyOrgModelMapOverrides applies per-org model map to the request context.
// The model map allows orgs to alias model names to specific providers.
func (h *Handlers) applyOrgModelMapOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
	if orgCfg == nil {
		return
	}

	// Start with explicit model map if present.
	if len(orgCfg.ModelMap) > 0 {
		rc.OrgModelMap = make(map[string]string, len(orgCfg.ModelMap))
		for k, v := range orgCfg.ModelMap {
			rc.OrgModelMap[k] = v
		}
	}

	// Also populate from org provider model lists so that models declared
	// under a provider are automatically routable without an explicit model_map entry.
	for providerID, pcfg := range orgCfg.Providers {
		if pcfg == nil || !pcfg.Enabled || len(pcfg.Models) == 0 {
			continue
		}
		if rc.OrgModelMap == nil {
			rc.OrgModelMap = make(map[string]string)
		}
		for _, m := range pcfg.Models {
			// Don't override explicit model_map entries.
			if _, exists := rc.OrgModelMap[m]; !exists {
				rc.OrgModelMap[m] = providerID
			}
		}
	}

	if len(rc.OrgModelMap) > 0 {
		rc.Metadata["org_model_map_enabled"] = "true"
		rc.Metadata["org_model_map_count"] = fmt.Sprintf("%d", len(rc.OrgModelMap))
	}
}

// orgModelTimeout returns the timeout the request's org set for rc.Model.
// Handlers resolve the timeout before they apply org overrides, so this reads
// the org from the request's key instead of from rc.
func (h *Handlers) orgModelTimeout(ctx context.Context, rc *models.RequestContext) (time.Duration, bool) {
	if h.tenantStore == nil {
		return 0, false
	}
	apiKey := h.executionKey(ctx, rc)
	if apiKey == nil {
		return 0, false
	}
	orgCfg := h.tenantStore.Get(apiKey.Metadata["org_id"])
	if orgCfg == nil || orgCfg.Routing == nil {
		return 0, false
	}
	raw, ok := orgCfg.Routing.ModelTimeouts[rc.Model]
	if !ok {
		return 0, false
	}
	d, err := time.ParseDuration(raw)
	if err != nil || d <= 0 {
		slog.Warn("org model timeout is not a positive duration, ignoring it",
			"model", rc.Model,
			"value", raw,
		)
		return 0, false
	}
	return d, true
}

// appliedTimeoutMs narrows the resolved timeout to the one that really bounded
// the call. The provider holds its own client timeout, which covers the whole
// exchange including a streamed body, so the shorter of the two is what the
// caller gets. Reporting the resolved value alone advertises a limit nothing
// enforces, which is how a per-model timeout above a provider's own came to
// look like it had been applied.
//
// resolved is already formatted; it is returned unchanged when the provider
// states no timeout. Callers that retry pass the instance that served the response.
func appliedTimeoutMs(provider providers.Provider, resolved string) string {
	ms, err := strconv.ParseInt(resolved, 10, 64)
	if err != nil || ms <= 0 {
		return resolved
	}
	reporter, ok := provider.(providers.ClientTimeoutReporter)
	if !ok {
		return resolved
	}
	ceiling := reporter.ClientTimeout()
	if ceiling <= 0 || ceiling.Milliseconds() >= ms {
		return resolved
	}
	return strconv.FormatInt(ceiling.Milliseconds(), 10)
}

// orgInstanceServed reports whether the org's own provider instance served the
// request, rather than the operator's base provider.
//
// Two of the three resolve paths leave a marker. The third,
// applyOrgProviderOverride, leaves none — but it runs exactly when
// shouldApplyOrgProviderOverride allows it, so asking that same question here
// keeps one answer in one place. The case it rules out is an internal key: it
// keeps the base provider even when its org has an instance of its own.
func orgInstanceServed(rc *models.RequestContext) bool {
	return rc.Metadata["org_provider"] == "true" ||
		rc.Metadata["org_provider_model_match"] != "" ||
		shouldApplyOrgProviderOverride(rc)
}

// recordServedBy records p as the provider instance that answered rc, for
// post-plugins that judge the response by its instance (reported cost). p is
// usually a narrower interface over the same instance.
func recordServedBy(rc *models.RequestContext, p any) {
	if served, ok := p.(providers.Provider); ok && served != nil {
		rc.ServedBy = served
	}
}

// servingProvider resolves the instance for handlers without chat retries.
// Chat response writers retain the successful instance instead, since retries
// can switch between base and org providers with the same ID.
func (h *Handlers) servingProvider(rc *models.RequestContext) (providers.Provider, bool) {
	if rc.Provider == "" {
		return nil, false
	}
	if h.orgProviderCache != nil && orgInstanceServed(rc) {
		if orgID := rc.Metadata["org_id"]; orgID != "" {
			if p := h.orgProviderCache.Get(orgID, rc.Provider); p != nil {
				return p, true
			}
		}
	}
	if h.registry == nil {
		return nil, false
	}
	return h.registry.GetProvider(rc.Provider)
}

// pinPriceTable records the price-table name of p, the instance that served rc.
// Chat pins it where the successful instance is known, since retries and
// failover can switch instances; embeddings pin it when the call succeeds, so
// an org cache eviction before costing cannot move it to the operator's
// instance. Other handlers leave it unset and servedPriceTableName derives it.
func pinPriceTable(rc *models.RequestContext, p providers.Provider) {
	name := providers.PriceTableName(p)
	rc.ServedPriceTable = &name
}

// servedPriceTableName is the name the price table keys the models of the
// provider that served rc under. It follows the instance that served, never
// the org's config, which can differ from it (an internal key keeps the base
// provider) and can change while the request runs.
func (h *Handlers) servedPriceTableName(rc *models.RequestContext) string {
	if rc.ServedPriceTable != nil {
		return *rc.ServedPriceTable
	}
	p, _ := h.servingProvider(rc)
	return providers.PriceTableName(p)
}

// resolveTimeout returns the effective timeout for a request.
// Priority: request header > the org's model timeout > config.yaml model
// timeout > server default, and never above server.max_request_timeout.
// The clamp is what keeps the answer honest: the request context carries that
// same maximum, so a larger value here would be a number nothing enforces.
func (h *Handlers) resolveTimeout(rc *models.RequestContext, r *http.Request) time.Duration {
	d := h.resolveRequestedTimeout(rc, r)
	if h.maxTimeout > 0 {
		return min(d, h.maxTimeout)
	}
	return d
}

// resolveRequestedTimeout is resolveTimeout before the clamp.
func (h *Handlers) resolveRequestedTimeout(rc *models.RequestContext, r *http.Request) time.Duration {
	// 1. Request header override.
	if d, ok := middleware.RequestTimeoutHeader(r); ok {
		return d
	}

	// 2. Per-model timeout from the org's config.
	if d, ok := h.orgModelTimeout(r.Context(), rc); ok {
		return d
	}

	// 3. Per-model timeout from config.yaml.
	if mt := h.modelTimeouts.Load(); mt != nil {
		if d, ok := (*mt)[rc.Model]; ok && d > 0 {
			return d
		}
	}

	// 4. Server default.
	return h.defaultTimeout
}

// ChatCompletion handles POST /v1/chat/completions.
func (h *Handlers) ChatCompletion(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "request_too_large",
			Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize),
		})
		return
	}

	var req models.ChatCompletionRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
		return
	}

	// Validate required fields.
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if len(req.Messages) == 0 {
		models.WriteError(w, models.ErrBadRequest("missing_messages", "messages is required and must not be empty"))
		return
	}

	rc.Model = req.Model
	rc.Request = &req
	if !completeChatWire(body) {
		rc.GuardrailInputUnsupported = "chat request contains unknown message fields"
	}
	rc.IsStream = req.Stream
	rc.UserID = req.User

	// Extract client IP for IP ACL and audit.
	rc.Metadata["client_ip"] = h.clientIP(r)

	// Pass Authorization header for auth plugin.
	setAuthMetadataFromRequest(rc, r)

	// Caller dimensions, from the x-agentcc-metadata header and the body's
	// own metadata field (with security key blocklist).
	if metaErr := validateCallerMetadataLimits(r, req.Extra["metadata"]); metaErr != nil {
		models.WriteError(w, metaErr)
		return
	}
	applyCallerMetadata(rc, r, req.Extra["metadata"])
	applyCallerExtras(rc, req.Extra)
	if sid := r.Header.Get("x-agentcc-session-id"); sid != "" {
		if len(sid) > maxSessionIDLen {
			models.WriteError(w, models.ErrBadRequest("session_id_too_long",
				fmt.Sprintf("x-agentcc-session-id exceeds maximum length of %d characters", maxSessionIDLen)))
			return
		}
		rc.SessionID = sid
	}
	// Also extract session_id from request body metadata (fallback).
	if rc.SessionID == "" {
		if sid := extractBodySessionID(req.Extra); sid != "" {
			if len(sid) > maxSessionIDLen {
				models.WriteError(w, models.ErrBadRequest("session_id_too_long",
					fmt.Sprintf("metadata.session_id exceeds maximum length of %d characters", maxSessionIDLen)))
				return
			}
			rc.SessionID = sid
		}
	}

	// Extract guardrail policy override header.
	if v := r.Header.Get("X-Guardrail-Policy"); v != "" {
		rc.Metadata["x-guardrail-policy"] = v
	}

	applyCacheHeaders(rc, r)

	// Resolve effective timeout (header > model > default) and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Early org_id extraction: auth plugin hasn't run yet but resolveOrgConfig
	// needs key_org_id. Peek at the API key metadata to populate it.
	key := h.executionKey(ctx, rc)
	applyKeyRoutingMetadata(rc, key)

	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}

	// Apply per-org overrides (routing, cache, rate limits).
	h.applyOrgRoutingOverrides(orgCfg, rc)
	h.applyOrgCacheOverrides(orgCfg, rc)
	h.applyOrgRateLimitOverrides(orgCfg, rc)
	h.applyOrgBudgetOverrides(orgCfg, rc)
	h.applyOrgCostTrackingOverrides(orgCfg, rc)
	h.applyOrgIPACLOverrides(orgCfg, rc)
	h.applyOrgAlertingOverrides(orgCfg, rc)
	h.applyOrgPrivacyOverrides(orgCfg, rc)
	h.applyOrgToolPolicyOverrides(orgCfg, rc)
	h.applyOrgMCPOverrides(orgCfg, rc)
	h.applyOrgAuditOverrides(orgCfg, rc)
	h.applyOrgA2AOverrides(orgCfg, rc)
	h.applyOrgModelDatabaseOverrides(orgCfg, rc)
	h.applyOrgModelMapOverrides(orgCfg, rc)

	// --- Phase 12A: Advanced routing pipeline ---

	if middleware.IsLicenseAuthorized(r.Context()) && rc.Metadata["key_access_groups"] == "" {
		rc.Metadata["key_access_groups"] = "internal"
		rc.Metadata["key_type"] = "internal"
	}

	// 1. Model access group alias resolution and access check.
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.RequestedModel = rc.Model
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
			req.Model = resolved
		}
		matchedGroup, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups)
		if !allowed && isScheduledReplay(ctx) {
			// The submitting key's groups no longer include the model: the
			// gateway's own key refusal, recorded as not authorized.
			models.WriteError(w, models.ErrForbidden(scheduled.ErrNotAuthorized.Error()))
			return
		}
		if !allowed {
			desc := h.accessGroupChecker.DescribeAllowed(keyGroups)
			models.WriteError(w, models.ErrForbidden(
				fmt.Sprintf("Model %q is not available for this API key. %s", rc.Model, desc)))
			return
		}
		if matchedGroup != "" {
			rc.SetMetadata("access_group_matched", matchedGroup)
		}
	}
	rc.Flags.AccessGroupModel = rc.Model

	// For a queued request, a narrowed model grant or model access group is a
	// terminal refusal, even if routing that model would also have failed for
	// another reason. The key is read as it is now, not as it was bound.
	schedKey, schedRefusal := scheduledCurrentKey(ctx)
	if schedRefusal == nil && schedKey != nil && (!schedKey.CanAccessModel(rc.Model) || h.scheduledGroupDenies(schedKey, rc.Model)) {
		schedRefusal = models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	if schedRefusal != nil {
		models.WriteError(w, schedRefusal)
		return
	}

	// 2. Provider locking — bypasses all routing if set.
	lockTarget, lockErr := h.requestedProviderLock(rc, r.Header, orgCfg)
	if lockErr != nil {
		models.WriteError(w, lockErr)
		return
	}
	providerLocked := lockTarget != ""
	var lockedProvider providers.Provider
	if providerLocked {
		lockedProvider, err = h.resolveLockedProvider(ctx, rc, orgID, orgCfg, lockTarget)
		if err != nil {
			models.WriteErrorFromError(w, err)
			return
		}
		rc.Provider = lockTarget
		rc.SetMetadata("provider_locked", "true")
		rc.SetMetadata("provider_lock_target", lockTarget)
	}

	// Keep the caller's model provenance before gateway retargeting (routing,
	// failover, fallback, mirror). Responses omissions no longer depend on
	// whether the caller or the gateway chose the target model.
	req.CallerModel = req.Model

	// 3. Complexity-based routing (only if not provider-locked).
	if !providerLocked && h.complexityAnalyzer.IsEnabled() && !strings.Contains(rc.Model, "/") {
		if override := r.Header.Get("x-agentcc-complexity-override"); override != "" {
			rc.SetMetadata("complexity_override", override)
		}
		result := h.complexityAnalyzer.Analyze(rc.Request)
		originalModel := rc.Model
		rc.Model = result.Model
		req.Model = result.Model
		routing.SetComplexityMetadata(rc, result, originalModel)
		if result.Provider != "" {
			rc.SetMetadata("complexity_provider", result.Provider)
		}
	}

	// Resolve provider (with load balancing and failover if configured).
	var provider providers.Provider
	if providerLocked {
		provider = lockedProvider
	} else {
		var err error
		provider, req.Model, err = h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, req.Model)
		if err != nil {
			models.WriteErrorFromError(w, err)
			return
		}
	}

	if refusal := scheduledScopeRefusal(ctx, rc); refusal != nil {
		models.WriteError(w, refusal)
		return
	}

	// Internal service keys: skip org provider override and ACL enforcement.
	// They resolve from global config.yaml providers only.
	if shouldApplyOrgProviderOverride(rc) {
		provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
	}
	// Enforce the key's provider list after routing. The auth plugin has not
	// run yet, so the list is read from the key store.
	if rc.Provider != "" && !h.requestedKeyProviderAllowed(rc, rc.Provider) {
		models.WriteError(w, models.ErrForbidden("API key does not have access to provider: "+rc.Provider))
		return
	}

	// A model the provider serves only on another route is refused before an
	// async job is accepted for it.
	if refusal := unsupportedChatRoute(provider, &req); refusal != nil {
		models.WriteErrorFromError(w, h.refuseChatRoute(ctx, rc, refusal))
		return
	}

	if req.N != nil && *req.N > 1 && !providerSupportsMultiChoice(rc.Provider, orgCfg, h.orgProviderCache) {
		models.WriteError(w, models.ErrBadRequest(
			"unsupported_parameter",
			fmt.Sprintf("Parameter 'n' > 1 is not supported by provider %q", rc.Provider),
		))
		return
	}

	// Check for async inference request.
	if h.AsyncMiddleware(w, r, rc) {
		return
	}

	if req.Stream {
		h.handleStream(ctx, w, rc, provider, orgCfg)
	} else {
		h.handleNonStream(ctx, w, rc, provider, orgCfg)
	}

	// Check if timeout occurred.
	if ctx.Err() == context.DeadlineExceeded {
		rc.Flags.Timeout = true
	}

	// Note: x-agentcc-timeout-ms is set via setAgentccHeaders (before WriteHeader)
	// using rc.Metadata["timeout_ms"] which was populated above.

	// Traffic mirroring (async, fire-and-forget).
	// Copy request fields before rc is released to the pool. Mirror targets are
	// configured providers, called outside the pipeline, so a key limited to
	// its org's providers is never mirrored: a managed key's mirrored request
	// would not pass through the credits plugin. A mirror target outside the
	// key's provider or model allow-list or its model access groups is skipped
	// (mirrorTargetCheck). A scheduled replay is never mirrored either, whether
	// served by a provider or from the cache: that check reads the presented
	// key, not the submitting key's grants as they are now.
	if m := h.mirror.Load(); m != nil && len(rc.Errors) == 0 && !rc.IsStream && !h.orgProvidersOnly(ctx, rc) && !isScheduledReplay(ctx) {
		reqCopy := *rc.Request

		// Build production info for shadow result capture.
		var prod *routing.ProductionInfo
		if m.Store != nil {
			prodTokens := 0
			prodResponse := ""
			if rc.Response != nil {
				if rc.Response.Usage != nil {
					prodTokens = rc.Response.Usage.TotalTokens
				}
				prodResponse = routing.ExtractResponseText(rc.Response)
			}
			prod = &routing.ProductionInfo{
				RequestID:  rc.RequestID,
				AuthKeyID:  rc.Metadata["auth_key_id"],
				OrgID:      rc.Metadata["org_id"],
				KeyOrgID:   rc.Metadata["key_org_id"],
				Model:      rc.Model,
				Response:   prodResponse,
				LatencyMs:  time.Since(rc.StartTime).Milliseconds(),
				Tokens:     prodTokens,
				StatusCode: 200,
			}
		}
		m.ExecuteAsyncChecked(&reqCopy, rc.Provider, rc.Model, prod, h.mirrorTargetCheck(rc))
	}
}

// mirrorTargetCheck limits a mirrored request to the providers and models the
// calling key may use: the provider allow-list the auth plugin records, the
// key's own model allow-list and the key's model access groups, checked as
// the request path checks them. A mirror is a call the caller did not route,
// so the key's provider list applies to it even for a key type whose routed
// requests skip that list. The lists are read now, while rc is still in use.
func (h *Handlers) mirrorTargetCheck(rc *models.RequestContext) routing.MirrorTargetCheck {
	allowedCSV, limited := rc.Metadata["auth_allowed_providers"]
	allowedProviders := splitCSV(allowedCSV)
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	checker := h.accessGroupChecker
	key := h.lookupRequestKey(rc)
	return func(provider, model string) bool {
		if limited && !slices.Contains(allowedProviders, provider) {
			return false
		}
		if checker.IsEnabled() && len(keyGroups) > 0 {
			if _, ok := checker.Check(model, keyGroups); !ok {
				return false
			}
		}
		return key == nil || key.CanAccessModel(model)
	}
}

// unavailableModelError explains why a non-internal key cannot use model. When
// one of the org's own providers lists the model but cannot be built (its
// base_url was refused, say) that is the reason to report: the generic
// answer would send the caller looking at their API key instead.
func (h *Handlers) modelKnownInCatalog(model string) bool {
	if db := h.ModelDB(); db != nil {
		if _, ok := db.GetExact(model); ok {
			return true
		}
	}
	if mf := h.modelFallbacks.Load(); mf != nil && mf.HasFallbacks(model) {
		return true
	}
	if h.registry != nil {
		if rtr := h.registry.Router(); rtr != nil && rtr.HasTargets(model) {
			return true
		}
		if !strings.Contains(model, "/") && len(h.registry.ProvidersFor(model)) > 0 {
			return true
		}
		for _, m := range h.registry.ListAllModels() {
			if m.ID == model || (m.OwnedBy != "" && strings.EqualFold(m.OwnedBy+"/"+m.ID, model)) {
				return true
			}
		}
	}
	return false
}

func (h *Handlers) unavailableModelError(rc *models.RequestContext, model string) error {
	orgHasAlias := false
	if orgID, orgCfg := h.resolveOrgConfig(rc); orgID != "" {
		if _, providerID, _, err := h.orgProviderFor(orgID, orgCfg, model); err != nil {
			return orgProviderError(model, providerID, err)
		}
		if orgCfg != nil && orgCfg.Routing != nil && len(orgCfg.Routing.ModelFallbacks[model]) > 0 {
			orgHasAlias = true
		}
	}
	if !orgHasAlias && !h.modelKnownInCatalog(model) {
		return models.ErrNotFound("model_not_found", fmt.Sprintf("Model %q not found", model))
	}
	return models.ErrForbidden(fmt.Sprintf("model %q is not available for this API key", model))
}

// orgProviderError turns an org provider that could not be built into the
// error the caller sees. Only a refused base_url is explained in detail; other
// build errors can carry config the caller should not see (orgProviderFor
// logs them).
func orgProviderError(model, providerID string, err error) *models.APIError {
	return orgProviderErrorForSubject(fmt.Sprintf("model %q", model), providerID, err)
}

func orgProviderErrorForSubject(subject, providerID string, err error) *models.APIError {
	var urlErr *providers.BaseURLError
	if errors.As(err, &urlErr) {
		status, errType, code := http.StatusForbidden, models.ErrTypePermission, "provider_base_url_blocked"
		if urlErr.Reason == providers.BaseURLInvalid || urlErr.Reason == providers.BaseURLUnresolvable {
			status, errType, code = http.StatusBadGateway, models.ErrTypeServer, "provider_base_url_unusable"
		}
		return &models.APIError{
			Status: status,
			Type:   errType,
			Code:   code,
			Message: fmt.Sprintf("%s is served by your organization's provider %q, but the gateway will not call it: %s.",
				subject, providerID, urlErr.PublicMessage()),
		}
	}
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeServer,
		Code:    "provider_unavailable",
		Message: fmt.Sprintf("%s is served by your organization's provider %q, but the gateway could not set that provider up; check its configuration.", subject, providerID),
	}
}

// orgProvidersOnly reports whether rc's key may use only its org's own
// providers: any key but an internal one, unless a license authorized the
// request.
func (h *Handlers) orgProvidersOnly(ctx context.Context, rc *models.RequestContext) bool {
	return h.orgProvidersOnlyForKeyType(ctx, rc.Metadata["key_type"])
}

// orgProvidersOnlyForKeyType is the rule behind orgProvidersOnly for callers
// that have a key type but no request context, such as the model listings.
func (h *Handlers) orgProvidersOnlyForKeyType(ctx context.Context, keyType string) bool {
	return h.keyStore != nil && keyType != "internal" && !middleware.IsLicenseAuthorized(ctx)
}

// configuredProvidersBarred reports whether rc's key may never be served by a
// configured provider, not even on the paths that accept one for a managed
// key: an accepted provider lock, a queued job under that lock, and a model
// fallback or failover under it. A managed key is the exception because the
// credits plugin, which runs before the provider call on each of those paths,
// draws its requests from the key's credit balance. Every other key limited
// to its org's providers is barred, including one whose type is unknown.
func (h *Handlers) configuredProvidersBarred(ctx context.Context, rc *models.RequestContext) bool {
	return h.orgProvidersOnly(ctx, rc) && rc.Metadata["key_type"] != "managed"
}

// requestedProviderLock applies the routing settings for just this request.
// The shared resolver stays immutable across organizations.
func (h *Handlers) requestedProviderLock(rc *models.RequestContext, header http.Header, orgCfg *tenant.OrgConfig) (string, *models.APIError) {
	var orgLock *tenant.ProviderLockConfig
	if orgCfg != nil && orgCfg.Routing != nil {
		orgLock = orgCfg.Routing.ProviderLock
	}
	_, fromMetadata := rc.Metadata["provider_lock"]
	requested := fromMetadata || len(header.Values("x-agentcc-provider-lock")) > 0
	if !requested {
		return "", nil
	}
	resolver := h.providerLockResolver
	if resolver == nil || !resolver.IsEnabled() {
		return "", models.ErrBadRequest("provider_lock_disabled", "Provider locking is disabled for this request.")
	}
	target := strings.TrimSpace(resolver.ExtractLock(rc, header))
	if target == "" {
		return "", models.ErrBadRequest("invalid_provider_lock", "A provider lock requires a provider ID.")
	}
	// Organization lists apply only when the organization enables its lock;
	// they can only narrow the operator policy checked by ValidateForOrg.
	var allowed, denied []string
	if orgLock != nil && orgLock.Enabled {
		allowed = orgLock.AllowedProviders
		denied = orgLock.DenyProviders
	}
	if err := resolver.ValidateForOrg(target, allowed, denied); err != nil {
		return "", models.ErrForbidden(err.Error())
	}
	return target, nil
}

// resolveLockedProvider returns the provider an accepted provider lock names.
// A key limited to its org's own providers gets the org's instance of that
// provider, built with the org's credentials, when the org has enabled
// credentials for it. Without them a managed key gets the configured provider
// and any other such key is refused. Internal keys get the configured provider.
// No key gets either while its org's config could not be built
// (unbuiltOrgError).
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
	p, ok := h.registry.GetProvider(lockTarget)
	if !ok {
		return nil, models.ErrNotFound("provider_not_found",
			fmt.Sprintf("Locked provider %q not found", lockTarget))
	}
	return p, nil
}

// globalModelsVisible reports whether r may see the global provider catalog.
// It mirrors the call-time guard in resolveProvider: a key that cannot call a
// global model must not be told the model exists.
func (h *Handlers) globalModelsVisible(r *http.Request) bool {
	keyType := ""
	if ki := h.lookupHeaderKey(r); ki != nil {
		keyType = ki.KeyType
	}
	return !h.orgProvidersOnlyForKeyType(r.Context(), keyType)
}

// resolveProvider resolves the provider for a model and the model name to send
// it. The two names differ when a conditional route, a routing target, or a
// model fallback overrides the requested model; the caller puts the returned
// name on its own request, since only chat requests live on rc.Request.
func (h *Handlers) resolveProvider(ctx context.Context, rc *models.RequestContext, model string) (providers.Provider, string, error) {
	return h.resolveProviderForOrg(ctx, rc, model, nil)
}

func (h *Handlers) resolveProviderForOrg(ctx context.Context, rc *models.RequestContext, model string, orgCfg *tenant.OrgConfig) (providers.Provider, string, error) {
	// An org whose config could not be built is served by no provider, for
	// any key type, so this runs before every other path below.
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, "", err
	}
	// Non-internal keys must not resolve to global (FutureAGI-credentialed) providers.
	// This guard runs first so no code path (model map, conditional routes, registry)
	// can bypass it for user keys.
	if h.orgProvidersOnly(ctx, rc) {
		return nil, "", h.unavailableModelError(rc, model)
	}

	// Check per-org model map first — allows orgs to alias model names to providers.
	if len(rc.OrgModelMap) > 0 {
		if providerID, ok := rc.OrgModelMap[model]; ok {
			p, found := h.registry.GetProvider(providerID)
			if found {
				rc.Provider = providerID
				rc.Metadata["model_map_matched"] = model
				rc.Metadata["model_map_provider"] = providerID
				return p, model, nil
			}
			slog.Warn("org model map matched but provider not found, falling through",
				"model", model, "provider", providerID)
		}
	}

	// Check conditional routes first.
	if cr := h.conditionalRouter.Load(); cr != nil {
		if action := cr.Evaluate(rc); action != nil {
			p, ok := h.registry.GetProvider(action.Provider)
			if ok {
				rc.Provider = action.Provider
				rc.Metadata["routing_rule"] = action.Name
				if action.ModelOverride != "" {
					rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: model, Upstream: action.ModelOverride}
					return p, action.ModelOverride, nil
				}
				return p, model, nil
			}
			slog.Warn("conditional route matched but provider not found",
				"rule", action.Name, "provider", action.Provider)
		}
	}

	// Try primary model first.
	var overrides orgTargetOverride
	if shouldApplyOrgProviderOverride(rc) {
		overrides = h.targetOverrides(ctx, rc, rc.Metadata["org_id"], orgCfg)
	}
	// A scheduled job's routing pick is made only among the targets its key,
	// as it is now, grants. Ordinary requests exclude nothing. A routed pick
	// is served as it is: it is never an excluded target. When resolution
	// fails or does not route (the model map's provider), the job is refused
	// as not authorized exactly where resolution with nothing excluded would
	// have gone to a provider the key does not grant; otherwise the success is
	// served, or the failure goes on to model fallbacks, as without the
	// exclusions. The restricted resolution and the comparison are judged
	// from one read of the targets and their health, so a target readmitted
	// or put in cooldown in between cannot turn a refusal into a retryable
	// error or a fallback, or the reverse. The check is not made after a
	// routed pick.
	excluded, err := scheduledExcludedTargets(h.withScheduledTargetGroups(ctx, rc), h.registry, model)
	if err != nil {
		return nil, "", err
	}
	result, unrestricted, err := h.registry.ResolveForScopeWithUnrestricted(model, excluded, overrides.healthException())
	if (err != nil || result.StrategyName == "") && scheduledResolutionRefused(unrestricted, excluded) {
		return nil, "", models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	if err == nil {
		rc.Provider = result.Provider.ID()
		p := overrides.apply(rc.Provider, result.Provider)
		if p != result.Provider {
			rc.Metadata["org_provider"] = "true"
		}
		if result.StrategyName != "" {
			rc.Metadata["routing_strategy"] = result.StrategyName
		} else if result.ModelMapAfterRouting {
			// No target could be picked; the model map's provider serves.
			rc.Flags.ModelMapLookup = true
		}
		if result.ModelOverride != "" {
			rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: model, Upstream: result.ModelOverride}
			return p, result.ModelOverride, nil
		}
		return p, model, nil
	}

	// The error the requested model failed with, and the one the request
	// fails with when no fallback model is used or admitted.
	primaryErr := err
	if router := h.registry.Router(); router != nil && router.TargetCount(model) > 0 {
		primaryErr = models.ErrProvidersUnavailable(fmt.Sprintf("all providers for model %q are unavailable", model))
	}

	// Try model fallbacks: org-level first, then global.
	var effectiveFallbacks *routing.ModelFallbacks
	if len(rc.OrgModelFallbacks) > 0 {
		effectiveFallbacks = routing.NewModelFallbacks(rc.OrgModelFallbacks)
	} else if mf := h.modelFallbacks.Load(); mf != nil {
		effectiveFallbacks = mf
	}

	if effectiveFallbacks != nil && effectiveFallbacks.HasFallbacks(model) {
		var orgCfg *tenant.OrgConfig
		if h.tenantStore != nil {
			orgCfg = h.tenantStore.Get(rc.Metadata["org_id"])
			rc.AddLogSecrets(orgCfg.ProviderSecrets()...)
		}
		// A scheduled job's key, as it is now, is checked against each
		// candidate before it is chosen; a provider it does not grant is
		// excluded and the same model resolved again, so another provider of
		// that model can still serve it. If that leaves none, the primary's own
		// unavailability is reported below, which stays retryable: skipping a
		// candidate does not refuse the job. A key that is gone, changed or
		// inactive refuses the job. This check passes every candidate of an
		// ordinary request.
		if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
			return nil, "", refusal
		}
		for _, fbModel := range effectiveFallbacks.GetChain(model) {
			// The key's own model and provider limits are checked here. The
			// pre-plugins have not run yet, so Engine.Process applies their
			// model checks to rc.FallbackModel as each of them runs, and
			// fails a refused one with the requested model's own error.
			if h.keyModelAllowed(rc, fbModel) != nil {
				continue
			}
			excluded := make(map[string]bool)
			for ctx.Err() == nil {
				p, id, upstream, ok := h.resolveFallbackProviderExcluding(ctx, rc.Metadata["org_id"], orgCfg, rc, fbModel, excluded)
				if !ok || excluded[id] {
					break
				}
				refusal, stop := h.scheduledCandidateRefusal(ctx, rc, fbModel, upstream, id)
				if stop {
					return nil, "", refusal
				}
				if refusal != nil || !h.keyProviderAllowed(rc, id) {
					excluded[id] = true
					continue
				}
				rc.Provider = id
				rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: fbModel, Upstream: upstream}
				rc.Flags.FallbackAccessGroupModel = fbModel
				rc.FallbackModel = fbModel
				rc.FallbackRefusal = primaryErr
				rc.Flags.FallbackUsed = true
				rc.Metadata["original_model"] = model
				rc.Metadata["fallback_model"] = upstream
				if base, exists := h.registry.GetProvider(id); !exists || base != p {
					rc.Metadata["org_provider_model_match"] = fbModel
				}
				return p, upstream, nil
			}
		}
	}
	return nil, "", primaryErr
}

// dispatchChat records translation decisions for this physical attempt and pins
// price and attribution to the adapter that actually served the response.
func (h *Handlers) dispatchChat(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, p providers.Provider) error {
	if refusal := h.scheduledDispatchRefusal(ctx, rc); refusal != nil {
		return routing.RejectDispatch(refusal)
	}
	noteRouteDrops(w, rc, p, rc.Request)
	markScheduledDispatch(ctx)
	resp, err := h.callChatProvider(ctx, p, rc.Request)
	if err != nil {
		if routing.IsGatewayToolRefusal(err) {
			recordScheduledToolRefusal(ctx, err)
		}
		return scheduledUpstreamError(ctx, err)
	}
	pinPriceTable(rc, p)
	rc.ServedBy = p
	rc.Response = resp
	rc.ResolvedModel = resp.Model
	return nil
}

func (h *Handlers) handleNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig) {
	// Determine effective failover: org routing config takes priority over global.
	effectiveFailover := h.effectiveFailover(orgCfg)
	// A fallback model resolved before the pipeline ran may be refused by
	// it; the later fallbacks are then tried here instead of failing.
	rc.FallbackCandidates = h.fallbackCandidates(rc)

	// A scheduled replay resolved to the model map's provider is dispatched
	// to it directly: failover would re-pick only among the routing targets,
	// none of which could be picked.
	if effectiveFailover != nil && effectiveFailover.IsEnabled() && h.registry.Router() != nil && h.registry.Router().HasTargets(rc.Model) && !keepsModelMapProvider(ctx, rc) {
		h.handleNonStreamWithFailover(ctx, w, rc, effectiveFailover, orgCfg)
		return
	}

	registry := h.healthMonitor.CircuitBreakerRegistry()
	originalModel := rc.Request.Model
	boundFallback := rc.FallbackModel
	servingProvider := provider
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		call := func(p providers.Provider, recheck bool) error {
			return h.callProvider(ctx, registry, rc, p, func() error {
				if recheck {
					if err := h.reAdmitChangedInspection(ctx, rc); err != nil {
						return routing.RejectDispatch(err)
					}
				}
				if err := h.dispatchChat(ctx, w, rc, p); err != nil {
					return err
				}
				servingProvider = p
				return nil
			})
		}
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callModelFallbacks(ctx, rc, orgCfg, rc.Model, refusedFallbackError(rc), true, func(p providers.Provider) error {
				return call(p, true)
			})
		}
		if err := call(provider, false); err != nil {
			return h.callModelFallbacks(ctx, rc, orgCfg, originalModel, err, effectiveFailover != nil && effectiveFailover.ShouldFailover(err) && !isGatewayToolRequestError(err), func(p providers.Provider) error {
				return call(p, true)
			})
		}
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "chat.completions", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Response == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	// A response served without a provider call, such as a cache hit, after
	// the pipeline refused the resolved fallback was not served by the
	// provider resolved for it.
	if resolvedFallbackRefused(rc, boundFallback) && rc.Flags.ShortCircuited {
		servingProvider = nil
	}
	h.setAgentccHeadersForProvider(w, rc, servingProvider)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(rc.Response)
}

func (h *Handlers) handleNonStreamWithFailover(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, fo *routing.Failover, orgCfg *tenant.OrgConfig) {
	originalModel := rc.Request.Model
	originalOverride := rc.Flags.UpstreamOverride
	originalGroupModel := rc.Flags.FallbackAccessGroupModel
	boundFallback := rc.FallbackModel
	registry := fo.CircuitBreakers()
	var servingProvider providers.Provider

	// Wrap the failover loop inside engine.Process so pre-plugins run once,
	// then the failover retries only the provider call, then post-plugins run once.
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		call := func(callCtx context.Context, p providers.Provider) error {
			if err := h.reAdmitChangedInspection(callCtx, rc); err != nil {
				return routing.RejectDispatch(err)
			}
			if err := h.dispatchChat(callCtx, w, rc, p); err != nil {
				return err
			}
			servingProvider = p
			return nil
		}
		// The request carries the refused fallback's model name, which no
		// provider may be sent; only the fallbacks still admitted are tried.
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callModelFallbacks(ctx, rc, orgCfg, rc.Model, refusedFallbackError(rc), true, func(p providers.Provider) error {
				return h.callProvider(ctx, registry, rc, p, func() error { return call(ctx, p) })
			})
		}
		foResult, err := h.executeProviderFailover(h.withScheduledTargetGroups(ctx, rc), rc, fo, orgCfg, func(ctx context.Context, providerID string, p providers.Provider, modelOverride string) error {
			// Reset for this attempt.
			rc.Provider = providerID
			rc.Response = nil
			rc.ResolvedModel = ""
			if modelOverride != "" {
				rc.Request.Model = modelOverride
				// A routing target's override serves the same logical model.
				rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: rc.Model, Upstream: modelOverride}
				rc.Flags.FallbackAccessGroupModel = ""
			} else {
				rc.Request.Model = originalModel
				rc.Flags.UpstreamOverride = originalOverride
				rc.Flags.FallbackAccessGroupModel = originalGroupModel
			}

			return call(ctx, p)
		})

		if err != nil {
			return h.callModelFallbacks(ctx, rc, orgCfg, originalModel, err, !isGatewayToolRequestError(err), func(p providers.Provider) error {
				return h.callProvider(ctx, registry, rc, p, func() error { return call(ctx, p) })
			})
		}

		// Record failover metadata.
		if foResult.FallbackUsed {
			rc.Flags.FallbackUsed = true
			rc.Metadata["failover_original_provider"] = foResult.OriginalProvider
		}
		rc.Metadata["failover_attempts"] = fmt.Sprintf("%d", foResult.Attempts)
		if foResult.StrategyName != "" {
			rc.Metadata["routing_strategy"] = foResult.StrategyName
		}
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "chat.completions", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Response == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeadersForProvider(w, rc, servingProvider)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(rc.Response)
}

func (h *Handlers) handleStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig) {
	sseWriter := streaming.NewSSEWriter(w)
	if sseWriter == nil {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}

	var chunks <-chan models.StreamChunk
	var errCh <-chan error
	var firstChunk *models.StreamChunk
	var servingProvider providers.Provider
	var upstreamStreamCancel context.CancelFunc
	// Time to the serving attempt's first chunk: the routing latency signal,
	// as before per-attempt sampling, rather than the whole stream's length.
	var firstChunkLatency time.Duration
	var lease *routing.ProbeLease
	defer func() { lease.Abandon() }()
	// When the serving attempt's first chunk is only an acknowledgement, the
	// routing latency is taken at the next chunk, counted from servingStart.
	var servingStart time.Time
	var awaitingOutput bool
	// routingLatency is the latency an outcome is recorded with: to the first
	// output, or, for a stream that ends before any, the time it ran.
	routingLatency := func() time.Duration {
		if awaitingOutput {
			return time.Since(servingStart)
		}
		return firstChunkLatency
	}
	defer func() {
		if upstreamStreamCancel != nil {
			upstreamStreamCancel()
		}
	}()
	effectiveFailover := h.effectiveFailover(orgCfg)
	registry := h.healthMonitor.CircuitBreakerRegistry()
	if effectiveFailover != nil {
		registry = effectiveFailover.CircuitBreakers()
	}
	// A fallback model resolved before the pipeline ran may be refused by
	// it; the later fallbacks are then tried here instead of failing.
	rc.FallbackCandidates = h.fallbackCandidates(rc)
	boundFallback := rc.FallbackModel
	finish := func(err error) {
		lease.Complete(ctx, err)
		h.recordProviderOutcome(ctx, servingProvider, routingLatency(), err)
	}

	// callCtx bounds an attempt only until its first chunk. The stream itself
	// lives on the request context: failover cancels callCtx as soon as the
	// attempt returns, which would otherwise end the stream after one chunk.
	openStream := func(callCtx context.Context, callProvider providers.Provider, routed bool) error {
		if refusal := h.scheduledDispatchRefusal(callCtx, rc); refusal != nil {
			return routing.RejectDispatch(refusal)
		}
		if err := h.reAdmitChangedInspection(callCtx, rc); err != nil {
			return routing.RejectDispatch(err)
		}
		attemptCtx, attemptCancel := context.WithCancel(ctx)
		start := time.Now()
		noteRouteDrops(w, rc, callProvider, rc.Request)
		markScheduledDispatch(callCtx)
		candidateChunks, candidateErrCh := callProvider.StreamChatCompletion(attemptCtx, rc.Request)
		if candidateChunks == nil {
			attemptCancel()
			err := models.ErrUpstreamProvider(http.StatusBadGateway, "upstream provider returned no stream")
			h.recordProviderOutcome(callCtx, callProvider, time.Since(start), err)
			return err
		}

		// Only routed attempts can switch providers before headers. On a
		// direct stream, deliver buffered output and then its terminal error.
		var chunk *models.StreamChunk
		var err error
		if routed {
			chunk, err = waitForFirstStreamChunk(callCtx, candidateChunks, candidateErrCh)
		} else {
			chunk, candidateErrCh, err = waitForFirstStreamChunkWithErrCh(callCtx, candidateChunks, candidateErrCh)
		}
		if err != nil {
			h.recordProviderOutcome(callCtx, callProvider, time.Since(start), err)
			cancelAndDrainStream(attemptCancel, candidateChunks)
			return err
		}
		firstChunkLatency = time.Since(start)
		servingStart = start
		awaitingOutput = chunk.Acknowledgement

		if upstreamStreamCancel != nil {
			cancelAndDrainStream(upstreamStreamCancel, chunks)
		}
		upstreamStreamCancel = attemptCancel
		servingProvider = callProvider
		pinPriceTable(rc, callProvider)
		rc.ServedBy = callProvider
		chunks = candidateChunks
		errCh = candidateErrCh
		firstChunk = chunk
		return nil
	}

	// Direct/model fallback calls own their admission; routed startup retries
	// are already admitted by executeProviderFailover.
	openAdmittedStream := func(callCtx context.Context, p providers.Provider) error {
		admitted, err := h.admitDirectProvider(callCtx, registry, rc, rc.Provider, p)
		if err != nil {
			return err
		}
		err = openStream(callCtx, p, false)
		if err != nil {
			admitted.Complete(callCtx, err)
		} else {
			lease = admitted
		}
		return err
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		originalModel := rc.Request.Model
		originalOverride := rc.Flags.UpstreamOverride
		originalGroupModel := rc.Flags.FallbackAccessGroupModel
		tryModelFallbacks := func(firstErr error) error {
			return h.callModelFallbacks(ctx, rc, orgCfg, originalModel, firstErr, effectiveFailover != nil && effectiveFailover.ShouldFailover(firstErr) && !isGatewayToolRequestError(firstErr), func(p providers.Provider) error {
				return openAdmittedStream(ctx, p)
			})
		}
		// The provider resolved for a refused fallback, and the model name it
		// carries, are not used; only the fallbacks still admitted are tried.
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callModelFallbacks(ctx, rc, orgCfg, rc.Model, refusedFallbackError(rc), true, func(p providers.Provider) error {
				return openAdmittedStream(ctx, p)
			})
		}

		if effectiveFailover != nil && effectiveFailover.IsEnabled() && h.registry.Router() != nil && h.registry.Router().HasTargets(rc.Model) {
			result, err := h.executeProviderFailover(h.withScheduledTargetGroups(ctx, rc), rc, effectiveFailover, orgCfg, func(callCtx context.Context, id string, p providers.Provider, modelOverride string) error {
				rc.Provider = id
				if modelOverride != "" {
					rc.Request.Model = modelOverride
					rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: rc.Model, Upstream: modelOverride}
					rc.Flags.FallbackAccessGroupModel = ""
				} else {
					rc.Request.Model = originalModel
					rc.Flags.UpstreamOverride = originalOverride
					rc.Flags.FallbackAccessGroupModel = originalGroupModel
				}
				return openStream(callCtx, p, true)
			}, &lease)
			if err != nil {
				return tryModelFallbacks(err)
			}
			if result != nil {
				rc.Provider = result.ProviderID
				if result.ModelOverride != "" {
					rc.Request.Model = result.ModelOverride
				}
				if result.FallbackUsed {
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_provider"] = result.OriginalProvider
					rc.Metadata["fallback_provider"] = result.ProviderID
				}
				if result.StrategyName != "" {
					rc.Metadata["routing_strategy"] = result.StrategyName
				}
			}
			return nil
		}

		if err := openAdmittedStream(ctx, provider); err != nil {
			return tryModelFallbacks(err)
		}
		return nil
	}

	// Run pre-plugins before opening the upstream stream.
	if err := h.processTextInspection(ctx, rc, "chat.completions", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		// Short-circuited (e.g., cache hit) - return as JSON even if stream was requested.
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(rc.Response)
		return
	}

	if chunks == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}

	// Set Prism headers after pre-plugins have run but before the streaming body starts.
	h.setAgentccHeadersForProvider(w, rc, servingProvider)
	sseWriter.WriteHeaders()

	// Create a cancellable context for stream guardrail checks.
	// Cancelling this ensures spawned guardrail goroutines are stopped on exit.
	streamCtx, streamCancel := context.WithCancel(ctx)
	defer streamCancel()

	// Track the last usage from stream chunks so we can populate rc.Response
	// after the stream completes (providers send usage in the final chunk).
	var seen streamUsage
	var streamID string
	var streamCreated int64
	capture := newStreamCapture(h.captureStreamContent)

	// finalizeStream populates rc.Response with accumulated usage and runs
	// post-plugins (cost, credits, logging, otel, prometheus). Must be called
	// before every return from the streaming loop. When detach is true, uses
	// a background context so post-plugins run even after client disconnect.
	finalizeStream := func(detach bool) *models.StreamChunk {
		usage := seen.accounted(rc)
		rc.Response = &models.ChatCompletionResponse{
			ID:      streamID,
			Object:  "chat.completion",
			Created: streamCreated,
			Model:   rc.ResolvedModel,
			Usage:   usage, // nil only when nothing was relayed
		}
		capture.applyTo(rc.Response)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
		if detach {
			return nil
		}
		return h.buildStreamingMetadataChunk(rc, streamID, streamCreated, seen.usage)
	}

	// Set up streaming guardrail checker if enabled.
	var streamChecker *guardrails.StreamGuardrailChecker
	if h.streamGuardrailCfg.Enabled && h.guardrailEngine != nil && h.guardrailEngine.PostCount() > 0 {
		var keyPolicy *policy.Policy
		if keyID := rc.Metadata["auth_key_id"]; keyID != "" && h.policyStore != nil {
			keyPolicy = h.policyStore.Get(keyID)
		}
		rp := policy.RequestPolicyNone
		if rpStr := rc.Metadata["x-guardrail-policy"]; rpStr != "" {
			if parsed, ok := policy.ParseRequestPolicy(rpStr); ok {
				rp = parsed
			}
		}
		streamChecker = guardrails.NewStreamChecker(
			h.guardrailEngine, h.streamGuardrailCfg,
			keyPolicy, rp, rc.Request, rc.Metadata,
		).WithCallerMetadataKeys(rc.CustomMetadataKeys)
	}

	for {
		if firstChunk != nil {
			chunk := *firstChunk
			firstChunk = nil
			if streamID == "" && chunk.ID != "" {
				streamID = chunk.ID
			}
			if streamCreated == 0 && chunk.Created != 0 {
				streamCreated = chunk.Created
			}
			if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
				rc.ResolvedModel = chunk.Model
			}
			seen.observe(chunk)
			capture.observe(chunk)

			if streamChecker != nil {
				if res := streamChecker.ProcessChunk(streamCtx, chunk); res.Blocked {
					res.StoreBlock(rc)
					sseWriter.WriteError(models.ErrGuardrailBlocked("stream_blocked", res.Message))
					finalizeStream(false)
					return
				}
			}

			if err := sseWriter.WriteChunk(chunk); err != nil {
				slog.Warn("error writing stream chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				finalizeStream(false)
				return
			}
			continue
		}

		select {
		case chunk, ok := <-chunks:
			if !ok {
				outcome := closedStreamOutcome(ctx, errCh)
				finish(outcome.err)
				if outcome.err != nil {
					markClientCancelled(ctx, rc)
					apiErr := outcome.apiError(ctx)
					if apiErr != nil {
						rc.AddError(apiErr)
						sseWriter.WriteError(apiErr)
					}
					finalizeStream(ctx.Err() != nil)
					return
				}
				// Stream complete — run final guardrail check.
				if streamChecker != nil {
					if res := streamChecker.Finish(streamCtx); res.Blocked {
						res.StoreBlock(rc)
						sseWriter.WriteError(models.ErrGuardrailBlocked("stream_blocked", res.Message))
					} else if res.Disclaimer != "" {
						disclaimer := res.Disclaimer
						disclaimerChunk := models.StreamChunk{
							Choices: []models.StreamChoice{
								{Delta: models.Delta{Content: &disclaimer}},
							},
						}
						sseWriter.WriteChunk(disclaimerChunk)
					}
				}
				metadataChunk := finalizeStream(false)
				if metadataChunk != nil {
					if err := sseWriter.WriteChunk(*metadataChunk); err != nil {
						slog.Warn("error writing final stream metadata chunk",
							"request_id", rc.RequestID,
							"error", err,
						)
					}
				}
				sseWriter.WriteDone()
				return
			}
			if awaitingOutput && !chunk.Acknowledgement {
				if chunk.ReceivedAt.IsZero() {
					firstChunkLatency = time.Since(servingStart)
				} else {
					firstChunkLatency = chunk.ReceivedAt.Sub(servingStart)
				}
				awaitingOutput = false
			}
			if streamID == "" && chunk.ID != "" {
				streamID = chunk.ID
			}
			if streamCreated == 0 && chunk.Created != 0 {
				streamCreated = chunk.Created
			}
			if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
				rc.ResolvedModel = chunk.Model
			}
			seen.observe(chunk)
			capture.observe(chunk)

			// Run streaming guardrail check.
			if streamChecker != nil {
				if res := streamChecker.ProcessChunk(streamCtx, chunk); res.Blocked {
					res.StoreBlock(rc)
					sseWriter.WriteError(models.ErrGuardrailBlocked("stream_blocked", res.Message))
					finalizeStream(false)
					return
				}
			}

			if err := sseWriter.WriteChunk(chunk); err != nil {
				slog.Warn("error writing stream chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				finalizeStream(false)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				// A terminal error travels on a separate channel. Account for usage
				// queued before it without forwarding content after the failure.
				for range len(chunks) {
					seen.observeCounts(<-chunks)
				}
				finish(err)
				outcome := streamOutcome{err: err, fromProvider: true}
				if apiErr := outcome.apiError(ctx); apiErr != nil {
					rc.AddError(apiErr)
					sseWriter.WriteError(apiErr)
				}
				finalizeStream(false)
				return
			}

		case <-ctx.Done():
			outcome := closedStreamOutcome(ctx, errCh)
			finish(outcome.err)
			markClientCancelled(ctx, rc)
			// The client left, or the request reached its deadline; only the
			// second has anyone to tell. streamCancel() in defer stops the
			// guardrail goroutines. Drain remaining chunks to unblock the
			// provider goroutine.
			if apiErr := outcome.apiError(ctx); apiErr != nil {
				rc.AddError(apiErr)
				sseWriter.WriteError(apiErr)
			}
			go func() {
				for range chunks {
				}
			}()
			// Run post-plugins synchronously with detached context to avoid
			// data race with defer rc.Release() in the caller.
			finalizeStream(true)
			return
		}
	}
}

func (h *Handlers) buildStreamingMetadataChunk(rc *models.RequestContext, streamID string, streamCreated int64, usage *models.Usage) *models.StreamChunk {
	model := rc.ResolvedModel
	if model == "" && rc.Request != nil {
		model = rc.Request.Model
	}
	if streamID == "" {
		streamID = rc.RequestID
	}
	if streamCreated == 0 {
		streamCreated = time.Now().Unix()
	}

	return &models.StreamChunk{
		ID:              streamID,
		Object:          "chat.completion.chunk",
		Created:         streamCreated,
		Model:           model,
		Choices:         []models.StreamChoice{},
		Usage:           usage,
		AgentccMetadata: streamMetadata(rc),
	}
}

// Routed chat can still fail over before it commits headers. A provider that has
// already reported failure is not a usable attempt, even with buffered text.
func waitForFirstStreamChunk(ctx context.Context, chunks <-chan models.StreamChunk, errCh <-chan error) (*models.StreamChunk, error) {
	first, remaining, err := waitForFirstStreamChunkWithErrCh(ctx, chunks, errCh)
	if err == nil {
		if queued := pendingStreamOutcome(remaining); queued != nil {
			return nil, queued
		}
	}
	return first, err
}

// waitForFirstStreamChunkWithErrCh waits for the first chunk or a startup error.
// If an error is observed while a chunk is already buffered on chunks, the
// stream has produced output: it returns that chunk, an error channel still
// carrying any saved terminal error, and a nil startup error so the caller
// forwards and accounts for the queued output before reporting the error.
func waitForFirstStreamChunkWithErrCh(ctx context.Context, chunks <-chan models.StreamChunk, errCh <-chan error) (*models.StreamChunk, <-chan error, error) {
	isEmptyAck := func(c models.StreamChunk) bool {
		return c.Acknowledgement && len(c.Choices) == 0 && c.Usage == nil
	}
	// Handle a queued failure exactly like one selected while waiting. A
	// provider queues its output before its terminal error, while an empty
	// acknowledgement carries no payload and must not suppress startup fallback.
	onError := func(err error) (*models.StreamChunk, <-chan error, error) {
		for {
			select {
			case chunk, ok := <-chunks:
				if !ok {
					return nil, errCh, err
				}
				if isEmptyAck(chunk) {
					continue
				}
				saved := make(chan error, 1)
				saved <- err
				close(saved)
				return &chunk, saved, nil
			default:
				return nil, errCh, err
			}
		}
	}
	if err := pendingStreamOutcome(errCh); err != nil {
		return onError(err)
	}

	for {
		select {
		case chunk, ok := <-chunks:
			if !ok {
				// A provider sends its error before it closes chunks, and
				// sends none once ctx is done; see closedStreamError.
				if outcome := closedStreamOutcome(ctx, errCh); outcome.err != nil {
					return nil, errCh, outcome.err
				}
				return nil, errCh, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream closed before sending any chunks")
			}
			if isEmptyAck(chunk) {
				if err := pendingStreamOutcome(errCh); err != nil {
					return onError(err)
				}
			}
			return &chunk, errCh, nil
		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				return onError(err)
			}
		case <-ctx.Done():
			return nil, errCh, closedStreamOutcome(ctx, errCh).err
		}
	}
}

func cancelAndDrainStream(cancel context.CancelFunc, chunks <-chan models.StreamChunk) {
	if cancel != nil {
		cancel()
	}
	if chunks == nil {
		return
	}
	go func() {
		for range chunks {
		}
	}()
}

func (h *Handlers) setAgentccHeaders(w http.ResponseWriter, rc *models.RequestContext) {
	provider, _ := h.servingProvider(rc)
	h.setAgentccHeadersForProvider(w, rc, provider)
}

// Chat retries can switch between base and org instances with the same ID.
// Pass the successful instance rather than reconstructing it from routing metadata.
func (h *Handlers) setAgentccHeadersForProvider(w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	w.Header().Set("x-agentcc-provider", rc.Provider)
	if rc.ResolvedModel != "" {
		w.Header().Set("x-agentcc-model-used", rc.ResolvedModel)
	}

	if reason := rc.Metadata[metadataErrorKey]; reason != "" {
		w.Header().Set("x-agentcc-metadata-error", reason)
	}

	latency := rc.Elapsed()
	w.Header().Set("x-agentcc-latency-ms", latencyString(latency))

	if cost, ok := rc.Metadata["cost"]; ok {
		w.Header().Set("x-agentcc-cost", cost)
	}
	if status, ok := rc.Metadata["cache_status"]; ok && status != "" {
		w.Header().Set("x-agentcc-cache", status)
	} else if rc.Flags.CacheHit {
		w.Header().Set("x-agentcc-cache", "hit")
	}
	// A cache hit makes no provider attempt, so nothing above set the notes
	// header. Report the notes the cache restored with the cached response;
	// callers cannot write translation_drops metadata (see the denylist).
	if rc.Flags.CacheHit {
		if drops := rc.Metadata["translation_drops"]; drops != "" {
			w.Header().Set("x-agentcc-translation-drops", drops)
		}
	}
	if rc.Flags.GuardrailTriggered {
		w.Header().Set("x-agentcc-guardrail-triggered", "true")
	}
	if rc.Flags.FallbackUsed {
		w.Header().Set("x-agentcc-fallback-used", "true")
	}
	if strategy, ok := rc.Metadata["routing_strategy"]; ok {
		w.Header().Set("x-agentcc-routing-strategy", strategy)
	}
	if timeout, ok := rc.Metadata["timeout_ms"]; ok {
		w.Header().Set("x-agentcc-timeout-ms", appliedTimeoutMs(provider, timeout))
	}

	// Advanced routing headers.
	if _, ok := rc.Metadata["provider_locked"]; ok {
		w.Header().Set("x-agentcc-provider-locked", rc.Metadata["provider_lock_target"])
	}
	if tier, ok := rc.Metadata["complexity_tier"]; ok {
		w.Header().Set("x-agentcc-complexity-tier", tier)
	}
	if winner, ok := rc.Metadata["race_winner"]; ok {
		w.Header().Set("x-agentcc-race-winner", winner)
	}

	// Credit headers for managed keys.
	if v, ok := rc.Metadata["credits_used"]; ok {
		w.Header().Set("x-agentcc-credits-used", v)
	}
	if v, ok := rc.Metadata["credits_remaining"]; ok {
		w.Header().Set("x-agentcc-credits-remaining", v)
	}

	// Rate limit headers.
	if v, ok := rc.Metadata["ratelimit_limit"]; ok {
		w.Header().Set("x-ratelimit-limit-requests", v)
	}
	if v, ok := rc.Metadata["ratelimit_remaining"]; ok {
		w.Header().Set("x-ratelimit-remaining-requests", v)
	}
	if v, ok := rc.Metadata["ratelimit_reset"]; ok {
		w.Header().Set("x-ratelimit-reset-requests", v)
	}
}

func latencyString(d time.Duration) string {
	return strconv.FormatInt(d.Milliseconds(), 10)
}

func splitCSV(s string) []string {
	parts := strings.Split(s, ",")
	result := make([]string, 0, len(parts))
	for _, p := range parts {
		if t := strings.TrimSpace(p); t != "" {
			result = append(result, t)
		}
	}
	return result
}

// applyCallerMetadata records the caller's own dimensions on the request
// context, from both channels that carry them: the x-agentcc-metadata header
// and the OpenAI-spec `metadata` body field. Either one is the gateway's
// equivalent of calling span.SetAttribute() in a natively instrumented service.
//
// The header wins on conflict. It is set by the calling infrastructure, and
// infrastructure tagging should not be overridable by the payload it forwards.
//
// body is the request body's own metadata object, or nil for endpoints whose
// body has no such field.
func applyCallerMetadata(rc *models.RequestContext, r *http.Request, body json.RawMessage) {
	if len(body) > 0 {
		mergeCallerMetadata(rc, body)
	}
	if meta := r.Header.Get("x-agentcc-metadata"); meta != "" {
		parseMetadataHeader(meta, rc)
	}
}

// metadataErrorKey flags a request whose x-agentcc-metadata header carried no
// dimensions because it is not a JSON object. The request still goes through:
// refusing it would break callers that send a bad header today. The flag
// reaches the request log row and the x-agentcc-metadata-error response
// header, so the unattributed cost can be traced back to its caller.
const metadataErrorKey = "metadata_error"

// parseMetadataHeader records the dimensions carried by the x-agentcc-metadata
// header, and flags a header that is not a JSON object.
func parseMetadataHeader(meta string, rc *models.RequestContext) {
	if !mergeCallerMetadata(rc, json.RawMessage(meta)) {
		rc.Metadata[metadataErrorKey] = "x-agentcc-metadata is not a JSON object"
		// Requests on config-file keys write no log row, so this line is what
		// an operator can find. The header's value is not logged.
		slog.Warn("x-agentcc-metadata is not a JSON object",
			"request_id", rc.RequestID, "header_bytes", len(meta))
	}
}

// applyCallerExtras snapshots the request body's unknown top-level fields onto
// the request context, so telemetry can export what the caller actually sent.
//
// These are not exotic: ChatCompletionRequest.UnmarshalJSON matches against a
// fixed list of ~23 field names, so every OpenAI parameter added since —
// reasoning_effort, parallel_tool_calls, store, prediction — arrives here too,
// alongside whatever an SDK's extra_body carried.
//
// Taken at parse time on purpose. The translation layer writes its own state
// into the same Extra map on the canonical request, and reading it later would
// export gateway internals as if the caller had sent them. A snapshot taken
// before any of that runs excludes them by provenance, with no list of our own
// key names to keep correct.
//
// Scalars only. A nested object or array cannot be exported as a queryable
// attribute anyway, and objects are where credentials live when someone passes
// service-account JSON through extra_body.
func applyCallerExtras(rc *models.RequestContext, extra map[string]json.RawMessage) {
	for k, raw := range extra {
		// metadata is the curated dimension channel and has already been read.
		if k == "metadata" {
			continue
		}
		recordCallerExtra(rc, k, raw)
	}
}

// applyCallerExtrasFromBody is applyCallerExtras for dialects the gateway does
// not unmarshal into a canonical struct — the Anthropic and Gemini endpoints.
//
// It reads the raw body instead of a parsed request because both of those
// handlers have a native pass-through path that forwards the caller's bytes
// untouched; there is no struct to hang unknown fields off, and adding one
// would still miss the pass-through. `known` is the dialect's own field set.
func applyCallerExtrasFromBody(rc *models.RequestContext, body []byte, known map[string]struct{}) {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(body, &raw); err != nil {
		return
	}
	for k, v := range raw {
		if _, isSpec := known[k]; isSpec {
			continue
		}
		recordCallerExtra(rc, k, v)
	}
}

// recordCallerExtra vets one caller-supplied body field and stores it.
func recordCallerExtra(rc *models.RequestContext, key string, raw json.RawMessage) {
	if isCredentialShapedKey(key) {
		rc.CallerExtrasDropped++
		return
	}
	v, ok := decodeScalar(raw)
	if !ok {
		rc.CallerExtrasDropped++
		return
	}
	if rc.CallerExtras == nil {
		rc.CallerExtras = make(map[string]any, 8)
	}
	rc.CallerExtras[key] = v
}

// decodeScalar returns a JSON string, number or bool as its Go value. Anything
// else — object, array, null — is not a scalar and is reported as such.
//
// Numbers keep their type rather than becoming strings: an integer exported as
// an int lands in the platform's numeric attribute column, where a range filter
// works. That is worth more than matching how metadata stringifies everything.
func decodeScalar(raw json.RawMessage) (any, bool) {
	var v any
	if err := json.Unmarshal(raw, &v); err != nil {
		return nil, false
	}
	switch t := v.(type) {
	case string, bool:
		return t, true
	case float64:
		// json.Unmarshal makes every number a float64. Integral values go back
		// to int64 so they render as 3 rather than 3.0 in a trace UI.
		if t == math.Trunc(t) && math.Abs(t) < 1<<53 {
			return int64(t), true
		}
		return t, true
	default:
		return nil, false
	}
}

// isCredentialShapedKey is the last line of defence over scalar-only filtering
// and value redaction, not the only one. Over-blocking here costs an absent
// attribute; under-blocking costs a leaked secret, so the match is deliberately
// broad.
func isCredentialShapedKey(key string) bool {
	lower := strings.ToLower(key)
	for _, needle := range []string{
		"secret", "token", "credential", "password", "passwd",
		"api_key", "apikey", "private_key", "bearer", "signature",
		// Not a bare "auth": that also swallows author and authority, which
		// are ordinary body fields. Separator-less forms like authtoken are
		// caught by "token" above.
		"authorization", "auth_", "auth-",
	} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
}

// mergeCallerMetadata merges one JSON object of caller dimensions into the
// request context. Security-sensitive keys are blocked to prevent client-side
// injection, and accepted keys are recorded on the context so telemetry can
// tell them apart from the metadata plugins write themselves.
//
// Values are decoded leniently: a JSON string is unquoted, anything else keeps
// its JSON text. Strict string-only decoding threw away the whole object over
// one numeric value, which is a silent and very confusing way to lose every
// dimension a caller sent.
func mergeCallerMetadata(rc *models.RequestContext, raw json.RawMessage) bool {
	var m map[string]json.RawMessage
	if err := json.Unmarshal(raw, &m); err != nil || m == nil {
		return false
	}
	for k, rv := range m {
		if isBlockedMetadataKey(k) {
			continue
		}
		var v string
		if err := json.Unmarshal(rv, &v); err != nil {
			v = string(rv)
		}
		// Dedup against the accepted list, not against rc.Metadata: that map
		// also holds internal keys the plugins wrote, and a caller key that
		// collides with one still has to be recorded as caller-supplied.
		if !slices.Contains(rc.CustomMetadataKeys, k) {
			rc.CustomMetadataKeys = append(rc.CustomMetadataKeys, k)
		}
		rc.Metadata[k] = v
	}
	return true
}

// isBlockedMetadataKey returns true for metadata keys that must not be
// set by external callers via x-agentcc-metadata header. These keys are
// reserved for internal use by auth, budget, rate-limiting, and other plugins.
func isBlockedMetadataKey(key string) bool {
	lower := strings.ToLower(key)
	for _, prefix := range []string{
		"auth_", "key_", "org_", "budget_", "ratelimit_",
		"cache_", "guardrail_", "credit_", "credits_",
		// The RBAC plugin owns the rbac_ family: the role and team it resolved
		// for the calling key. Budgets charge rbac_team when the key names no
		// team, so it must come from the plugin and never from the caller.
		"rbac_",
		// License auth, inspection dispatch, and edge-cache headers/opt-in are
		// reserved for server-managed request metadata.
		"license_", "inspection_", "edge_cache",
	} {
		if strings.HasPrefix(lower, prefix) {
			return true
		}
	}
	// Block specific keys that don't follow a prefix pattern.
	//
	// The cost family is listed exactly rather than by prefix. The plugins own
	// "cost", "cost_source" and the four cost_* keys below and nothing else,
	// while any prefix wide enough to cover them also swallows cost_center and
	// cost_code — ordinary business dimensions. A new internal cost_* key must
	// be added here by hand (the cost plugin's Metadata* constants).
	switch lower {
	case "authorization", "client_ip", "timeout_ms", "cost", "cost_source",
		"cost_reported_unit", "cost_is_byok", "cost_catalogue", "cost_reported_zero",
		"translation_drops", usageEstimatedKey, metadataErrorKey:
		return true
	case "provider_locked", "provider_lock_target":
		// Lock results belong to the server; provider_lock remains a caller request.
		return true
	case "gateway_log_storage_mode", "gateway_logs_storage_mode", "gateway_log_storage_enabled":
		// Owned by the organization retention/ZDR policy (OME-1480). Callers
		// must never inject log-storage control flags through x-agentcc-metadata
		// or request body metadata to bypass request logging, alerts, webhooks,
		// or storage metering.
		return true
	case "model_alias":
		// The access-group alias a request named. The server writes it after
		// the caller's metadata is merged, and only when an alias resolves; the
		// cost plugin multiplies the cost by the alias's configured factor
		// (cost_tracking.alias_cost_factors). Listed exactly, like the cost
		// family: a model_ prefix would also swallow caller dimensions such as
		// model_version. Another model_* key that pricing or budgets read must
		// be added here by hand.
		return true
	case "audio_seconds", "input_characters":
		// Usage the server measures on audio, speech and embedding requests,
		// which the cost plugin prices and the request log stores. Listed
		// exactly, like the cost family: an audio_ or input_ prefix would also
		// swallow caller dimensions such as audio_language or input_source.
		// Another measured-usage key the cost plugin prices must be added here
		// by hand.
		return true
	case models.MetadataVideoID, models.MetadataVideoSettlement, models.MetadataVideoCostUSD,
		models.MetadataVideoGlobalScopes, models.MetadataVideoWire:
		// The video family is listed exactly too, for the same reason as the
		// cost family. The video lifecycle and the budget and cost plugins own
		// these keys: they say whether a request's spend is already recorded,
		// what a video request cost, which budget scopes a submission reserves
		// and which job and dialect it belongs to. A video_ prefix would also
		// swallow ordinary business dimensions such as video_title. A new
		// internal video_* key must be added here by hand (the
		// models.MetadataVideo* constants).
		return true
	}
	return false
}

// clientIP returns the client address recorded as client_ip and judged by
// ip_acl and per-key allowed_ips. X-Forwarded-For is honoured only for the
// configured number of trusted proxy hops (ip_acl.trusted_proxies); with the
// default of 0 it is the TCP peer. X-Real-IP is never trusted. See
// trustedClientIP.
func (h *Handlers) clientIP(r *http.Request) string {
	return trustedClientIP(r, h.trustedProxies)
}

// extractBodySessionID extracts session_id from the request body's "metadata"
// field (which lands in Extra for chat completion requests).
func extractBodySessionID(extra map[string]json.RawMessage) string {
	if extra == nil {
		return ""
	}
	raw, ok := extra["metadata"]
	if !ok {
		return ""
	}
	var meta map[string]interface{}
	if err := json.Unmarshal(raw, &meta); err != nil {
		return ""
	}
	if sid, ok := meta["session_id"].(string); ok && sid != "" {
		return sid
	}
	return ""
}

// ModelDB returns the current model database.
func (h *Handlers) ModelDB() *modeldb.ModelDB {
	if h.modelDB == nil {
		return nil
	}
	return h.modelDB.Load()
}

// discoveryModels gives list and detail the same provider for each visible ID,
// filtered to what the caller's API key is permitted to invoke.
func (h *Handlers) discoveryModels(r *http.Request) []models.ModelObject {
	var global []models.ModelObject
	if h.globalModelsVisible(r) {
		global = h.registry.ListAllModels()
	}
	merged := mergeModelObjects(global, h.orgScopedModels(r, global))
	ki := h.lookupHeaderKey(r)
	if ki == nil || (len(ki.AllowedModels) == 0 && len(ki.AllowedProviders) == 0) {
		return merged
	}
	return filterDiscoveryModelsForKey(ki, merged)
}

func keyAllowsProvider(ki *authpkg.APIKey, provider string) bool {
	if ki == nil || ki.KeyType == "internal" || len(ki.AllowedProviders) == 0 {
		return true
	}
	for _, p := range ki.AllowedProviders {
		if p == "*" || strings.EqualFold(p, provider) {
			return true
		}
	}
	return false
}

// matchedAllowedModelID returns the callable model ID for m if ki permits it.
// Supports both bare IDs ("gpt-4o-mini") and provider-qualified IDs
// ("openrouter/openai/gpt-4o-mini"), matching the provider prefix case-insensitively.
func matchedAllowedModelID(ki *authpkg.APIKey, m models.ModelObject) (string, bool) {
	if ki == nil || len(ki.AllowedModels) == 0 {
		return m.ID, true
	}
	if ki.CanAccessModel(m.ID) {
		return m.ID, true
	}
	if m.OwnedBy != "" {
		qualified := m.OwnedBy + "/" + m.ID
		if ki.CanAccessModel(qualified) {
			return qualified, true
		}
		// Handle case-variant provider names (e.g. stored "OpenRouter" vs key "openrouter/...")
		prefix := m.OwnedBy + "/"
		for _, allowed := range ki.AllowedModels {
			if len(allowed) > len(prefix) && strings.EqualFold(allowed[:len(prefix)], prefix) && allowed[len(prefix):] == m.ID {
				return allowed, true
			}
		}
	}
	return "", false
}

func filterDiscoveryModelsForKey(ki *authpkg.APIKey, in []models.ModelObject) []models.ModelObject {
	out := make([]models.ModelObject, 0, len(in))
	seen := make(map[string]bool, len(in))
	for _, m := range in {
		if !keyAllowsProvider(ki, m.OwnedBy) {
			continue
		}
		id, ok := matchedAllowedModelID(ki, m)
		if !ok || seen[id] {
			continue
		}
		seen[id] = true
		m.ID = id
		out = append(out, m)
	}
	return out
}

// ListModels handles GET /v1/models.
func (h *Handlers) ListModels(w http.ResponseWriter, r *http.Request) {
	allModels := h.discoveryModels(r)
	db := h.ModelDB()
	quote := h.discoveryQuote(r)
	enriched := make([]models.EnrichedModelObject, 0, len(allModels))
	for _, m := range allModels {
		table := quote(m)
		enriched = append(enriched, enrichModel(db, m, table))
	}

	resp := models.EnrichedModelListResponse{
		Object: "list",
		Data:   enriched,
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

// enrichModel adds what the price table says about m. The entry is found by
// ModelDB.PriceKey, as the cost plugin prices a request, so a model the
// provider lists bare ("sonar") shows the entry keyed under the provider
// ("perplexity/sonar"). table is the provider's price-table name.
func enrichModel(db *modeldb.ModelDB, m models.ModelObject, table string) models.EnrichedModelObject {
	em := models.EnrichedModelObject{
		ID:      m.ID,
		Object:  m.Object,
		Created: m.Created,
		OwnedBy: m.OwnedBy,
	}
	if db == nil {
		return em
	}
	info, ok := db.Get(db.PriceKey(m.ID, m.OwnedBy, table))
	if !ok {
		return em
	}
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
	return em
}

// priceTableName is the name the price table keys a provider's models under,
// as the provider that would serve an org's request states it: the org's own
// provider when the org has that provider enabled, else the config.yaml
// provider with that ID. The org's name comes from its config, not from a
// built instance, which exists only after the org's first request through it.
// It is for model discovery, where nothing is served; costing uses
// servedPriceTableName.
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

// discoveryQuote caches table names by instance, not just provider ID: the
// same internal key may see base and explicitly selected org models together.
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
			// Org-only discovery still lists configured models before credentials are added.
			if pc != nil && pc.Enabled && (orgOnly || pc.HasCredentials() && (allowsImplicitOrgOverride(keyType) ||
				len(orgModelMatches(cfg, []string{m.OwnedBy}, m.ID)) != 0)) {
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

// lookupHeaderKey returns the API key presented in r's headers, or nil.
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

func (h *Handlers) orgScopedModels(r *http.Request, global []models.ModelObject) []models.ModelObject {
	if h.tenantStore == nil {
		return nil
	}
	ki := h.lookupHeaderKey(r)
	if ki == nil {
		return nil
	}
	orgID := ki.Metadata["org_id"]
	if orgID == "" {
		return nil
	}
	orgCfg := h.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Providers == nil {
		return nil
	}

	// A model several providers list is owned by the one inference routes to
	// (orgModelMatches), so its price is the same on every call and matches
	// what a request costs. A model only providers that cannot serve list keeps
	// the first of those.
	servable, unservable := orgProviderIDs(orgCfg)
	globalIDs := make(map[string]bool, len(global))
	for _, m := range global {
		globalIDs[m.ID] = true
	}
	seen := make(map[string]bool)
	result := make([]models.ModelObject, 0)
	for _, providerName := range append(servable, unservable...) {
		for _, modelID := range orgCfg.Providers[providerName].Models {
			if seen[modelID] {
				continue
			}
			seen[modelID] = true
			owner := providerName
			if matches := orgModelMatches(orgCfg, servable, modelID); len(matches) > 0 {
				owner = matches[0].providerID
			} else if globalIDs[modelID] {
				// An org entry without credentials cannot shadow the serving global provider.
				continue
			}
			result = append(result, models.ModelObject{
				ID:      modelID,
				Object:  "model",
				OwnedBy: owner,
			})
		}
	}
	return result
}

// GetModel handles GET /v1/models/{model}.
func (h *Handlers) GetModel(w http.ResponseWriter, r *http.Request) {
	modelID := r.URL.Query().Get("model")
	if modelID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model ID is required"))
		return
	}

	for _, m := range h.discoveryModels(r) {
		if m.ID == modelID {
			em := enrichModel(h.ModelDB(), m, h.discoveryQuote(r)(m))
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(em)
			return
		}
	}

	models.WriteError(w, models.ErrNotFound("model_not_found", "Model '"+modelID+"' not found"))
}

// NotImplemented returns 501 for endpoints that are registered but not yet built.
func NotImplemented(w http.ResponseWriter, r *http.Request) {
	models.WriteError(w, &models.APIError{
		Status:  http.StatusNotImplemented,
		Type:    models.ErrTypeServer,
		Code:    "not_implemented",
		Message: "This endpoint is not yet implemented",
	})
}
