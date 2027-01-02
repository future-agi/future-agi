package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/async"
	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/edge"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/affinity"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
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
	schemas        sentSchemas // added_parts.go
	registry       *providers.Registry
	engine         *pipeline.Engine
	catalogue      *modeldb.Catalogue
	runCharges     runChargeStore // Assistants runs awaiting their charge (run_charges.go)
	healthMonitor  *routing.HealthMonitor
	maxBodySize    int64
	defaultTimeout time.Duration

	// Nil native hooks cannot authorize controlled native dispatch.
	nativeCaps        NativeCapHooks
	computerUseSource ComputerUseSource

	// maxTimeout is the ceiling resolveTimeout clamps to, the same one
	// middleware.Timeout puts on the request context. Zero means no clamp,
	// for a Handlers built without it.
	maxTimeout time.Duration

	// captureStreamContent reassembles streamed completions so post-plugins
	// see the text. Set when a sink is configured to record bodies.
	captureStreamContent bool

	held heldMemory // held_buffer.go

	// Streaming guardrail support.
	guardrailEngine    *guardrails.Engine
	policyStore        *policy.Store
	streamGuardrailCfg config.StreamingGuardrailConfig

	// Model metadata database (shared atomic pointer for hot-reload).
	modelDB *atomic.Pointer[modeldb.ModelDB]
	// modelDBMu makes each refreshModelDB read its inputs, build and publish
	// before the next one starts, so the newest inputs are published last.
	// Requests load modelDB and never take it.
	modelDBMu sync.Mutex

	// Per-org multi-tenant support.
	tenantStore      *tenant.Store
	orgProviderCache *providers.OrgProviderCache
	rateLimiter      *ratelimitplugin.Plugin

	// Enterprise multi-account credential pooling.
	accountPoolMgr             *accountpool.Manager
	accountPoolCaller          accountpool.CallerResolver
	copilotPoolCache           *copilotPoolCache
	allowConfigBaseURLForOAuth bool // test-only: always false in production

	// Key store for early org_id peek (before auth plugin runs).
	keyStore *authpkg.KeyStore

	// Managed models: the managed providers' catalogs and the markup billed
	// on what they serve (see managed.go).
	catalog                *catalog.Store
	managedMarkupPercent   float64
	orgLedger              *creditsplugin.OrgLedger
	requireManagedCredits  bool
	managedUpstreamKeyMode string
	modelOverrides         atomic.Pointer[map[string]modeldb.ModelOverride]
	// reserveDefaultOutputTokens is managed.reserve_default_output_tokens:
	// the output a hold assumes for a request with no max output, below the
	// model's own maximum (heldResponsesUsage, as the credits plugin's hold).
	reserveDefaultOutputTokens            int
	requireInternalListenerForProviderKey bool
	// mixedBillingChains is managed.mixed_billing_chains: whether one
	// request's attempts may change billing mode (managed to byok or back).
	// Off, mixedBillingRefusal skips every such hop (mixed_billing.go).
	mixedBillingChains bool

	// The model shutdown calendar (catalog/deprecations.json) and each
	// configured provider's calendar host (providers.DeprecationHost of its
	// api_format and base URL, or of a managed provider's type and list
	// address), set at wiring.
	// Eligibility rule 4 and the image handler
	// refuse a model past its shutdown date with 410 model_expired.
	deprecations     *modeldb.Deprecations
	goneModels       goneModels // gone_models.go
	providerHosts    map[string]string
	operatorPolicies map[string]operatorProviderPolicy
	// thoughtSignatureModels is catalog.thought_signature_models as the
	// operator set it, passed into every eligibility input; nil (unset)
	// leaves the engine's own rule (eligibility.ThoughtSignatureFromGeneration).
	thoughtSignatureModels []string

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

	// Video generation store.
	videoIPACL    config.IPACLConfig
	videoStore    video.Store
	videoService  *lifecycle.Service
	videoSyncWait time.Duration

	// Phase 12A: Advanced routing components.
	complexityAnalyzer   *routing.ComplexityAnalyzer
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

	// runBudgetReleased is set when Shutdown removes an installed run budget,
	// so a call that starts afterwards is refused (runBudgetCap).
	runBudgetReleased atomic.Bool

	// Request-path seams: injected dependencies, billing hooks,
	// the generation recorder and the hook observer, each in its own file.
	injectedDepsHolder
	billingHolder
	generationHolder
	hookTrace
	idempotencyHolder

	// mirrorSlots counts in-flight mirror requests across reloads: the
	// requests a replaced mirror started still count against the new one.
	mirrorSlots *routing.MirrorSlots

	// Sticky prompt_cache_key -> provider affinity (bounded LRU with TTL).
	promptCacheOnce sync.Once
	promptCache     *affinity.PromptCacheStore

	// Config-driven OSS model bundle admission, fail-closed Redis quota, and dual-mode OSS routing.
	bundleEnabled        bool
	bundleQuota          *redisstate.BundleQuotaStore
	bundlePolicies       *catalog.BundlePolicyRegistry
	bundlePromoExpiresAt string
	ossRouting           *routing.OSSRoutingController
	dcIPGate             *catalog.DatacenterIPGate
	bundleResolver       BundleEntitlementResolver
	bundleSettleHooks    sync.Map // nonce -> func() for pre-header non-stream settlement
}

// orgModelMatches checks if an org provider's registered model matches the
// requested model. It first tries exact match, then prefix-stripping:
// "anthropic/claude-haiku-4-5" matches provider "anthropic" with model "claude-haiku-4-5".
func orgModelMatches(registeredModel, requestedModel, providerID string) bool {
	if registeredModel == requestedModel {
		return true
	}
	if idx := strings.IndexByte(requestedModel, '/'); idx > 0 {
		prefix := requestedModel[:idx]
		bareModel := requestedModel[idx+1:]
		if strings.EqualFold(prefix, providerID) && registeredModel == bareModel {
			return true
		}
	}
	return false
}

// applyCacheHeaders copies the cache request headers into the metadata the
// cache plugin reads. Every route that runs the cache plugin calls it. The
// edge worker and async markers are named in the reserved edge_cache family,
// so a caller's own edge_region or async_request stays its dimension.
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
	if v := r.Header.Get("x-agentcc-edge-region"); v != "" {
		rc.Metadata["edge_cache_region"] = v
	}
	if v := r.Header.Get(edge.WorkerVersionHeader); v != "" {
		rc.Metadata["edge_cache_worker_version"] = v
	}
	if r.Header.Get("x-agentcc-async") == "true" {
		rc.Metadata["edge_cache_async"] = "true"
		return
	}
	if r.Header.Get(edge.WorkerVersionHeader) == edge.WorkerVersion {
		if v := r.Header.Get("If-None-Match"); v != "" {
			rc.Metadata["if_none_match"] = v
		}
	}
}

func isConditionalCacheHit(rc *models.RequestContext) bool {
	return rc.Flags.CacheHit && rc.Metadata["cache_status"] == "hit_conditional" && len(rc.Errors) == 0
}

func (h *Handlers) writeConditionalCacheHit(w http.ResponseWriter, rc *models.RequestContext) {
	h.setAgentccHeadersForProvider(w, rc, nil)
	w.WriteHeader(http.StatusNotModified)
}

func setAuthMetadataFromRequest(rc *models.RequestContext, r *http.Request) {
	if middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		return
	}
	if rc.EndpointType == "files" {
		if key := middleware.RequestAPIKey(r); key != "" {
			rc.Metadata["authorization"] = "Bearer " + key
		}
		return
	}
	authHeader := r.Header.Get("Authorization")
	if authHeader == "" {
		if apiKey := r.Header.Get("x-api-key"); apiKey != "" {
			authHeader = "Bearer " + apiKey
		}
	}
	if authHeader != "" {
		rc.Metadata["authorization"] = authHeader
	}
}

// readGuardrailPolicyHeader puts the request's X-Guardrail-Policy on rc,
// where the guardrail plugin applies it under the key's
// allow_policy_override (refused before the provider without it), on every
// route a check on the request reads: chat and completions, /v1/messages and
// its count, /v1beta and /v1/responses.
func readGuardrailPolicyHeader(rc *models.RequestContext, r *http.Request) {
	if v := r.Header.Get("X-Guardrail-Policy"); v != "" {
		rc.Metadata["x-guardrail-policy"] = v
	}
}

func cloneRequestHeaders(r *http.Request) http.Header {
	headers := r.Header.Clone()
	// A caller's own provider key is for one decision call. Whatever route it
	// was sent to, the copy kept for logs, spans and plugins never carries it.
	headers.Del(models.ProviderKeyHeader)
	headers.Del("X-Gateway-Admin-Token")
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
	if rc.Metadata["key_type"] == "internal" {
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

func (h *Handlers) resolveProviderWithOrgFallback(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	provider, upstreamModel, err := h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, model)
	if err != nil {
		return nil, "", err
	}

	if shouldApplyOrgProviderOverride(rc) {
		provider = h.overrideWithOrgKey(rc, orgID, orgCfg, provider)
	}
	return provider, upstreamModel, nil
}

// resolveProviderOrgFirst resolves model to the org's own provider for it when
// there is one (orgRouteFor), and otherwise through resolveProvider. A chat
// request mapped to an alias of a one-model provider carries that model on
// rc.Request. When the org's providers for the model all fail to build and
// the key may use only those, it reports that failure without trying them
// again.
//
// The org's provider is sent the id the org registered for it, the one its
// host takes ("gpt-4o-mini" for "openai/gpt-4o-mini"), in the form its
// adapter needs (orgModelFor); chat gets it on rc.Request too, and rc.Model
// keeps the model the caller asked for. The registered id is recorded on rc
// when it differs (metaOrgUpstreamModel).
//
// When nothing serves the model but connected accounts that rest, the answer
// is their 429, not that the model does not exist.
func (h *Handlers) resolveProviderOrgFirst(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	if p, upstreamModel, resting, err := h.resolveProviderOrgFirstExact(ctx, rc, orgID, orgCfg, model); err == nil {
		return p, upstreamModel, nil
	} else {
		// Retry with the base model when the caller supplied a routing variant
		// suffix such as `:nitro` or `:floor` and no provider registered the
		// suffixed ID verbatim. Managed catalog listings never strip variants:
		// managed variants are served only when listed verbatim.
		if base, variant, hasVariant := stripModelVariantSuffix(model); hasVariant {
			prevProvider := rc.Provider
			p, upstreamModel, baseResting, baseErr := h.resolveProviderOrgFirstExact(ctx, rc, orgID, orgCfg, base)
			if resting == nil {
				resting = baseResting
			}
			if baseErr == nil {
				if !h.registry.IsManaged(rc.Provider) {
					rc.Metadata["routing_variant"] = variant
					rc.ResolvedModel = upstreamModel
					if rc.Request != nil {
						rc.Request.Model = upstreamModel
					}
					return p, upstreamModel, nil
				}
				rc.Provider = prevProvider
			}
		}
		var apiErr *models.APIError
		if resting != nil && errors.As(err, &apiErr) && apiErr.NotServed {
			return nil, "", resting
		}
		return nil, "", err
	}
}

type orgBuildErrorKey struct{}

func withOrgBuildError(ctx context.Context, err error) context.Context {
	return context.WithValue(ctx, orgBuildErrorKey{}, err)
}

func orgBuildErrorFromContext(ctx context.Context) error {
	if ctx == nil {
		return nil
	}
	err, _ := ctx.Value(orgBuildErrorKey{}).(error)
	return err
}

type accountsRestingKey struct{}

// withAccountsResting tells resolveProviderFor that connected accounts for the
// model rest, and the answer for that.
func withAccountsResting(ctx context.Context, resting *models.APIError) context.Context {
	if resting == nil {
		return ctx
	}
	return context.WithValue(ctx, accountsRestingKey{}, resting)
}

func accountsRestingFromContext(ctx context.Context) *models.APIError {
	resting, _ := ctx.Value(accountsRestingKey{}).(*models.APIError)
	return resting
}

// resolveProviderOrgFirstExact is resolveProviderOrgFirst for model as named.
// resting is the 429 of the connected accounts for it, when they all rest.
func (h *Handlers) resolveProviderOrgFirstExact(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (_ providers.Provider, _ string, resting *models.APIError, _ error) {
	var deniedCount int
	var firstDeniedID string
	if orgID != "" {
		allowedCSV := ""
		if rc != nil && rc.Metadata != nil {
			allowedCSV = rc.Metadata[metaKeyAllowedProviders]
		}
		p, providerID, upstream, host, dCount, dID, err := h.orgRouteForFiltered(rc, orgID, orgCfg, model, nil, allowedCSV, rc.Flags.AdmissionDryRun != nil)
		deniedCount, firstDeniedID = dCount, dID
		if p != nil {
			rc.Provider = providerID
			rc.Metadata["org_provider_model_match"] = model
			rc.Metadata["billing_mode"] = billingBYOK
			noteOrgUpstreamModel(rc, model, host)
			if rc.Request != nil {
				rc.Request.Model = upstream
			}
			return p, upstream, nil, nil
		}
		if err != nil && h.orgProvidersOnly(ctx, rc) {
			primaryErr := orgProviderError(model, providerID, err)
			if rc.Request == nil {
				return nil, "", nil, primaryErr
			}
			failed := unbuiltProvider(orgCfg, providerID, model, err, primaryErr) // before those of its fallbacks
			p, upstream, fbErr := h.resolveProviderFor(withOrgBuildError(ctx, primaryErr), rc, orgCfg, orgCfg, model)
			if fbErr == nil {
				rc.UnbuiltPrimary = failed
			}
			return p, upstream, nil, fbErr
		}
		if deniedCount > 0 && h.orgProvidersOnly(ctx, rc) {
			return nil, "", nil, keyOrgProvidersDeniedError(deniedCount, firstDeniedID)
		}
	}
	if p, upstream, ok, err := h.resolveAccountPoolProviderWithErr(ctx, rc, orgID, model); err != nil {
		errors.As(err, &resting)
		var mayFallBack *accountsRestingError
		if !errors.As(err, &mayFallBack) {
			return nil, "", resting, err
		}
	} else if ok {
		return p, upstream, nil, nil
	}
	p, upstream, err := h.resolveProviderFor(withAccountsResting(ctx, resting), rc, orgCfg, orgCfg, model)
	if err != nil && deniedCount > 0 {
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
			return nil, "", nil, keyOrgProvidersDeniedError(deniedCount, firstDeniedID)
		}
	}
	return p, upstream, resting, err
}

// unbuiltProvider describes the org's provider providerID, which cause kept the
// gateway from setting up for model, for the request's log. answer is the error
// the caller gets when nothing takes its place. A host that does not resolve is
// a network failure, as a refused connection is; the gateway cannot tell what
// the other causes are, and answer says it.
func unbuiltProvider(orgCfg *tenant.OrgConfig, providerID, model string, cause, answer error) *models.UnbuiltProvider {
	u := &models.UnbuiltProvider{Provider: providerID, Model: model, Err: answer,
		Class: models.ErrClassUnknown, Origin: models.OriginGateway, At: time.Now()}
	if pcfg := orgCfg.Providers[providerID]; pcfg != nil {
		if listed, ok := orgProviderListing(pcfg, providerID, model); ok {
			u.Model = listed
		}
	}
	var urlErr *providers.BaseURLError
	if errors.As(cause, &urlErr) && urlErr.Reason == providers.BaseURLUnresolvable {
		u.Class, u.Origin, u.Reason = models.ErrClassNetwork, models.OriginUpstream, models.ReasonNetwork
	}
	return u
}

func keyOrgProvidersDeniedError(deniedCount int, firstDeniedID string) *models.APIError {
	if deniedCount == 1 && firstDeniedID != "" {
		return errKeyProviderDenied(firstDeniedID)
	}
	return errKeyNoAllowedProvider()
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
	h.setNodeFallbackPlans(modelFallbacks)
	h.conditionalRouter.Store(conditionalRouter)
	if len(modelTimeouts) > 0 {
		h.modelTimeouts.Store(&modelTimeouts)
	}
	h.mirrorSlots = &routing.MirrorSlots{}
	mirror.ShareSlots(h.mirrorSlots)
	h.mirror.Store(mirror)
	h.deps.Store(h.defaultInjectedDeps())
	return h
}

// ReloadRouting rebuilds all routing components from new config and atomically swaps them.
func (h *Handlers) ReloadRouting(cfg *config.Config, registry *providers.Registry) error {
	// Build the routing pieces that can fail before anything is swapped, so a
	// refused reload leaves the gateway whole on its old state. The registry
	// swaps its router only once the new one is built.
	cr, err := routing.NewConditionalRouter(cfg.Routing.ConditionalRoutes)
	if err != nil {
		return fmt.Errorf("reload conditional routes: %w", err)
	}
	if err := registry.ReloadRouter(cfg.Routing, h.healthMonitor); err != nil {
		return fmt.Errorf("reload router: %w", err)
	}

	// Rebuild model database and update shared pointer. The catalogue keeps
	// the last fetched models; rebuilding from BundledModels would drop them.
	if h.catalogue != nil {
		overrides := ConvertModelOverrides(cfg.ModelDatabase.Overrides)
		h.modelOverrides.Store(&overrides)
		h.catalogue.SetOverrides(overrides)
	} else if h.modelDB != nil {
		overrides := ConvertModelOverrides(cfg.ModelDatabase.Overrides)
		h.modelOverrides.Store(&overrides)
		h.refreshModelDB(h.catalog.Load)
	}

	// Swap in the conditional router (nil when the file has no routes).
	h.conditionalRouter.Store(cr)

	// Rebuild model fallbacks.
	h.setNodeFallbackPlans(nodeFallbackPlans(&cfg.Routing))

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
		m := routing.NewMirror(cfg.Routing.Mirror, mirrorLookup(registry))
		m.ShareSlots(h.mirrorSlots)
		h.mirror.Store(m)
	} else {
		h.mirror.Store(nil)
	}

	return nil
}

// resolveOrgConfig extracts the org config from the tenant store based on
// the API key's org_id metadata (set by the auth plugin).
func (h *Handlers) resolveOrgConfig(rc *models.RequestContext) (string, *tenant.OrgConfig) {
	if h.tenantStore == nil {
		return "", nil
	}
	orgID, orgCfg := h.tenantStore.ResolveOrgConfig(rc.Metadata)
	rc.AddLogSecrets(orgCfg.ProviderSecrets()...)
	return orgID, orgCfg
}

// lookupRequestKey returns a read-only snapshot of the API key the request
// presented, or nil. It does not authenticate and must not be used for credits.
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
	return h.keyStore.Snapshot(h.keyStore.Lookup(rawKey))
}

// callerOrgID is the org of the API key that KeyAuth authenticated for this
// request, as KeyAuth recorded it: the owner of the jobs, files and stored
// responses that key creates and the only org whose objects it may read. It is
// "" for keys without an org, for license-authorized requests, and when auth
// is off (single tenant).
//
// When auth is on and KeyAuth authenticated nothing for this request, it
// writes 401 and returns false: such a request must not fall into the no-org
// tenant. It never looks the key up again, so a key revoked, expired or
// re-synced after KeyAuth cannot change the answer.
func (h *Handlers) callerOrgID(w http.ResponseWriter, r *http.Request) (string, bool) {
	id, ok := h.callerIdentity(r)
	if !ok {
		models.WriteError(w, middleware.ErrUnauthorizedKey(middleware.RequestAPIKey(r)))
		return "", false
	}
	return id.OrgID, true
}

// callerIdentity is the identity of the API key KeyAuth authenticated for this
// request, under callerOrgID's rule: the zero identity (no key, no org) when
// auth is off or a license authorized the request, and ok false when auth is
// on and KeyAuth authenticated nothing. It never looks the key up again.
func (h *Handlers) callerIdentity(r *http.Request) (authpkg.Identity, bool) {
	if h.keyStore == nil {
		return authpkg.Identity{}, true
	}
	if id, ok := middleware.KeyIdentity(r.Context()); ok {
		return id, true
	}
	if middleware.IsLicenseAuthorized(r.Context()) {
		return authpkg.Identity{}, true
	}
	return authpkg.Identity{}, false
}

// peekKeyOrgID does a lightweight key lookup to extract org_id from the API key
// metadata BEFORE the auth plugin runs. This is needed because resolveOrgConfig
// depends on rc.Metadata["key_org_id"] which the auth plugin sets — but auth runs
// inside engine.Process, after org config resolution.
//
// The auth plugin still performs full validation (status, expiry, IP, model access).
// This peek is read-only and does NOT authenticate. Besides the org_id it
// copies the key's provider and model ACL (recordKeyACL), so the provider-ACL
// exits and eligibility apply them before the provider is called.
func (h *Handlers) peekKeyOrgID(rc *models.RequestContext) {
	found := h.lookupRequestKey(rc)
	if found == nil {
		return
	}
	h.applyPeekedKey(rc, found)
}

func (h *Handlers) peekBatchKey(ctx context.Context, rc *models.RequestContext) bool {
	if h.keyStore == nil {
		return false
	}
	bkID, bkOrg, ok := authpkg.BatchKeyPrincipal(ctx)
	if !ok {
		return false
	}
	found := h.keyStore.Get(bkID)
	if found == nil || !found.IsActive() || h.keyStore.Identity(found).OrgID != bkOrg {
		return true
	}
	h.applyPeekedKey(rc, found)
	return true
}

func (h *Handlers) applyPeekedKey(rc *models.RequestContext, found *authpkg.APIKey) {
	// Read under the store lock: an admin key update may run alongside.
	apiKey := h.keyStore.Peek(found)
	recordKeyACL(rc, apiKey)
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
	if byok, ok := apiKey.Metadata["auth_platform_byok"]; ok && byok != "" {
		rc.Metadata[platformByokMetadata] = byok
	}
	// The key's content mode, for step 5. Copied whenever the key is
	// found, empty included, so resolveContentMode never looks the key up
	// again. Step 5 and the logging plugin keep an empty copy out of the log.
	rc.Metadata[privacy.KeyLogContentRequestMetadata] = apiKey.Metadata[privacy.KeyLogContentMetadata]
}

// orgProviderOverride returns the org's own provider instance for providerID
// when the org has enabled credentials for it. It returns (nil, nil) when no
// enabled org credentials exist for providerID, or (nil, err) when they do but
// building the provider instance fails.
func (h *Handlers) orgProviderOverride(orgID string, orgCfg *tenant.OrgConfig, providerID string, dryRun ...bool) (providers.Provider, error) {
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
	orgProvider, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, provCfg.APIKey, provCfg, dryRun...)
	if err != nil {
		return nil, err
	}

	if len(dryRun) == 0 || !dryRun[0] {
		slog.Debug("using per-org provider API key",
			"org_id", orgID,
			"provider", providerID,
		)
	}
	return orgProvider, nil
}

// applyOrgProviderOverride checks if the org has a custom API key for the
// resolved provider and returns a provider instance with the org's key.
// If no override exists, returns the original provider unchanged.
func (h *Handlers) applyOrgProviderOverride(orgID string, orgCfg *tenant.OrgConfig, providerID string, provider providers.Provider, dryRun ...bool) providers.Provider {
	orgProvider, err := h.orgProviderOverride(orgID, orgCfg, providerID, dryRun...)
	if err != nil {
		if len(dryRun) > 0 && dryRun[0] {
			return provider
		}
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

// overrideWithOrgKey is applyOrgProviderOverride for the provider rc was
// routed to. A call the org's own key serves is the org's own call (byok),
// even when it was resolved through the Future AGI provider's id, as chat's
// route is (resolveRoute): it is never billed to Future AGI credits.
func (h *Handlers) overrideWithOrgKey(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, provider providers.Provider) providers.Provider {
	own := h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
	if own != provider {
		// An org BYOK key for the selected provider supersedes a pooled
		// credential. Drop the pool attempt before the call so its response
		// cannot cool or mark the pooled account.
		if strings.TrimSpace(rc.Metadata["account_pool_id"]) != "" {
			h.releaseAccountPoolReservation(rc)
			for _, key := range []string{"account_pool_id", "account_pool_scope", "account_pool_workspace_id", "account_pool_attempt", "account_pool_model"} {
				delete(rc.Metadata, key)
			}
		}
		rc.Metadata["org_provider"] = "true"
		rc.Metadata["billing_mode"] = billingBYOK
	}
	return own
}

// resolveOrgProvider finds the org's own provider for model (orgRouteForKey)
// for a handler that does not apply the org's model_map: a model_map alias
// whose provider would be sent another model name is not taken here, so it
// resolves as before the map was read. It returns the provider, its ID and
// the model to send it (the id the org registered, in the form its adapter
// needs: orgModelFor), which the caller puts on its request, and records on rc
// that the call is the org's own (byok) and the id the org registered when it
// differs from model (metaOrgUpstreamModel).
func (h *Handlers) resolveOrgProvider(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, string) {
	p, providerID, upstream, host := h.orgRouteForKey(rc, orgID, orgCfg, model)
	if p == nil {
		return nil, "", ""
	}
	if host == "" && upstream != model {
		return nil, "", ""
	}
	rc.Metadata["billing_mode"] = billingBYOK
	noteOrgUpstreamModel(rc, model, host)
	return p, providerID, upstream
}

// orgProviderFor returns the org's own provider for model (orgRouteFor's
// rule), its ID, and the id it lists that model matched (orgModelMatches):
// the id its host takes, model itself or model without its "<provider>/"
// prefix; "" for a model_map route to a provider that does not list model.
// When it cannot be built, it returns the failure and that provider's ID
// instead.
func (h *Handlers) orgProviderFor(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, dryRun ...bool) (providers.Provider, string, string, error) {
	p, providerID, _, host, err := h.orgRouteFor(rc, orgID, orgCfg, model, dryRun...)
	return p, providerID, host, err
}

// orgRouteFor returns the org's own provider for model, its ID, the model
// name to send it and the id the org registered that model matched:
//  1. When the org's model_map maps model to one of its own enabled
//     providers with credentials, that provider: model is sent as named when
//     the provider lists it or lists several models, and as the provider's
//     only model when it lists exactly one and not this name (an alias). A
//     map entry naming any other provider (one of the gateway's) is not the
//     org's and is skipped here.
//  2. Else, for a "<provider>/<model>" id, the org's enabled provider with
//     credentials that its prefix names, when that provider lists the id
//     (orgPrefixProvider): it wins over any other provider that lists the
//     whole id as its own model name.
//  3. Else the org's enabled providers with credentials whose model list
//     matches model, in sorted provider-id order (byte order): the first that
//     builds.
//
// Rules 1 and 3 pass over a provider that the org's provider lock or data
// policy refuses for rc while another one serves model.
//
// A provider that lists model is sent the id it registered for it
// (orgProviderListing), in the form its adapter needs (orgModelFor), and
// that id is the fourth result; it is "" when the provider does not list
// model (rule 1's alias and several-models cases).
//
// When the provider it chose (or every one that lists model) fails to build,
// it returns the first failure and that provider's ID instead.
func (h *Handlers) orgRouteFor(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, dryRun ...bool) (providers.Provider, string, string, string, error) {
	return h.orgRouteForExcluding(rc, orgID, orgCfg, model, nil, dryRun...)
}

// orgRouteForKey is orgRouteFor among the providers that the key's own provider
// list allows. When the list leaves out every one that serves model, the choice
// is orgRouteFor's: the caller's own check then refuses the call with the list
// as the reason.
func (h *Handlers) orgRouteForKey(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, string, string) {
	p, providerID, upstream, host, denied, _, _ := h.orgRouteForFiltered(rc, orgID, orgCfg, model, nil, rc.Metadata[metaKeyAllowedProviders])
	if p == nil && denied > 0 {
		p, providerID, upstream, host, _ = h.orgRouteFor(rc, orgID, orgCfg, model)
	}
	return p, providerID, upstream, host
}

func (h *Handlers) orgRouteForExcluding(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, excluded map[string]bool, dryRun ...bool) (providers.Provider, string, string, string, error) {
	p, providerID, upstream, host, _, _, err := h.orgRouteForFiltered(rc, orgID, orgCfg, model, excluded, "", dryRun...)
	return p, providerID, upstream, host, err
}

func providerAllowedByCSV(allowedCSV, providerID string) bool {
	return allowedCSV == "" || eligibility.CSVContains(allowedCSV, providerID)
}

func (h *Handlers) orgRouteForFiltered(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, excluded map[string]bool, allowedCSV string, dryRun ...bool) (providers.Provider, string, string, string, int, string, error) {
	if orgCfg == nil || h.orgProviderCache == nil {
		return nil, "", model, "", 0, "", nil
	}
	deniedIDs := make(map[string]struct{})
	var firstDeniedID string
	noteDenied := func(id string) {
		if _, seen := deniedIDs[id]; !seen {
			deniedIDs[id] = struct{}{}
			if firstDeniedID == "" {
				firstDeniedID = id
			}
		}
	}
	// The first provider the org's rules pass over is the answer only when no
	// other serves model: the caller's own check then refuses the call with
	// the rule as the reason.
	var refused struct {
		p                        providers.Provider
		providerID, upstream, id string
	}
	ruledOut := func(p providers.Provider, providerID, upstream, id string) bool {
		if !passedOver(h.ownKeyPolicyRefusal(rc, orgCfg, providerID, upstream, p), model, providerID) {
			return false
		}
		if refused.p == nil {
			refused.p, refused.providerID, refused.upstream, refused.id = p, providerID, upstream, id
		}
		return true
	}
	if providerID, upstream, ok := orgMappedRoute(orgCfg, model); ok && !excluded[providerID] {
		if !providerAllowedByCSV(allowedCSV, providerID) {
			noteDenied(providerID)
		} else {
			pcfg := orgCfg.Providers[providerID]
			p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, pcfg.APIKey, pcfg, dryRun...)
			if err != nil {
				if len(dryRun) == 0 || !dryRun[0] {
					slog.Warn("failed to create org provider for mapped model",
						"org_id", orgID, "provider", providerID, "model", model, "error", err)
				}
				return nil, providerID, model, "", len(deniedIDs), firstDeniedID, err
			}
			host, listed := orgProviderListing(pcfg, providerID, model)
			if listed {
				upstream = orgModelFor(p, model, host)
			}
			if !ruledOut(p, providerID, upstream, host) {
				return p, providerID, upstream, host, len(deniedIDs), firstDeniedID, nil
			}
		}
	}
	if providerID, pcfg := orgPrefixProvider(orgCfg, model); pcfg != nil && !excluded[providerID] {
		if !providerAllowedByCSV(allowedCSV, providerID) {
			noteDenied(providerID)
		} else {
			p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, pcfg.APIKey, pcfg, dryRun...)
			if err != nil {
				if len(dryRun) == 0 || !dryRun[0] {
					slog.Warn("failed to create org provider for model",
						"org_id", orgID, "provider", providerID, "model", model, "error", err)
				}
				if refused.p != nil {
					return refused.p, refused.providerID, refused.upstream, refused.id, len(deniedIDs), firstDeniedID, nil
				}
				return nil, providerID, model, "", len(deniedIDs), firstDeniedID, err
			}
			host, _ := orgProviderListing(pcfg, providerID, model)
			return p, providerID, orgModelFor(p, model, host), host, len(deniedIDs), firstDeniedID, nil
		}
	}
	var failedID string
	var firstErr error
	for after, started := "", false; ; started = true {
		providerID, pcfg := nextOrgProviderListing(orgCfg, model, after, started)
		if pcfg == nil {
			break
		}
		after = providerID
		if excluded[providerID] {
			continue
		}
		if !providerAllowedByCSV(allowedCSV, providerID) {
			noteDenied(providerID)
			continue
		}
		p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, pcfg.APIKey, pcfg, dryRun...)
		if err != nil {
			if len(dryRun) == 0 || !dryRun[0] {
				slog.Warn("failed to create org provider for model",
					"org_id", orgID, "provider", providerID, "model", model, "error", err)
			}
			if firstErr == nil {
				failedID, firstErr = providerID, err
			}
			continue
		}
		host, _ := orgProviderListing(pcfg, providerID, model)
		upstream := orgModelFor(p, model, host)
		if ruledOut(p, providerID, upstream, host) {
			continue
		}
		return p, providerID, upstream, host, len(deniedIDs), firstDeniedID, nil
	}
	// Last, after every provider that names the model itself.
	if providerID, listed := h.vercelKeyServing(orgCfg, model, excluded); providerID != "" {
		if !providerAllowedByCSV(allowedCSV, providerID) {
			noteDenied(providerID)
		} else {
			pcfg := orgCfg.Providers[providerID]
			p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, pcfg.APIKey, pcfg, dryRun...)
			switch {
			case err != nil:
				if len(dryRun) == 0 || !dryRun[0] {
					slog.Warn("failed to create org provider for model",
						"org_id", orgID, "provider", providerID, "model", model, "error", err)
				}
				if firstErr == nil {
					failedID, firstErr = providerID, err
				}
			default:
				upstream := orgModelFor(p, model, listed)
				if !ruledOut(p, providerID, upstream, listed) {
					return p, providerID, upstream, listed, len(deniedIDs), firstDeniedID, nil
				}
			}
		}
	}
	if refused.p != nil {
		return refused.p, refused.providerID, refused.upstream, refused.id, len(deniedIDs), firstDeniedID, nil
	}
	return nil, failedID, model, "", len(deniedIDs), firstDeniedID, firstErr
}

// passedOver reports whether refusal, the answer of the org's provider lock or
// data policy for providerID, leaves it out of the choice of a provider for
// model. One the caller named ("<provider>/<model>", compared without case as
// orgPrefixProvider does) is never passed over: its refusal is the answer.
func passedOver(refusal *models.APIError, model, providerID string) bool {
	if refusal == nil {
		return false
	}
	prefix, _, ok := strings.Cut(model, "/")
	return !ok || !strings.EqualFold(prefix, providerID)
}

// orgPrefixProvider is the org's usable provider that a "<provider>/<model>"
// id names by its prefix (compared without case, as orgModelMatches does) and
// that lists the id, bare or whole; "" and nil when there is none. Such an id
// reaches that provider ahead of any other provider that lists the whole id
// as its own model name (orgRouteFor rule 2). With several ids that differ
// only in case, the smallest.
func orgPrefixProvider(orgCfg *tenant.OrgConfig, model string) (string, *tenant.ProviderConfig) {
	idx := strings.IndexByte(model, '/')
	if orgCfg == nil || idx <= 0 {
		return "", nil
	}
	prefix := model[:idx]
	var bestID string
	var best *tenant.ProviderConfig
	for providerID, pcfg := range orgCfg.Providers {
		if !strings.EqualFold(providerID, prefix) || (best != nil && providerID >= bestID) {
			continue
		}
		if orgProviderUsable(pcfg) && orgProviderLists(pcfg, providerID, model) {
			bestID, best = providerID, pcfg
		}
	}
	return bestID, best
}

// orgProviderUsable reports whether an org provider can serve a customer
// key: enabled and with credentials.
func orgProviderUsable(pcfg *tenant.ProviderConfig) bool {
	return pcfg != nil && pcfg.Enabled && pcfg.HasCredentials()
}

// orgProviderListing returns the id the org provider providerID lists that
// model matches (orgModelMatches: model itself or model without its
// "<provider>/" prefix), and whether it lists model.
func orgProviderListing(pcfg *tenant.ProviderConfig, providerID, model string) (string, bool) {
	for _, m := range pcfg.Models {
		if orgModelMatches(m, model, providerID) {
			return m, true
		}
	}
	return "", false
}

// orgProviderLists reports whether the org provider providerID lists model.
func orgProviderLists(pcfg *tenant.ProviderConfig, providerID, model string) bool {
	_, ok := orgProviderListing(pcfg, providerID, model)
	return ok
}

// orgMappedRoute is model_map's entry for model when it names one of the
// org's own usable providers: that provider's ID and the model to send it
// (orgRouteFor rule 1).
func orgMappedRoute(orgCfg *tenant.OrgConfig, model string) (string, string, bool) {
	providerID, ok := orgCfg.ModelMap[model]
	if !ok {
		return "", "", false
	}
	pcfg := orgCfg.Providers[providerID]
	if !orgProviderUsable(pcfg) {
		return "", "", false
	}
	if len(pcfg.Models) == 1 && !orgProviderLists(pcfg, providerID, model) {
		return providerID, pcfg.Models[0], true
	}
	return providerID, model, true
}

// nextOrgProviderListing returns the usable org provider with the smallest
// ID that lists model and sorts after after (any ID when started is false),
// and nil when there is none: sorted provider-id order without allocating.
func nextOrgProviderListing(orgCfg *tenant.OrgConfig, model, after string, started bool) (string, *tenant.ProviderConfig) {
	var bestID string
	var best *tenant.ProviderConfig
	for providerID, pcfg := range orgCfg.Providers {
		if (started && providerID <= after) || (best != nil && providerID >= bestID) {
			continue
		}
		if orgProviderUsable(pcfg) && orgProviderLists(pcfg, providerID, model) {
			bestID, best = providerID, pcfg
		}
	}
	return bestID, best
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

	// An org without cache.semantic.enabled has not chosen: the gateway's own
	// cache.semantic applies.
	if cache.Semantic != nil && cache.Semantic.Enabled != nil {
		rc.Metadata["org_cache_semantic_enabled"] = strconv.FormatBool(*cache.Semantic.Enabled)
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
	// The rate-limit plugin reads these; only the handler stamps them.
	if rl.PerKeyTPM > 0 {
		rc.Metadata["org_rate_limit_per_key_tpm"] = strconv.Itoa(rl.PerKeyTPM)
	}
	if rl.PerKeyMaxParallel > 0 {
		rc.Metadata["org_rate_limit_per_key_max_parallel"] = strconv.Itoa(rl.PerKeyMaxParallel)
	}
	if rl.PerModelRPM > 0 {
		rc.Metadata["org_rate_limit_per_model_rpm"] = perModelRPMStamp(rc.Model, rl.PerModelRPM)
	}
}

// perModelRPMStamp is org_rate_limit_per_model_rpm: a compact JSON object of
// model -> requests per minute, keys sorted. The org config's per_model_rpm
// is one limit that applies to each model, so the object holds the
// request's model (rc.Model when the overrides are applied).
func perModelRPMStamp(model string, rpm int) string {
	name, err := json.Marshal(model)
	if err != nil { // a string always marshals
		name = []byte(`""`)
	}
	return "{" + string(name) + ":" + strconv.Itoa(rpm) + "}"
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

// requestOrgConfig is the stored config of the request's org, nil when there is
// none. Handlers resolve the timeout before they apply org overrides, so this
// reads the org from the request's key instead of from rc, and writes nothing.
// Delegation comes only from the verified in-process context, never from an org
// header or user-controlled request metadata.
func (h *Handlers) requestOrgConfig(rc *models.RequestContext, r *http.Request) *tenant.OrgConfig {
	if h.tenantStore == nil {
		return nil
	}
	apiKey := authpkg.DelegatedPrincipal(r.Context())
	if apiKey == nil {
		apiKey = authpkg.BundleTUIPrincipal(r.Context())
	}
	if apiKey == nil && h.keyStore != nil {
		if bkID, bkOrg, ok := authpkg.BatchKeyPrincipal(r.Context()); ok {
			if k := h.keyStore.Get(bkID); k != nil && k.IsActive() && h.keyStore.Identity(k).OrgID == bkOrg {
				apiKey = h.keyStore.Snapshot(k)
			}
		}
	}
	if apiKey == nil {
		apiKey = h.lookupRequestKey(rc)
	}
	if apiKey == nil {
		return nil
	}
	return h.tenantStore.Get(apiKey.Metadata["org_id"])
}

// orgModelTimeoutFor returns the timeout orgCfg sets for model: the
// effective org config on chat (call-order step 4 may have chosen a rollout
// candidate). A timeout saved for "gpt-4o" also covers "openai/gpt-4o", the
// same model named with its provider; one saved for the whole id wins.
func (h *Handlers) orgModelTimeoutFor(orgCfg *tenant.OrgConfig, model string) (time.Duration, bool) {
	if orgCfg == nil || orgCfg.Routing == nil || len(orgCfg.Routing.ModelTimeouts) == 0 {
		return 0, false
	}
	for _, name := range [2]string{model, h.modelWithoutProvider(orgCfg, model)} {
		raw, ok := orgCfg.Routing.ModelTimeouts[name]
		if !ok || name == "" {
			continue
		}
		if d, err := time.ParseDuration(raw); err == nil && d > 0 {
			return d, true
		}
		slog.Warn("org model timeout is not a positive duration, ignoring it",
			"model", name,
			"value", raw,
		)
	}
	return 0, false
}

// modelWithoutProvider is the "<model>" of a "<provider>/<model>" id, and "" for
// any other id. The first segment counts as a provider only when it names the
// one that serves the id, in the order that routes it (orgRouteFor, then the
// gateway's registry). In "openai/gpt-4o" on an org's OpenRouter it is part of
// the model's own name, also when the gateway has a provider "openai".
func (h *Handlers) modelWithoutProvider(orgCfg *tenant.OrgConfig, model string) string {
	provider, bare, ok := strings.Cut(model, "/")
	if !ok || provider == "" {
		return ""
	}
	if orgCfg != nil {
		serving, _, mapped := orgMappedRoute(orgCfg, model)
		if !mapped {
			serving, _ = orgPrefixProvider(orgCfg, model)
		}
		if serving == "" {
			serving, _ = nextOrgProviderListing(orgCfg, model, "", false)
		}
		if serving == "" {
			serving, _ = h.vercelKeyServing(orgCfg, model, nil)
		}
		switch {
		case strings.EqualFold(serving, provider):
			return bare
		case serving != "":
			return ""
		}
	}
	if h.registry != nil && h.registry.ServedByPrefix(model) {
		return bare
	}
	return ""
}

// appliedTimeoutMs narrows the resolved timeout to the one that really bounded
// the call. The provider holds its own client timeout, which covers the whole
// exchange, or for a streamed answer each wait for more of it
// (common.DoStream), so the shorter of the two is what the caller gets. Reporting the resolved value alone advertises a limit nothing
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
		if rc.Request != nil {
			noteRouteDrops(nil, rc, served, rc.Request)
		}
	}
	followServedModel(rc)
}

// followServedModel books an alias's spend under the model the serving
// attempt sent (OME-1005): when a routing override renamed the request
// (rc.RoutedModel) and a failover or model fallback served it as another
// model, RoutedModel follows rc.Request.Model, the model that attempt sent,
// so the routed model that failed is not charged for it. A request no
// override renamed is left as it is. Admission checks have already run.
func followServedModel(rc *models.RequestContext) {
	if rc.RoutedModel == "" || rc.Request == nil {
		return
	}
	sent := rc.Request.Model
	if sent == "" || sent == rc.RoutedModel || (rc.RoutedSent != "" && sent == rc.RoutedSent) {
		return
	}
	if sent == rc.Model {
		rc.RoutedModel = ""
		return
	}
	rc.RoutedModel = sent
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

// requestTimeout is the timeout a request asks for under the stored config
// of its key's org, before any ceiling. Priority: request header > the org's
// model timeout for rc.Model > the node's own timeout for it
// (nodeModelTimeout: config.yaml model timeout > server default).
// resolveTimeout holds it at server.max_request_timeout; an async job runs to
// it (AsyncMiddleware).
func (h *Handlers) requestTimeout(rc *models.RequestContext, r *http.Request) time.Duration {
	return h.requestTimeoutFor(rc, r, h.requestOrgConfig(rc, r))
}

// requestTimeoutFor is requestTimeout under orgCfg, the org config the
// request is routed by: the effective one on chat.
func (h *Handlers) requestTimeoutFor(rc *models.RequestContext, r *http.Request, orgCfg *tenant.OrgConfig) time.Duration {
	own, ok := h.orgModelTimeoutFor(orgCfg, rc.Model)
	if !ok {
		own = h.nodeModelTimeout(orgCfg, rc.Model)
	}
	return headerTimeoutOr(r, own)
}

// headerTimeoutOr is the request's timeout header, else own, the gateway's
// timeout for the request. It records own on the request either way, so a call
// the header ends can be told from one the gateway would have ended by then
// (models.EndedByCaller).
func headerTimeoutOr(r *http.Request, own time.Duration) time.Duration {
	models.SetGatewayTimeout(r.Context(), own)
	if d, asked := middleware.RequestTimeoutHeader(r); asked {
		return d
	}
	return own
}

// resolveTimeout returns the effective timeout for a request under the
// stored config of its key's org: requestTimeout, never above
// server.max_request_timeout. The clamp is what keeps the answer honest: the
// request context carries that same maximum, so a larger value here would be
// a number nothing enforces.
func (h *Handlers) resolveTimeout(rc *models.RequestContext, r *http.Request) time.Duration {
	return h.clampTimeout(h.requestTimeout(rc, r))
}

// resolveTimeoutFor is resolveTimeout under orgCfg, the org config the
// request is routed by: the effective one on chat. It is held at the same
// ceiling.
func (h *Handlers) resolveTimeoutFor(rc *models.RequestContext, r *http.Request, orgCfg *tenant.OrgConfig) time.Duration {
	return h.clampTimeout(h.requestTimeoutFor(rc, r, orgCfg))
}

// withRequestTimeout bounds a request at its resolved timeout. For a streamed
// answer that is the longest wait for its first words, and then for more of
// them: a stream that still arrives goes on, up to server.max_request_timeout
// (middleware.Timeout) or the time the caller set itself, which bounds the
// whole answer, also in a handler that is called without that middleware.
func withRequestTimeout(ctx context.Context, r *http.Request, timeout time.Duration, stream bool) (context.Context, context.CancelFunc) {
	if !stream {
		return context.WithTimeout(ctx, timeout)
	}
	release := func() {}
	if r != nil {
		if _, asked := middleware.RequestTimeoutHeader(r); asked {
			ctx, release = context.WithTimeout(ctx, timeout)
			ctx = models.WithExplicitTimeout(ctx, timeout)
		}
	}
	ctx, cancel := models.WithStreamLimit(ctx, timeout)
	return ctx, func() {
		cancel()
		release()
	}
}

// withExplicitStreamModelTimeoutFor records an explicit routing.model_timeouts
// value on ctx for a single streamed attempt so common.DoStream honors it above
// a shorter provider client timeout. Routed streams attach this per attempt in
// withModelAttemptTimeout/openRoutedStream so fallback models never inherit the
// primary model's timeout. Caller timeout headers already attach explicit
// timeout in withRequestTimeout and keep precedence.
func (h *Handlers) withExplicitStreamModelTimeoutFor(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, asked, model string) context.Context {
	if rc == nil || !rc.IsStream {
		return ctx
	}
	if len(rc.RequestHeaders) > 0 {
		if _, hasHeader := middleware.RequestTimeoutHeader(&http.Request{Header: rc.RequestHeaders}); hasHeader {
			return ctx
		}
	}
	ceiling := h.maxTimeout
	if isAsyncJobContext(ctx) {
		ceiling = 0
	}
	d, ok := h.resolveModelTimeoutFor(orgCfg, asked, ceiling)
	if !ok {
		d, ok = h.resolveModelTimeoutFor(orgCfg, model, ceiling)
	}
	if ok && d > 0 {
		return models.WithExplicitTimeout(ctx, d)
	}
	return ctx
}

// clampTimeout holds d at server.max_request_timeout, the ceiling
// middleware.Timeout puts on every request context. A zero maxTimeout means
// no clamp, for a Handlers built without it.
func (h *Handlers) clampTimeout(d time.Duration) time.Duration {
	if h.maxTimeout > 0 {
		return min(d, h.maxTimeout)
	}
	return d
}

// ChatCompletion handles POST /v1/chat/completions.
func (h *Handlers) ChatCompletion(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	r = r.WithContext(models.WithUpstreamHeaderObserver(r.Context(), rc.RecordUpstreamHeaders))
	defer rc.Release()
	defer h.releaseAccountPoolReservation(rc)
	defer rc.RunFinalizers()
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := takeBody(r, h.maxBodySize)
	if err != nil {
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		setFailedChargeEvidenceHeaders(w, rc)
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
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}

	// Allow OpenRouter-style requests that omit top-level `model` and supply
	// `models: [...]` instead; leave `models` and `fallbacks` in req.Extra for
	// applyRoutingOptions (reqopts.Parse) to validate and populate rc.Routing.Models.
	if req.Model == "" && len(req.Extra) > 0 {
		if rawModels, ok := req.Extra["models"]; ok {
			var list []string
			if json.Unmarshal(rawModels, &list) == nil {
				for _, m := range list {
					if m = strings.TrimSpace(m); m != "" {
						req.Model = m
						break
					}
				}
			}
		}
	}

	// Validate required fields.
	if req.Model == "" {
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if len(req.Messages) == 0 {
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, models.ErrBadRequest("missing_messages", "messages is required and must not be empty"))
		return
	}
	if req.N != nil && (*req.N < 1 || *req.N > 128) {
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, models.ErrBadRequest("invalid_n", "n must be between 1 and 128"))
		return
	}

	rc.Model = req.Model
	rc.Request = &req
	rc.IsStream = req.Stream
	rc.UserID = req.User
	if req.HasUnknownMessageFields {
		rc.GuardrailInputUnsupported = "chat request contains unknown message fields"
	}

	// Ensure streaming requests always include usage in the final chunk
	// so post-plugins (cost, logging) have accurate token counts. Whether
	// the client asked for it is kept first: only then does the client get
	// the usage chunk; another client gets the usage on the finish chunk
	// (handleStream, finishHold).
	if req.Stream {
		rc.Flags.ClientIncludeUsage = req.StreamOptions != nil && req.StreamOptions.IncludeUsage
		if req.StreamOptions == nil {
			req.StreamOptions = &models.StreamOptions{IncludeUsage: true}
		} else {
			req.StreamOptions.IncludeUsage = true
		}
	}

	// Extract client IP for IP ACL and audit.
	rc.Metadata["client_ip"] = middleware.ClientIP(r)

	// Pass Authorization header for auth plugin.
	setAuthMetadataFromRequest(rc, r)

	// Caller dimensions, from the x-agentcc-metadata header and the body's
	// own metadata field (with security key blocklist).
	applyCallerMetadata(rc, r, req.Extra["metadata"])
	applyCallerExtras(rc, req.Extra)
	if pck := extractPromptCacheKeyFromExtra(r, req.Extra); pck != "" {
		rc.Metadata[metaPromptCacheKey] = pck
	}
	if sid := r.Header.Get("x-agentcc-session-id"); sid != "" {
		if len(sid) > maxSessionIDLen {
			setFailedChargeEvidenceHeaders(w, rc)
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
				setFailedChargeEvidenceHeaders(w, rc)
				models.WriteError(w, models.ErrBadRequest("session_id_too_long",
					fmt.Sprintf("metadata.session_id exceeds maximum length of %d characters", maxSessionIDLen)))
				return
			}
			rc.SessionID = sid
		}
	}

	// Extract guardrail policy override header.
	readGuardrailPolicyHeader(rc, r)

	applyCacheHeaders(rc, r)

	// Request retry headers: they only tighten the org's retries and
	// reach the retry loop on the request context, for stream and non-stream.
	retryOverrides, apiErr := routing.ParseRetryOverrides(r.Header)
	if apiErr != nil {
		setFailedChargeEvidenceHeaders(w, rc)
		models.WriteError(w, apiErr)
		return
	}

	// The stored org config's timeout stands until step 4 has chosen the
	// effective config, so gateway headers rendered inside steps 1 to 10
	// carry x-agentcc-timeout-ms. requested is that timeout before the
	// ceiling, which an async job of this request runs to (AsyncMiddleware).
	// Both are resolved on the model the client asked for, before routing
	// (step 11) can rename it.
	requested := h.requestTimeout(rc, r)
	timeout := h.clampTimeout(requested)
	rc.Metadata["timeout_ms"] = strconv.FormatInt(timeout.Milliseconds(), 10)

	// Call-order steps 1 to 10 (hook_chain.go): runtime identity, the org,
	// the agent context, the effective org config and its overrides, content
	// mode, routing options, presets, idempotency and the run budget.
	orgCfg, ok := h.chatPreRoute(w, r, rc, &req, body)
	if !ok {
		return
	}
	// Platform execution metadata headers are trusted only after chatPreRoute
	// has peeked the caller key and stamped key_auth_platform_byok == "true".
	applyPlatformMetadataHeaders(rc, r)

	// 4-tier OSS model bundle strict admission, payload clamping, pool-scoped
	// auto resolution, fail-closed atomic Redis Lua pre-flight hold, and
	// dual-mode OSS target selection.
	ossTargets, apiErr := h.admitBundleChatRequest(r.Context(), r, rc, &req)
	if apiErr != nil {
		h.failChat(w, rc, h.routeRefusal(r.Context(), rc, apiErr))
		return
	}

	// The effective config's timeout (header > its model timeout > the
	// node's) bounds everything from routing on; steps 1 to 10 ran on
	// r.Context(). Only a rollout candidate's config differs from the stored
	// one the stable timeout was read from.
	if rc.Evidence.PolicyVariant == tenant.PolicyVariantCandidate {
		requested = h.requestTimeoutFor(rc, r, orgCfg)
		if effective := h.clampTimeout(requested); effective != timeout {
			timeout = effective
			rc.Metadata["timeout_ms"] = strconv.FormatInt(timeout.Milliseconds(), 10)
		}
	}
	retryOverrides = mergeConfigRetryOverrides(r.Context(), retryOverrides, orgCfg)
	outerTimeout := h.resolveOuterTimeoutFor(r, rc, orgCfg, retryOverrides, timeout, req.Stream)
	ctx, cancel := withRequestTimeout(routing.WithRetryOverrides(r.Context(), retryOverrides), r, outerTimeout, req.Stream)
	defer cancel()
	if len(ossTargets) > 0 {
		ctx = withBundleOSSTargets(ctx, ossTargets)
	}

	// --- Phase 12A: Advanced routing pipeline ---
	// A refusal from here to the pipeline is a route-stage refusal
	// (routeRefusal): logged once the key authenticates.
	callerModel := rc.Model
	rawProviderKey, providerHint, keyHdrErr := h.extractPlatformProviderKey(r, rc)
	if keyHdrErr != nil {
		h.failChat(w, rc, h.routeRefusal(ctx, rc, keyHdrErr))
		return
	}
	var provider providers.Provider
	if len(ossTargets) > 0 {
		provider, err = h.resolveBundleOSSProvider(rc, ossTargets)
	} else if rawProviderKey != "" {
		provider, _, err = h.resolveProviderWithPlatformKey(ctx, rc, rc.Metadata["org_id"], orgCfg, rc.Model, rawProviderKey, providerHint)
	} else {
		provider, _, err = h.resolveRoute(ctx, r, rc, orgCfg, "chat")
	}
	if err != nil {
		h.failChat(w, rc, h.routeRefusal(ctx, rc, providerFailure(rc, err)))
		return
	}
	if isoErr := h.enforceOSSFailoverIsolation(rc, rc.Provider, rc.Model); isoErr != nil {
		h.failChat(w, rc, h.routeRefusal(ctx, rc, providerFailure(rc, isoErr)))
		return
	}
	if apiErr := h.checkRoutedRequest(rc); apiErr != nil { // Managed routing fields and allowlist
		h.failChat(w, rc, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	h.tellsTools(rc)
	if apiErr := capbudget.QualifyCapChat(rc, h.capPrices(rc), int(math.Round(h.managedMarkupPercent*100)), 4096); apiErr != nil {
		h.failChat(w, rc, h.routeRefusal(ctx, rc, apiErr))
		return
	}

	// Check for async inference request. The job runs on the provider
	// resolved above, as this request would, and to the timeout resolved
	// before routing.
	if h.AsyncMiddleware(w, r, rc, provider, orgCfg, requested) {
		return
	}

	if req.Stream {
		if postOuter := h.resolveOuterTimeoutFor(r, rc, orgCfg, retryOverrides, timeout, true); postOuter > models.StreamLimitTimeout(ctx) {
			models.StreamSetTimeout(ctx, postOuter)
		}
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

	// Provider health and latency for routing are recorded per upstream
	// attempt (callChat, openRoutedStream and the stream's end, through
	// recordProviderOutcome), never for a request its client cancelled.

	// Traffic mirroring (async, fire-and-forget): global routing.mirror or
	// per-request x-agentcc-config mirror, never to a managed provider and
	// never across billing modes (mirror_guard.go).
	if len(rc.Errors) == 0 && rc.Response != nil && !rc.IsStream && capbudget.RequestAdmission(rc) == nil {
		h.dispatchChatMirror(ctx, r.Context(), rc, orgCfg)
	}
}

// applyOrgOverrides applies the org config's per-org overrides (routing,
// cache, rate limits, budgets, cost tracking, IP ACL, alerting, privacy, tool
// policy, MCP, audit, A2A, model database and model map) to rc.
func (h *Handlers) applyOrgOverrides(orgCfg *tenant.OrgConfig, rc *models.RequestContext) {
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
}

// unavailableModelError explains why a non-internal key cannot use model
// under orgCfg, the org config the request is routed by. When one of the
// org's own providers lists the model but cannot be built (its base_url was
// refused, say) that is the reason to report: the generic answer would send
// the caller looking at their API key instead. Otherwise modelNotServed
// tells a key restriction, Future AGI credits being off and an unknown
// model apart.
func (h *Handlers) unavailableModelError(rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) error {
	if orgID := rc.Metadata[tenant.MetadataKeyOrgID]; orgID != "" {
		if _, providerID, _, err := h.orgProviderFor(rc, orgID, orgCfg, model, rc.Flags.AdmissionDryRun != nil); err != nil {
			return orgProviderError(model, providerID, err)
		}
	}
	if err := h.unavailableRouterCreditError(rc, orgCfg, model); err != nil {
		return err
	}
	return h.modelNotServed(rc, orgCfg, model)
}

// errModelNotAvailable is the 403 for a model that only providers the key
// may not use serve (modelNotServed's last answer).
func errModelNotAvailable(model string) *models.APIError {
	return models.ErrForbidden(fmt.Sprintf("model %q is not available for this API key", model))
}

// orgProviderError turns an org provider that could not be built into the
// error the caller sees. Only a refused base_url is explained in detail; other
// build errors can carry config the caller should not see (orgProviderFor
// logs them).
func orgProviderError(model, providerID string, err error) *models.APIError {
	var configErr *providers.ConfigurationError
	if errors.As(err, &configErr) {
		return &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "provider_configuration_error",
			Message: configErr.Error(),
		}
	}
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
			Message: fmt.Sprintf("model %q is served by your organization's provider %q, but the gateway will not call it: %s.",
				model, providerID, urlErr.PublicMessage()),
		}
	}
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeServer,
		Code:    "provider_unavailable",
		Message: fmt.Sprintf("model %q is served by your organization's provider %q, but the gateway could not set that provider up; check its configuration.", model, providerID),
	}
}

// credentialSourceOf names whose credentials p calls its upstream with, for
// a request of orgID: "org" when p was built from that org's own provider
// config, "platform" when it is one of the gateway's own providers.
func credentialSourceOf(p providers.Provider, orgID string) string {
	if providers.IsOrgInstance(p, orgID) {
		return "org"
	}
	return "platform"
}

// orgProvidersOnly reports whether rc's key may use only its org's own
// providers: any key but an internal one, unless a license authorized the
// request.
func (h *Handlers) orgProvidersOnly(ctx context.Context, rc *models.RequestContext) bool {
	// A model-only probe uses the same restrictive org routing as service
	// chat, without retaining its caller's service, license or key identity.
	// In particular auth.enabled=false must not grant operator routing.
	if rc.Flags.AdmissionDryRun != nil {
		return true
	}
	return h.orgProvidersOnlyForKeyType(ctx, rc.Metadata["key_type"])
}

// orgProvidersOnlyForKeyType is the rule behind orgProvidersOnly for callers
// that have a key type but no request context, such as the model listings.
func (h *Handlers) orgProvidersOnlyForKeyType(ctx context.Context, keyType string) bool {
	if middleware.IsInternalService(ctx) {
		return true
	}
	// A platform sandbox key (admin-minted only) may use the gateway's own
	// providers too; its model list, expiry and budget still bound it.
	if keyType == authpkg.KeyTypePlatformSandbox {
		return false
	}
	return h.keyStore != nil && keyType != "internal" && !middleware.IsLicenseAuthorized(ctx)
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

// resolveProvider is resolveProviderFor for the handlers that do not run
// call-order step 4. An internal key uses the gateway's own providers here:
// orgCfg, the config of the request's org, gives it only the org's rules.
func (h *Handlers) resolveProvider(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	rules := orgCfg
	if !h.orgProvidersOnly(ctx, rc) {
		orgCfg = nil
	}
	return h.resolveProviderFor(ctx, rc, orgCfg, rules, model)
}

// resolveProviderFor resolves the provider for a model and the model name to
// send it. The two names differ when a managed model, a conditional route or
// a routing target overrides the requested model, or a chat request takes a
// model fallback. Chat also gets the name on rc.Request; every other endpoint
// has no rc.Request and puts the returned name on its own request.
// orgCfg decides managed models for a key limited to its org's providers:
// the effective org config on chat, so a rollout candidate's managed_models
// applies to candidate traffic. rules is the config whose provider lock and
// data policy narrow the choice, also where orgCfg is nil.
func (h *Handlers) resolveProviderFor(ctx context.Context, rc *models.RequestContext, orgCfg, rules *tenant.OrgConfig, model string) (providers.Provider, string, error) {
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, "", err
	}
	// Bundle-funded requests (e.g. Frontier-tier models on /v1/chat/completions,
	// /v1/messages, or /v1/responses) have already passed seat/tier/model admission
	// and atomically reserved funds in Redis from the bundle pool. Pin strictly to
	// the admitted canonical model and resolve directly against the platform registry
	// (never letting org model_map or conditional routes switch models).
	if rc.Flags.AdmissionDryRun == nil && models.BundleFunded(rc) && rc.Metadata[metaBundleModel] != "" {
		admitted := rc.Metadata[metaBundleModel]
		if spec, ok := catalog.ClassifyBundleModel(model); !ok || spec.CanonicalID != admitted {
			return nil, "", models.ErrForbidden(fmt.Sprintf("bundle-funded request is pinned to model %q and cannot be rerouted to %q", admitted, model))
		}
		if p, err := h.registry.Resolve(model); err == nil {
			rc.Provider = p.ID()
			return p, model, nil
		}
	}
	// Non-internal keys must not resolve to global (FutureAGI-credentialed) providers.
	// This guard runs first so no code path (model map, conditional routes, registry)
	// can bypass it for user keys.
	if h.orgProvidersOnly(ctx, rc) {
		orgErr := orgBuildErrorFromContext(ctx)
		if orgErr == nil {
			if p, upstream, ok := h.resolveManaged(rc, orgCfg, model); ok {
				return p, upstream, nil
			}
			if p, upstream, ok, err := h.resolveOnOrgKeyUnderManagedID(ctx, rc, orgCfg, model); ok {
				return p, upstream, err
			}
			if apiErr := h.ambiguousManagedModel(rc, orgCfg, model); apiErr != nil {
				return nil, "", apiErr
			}
		}
		primaryErr := orgErr
		if primaryErr == nil {
			primaryErr = h.unavailableModelError(rc, orgCfg, model)
		}
		// A 5xx org-provider setup failure (e.g. unresolvable base_url) or,
		// for a request that sent models[]/fallbacks[], a 404 for a model no
		// provider serves (model_not_found) falls back at resolution time;
		// other local availability/permission denials (403, SSRF/config
		// blocks) reject.
		var orgAPIErr, primaryAPIErr *models.APIError
		allowOrgFallback := (orgErr != nil && (!errors.As(orgErr, &orgAPIErr) || orgAPIErr.Status >= http.StatusInternalServerError)) ||
			(errors.As(primaryErr, &primaryAPIErr) && primaryAPIErr.Status == http.StatusNotFound && requestFallbackErr(rc, orgCfg, primaryErr))
		if resting := accountsRestingFromContext(ctx); resting != nil && primaryAPIErr != nil && primaryAPIErr.NotServed {
			primaryErr = resting
			// The account's own live failure would move on to the request's
			// fallback plan, on BYOK like the account, so its rest does too.
			if !allowOrgFallback && shouldTryModelFallback(h.effectiveFailover(orgCfg), rc, orgCfg, resting) {
				allowOrgFallback = true
				setChainMode(rc, models.CredentialBYOK)
			}
		}
		if rc.Request != nil && allowOrgFallback {
			orgID := rc.Metadata["org_id"]
			if orgErr != nil {
				// The request was routed to the org's own provider, which could
				// not be built, so it is billed on the org's own key: its
				// fallback plan is held to that mode (MIXED-HOP-GUARD-1), as
				// every other hop is. A model no provider serves has no mode.
				setChainMode(rc, models.CredentialBYOK)
			}
			// refused is the first refusal of a skipped entry of the caller's own
			// list: the answer when no entry is left, as on the global route below.
			var refused *models.APIError
			refusedProviders := make(map[string]bool)
			for _, fbModel := range h.effectiveFallbackPlan(rc, h.provisionalFallbackRoute(rc, model)) {
				for ctx.Err() == nil {
					before := saveHopRouting(rc)
					fbP, fbProviderID, upstreamModel, routed, ok := h.resolveFallbackProviderWithExclusion(ctx, orgID, orgCfg, rc, fbModel, refusedProviders)
					if !ok || refusedProviders[fbProviderID] {
						before.restore(rc)
						break
					}
					if reason := h.mixedBillingRefusal(rc, credentialType(rc)); reason != "" {
						h.recordCrossModeSkip(rc, fallbackKind(rc), reason, fbProviderID, upstreamModel)
						before.restore(rc)
						break
					}
					var apiErr *models.APIError
					platformFallbackRefused := false
					h.withKeyIdentity(rc, func() {
						if !h.keyProviderAllowed(rc, fbProviderID) {
							apiErr = models.ErrForbidden(fmt.Sprintf("API key does not have access to provider: %s", fbProviderID))
							refusedProviders[fbProviderID] = true
							return
						}
						if err := h.engine.AdmitProvider(ctx, rc, fbProviderID); err != nil {
							apiErr = err
							refusedProviders[fbProviderID] = true
							if rc.RefusedFallbackProvider == "" {
								rc.RefusedFallbackProvider = fbProviderID
							}
							return
						}
						apiErr = h.hopPolicyRefusal(rc, fbProviderID, fbModel, routed)
						if apiErr == nil && platformRunOutsideOrgRules(rc, orgCfg) {
							// The route's own check leaves the provider of a
							// platform run as it is, so a fallback is judged here.
							if err := h.orgPolicyRefusal(rc, orgCfg, fbProviderID, upstreamModel, fbP); err != nil {
								apiErr = err
								platformFallbackRefused = true
							}
						}
					})
					if apiErr != nil {
						if refused == nil && !platformFallbackRefused {
							refused = apiErr
						}
						before.restore(rc)
						if refusedProviders[fbProviderID] {
							continue
						}
						break
					}
					rc.Provider = fbProviderID
					noteHopModel(rc, hopRouted(rc, rc.Provider, fbModel, routed), upstreamModel)
					rc.Request.Model = upstreamModel
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_model"] = model
					rc.Metadata["fallback_model"] = fbModel
					return fbP, upstreamModel, nil
				}
			}
			if refused != nil && orgErr == nil {
				// No provider serves the model, so accounts for it that rest still
				// answer in place of the refusal, also when only its name without
				// the suffix finds them.
				answer := *refused
				answer.NotServed = true
				return nil, "", &answer
			}
		}
		return nil, "", primaryErr
	}

	// Check per-org model map first — allows orgs to alias model names to providers.
	if len(rc.OrgModelMap) > 0 {
		if providerID, ok := rc.OrgModelMap[model]; ok {
			p, found := h.registry.GetProvider(providerID)
			if found && passedOver(h.choiceRefusal(rc, rules, providerID, model, p), model, providerID) {
				for id, pcfg := nextOrgProviderListing(rules, model, "", false); pcfg != nil; id, pcfg = nextOrgProviderListing(rules, model, id, true) {
					if other, ok := h.registry.GetProvider(id); ok && !passedOver(h.choiceRefusal(rc, rules, id, model, other), model, id) {
						providerID, p = id, other
						break
					}
				}
			}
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
				rc.SetMetadata(routing.RouteReasonConditional, action.Name)
				if action.ModelOverride != "" {
					noteRoutedModel(rc, action.Provider, model, action.ModelOverride)
					if rc.Request != nil {
						rc.Request.Model = action.ModelOverride
					}
					return p, action.ModelOverride, nil
				}
				return p, model, nil
			}
			slog.Warn("conditional route matched but provider not found",
				"rule", action.Name, "provider", action.Provider)
		}
	}

	// Try primary model first, honoring any sticky prompt_cache_key affinity
	// and scheduled replay target exclusions.
	if isScheduledReplay(ctx) {
		excluded, exclErr := scheduledExcludedTargets(h.withScheduledTargetGroups(ctx, rc), h.registry, model)
		if exclErr != nil {
			return nil, "", exclErr
		}
		result, unrestricted, err := h.registry.ResolveForScopeWithUnrestricted(model, excluded, nil)
		if (err != nil || result.StrategyName == "") && scheduledResolutionRefused(unrestricted, excluded) {
			return nil, "", models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
		}
		if err == nil {
			rc.Provider = result.Provider.ID()
			if result.StrategyName != "" {
				rc.Metadata["routing_strategy"] = result.StrategyName
			} else if result.ModelMapAfterRouting {
				rc.Flags.ModelMapLookup = true
			}
			if result.ModelOverride != "" {
				rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: model, Upstream: result.ModelOverride}
				if result.Routed {
					noteRoutedModel(rc, rc.Provider, model, result.ModelOverride)
				}
				if rc.Request != nil {
					rc.Request.Model = result.ModelOverride
				}
				return result.Provider, result.ModelOverride, nil
			}
			return result.Provider, model, nil
		}
		if allowsResolutionFallback(rc) {
			if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
				return nil, "", refusal
			}
			var hopRefused *models.APIError
			chain := h.effectiveFallbackPlan(rc, h.provisionalFallbackRoute(rc, model))
			for idx, fbModel := range chain {
				if h.keyModelAllowed(rc, fbModel) != nil {
					continue
				}
				fbExcluded := make(map[string]bool)
				for ctx.Err() == nil {
					p, id, upstream, ok := h.resolveFallbackProviderExcluding(ctx, rc.Metadata["org_id"], orgCfg, rc, fbModel, fbExcluded)
					if !ok || fbExcluded[id] {
						break
					}
					refusal, stop := h.scheduledCandidateRefusal(ctx, rc, fbModel, upstream, id)
					if stop {
						return nil, "", refusal
					}
					if refusal != nil || !h.keyProviderAllowed(rc, id) {
						fbExcluded[id] = true
						continue
					}
					var hopErr *models.APIError
					if h.engine != nil {
						h.withKeyIdentity(rc, func() {
							if err := h.engine.AdmitProvider(ctx, rc, id); err != nil {
								hopErr = err
								if rc.RefusedFallbackProvider == "" {
									rc.RefusedFallbackProvider = id
								}
								return
							}
							hopErr = h.engine.CheckHop(ctx, rc, id, hopNames(rc, fbModel, upstream)...)
						})
					}
					if hopErr != nil {
						if hopRefused == nil {
							hopRefused = hopErr
						}
						fbExcluded[id] = true
						continue
					}
					rc.Provider = id
					rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: fbModel, Upstream: upstream}
					rc.Flags.FallbackAccessGroupModel = fbModel
					rc.FallbackModel = fbModel
					rc.FallbackRefusal = err
					rc.FallbackCandidates = h.remainingFallbackCandidates(rc, chain, idx)
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_model"] = model
					rc.Metadata["fallback_model"] = upstream
					if rc.Request != nil {
						rc.Request.Model = upstream
					}
					return p, upstream, nil
				}
			}
			if hopRefused != nil {
				return nil, "", hopRefused
			}
		}
		return nil, "", err
	}
	result, err := h.resolveAllowedRegistryModel(rc, rules, model)
	if err == nil {
		rc.Provider = result.Provider.ID()
		if result.StrategyName != "" {
			rc.Metadata["routing_strategy"] = result.StrategyName
		}
		if result.ModelOverride != "" {
			if result.Routed {
				noteRoutedModel(rc, rc.Provider, model, result.ModelOverride)
			}
			if rc.Request != nil {
				rc.Request.Model = result.ModelOverride
			}
			return result.Provider, result.ModelOverride, nil
		}
		return result.Provider, model, nil
	}

	// Try the request's model fallback plan (fallback_plan.go), the one
	// admission judges and dispatch walks. Routing has not fixed the route
	// yet (it is choosing the first attempt), so the plan is resolved on a
	// provisional route for model.
	// Only chat and native GenAI routes take a model fallback here: other
	// non-chat requests (embeddings, rerank, images, audio, OCR) served by
	// another model than the one named would answer in another model's terms,
	// and an embedding would land in another vector space.
	var primaryAPIErr *models.APIError
	primaryNotServed := errors.As(err, &primaryAPIErr) && primaryAPIErr.NotServed
	tryFallback := allowsResolutionFallback(rc)
	if resting := accountsRestingFromContext(ctx); resting != nil && primaryNotServed {
		if !shouldTryModelFallback(h.effectiveFailover(rules), rc, rules, resting) {
			tryFallback = false
		}
	}
	if tryFallback {
		// refused is the first refusal of a skipped entry: when every entry
		// that resolves is refused, the request gets the answer a direct
		// request for it gets, not the resolution error.
		var refused *models.APIError
		refusedProviders := make(map[string]bool)
		for _, fbModel := range h.effectiveFallbackPlan(rc, h.provisionalFallbackRoute(rc, model)) {
			modelExcluded := make(map[string]bool, len(refusedProviders))
			for id := range refusedProviders {
				modelExcluded[id] = true
			}
			for ctx.Err() == nil {
				fbResult, fbErr := h.resolveRegistryModelExcluding(fbModel, modelExcluded)
				if fbErr != nil {
					break
				}
				fbProviderID := fbResult.Provider.ID()
				if modelExcluded[fbProviderID] {
					break
				}
				upstreamModel, routed := fbModel, ""
				if fbResult.ModelOverride != "" {
					upstreamModel = fbResult.ModelOverride
					if fbResult.Routed {
						routed = upstreamModel
					}
				}
				var apiErr *models.APIError
				providerRefused := false
				h.withKeyIdentity(rc, func() {
					if !h.keyProviderAllowed(rc, fbProviderID) {
						apiErr = models.ErrForbidden(fmt.Sprintf("API key does not have access to provider: %s", fbProviderID))
						providerRefused = true
						return
					}
					if err := h.engine.AdmitProvider(ctx, rc, fbProviderID); err != nil {
						apiErr = err
						providerRefused = true
						if rc.RefusedFallbackProvider == "" {
							rc.RefusedFallbackProvider = fbProviderID
						}
						return
					}
					apiErr = h.hopPolicyRefusal(rc, fbProviderID, fbModel, routed)
				})
				if apiErr != nil {
					modelExcluded[fbProviderID] = true
					if providerRefused {
						refusedProviders[fbProviderID] = true
					}
					slog.Warn("fallback candidate refused",
						"fallback_model", fbModel,
						"provider", fbProviderID,
						"error", rc.RedactForLog(apiErr.Message),
						"request_id", rc.RequestID,
					)
					if refused == nil {
						refused = apiErr
					}
					continue
				}
				rc.Provider = fbProviderID
				noteHopModel(rc, hopRouted(rc, rc.Provider, fbModel, routed), upstreamModel)
				if rc.Request != nil {
					rc.Request.Model = upstreamModel
				}
				rc.Flags.FallbackUsed = true
				rc.Metadata["original_model"] = model
				rc.Metadata["fallback_model"] = fbModel
				if fbResult.StrategyName != "" {
					rc.Metadata["routing_strategy"] = fbResult.StrategyName
				}
				return fbResult.Provider, upstreamModel, nil
			}
			if orgCfg != nil && !h.orgProvidersOnly(ctx, rc) {
				for ctx.Err() == nil {
					orgProv, orgProvID, upstreamModel, _, _ := h.orgRouteForExcluding(rc, rc.Metadata["org_id"], orgCfg, fbModel, modelExcluded)
					if orgProv == nil || modelExcluded[orgProvID] {
						break
					}
					var apiErr *models.APIError
					providerRefused := false
					h.withKeyIdentity(rc, func() {
						if !h.keyProviderAllowed(rc, orgProvID) {
							apiErr = models.ErrForbidden(fmt.Sprintf("API key does not have access to provider: %s", orgProvID))
							providerRefused = true
							return
						}
						if err := h.engine.AdmitProvider(ctx, rc, orgProvID); err != nil {
							apiErr = err
							providerRefused = true
							if rc.RefusedFallbackProvider == "" {
								rc.RefusedFallbackProvider = orgProvID
							}
							return
						}
						apiErr = h.hopPolicyRefusal(rc, orgProvID, fbModel, "")
					})
					if apiErr != nil {
						modelExcluded[orgProvID] = true
						if providerRefused {
							refusedProviders[orgProvID] = true
						}
						slog.Warn("fallback candidate refused",
							"fallback_model", fbModel,
							"provider", orgProvID,
							"error", rc.RedactForLog(apiErr.Message),
							"request_id", rc.RequestID,
						)
						if refused == nil {
							refused = apiErr
						}
						continue
					}
					rc.Provider = orgProvID
					rc.Metadata["billing_mode"] = billingBYOK
					noteHopModel(rc, hopRouted(rc, rc.Provider, fbModel, ""), upstreamModel)
					if rc.Request != nil {
						rc.Request.Model = upstreamModel
					}
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_model"] = model
					rc.Metadata["fallback_model"] = fbModel
					return orgProv, upstreamModel, nil
				}
			}
		}
		if refused != nil && declaresFallbackPlan(rc) {
			if primaryNotServed {
				answer := *refused
				answer.NotServed = true
				return nil, "", &answer
			}
			return nil, "", refused
		}
	}

	return nil, "", err
}

func (h *Handlers) remainingFallbackCandidates(rc *models.RequestContext, chain []string, chosenIdx int) []string {
	if chosenIdx < 0 || chosenIdx+1 >= len(chain) {
		return nil
	}
	var candidates []string
	for _, m := range chain[chosenIdx+1:] {
		if h.keyModelAllowed(rc, m) == nil {
			candidates = append(candidates, m)
		}
	}
	return candidates
}

func allowsResolutionFallback(rc *models.RequestContext) bool {
	if rc == nil {
		return false
	}
	if rc.Request != nil {
		return true
	}
	switch rc.EndpointType {
	case "genai_generate", "genai_stream", "genai_embed", "genai_count_tokens":
		return true
	default:
		return false
	}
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

// noteRoutedModel records on rc the model a routing override (a
// routing.targets entry's or a conditional route's model_override) sends
// the request to in place of model, the model it named (OME-1005): the
// policy plugins (auth's allowed_models, RBAC, budget) and resolveRoute's
// routedModelACL then hold the request to both names (PolicyModels), and
// per-model spend is booked under the one sent (SpendModel). rc.Model keeps
// the requested name for the request log and audit. An override that names
// the same model, bare or with providerID's prefix, renames nothing.
func noteRoutedModel(rc *models.RequestContext, providerID, model, override string) {
	if override == "" || override == model || override == rc.Model ||
		providerID+"/"+override == model || override == providerID+"/"+model {
		return
	}
	rc.RoutedModel = override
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

// ModelDB returns the current model database.
func (h *Handlers) ModelDB() *modeldb.ModelDB {
	if h.modelDB == nil {
		return nil
	}
	return h.modelDB.Load()
}

// NotImplemented returns 501 for endpoints that are registered but not yet built.
func NotImplemented(w http.ResponseWriter, r *http.Request) {
	models.WriteError(w, &models.APIError{
		Status:  http.StatusNotImplemented,
		Type:    models.ErrTypeServer,
		Code:    "not_implemented",
		Message: "This endpoint is not available in this release",
	})
}
