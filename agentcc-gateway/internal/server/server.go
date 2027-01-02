package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/audit"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	catalogdata "github.com/futureagi/agentcc-gateway/catalog"
	"github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/cluster"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/edge"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/rotation"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

// Server is the Agentcc gateway HTTP server.
type Server struct {
	// alertTestEgress is the guarded dialer alert channel tests send through
	// (routes_alerting.go).
	alertTestEgress      alertTestEgress
	videoAudit           *audit.Logger
	videoAuditOnce       sync.Once
	cfg                  *config.Config
	adminMu              sync.RWMutex
	configPath           string
	reloadHooks          []func(*config.Config) // run after a config reload applied
	httpServer           *http.Server
	bodyLine             *middleware.BodyLine
	bodyBudget           *middleware.BodyBudget
	httpsServer          *http.Server
	certs                *certReloader
	lifecycle            sync.Mutex
	listenAddrs          map[string]string
	stopCertReload       context.CancelFunc
	shuttingDown         bool
	reqBaseCtx           context.Context
	cancelRequests       context.CancelCauseFunc
	inFlightMu           sync.Mutex
	inFlight             int
	inFlightZero         chan struct{}
	shutdownCancelGrace  time.Duration
	internalServer       *http.Server
	internalInitErr      error
	router               *Router
	registry             *providers.Registry
	engine               *pipeline.Engine
	handlers             *Handlers
	keyStore             *auth.KeyStore
	keyHandlers          *KeyHandlers
	orgHandlers          *OrgConfigHandlers // the per-org config admin handlers
	metricsRegistry      *metrics.Registry
	logFlusherDroppedFn  func() int64
	otelDroppedFn        func() int64
	rateLimiter          *ratelimitplugin.Plugin
	batchProcessor       *batch.Processor
	delegated            *auth.EnvelopeVerifier
	clusterMgr           *cluster.Manager
	TenantStore          *tenant.Store
	OrgProviderCache     *providers.OrgProviderCache
	asyncWorker          *async.Worker
	videoWorker          *lifecycle.Worker
	videoExporter        otel.SpanExporter
	videoInitErr         error
	shadowFlusher        *routing.ShadowFlusher
	realtimeTracker      *realtime.SessionTracker
	earlyHTTP            *EarlyHTTPListener
	adminRouter          *Router
	adminServer          *http.Server
	ready                atomic.Bool
	stateStoreDurability atomic.Pointer[redisstate.DurabilityReport]
	// waitForKeyList holds /readyz at 503 until the key store has loaded a
	// key list from the control plane, when one syncs keys (readyHandler),
	// and until the tenant store has loaded its org configs.
	hosted                 bool
	hostedRedisReady       func(context.Context) error
	redisConfigured        bool
	waitForKeyList         bool
	managed                ManagedSettings
	mcp                    *mcp.Server // nil when MCP is disabled (routes_mcp.go)
	closeMCP               func()
	mcpClientSignIn        bool // MCP clients can sign in with OAuth (routes_mcp_oauth.go)
	a2aServer              *a2a.Server
	redisClient            *redisstate.Client
	stateRedisClient       *redisstate.Client
	initialSyncDone        atomic.Bool
	usageState             func(context.Context) error // usage_state_ready.go
	usageStateRead         atomic.Bool
	usageStateMissing      func() bool // SetUsageStateMissing
	startupCtx             context.Context
	pcaeGate               *pcae.Gate
	pcaeClassifier         func(serverID, method, path string) pcae.EffectClass
	pcaeStateRootResolver  func(r *http.Request, tenantID, serverID string) (string, error)
	connectorTriggers      *connectortriggers.Service
	triggerControlPlane    ConnectorTriggerControlPlane
	triggerBudget          triggerIngressBudget
	keyScopes              *keyScopeState // scoped keys (key_scope.go)
	accountPoolMgr         *accountpool.Manager
	copilotPoolCache       *copilotPoolCache
	accountPoolHandler     *accountpool.HTTPHandler
	accountPoolInitErr     error
	accountPoolTestLimiter *poolTestRateLimiter
	modelDBHTTPClient      *http.Client

	// orgSectionsEnforced is GET /-/config's org_sections_enforced,
	// set by SetOrgSectionsEnforced; nil leaves the field out.
	orgSectionsEnforced []string
	// orgSectionsNotEnforced is GET /-/config's org_sections_not_enforced:
	// section -> why this node does not enforce it (SetOrgSectionsNotEnforced).
	orgSectionsNotEnforced map[string]string
	// publicPriceFeed is the startup copy of public_price_feed: the public
	// feed serves it and GET /-/config reports it. A routing reload replaces
	// cfg, never this copy, so it changes only on restart.
	publicPriceFeed config.PublicPriceFeedConfig
	// rotation serves provider key rotation (admin_rotation.go).
	rotation *rotation.Manager
	// budgetSeedHold and spendReseed are the start-up spend seed's hold
	// status and operator re-seed (budget_seed_hold.go); nil when this
	// gateway does not seed budget spend.
	budgetSeedHold func() (bool, string)
	spendReseed    func() bool

	// budgetLevelSpend reads what a budget level has spent, for GET /v1/key
	// (key_budget_spend.go); nil on a gateway without the budget plugin.
	budgetLevelSpend      func(orgID, level, key, period string) (usd float64, known bool)
	budgetLevelModelSpend func(orgID, level, key, period, model string) (usd float64, known bool)
	// tagBudgetSpend reads what a tag budget has spent, for the Budgets page
	// (admin_tag_budgets.go).
	tagBudgetSpend func(orgID, key, period string) (usd float64, known bool, since time.Time)

	// internalInspections records non-HTTP internal execution entrypoints in
	// the route inspection inventory.
	internalInspections []RouteInspection

	// shutdownOnce makes Shutdown safe to call more than once; later calls
	// return the first call's result.
	shutdownOnce sync.Once
	shutdownErr  error
	scheduler    *scheduled.Scheduler
	catalogue    *modeldb.Catalogue
	onCloseStep  func(string)
	// stateRoot is the folder that keeps files and responses, nil without one.
	// It is held here because its lock ends when nothing refers to it.
	stateRoot            *statedir.Root
	stateDirUsed         bool               // files and responses are in the state folder
	cleanEvery           time.Duration      // how often expired responses are removed
	stopCleaning         context.CancelFunc // ends their removal
	cleaningDone         chan struct{}
	bundleQuota          *redisstate.BundleQuotaStore
	bundlePolicies       *catalog.BundlePolicyRegistry
	bundlePromoExpiresAt string
	bundleActive         bool
	ossRouting           *routing.OSSRoutingController
}

// routeStub is one routes_<concern>.go file's registration function.
type routeStub struct {
	name     string
	register func(s *Server, router *Router)
}

// routeStubs are the per-concern route files, registered by New in this
// order. Each concern's lane owns its routes_<concern>.go file; adding a
// concern here is an integrator change.
var routeStubs = []routeStub{
	{"catalog_admin", (*Server).registerCatalogAdminRoutes},
	{"credits_admin", (*Server).registerCreditsAdminRoutes},
	{"capabilities", (*Server).registerCapabilitiesRoutes},
	{"models", (*Server).registerModelsRoutes},
	{"tools", (*Server).registerToolsRoutes},
	{"generation", (*Server).registerGenerationRoutes},
	{"account", (*Server).registerAccountRoutes},
	{"account_pools", (*Server).registerAccountPoolRoutes},
	{"key", (*Server).registerKeyRoutes},
	{"feedback", (*Server).registerFeedbackRoutes},
	{"catalog_access", (*Server).registerCatalogAccessRoutes},
	{"replay", (*Server).registerReplayRoutes},
	{"spendguard", (*Server).registerSpendGuardRoutes},
	{"runtime", (*Server).registerRuntimeRoutes},
	{"mcp", (*Server).registerMCPRoutes},
	{"connector_proxy", (*Server).registerConnectorProxyRoutes},
	{"connector_triggers", (*Server).registerConnectorTriggerRoutes},
	{"capability_echo", (*Server).registerCapabilityEchoRoutes},
	{"cap_daily", (*Server).registerCapDailyRoutes},
	{"alerting", (*Server).registerAlertingRoutes},
	{"stored_content", (*Server).registerStoredContentRoutes},
}

// OrgConfigHandlers returns the per-org config admin handlers (PUT, GET and
// DELETE /-/orgs/{org_id}/config and the bulk load), for the wiring that
// hands them the tool catalog.
func (s *Server) OrgConfigHandlers() *OrgConfigHandlers { return s.orgHandlers }

// Handlers returns the server's HTTP handlers, for the wiring that installs
// dependencies on them after New.
func (s *Server) Handlers() *Handlers { return s.handlers }

// SetEnvelopeNonceStore makes delegated envelopes' nonces consumed in store,
// which the replicas share, so a cluster can serve delegated calls. Call
// after New() and before Start().
func (s *Server) SetEnvelopeNonceStore(store auth.NonceStore) {
	s.delegated.SetNonceStore(store)
}

// newBatchProcessor runs each batch item as a POST /v1/chat/completions
// through this server's own chain, under an in-process delegated person,
// checked against the key store's delegations. A cluster node with Redis
// keeps its batches there, under the gateway's key prefix, so the replica
// that took a batch runs it and any replica gets, lists and cancels it; the
// batch's owner is this node's cluster id. extra comes after the options of
// this function.
func (s *Server) newBatchProcessor(redisClient *redisstate.Client, extra ...batch.Option) *batch.Processor {
	opts := []batch.Option{
		batch.WithKeyStore(s.keyStore, s.cfg.Auth.Enabled),
		batch.WithRetention(s.cfg.Batches.Retention(redisClient != nil)),
		batch.WithItemLimit(s.cfg.Server.MaxBatchItemsInFlight()),
	}
	handler := batch.RunAsChatRequest(func() http.Handler { return middleware.BodyWaitsForRoom(s.httpServer.Handler) })
	if redisClient != nil {
		prefix := s.cfg.Redis.Prefix
		if prefix == "" {
			prefix = "agentcc:"
		}
		nodeID := ""
		if s.clusterMgr != nil {
			nodeID = s.clusterMgr.NodeID()
		}
		if nodeID == "" {
			if h, err := os.Hostname(); err == nil && h != "" {
				nodeID = h
			} else {
				nodeID = "gateway-node"
			}
		}
		// An unkeyed batch lives in the shared store, where every replica gets,
		// lists and cancels it. A batch submitted with an idempotency key lives
		// in the replicated store, which names it once across replicas. Either
		// way each item runs as its submitter. The replicated store's keys are
		// under batch:v2:, which a gateway that runs batches without their
		// submitter never reads, so no replica of an earlier version claims
		// these batches during a rolling update.
		opts = append(opts, batch.WithSharedStore(redisstate.NewBatchStore(redisClient, prefix+"batch:"), nodeID))
		return batch.NewSharedProcessor(handler, batch.NewRedisStore(redisClient, prefix+"batch:v2:"), opts...)
	}
	return batch.NewProcessor(handler, append(opts, extra...)...)
}

// PriceTableName is the name the price table keys a provider's models under,
// as the provider that served an org's request states it: the org's own
// instance when the org has one, else the config.yaml provider with that ID.
// The cost plugin reads it (cost.Plugin.SetPriceTables).
func (s *Server) PriceTableName(orgID, providerID string) string {
	return providers.PriceTableName(s.providerOf(orgID, providerID))
}

// ProviderVendor is the vendor whose own address the provider of PriceTableName
// calls (providers.Vendor), for the cost plugin (cost.Plugin.SetVendors).
func (s *Server) ProviderVendor(orgID, providerID string) string {
	return providers.Vendor(s.providerOf(orgID, providerID))
}

// providerOf is the org's own instance of providerID when it has one, else the
// config.yaml provider with that ID, or nil.
func (s *Server) providerOf(orgID, providerID string) providers.Provider {
	var p providers.Provider
	if orgID != "" && s.OrgProviderCache != nil {
		p = s.OrgProviderCache.Get(orgID, providerID)
	}
	if p == nil && s.registry != nil {
		p, _ = s.registry.GetProvider(providerID)
	}
	return p
}

// ReportedCostVendor is the vendor whose own statement of what rc cost the
// cost plugin may record, judged on the provider instance that served rc, or
// "" when rc is priced from the catalogue. See providers.ReportedCostVendor
// for the rule.
//
// The instance is the one the chat handlers recorded as answering
// (rc.ServedBy): an org's instance and the operator's share a provider ID,
// and a model fallback can move a request from one to the other while the
// routing markers still describe the first. Routes that record none have no
// fallback, and are judged the way the handlers resolve them: the org's
// instance when it served (an internal key never uses it), else the
// config.yaml provider.
func (s *Server) ReportedCostVendor(rc *models.RequestContext) string {
	p, ok := s.servedBy(rc)
	if !ok {
		return ""
	}
	return providers.ReportedCostVendor(p, rc.Provider)
}

// AcceptsStatedCost reports whether the cost plugin may record the usage.cost
// in rc's response when nothing else prices rc, judged on the same instance
// as ReportedCostVendor. See providers.AcceptsStatedCost for the rule.
func (s *Server) AcceptsStatedCost(rc *models.RequestContext) bool {
	p, ok := s.servedBy(rc)
	return ok && providers.AcceptsStatedCost(p, rc.Provider)
}

// servedBy is the provider instance that served rc (ReportedCostVendor).
func (s *Server) servedBy(rc *models.RequestContext) (providers.Provider, bool) {
	if p, ok := rc.ServedBy.(providers.Provider); ok && p != nil {
		return p, true
	}
	if s.handlers == nil {
		return nil, false
	}
	return s.handlers.servingProvider(rc)
}

// SetKeyRevocationPublisher attaches a pub/sub broadcaster for multi-replica
// key revocation. Call after New() and before Start().
func (s *Server) SetKeyRevocationPublisher(pub KeyRevocationPublisher) {
	if s.keyHandlers != nil {
		s.keyHandlers.SetRevocationPublisher(pub)
	}
}

// SetSharedCreatedKeyStore attaches a shared store for newly created keys so
// keys minted on one replica can immediately authenticate on another.
func (s *Server) SetSharedCreatedKeyStore(store SharedCreatedKeyStore) {
	if s.keyHandlers != nil {
		s.keyHandlers.SetSharedCreatedKeyStore(store)
	}
}

// SetKeyCreditStore attaches a shared Redis credit store so managed-key credit
// top-ups update Redis atomically across replicas.
func (s *Server) SetKeyCreditStore(store SharedKeyCreditStore) {
	if s.keyHandlers != nil {
		s.keyHandlers.SetCreditStore(store)
	}
}

// New creates a new gateway server.
func New(cfg *config.Config, configPath string, registry *providers.Registry, engine *pipeline.Engine, keyStore *auth.KeyStore, guardrailEngine *guardrails.Engine, policyStore *policy.Store, metricsRegistry *metrics.Registry, modelDBPtr *atomic.Pointer[modeldb.ModelDB], tenantStore *tenant.Store, onOrgConfigChange func(string), redisClients ...*redisstate.Client) *Server {
	return NewWithStartupContext(context.Background(), cfg, configPath, registry, engine, keyStore, guardrailEngine, policyStore, metricsRegistry, modelDBPtr, tenantStore, onOrgConfigChange, redisClients...)
}

// NewWithStartupContext lets shutdown interrupt an in-progress MCP handshake.
// Accepted sessions are owned by the server, not by the handshake context.
func NewWithStartupContext(startup context.Context, cfg *config.Config, configPath string, registry *providers.Registry, engine *pipeline.Engine, keyStore *auth.KeyStore, guardrailEngine *guardrails.Engine, policyStore *policy.Store, metricsRegistry *metrics.Registry, modelDBPtr *atomic.Pointer[modeldb.ModelDB], tenantStore *tenant.Store, onOrgConfigChange func(string), redisClients ...*redisstate.Client) *Server {
	if startup == nil {
		startup = context.Background()
	}
	// redisClients[0] is the main client; redisClients[1], when given, is the
	// client the state stores use (its own breaker on the same pool, shared
	// with the MCP session store the caller wires). Without it the server
	// makes one.
	var redisClient, stateRedis *redisstate.Client
	if len(redisClients) > 0 {
		redisClient = redisClients[0]
	}
	if len(redisClients) > 1 {
		stateRedis = redisClients[1]
	} else {
		stateRedis = redisClient.WithOwnBreaker()
	}
	authEnabled := false
	if cfg != nil {
		authEnabled = cfg.Auth.Enabled
	}
	if cfg != nil {
		cfg.ControlPlane.BoundKeySyncInterval()
	}
	if cfg != nil && keyStore == nil {
		keyStore = auth.NewKeyStore(cfg.Auth, cfg.ControlPlane.SyncsKeys())
	}
	// Load settles this, but a Config built in code need not have been through
	// it, and a server without a ceiling is one no request is bounded by.
	if cfg != nil && cfg.Server.MaxRequestTimeout <= 0 {
		cfg.Server.MaxRequestTimeout = cfg.Server.WriteTimeout
	}
	authKeyStore := keyStore
	if !authEnabled {
		authKeyStore = nil
	}

	orgProviderCache := providers.NewOrgProviderCache(cfg.Providers, cfg.OrgProviders.AllowPrivateURLs)
	orgProviderCache.SetDefaultQueueTimeout(cfg.ProviderDefaults.QueueTimeout)
	if cfg.OrgProviders.AllowPrivateURLs {
		slog.Warn("org provider base URLs may point at private/LAN addresses; do not enable this on a gateway shared by untrusted orgs",
			"env", config.EnvAllowPrivateProviderURLs)
	}

	s := &Server{
		startupCtx:       startup,
		cfg:              cfg,
		configPath:       configPath,
		registry:         registry,
		engine:           engine,
		keyStore:         keyStore,
		metricsRegistry:  metricsRegistry,
		TenantStore:      tenantStore,
		OrgProviderCache: orgProviderCache,
		publicPriceFeed:  startupPricePublication(cfg.PublicPriceFeed),
		cleanEvery:       cleanResponsesEvery,
	}
	// The startup config decides: cmd/agentcc starts the control plane sync
	// once, from it, and a reload does not restart it.
	s.waitForKeyList = cfg.ControlPlane.SyncsKeys()
	s.hosted = cfg.IsHosted()
	s.redisConfigured = cfg != nil && cfg.Redis.Enabled
	if s.hosted && redisClient != nil {
		s.hostedRedisReady = redisClient.Ready
	}
	s.delegated = auth.NewEnvelopeVerifier(cfg.Admin.Token, time.Now(), s.recordEnvelopeRejection)

	// Create retry and failover handlers if routing is configured.
	var retryer *routing.Retryer
	if cfg.Routing.Retry.Enabled {
		retryer = routing.NewRetryer(cfg.Routing.Retry)
		slog.Info("retry enabled",
			"max_retries", cfg.Routing.Retry.MaxRetries,
		)
	}

	// Create circuit breaker registry.
	var cbReg *routing.CircuitBreakerRegistry
	if cfg.Routing.CircuitBreaker.Enabled {
		var onChange func(string, bool)
		if router := registry.Router(); router != nil {
			onChange = router.SetHealthy
		}
		cbReg = routing.NewCircuitBreakerRegistry(cfg.Routing.CircuitBreaker, onChange)
		slog.Info("circuit breaker enabled",
			"failure_threshold", cfg.Routing.CircuitBreaker.FailureThreshold,
			"cooldown", cfg.Routing.CircuitBreaker.Cooldown,
		)
	}

	var failover *routing.Failover
	if registry.Router() != nil && cfg.Routing.Failover.Enabled {
		failover = routing.NewFailover(cfg.Routing.Failover, registry.Router(), retryer, cbReg)
		slog.Info("failover enabled",
			"max_attempts", cfg.Routing.Failover.MaxAttempts,
		)
	}

	// Create model fallback chains.
	modelFallbacks := nodeFallbackPlans(&cfg.Routing)
	if modelFallbacks != nil {
		slog.Info("model fallbacks configured",
			"models", nodeFallbackCount(&cfg.Routing),
		)
	}

	// Create conditional router.
	var condRouter *routing.ConditionalRouter
	if len(cfg.Routing.ConditionalRoutes) > 0 {
		var err error
		condRouter, err = routing.NewConditionalRouter(cfg.Routing.ConditionalRoutes)
		if err != nil {
			slog.Error("failed to create conditional router", "error", err)
		} else if condRouter != nil {
			slog.Info("conditional routing enabled",
				"routes", condRouter.RouteCount(),
			)
		}
	}

	// Share the router's monitor so adaptive weights are driven by actual
	// request outcomes. A separate monitor would stay empty forever.
	var healthMonitor *routing.HealthMonitor
	var latencyTracker *routing.LatencyTracker
	if router := registry.Router(); router != nil {
		latencyTracker = router.GetLatencyTracker()
		healthMonitor = router.GetHealthMonitor()
	}
	if healthMonitor == nil {
		if latencyTracker == nil {
			latencyTracker = routing.NewLatencyTracker(0.3)
		}
		healthMonitor = routing.NewHealthMonitor(latencyTracker, cbReg)
	} else {
		healthMonitor.SetCircuitBreakerRegistry(cbReg)
	}

	// Create traffic mirror.
	var mirror *routing.Mirror
	if cfg.Routing.Mirror.Enabled && len(cfg.Routing.Mirror.Rules) > 0 {
		mirror = routing.NewMirror(cfg.Routing.Mirror, mirrorLookup(registry))
		slog.Info("traffic mirroring enabled",
			"rules", len(cfg.Routing.Mirror.Rules),
		)

		// Shadow result capture: create store + flusher when capture is enabled.
		if cfg.Routing.Mirror.CaptureResults {
			maxStored := cfg.Routing.Mirror.MaxStored
			if maxStored <= 0 {
				maxStored = 10000
			}
			shadowStore := routing.NewShadowStore(maxStored)
			mirror.Store = shadowStore

			// Start flusher if control plane URL is configured.
			if cfg.ControlPlane.URL != "" {
				flushInterval := time.Duration(cfg.Routing.Mirror.FlushIntervalSec) * time.Second
				if flushInterval <= 0 {
					flushInterval = 60 * time.Second
				}
				webhookURL := routing.FormatWebhookURL(cfg.ControlPlane.URL)
				s.shadowFlusher = routing.NewShadowFlusher(shadowStore, webhookURL, cfg.ControlPlane.WebhookSecret, flushInterval)
				go s.shadowFlusher.Run(context.Background())
				slog.Info("shadow result capture enabled",
					"max_stored", maxStored,
					"flush_interval", flushInterval.String(),
					"webhook_url", webhookURL,
				)
			} else {
				slog.Info("shadow result capture enabled (no flusher — control_plane.url not set)",
					"max_stored", maxStored,
				)
			}
		}
	}

	handlers := NewHandlers(registry, engine, cfg.Server.MaxRequestBodySize, cfg.Server.DefaultRequestTimeout, cfg.Server.MaxRequestTimeout, failover, modelFallbacks, condRouter, healthMonitor, cfg.Routing.ModelTimeouts, mirror, guardrailEngine, policyStore, cfg.Guardrails.Streaming, modelDBPtr, tenantStore, orgProviderCache, authKeyStore)
	// A streamed completion exists nowhere else — it has to be assembled while
	// the chunks go past, and only if something is going to record it.
	handlers.SetCaptureStreamContent(cfg.Logging.RequestLogging.IncludeBodies || (cfg.OTel.Enabled && cfg.OTel.IncludeBodies))
	handlers.reserveDefaultOutputTokens = cfg.Managed.ReserveDefaultOutputTokens
	handlers.held.packOver = cfg.HeldStreamBytes()
	handlers.SetRequireInternalListenerForProviderKey(cfg.Security.InternalListenAddr != "")
	s.initAccountPools(redisClient)
	if s.accountPoolMgr != nil {
		handlers.SetAccountPoolManager(s.accountPoolMgr, s.resolveAccountPoolCaller)
		handlers.copilotPoolCache = s.copilotPoolCache
	}
	// Configured Redis is authoritative even when unavailable: never fall back
	// to a per-process claim store and risk duplicate managed charges.
	if redisClient != nil || cfg.Redis.Enabled {
		handlers.idempotencyStore = redisstate.NewRedisIdempotencyStore(redisClient, cfg.Redis.Prefix)
	}
	// managed.mixed_billing_chains: off unless the
	// operator turns it on; read at startup (mixed_billing.go).
	handlers.mixedBillingChains = cfg.Managed.MixedBillingChains
	handlers.videoIPACL = cfg.IPACL
	s.handlers = handlers

	if engine != nil {
		if rl, ok := engine.Plugin("ratelimit").(*ratelimitplugin.Plugin); ok && rl != nil {
			if tenantStore != nil {
				rl.SetTenantStore(tenantStore)
				rl.SetModelProviders(handlers.providersListing)
			}
			if modelDBPtr != nil {
				rl.SetModelDB(func() *modeldb.ModelDB { return modelDBPtr.Load() })
			}
			if metricsRegistry != nil {
				rl.SetMetrics(metricsRegistry)
			}
			if cfg != nil && len(cfg.Providers) > 0 {
				rl.SetOperatorProviderLimits(cfg.Providers)
			}
			handlers.rateLimiter = rl
			s.rateLimiter = rl
			s.OnConfigReload(func(next *config.Config) {
				if next != nil {
					rl.SetOperatorProviderLimits(next.Providers)
				}
			})
		}
	}

	// The model shutdown calendar and the provider hosts it is looked up by.
	if cal, err := catalogdata.Deprecations(); err != nil {
		slog.Error("model shutdown calendar not loaded; no model is refused as shut down", "error", err)
	} else {
		handlers.deprecations = cal
	}
	handlers.providerHosts = providerHostsFor(cfg, registry)
	handlers.operatorPolicies = operatorPoliciesFor(cfg)
	// catalog.thought_signature_models as the operator set it: nil
	// keeps the eligibility engine's own rule.
	handlers.thoughtSignatureModels = cfg.Catalog.ThoughtSignatureModels

	redisPrefix := cfg.Redis.Prefix
	if redisPrefix == "" {
		redisPrefix = "agentcc:"
	}

	// The state stores trip a circuit breaker of their own on the same
	// connection pool: an upload or a job payload that stalls Redis must not
	// open the breaker that credits, budgets and rate limits depend on.
	s.stateRedisClient = stateRedis

	// Set up Files API store.
	var fileStore *files.Store
	if stateRedis != nil {
		fileStore = files.NewRedisStoreWithTTL(stateRedis, redisPrefix+"files:v1:", cfg.Redis.FileTTL)
	} else {
		fileStore = files.NewStore()
	}
	handlers.fileStore = fileStore

	// Set up Responses API store.
	var responsesStore *responses.Store
	if stateRedis != nil {
		responsesStore = responses.NewRedisStore(stateRedis, redisPrefix+"responses:v1:", responses.DefaultResponseTTL)
	} else {
		responsesStore = responses.NewStore(responses.DefaultResponseTTL)
	}
	handlers.responsesStore = responsesStore

	// Video routes stay unconfigured when disabled (pin N2).
	if cfg.Video.Enabled {
		s.videoInitErr = s.configureVideo(redisClient)
	}

	// Assistants runs awaiting their charge: shared through Redis when there
	// is one, so the pod that sees a run finish can charge it whichever pod
	// started it.
	if redisClient != nil {
		handlers.runCharges = &redisRunCharges{client: redisClient}
	} else {
		handlers.runCharges = newMemoryRunCharges()
	}

	// Set up async inference support.
	var asyncStore *async.Store
	if stateRedis != nil {
		asyncStore = async.NewRedisStore(stateRedis, redisPrefix+"async:v1:")
	} else {
		asyncStore = async.NewStore()
	}
	handlers.asyncStore = asyncStore
	handlers.asyncKeyRequired = !authEnabled && cfg.LicenseAuth.Enabled
	handlers.resultIPACL = cfg.IPACL
	asyncInspection := s.registerInternalInspection("internal.async", "queued executor inspection is unsupported")
	asyncProviderFn := func(ctx context.Context, req *models.ChatCompletionRequest, metadata map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		rc := models.AcquireRequestContext()
		defer func() {
			models.AddContextLogSecrets(ctx, rc.LogSecrets()...)
			rc.Release()
		}()
		// Never restore HTTP inspection receipts or creator verdicts from job
		// metadata. Selected blocking policies refuse this unqualified executor.
		rc.Inspection = models.NewInspectionState(asyncInspection)
		rc.Model = req.Model
		rc.Request = req
		rc.IsStream = false
		for k, v := range metadata {
			rc.Metadata[k] = v
		}
		// The submitting request handed its pooled-account quota reservation to
		// this job, which holds it until it ends, however it ends.
		defer handlers.releaseAccountPoolReservation(rc)
		stripEdgeRevalidation(rc.Metadata)
		if keyID, subOrgID, keyHash, ok := async.SubmitterFromContext(ctx); ok && authKeyStore != nil {
			ident := (&auth.APIKey{
				ID:       keyID,
				KeyHash:  keyHash,
				Metadata: map[string]string{"org_id": subOrgID},
			}).ScheduledIdentity()
			var bound bool
			ctx, bound = authKeyStore.BindScheduledKey(ctx, ident)
			if !bound {
				return nil, nil, models.ErrUnauthorized("Invalid or missing API key")
			}
			delete(rc.Metadata, "authorization")
		}
		rc.CustomMetadataKeys = append(rc.CustomMetadataKeys[:0], async.CallerMetadataKeysFromContext(ctx)...)
		if routing := async.RoutingOptionsFromContext(ctx); routing != nil {
			rc.Routing = *routing
		}

		handlers.peekKeyOrgID(rc)
		orgID, orgCfg := handlers.resolveOrgConfig(rc)
		models.AddContextLogSecrets(ctx, rc.LogSecrets()...)
		if orgID != "" {
			rc.Metadata["org_id"] = orgID
		}
		handlers.applyOrgRoutingOverrides(orgCfg, rc)
		handlers.applyOrgModelMapOverrides(orgCfg, rc)

		var provider providers.Provider
		if handlers.orgProvidersOnly(ctx, rc) {
			// The queuing key is limited to its org's own providers, so the job
			// is resolved by the same rules as the request that queued it. A
			// managed key's accepted lock may name a configured provider; the
			// credits plugin in engine.Process below checks its balance first.
			p, upstreamModel, err := handlers.queuedOrgProvider(ctx, rc, req.Model)
			if err != nil {
				return nil, nil, err
			}
			// Keep rc.Model as the requested model so policy plugins key on
			// the same model on async and sync; send only the wire name upstream.
			if upstreamModel != req.Model {
				queued := *req
				queued.Model = upstreamModel
				rc.Request = &queued
			}
			provider = p
		} else if rc.Metadata["provider_locked"] == "true" {
			lockTarget := rc.Metadata["provider_lock_target"]
			p, err := handlers.resolveLockedProvider(ctx, rc, orgID, orgCfg, lockTarget)
			if err != nil {
				return nil, nil, err
			}
			rc.Provider = lockTarget
			provider = p
		} else {
			p, upstreamModel, err := handlers.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, req.Model)
			if err != nil {
				return nil, nil, err
			}
			if shouldApplyOrgProviderOverride(rc) {
				p = handlers.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, p)
			}
			if upstreamModel != req.Model {
				queued := *req
				queued.Model = upstreamModel
				rc.Request = &queued
			}
			provider = p
		}
		// The submit checked the org's rules as they were then. They can have
		// changed since, and the provider was resolved again: rules that the
		// org extends to every endpoint hold here too.
		if orgCfg.ProviderRulesOnAllEndpoints() {
			if apiErr := handlers.orgPolicyRefusal(rc, orgCfg, rc.Provider, rc.Request.Model, provider); apiErr != nil {
				return nil, nil, apiErr
			}
		}
		handlers.noteEndedModel(rc, orgCfg, rc.Provider, rc.Request.Model)
		handlers.noteOnlyProvider(ctx, rc, orgCfg, rc.Request.Model)

		providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
			handlers.rewriteUpstreamRouting(callRC, provider, callRC.Request)
			noteRouteDrops(nil, callRC, provider, callRC.Request)
			resp, err := handlers.sendChat(callCtx, callRC, provider, callRC.Request, provider.ChatCompletion)
			if err != nil {
				stampProvider(callRC, err, callRC.Provider)
				return err
			}
			recordServedBy(callRC, provider)
			callRC.Response = resp
			callRC.ResolvedModel = resp.Model
			return nil
		}

		err := handlers.engine.Process(ctx, rc, providerCall)
		meta := make(map[string]string, len(rc.Metadata))
		for k, v := range rc.Metadata {
			meta[k] = v
		}
		return rc.Response, meta, endedModelFailure(rc, err)
	}

	workerCfg := asyncWorkerConfig(cfg)
	workerCfg.ProviderFn = asyncProviderFn
	asyncWorker := async.NewWorker(asyncStore, workerCfg)
	s.redisClient = redisClient
	if cfg.ControlPlane.URL != "" && cfg.ControlPlane.SyncOnStartup {
		s.initialSyncDone.Store(false)
		asyncWorker.SetClaimReady(s.initialSyncDone.Load)
	} else {
		s.initialSyncDone.Store(true)
	}
	handlers.asyncWorker = asyncWorker
	s.asyncWorker = asyncWorker
	asyncWorker.Start()

	// --- Phase 12A: Advanced routing initialization ---

	// Complexity-based routing.
	if cfg.Routing.Complexity.Enabled {
		handlers.complexityAnalyzer = routing.NewComplexityAnalyzer(cfg.Routing.Complexity)
		if handlers.complexityAnalyzer != nil {
			slog.Info("complexity routing enabled",
				"tiers", len(cfg.Routing.Complexity.Tiers),
			)
		}
	}

	// Fastest-response (race) mode is accepted, and does not race.
	if routing.CanonicalStrategy(cfg.Routing.DefaultStrategy) == "fastest" || cfg.Routing.Fastest.MaxConcurrent > 0 {
		slog.Warn("fastest-response (race) mode is not available: default_strategy \"fastest\" runs as round-robin and routing.fastest has no effect")
	}

	// Decision calls by internal callers take only a base_url from config.yaml.
	handlers.decisionBaseURLs = providers.DecisionDialectBaseURLs(cfg.Providers)

	// Provider locking.
	handlers.providerLockResolver = routing.NewProviderLockResolver(cfg.Routing.ProviderLock)
	handlers.routingStrategy = cfg.Routing.DefaultStrategy

	// Model access groups.
	if len(cfg.Routing.AccessGroups) > 0 {
		handlers.accessGroupChecker = routing.NewAccessGroupChecker(cfg.Routing.AccessGroups)
		slog.Info("model access groups configured",
			"groups", len(cfg.Routing.AccessGroups),
		)
	}

	// Scheduled completions.
	if cfg.Routing.Scheduled.Enabled {
		var scheduledStore scheduled.Store
		if redisClient != nil {
			schedPrefix := cfg.Redis.Prefix
			if schedPrefix == "" {
				schedPrefix = "agentcc:"
			}
			scheduledStore = scheduled.NewRedisStore(redisClient, schedPrefix+"scheduled:v1:", cfg.Routing.Scheduled.MaxPendingJobs, cfg.Routing.Scheduled.MaxScheduleAhead)
			if policy, err := redisClient.MaxMemoryPolicy(startup); err == nil && policy != "" && policy != "noeviction" {
				slog.Warn("redis maxmemory-policy can evict scheduled jobs", "maxmemory_policy", policy)
			}
		} else {
			scheduledStore = scheduled.NewMemoryStore(cfg.Routing.Scheduled.MaxPendingJobs)
			slog.Info("scheduled jobs are kept in this replica's memory; enable redis so every replica can read and cancel them")
		}
		handlers.scheduledStore = scheduledStore
		handlers.scheduledMaxAhead = cfg.Routing.Scheduled.MaxScheduleAhead
		retryAttempts := cfg.Routing.Scheduled.RetryAttempts
		if retryAttempts <= 0 {
			retryAttempts = 3
		}
		handlers.scheduledRetryAttempts = retryAttempts
		s.registerInternalInspection("internal.scheduled", "delegates to inspected chat completion dispatch as the submitting caller")
	}

	// Build route table. Every registration, including future Handle calls,
	// inherits declaration admission and the nonbuffering release boundary.
	router := NewRouter()
	router.configureInspection(engine, authKeyStore, cfg.IPACL, tenantStore, cfg.Server.MaxRequestBodySize)
	s.router = router

	// Proxy endpoints.
	router.HandleInspected("POST", "/v1/chat/completions", handlers.ChatCompletion, textInspection("chat.completions"))
	router.HandleInspected("POST", "/v1/completions", handlers.TextCompletion, textInspection("completions"))
	router.HandleInspected("POST", "/v1/embeddings", handlers.CreateEmbedding, models.InspectionContract{Operation: "embeddings.create", Input: models.InspectionSupported, Reason: "text-only input is inspected; embedding output is opaque"})
	router.Handle("POST", "/v1/images/generations", handlers.CreateImage)
	router.HandleInspected("POST", "/v1/audio/speech", handlers.CreateSpeech, models.InspectionContract{Operation: "audio.speech", Input: models.InspectionSupported, Reason: "complete synthesis text is inspected; binary audio output is opaque"})
	router.Handle("POST", "/v1/audio/transcriptions", handlers.CreateTranscription)
	router.HandleInspected("POST", "/v1/audio/speech/stream", handlers.StreamSpeech, models.InspectionContract{Operation: "audio.speech.stream", Input: models.InspectionSupported, Reason: "complete synthesis text is inspected; binary audio stream output is opaque"})
	router.Handle("POST", "/v1/audio/translations", handlers.CreateTranslation)
	router.Handle("POST", "/v1/rerank", handlers.Rerank)
	// Structured decisions, on the customer's own provider key only.
	router.Handle("POST", "/v1/systemone", handlers.SystemOne)
	router.Handle("POST", "/v1/decisions", handlers.Decisions)
	router.handleInspected("GET", "/v1/decisions/models", "", handlers.DecisionModels, RouteInspection{Auth: inspectionAuthMiddleware})
	router.HandleInspected("POST", "/v1/responses", handlers.CreateResponse, textInspection("responses.create"))
	router.handleInspected("GET", "/v1/responses/{id}", "", handlers.GetResponse, RouteInspection{Auth: inspectionAuthStored})
	router.handleInspected("DELETE", "/v1/responses/{id}", "", handlers.DeleteResponse, RouteInspection{Auth: inspectionAuthStored})
	// Files API.
	router.Handle("POST", "/v1/files", handlers.UploadFile)
	router.HandleInspected("GET", "/v1/files", handlers.ListFiles, models.InspectionContract{
		Operation: "files.list",
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionNotApplicable,
		Reason:    "file listing returns stored file metadata only; it neither accepts nor returns model content",
	})
	router.HandleInspected("GET", "/v1/files/{file_id}", handlers.GetFile, models.InspectionContract{
		Operation: "files.get",
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionNotApplicable,
		Reason:    "file metadata lookup returns stored file metadata only; it neither accepts nor returns model content",
	})
	router.HandleInspected("DELETE", "/v1/files/{file_id}", handlers.DeleteFile, models.InspectionContract{
		Operation: "files.delete",
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionNotApplicable,
		Reason:    "file deletion removes a stored file by identifier; it neither accepts nor returns model content",
	})
	router.Handle("GET", "/v1/files/{file_id}/content", handlers.GetFileContent)

	// Native Anthropic Messages API.
	router.Handle("POST", "/v1/messages/count_tokens", handlers.AnthropicCountTokens) // count_tokens before /v1/messages
	router.HandleInspected("POST", "/v1/messages", handlers.AnthropicMessages, textInspection("messages.create"))

	router.handleInspected("POST", "/v1/count_tokens", "", handlers.CountTokens, RouteInspection{Auth: inspectionAuthMiddleware})

	// Assistants API. With assistants.enabled false (default true) every
	// assistants, threads and vector stores route answers 404 naming the
	// switch, and nothing is proxied.
	assistantsRoute := assistantsSwitch(cfg.Assistants.Enabled)
	router.Handle("POST", "/v1/assistants", assistantsRoute(handlers.CreateAssistant))
	router.Handle("GET", "/v1/assistants", assistantsRoute(handlers.ListAssistants))
	router.Handle("GET", "/v1/assistants/{assistant_id}", assistantsRoute(handlers.GetAssistant))
	router.Handle("POST", "/v1/assistants/{assistant_id}", assistantsRoute(handlers.UpdateAssistant))
	router.Handle("DELETE", "/v1/assistants/{assistant_id}", assistantsRoute(handlers.DeleteAssistant))

	// Threads.
	router.Handle("POST", "/v1/threads", assistantsRoute(handlers.CreateThread))
	// NOTE: /v1/threads/runs must be before /v1/threads/{thread_id} to avoid "runs" matching as thread_id.
	router.Handle("POST", "/v1/threads/runs", assistantsRoute(handlers.CreateThreadAndRun))
	router.Handle("GET", "/v1/threads/{thread_id}", assistantsRoute(handlers.GetThread))
	router.Handle("POST", "/v1/threads/{thread_id}", assistantsRoute(handlers.UpdateThread))
	router.Handle("DELETE", "/v1/threads/{thread_id}", assistantsRoute(handlers.DeleteThread))

	// Messages.
	router.Handle("POST", "/v1/threads/{thread_id}/messages", assistantsRoute(handlers.CreateMessage))
	router.Handle("GET", "/v1/threads/{thread_id}/messages", assistantsRoute(handlers.ListMessages))
	router.Handle("GET", "/v1/threads/{thread_id}/messages/{message_id}", assistantsRoute(handlers.GetMessage))
	router.Handle("POST", "/v1/threads/{thread_id}/messages/{message_id}", assistantsRoute(handlers.UpdateMessage))
	router.Handle("DELETE", "/v1/threads/{thread_id}/messages/{message_id}", assistantsRoute(handlers.DeleteMessage))

	// Runs.
	router.Handle("POST", "/v1/threads/{thread_id}/runs", assistantsRoute(handlers.CreateRun))
	router.Handle("GET", "/v1/threads/{thread_id}/runs", assistantsRoute(handlers.ListRuns))
	// NOTE: cancel and submit_tool_outputs must be before /v1/threads/{thread_id}/runs/{run_id}.
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}/cancel", assistantsRoute(handlers.CancelRun))
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}/submit_tool_outputs", assistantsRoute(handlers.SubmitToolOutputs))
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}", assistantsRoute(handlers.GetRun))
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}", assistantsRoute(handlers.UpdateRun))

	// Run Steps.
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}/steps", assistantsRoute(handlers.ListRunSteps))
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}/steps/{step_id}", assistantsRoute(handlers.GetRunStep))

	// Vector Stores API.
	router.Handle("POST", "/v1/vector_stores", assistantsRoute(handlers.CreateVectorStore))
	router.Handle("GET", "/v1/vector_stores", assistantsRoute(handlers.ListVectorStores))
	// NOTE: Specific sub-resource routes before generic {vector_store_id} routes.
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/search", assistantsRoute(handlers.SearchVectorStore))
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/files", assistantsRoute(handlers.CreateVectorStoreFile))
	router.Handle("GET", "/v1/vector_stores/{vector_store_id}/files", assistantsRoute(handlers.ListVectorStoreFiles))
	router.Handle("DELETE", "/v1/vector_stores/{vector_store_id}/files/{file_id}", assistantsRoute(handlers.DeleteVectorStoreFile))
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/file_batches", assistantsRoute(handlers.CreateVectorStoreFileBatch))
	router.Handle("GET", "/v1/vector_stores/{vector_store_id}", assistantsRoute(handlers.GetVectorStore))
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}", assistantsRoute(handlers.UpdateVectorStore))
	router.Handle("DELETE", "/v1/vector_stores/{vector_store_id}", assistantsRoute(handlers.DeleteVectorStore))

	// Native Google GenAI API.
	genaiInspection := RouteInspection{Auth: inspectionAuthGenAI, Discriminator: "genai-action", Variants: []models.InspectionContract{
		textInspection("generateContent"), textInspection("streamGenerateContent"),
		{Operation: "countTokens", Reason: "native count input and response shape are not completely inspected"},
		{Operation: "embedContent", Reason: "native embedding input and response shape are not completely inspected"},
	}}
	router.handleInspected("POST", "/v1beta/models/{model_action}", "", handlers.GenAIHandler, genaiInspection)
	// A provider's own model names can hold slashes (groq/openai/gpt-oss-120b),
	// so everything behind the provider is the model and its action.
	router.handleInspected("POST", "/v1beta/models/{provider}/{model_action...}", "", handlers.GenAIHandler, genaiInspection)

	// Search API.
	router.Handle("POST", "/v1/search", handlers.Search)

	// OCR API.
	router.Handle("POST", "/v1/ocr", handlers.OCR)

	// Realtime WebSocket API.
	realtimeTracker := realtime.NewSessionTracker(5)
	s.realtimeTracker = realtimeTracker
	realtimeHandler := NewRealtimeHandler(realtimeTracker, registry, authKeyStore, realtimeHandlerConfig{
		MaxSessionDuration: 3600 * time.Second,
		PingInterval:       30 * time.Second,
		PongTimeout:        10 * time.Second,
		ReadBufferSize:     32768,
		WriteBufferSize:    32768,
		MaxMessageSize:     16 * 1024 * 1024,
		AllowedOrigins:     cfg.CORS.AllowedOrigins,
	})
	realtimeHandler.known = handlers.catalogueKnows
	router.handleInspected("GET", "/v1/realtime", "", realtimeHandler.HandleRealtime, RouteInspection{Auth: inspectionAuthRealtime})

	// Speech vendors' own streaming APIs (Deepgram, Cartesia), each under the vendor's name.
	for _, ep := range speech.Endpoints() {
		router.handleInspected("GET", "/"+ep.Vendor+ep.Path, "", handlers.SpeechRelay(ep.Vendor, ep.Path), RouteInspection{Auth: inspectionAuthSpeech})
	}

	// Video Generation API.
	router.Handle("POST", "/v1/videos", handlers.SubmitVideo)
	router.Handle("GET", "/v1/videos", handlers.ListVideos)
	// NOTE: specific sub-routes before generic {video_id}.
	router.Handle("POST", "/v1/videos/{video_id}/cancel", handlers.CancelVideo)
	router.Handle("GET", "/v1/videos/{video_id}/content", handlers.GetVideoContent)
	router.Handle("GET", "/v1/videos/{video_id}", handlers.GetVideoStatus)
	router.Handle("DELETE", "/v1/videos/{video_id}", handlers.DeleteVideo)

	// Scheduled completions API.
	router.handleInspected("POST", "/v1/scheduled", "", handlers.SubmitScheduled, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("GET", "/v1/scheduled", "", handlers.ListScheduledJobs, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("GET", "/v1/scheduled/{job_id}", "", handlers.GetScheduledJob, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("DELETE", "/v1/scheduled/{job_id}", "", handlers.CancelScheduledJob, RouteInspection{Auth: inspectionAuthMiddleware})

	// Async inference endpoints.
	router.handleInspected("GET", "/v1/async/{job_id}", "", handlers.GetAsyncJob, RouteInspection{Auth: inspectionAuthStored})
	router.handleInspected("DELETE", "/v1/async/{job_id}", "", handlers.DeleteAsyncJob, RouteInspection{Auth: inspectionAuthStored})

	// Health endpoints.
	router.Handle("GET", "/healthz", s.healthHandler)
	router.Handle("GET", "/-/health", s.keyHealthHandler)
	router.Handle("GET", "/readyz", s.readyHandler)
	router.Handle("GET", "/livez", s.healthHandler)

	adminAddr := strings.TrimSpace(cfg.Admin.ListenAddr)
	adminRouter := router
	if adminAddr != "" {
		adminRouter = NewRouter()
	}

	// Admin endpoints (core).
	adminRouter.Handle("POST", "/-/reload", s.reloadHandler)
	adminRouter.Handle("POST", "/-/modeldb/refresh", s.modelDBRefreshHandler)
	adminRouter.Handle("GET", "/-/config", s.configHandler)
	adminRouter.Handle("GET", "/-/model-catalogue/source", s.catalogueSourceHandler)
	adminRouter.Handle("GET", "/-/health/providers", s.providerHealthHandler)
	adminRouter.Handle("GET", "/-/health/providers/{org_id}", s.orgProviderHealthHandler)

	// Prometheus metrics endpoint, at prometheus.path (default /-/metrics).
	if metricsRegistry != nil {
		adminRouter.handleInspected("GET", metricsPath(cfg), "", s.metricsHandler, RouteInspection{Auth: inspectionAuthPublic})
	}
	adminRouter.Handle("GET", "/-/telemetry-drops", s.telemetryDropsHandler)

	// A cluster node, named by its id to the other replicas.
	if cfg.Cluster.Enabled {
		s.clusterMgr = cluster.NewManager(cfg.Cluster, cfg.Addr(), "0.1.0")
	}

	// Batch API endpoints. Each item runs as a POST /v1/chat/completions
	// through this server's own chain under an in-process delegated person:
	// its own request id, the batch trace, org config, providers, guardrails,
	// budgets, credits and request log. No key is minted or forwarded. A
	// cluster node with Redis keeps its batches there, on the state stores'
	// own circuit breaker so large batch traffic cannot trip the main breaker.
	s.batchProcessor = s.newBatchProcessor(stateRedis)
	s.registerInternalInspection("internal.batch", "batch executor has no authenticated inspection context")
	adminRouter.Handle("POST", "/-/delegated/v1/chat/completions", s.delegatedChatHandler)
	adminRouter.Handle("POST", "/-/batches", s.submitBatchHandler)
	adminRouter.Handle("GET", "/-/batches", s.listBatchesHandler)
	adminRouter.Handle("GET", "/-/batches/{batch_id}", s.getBatchHandler)
	adminRouter.Handle("POST", "/-/batches/{batch_id}/cancel", s.cancelBatchHandler)
	s.registerCallerBatchRoutes(router)

	// Warn at startup if admin token is not configured.
	if cfg.Admin.Token == "" {
		slog.Warn("AGENTCC_ADMIN_TOKEN is not set — all admin endpoints (/-/keys, /-/orgs, /-/config, " + metricsPath(cfg) + ", /-/batches) will return 401. Set admin.token in config.yaml or AGENTCC_ADMIN_TOKEN env var.")
	}

	// Admin key management endpoints.
	if keyStore != nil {
		s.keyHandlers = NewKeyHandlers(keyStore, cfg.Admin.Token)
		s.keyHandlers.SetAdminAuth(s.matchAdminBearer)
		s.keyHandlers.authoringMeterReady = cfg.Auth.Enabled && redisClient != nil && cfg.ControlPlane.URL != "" && cfg.ControlPlane.WebhookSecret != ""
		if stateRedis != nil {
			sharedKeys := redisstate.NewSharedKeyStore(stateRedis, redisPrefix+"created_key:")
			keyStore.SetSharedKeyLookup(sharedKeys.Lookup)
			s.keyHandlers.SetSharedCreatedKeyStore(sharedKeys)
			s.keyHandlers.SetCreditStore(redisstate.NewCreditStore(stateRedis, redisPrefix+"credits:"))
		}
		adminRouter.Handle("GET", "/-/keys", s.keyHandlers.ListKeys)
		adminRouter.Handle("POST", "/-/keys", s.keyHandlers.CreateKey)
		adminRouter.Handle("POST", "/-/keys/sync", s.keyHandlers.ImportKeys)
		adminRouter.Handle("GET", "/-/keys/{key_id}", s.keyHandlers.GetKey)
		adminRouter.Handle("DELETE", "/-/keys/{key_id}", s.keyHandlers.RevokeKey)
		adminRouter.Handle("PUT", "/-/keys/{key_id}", s.keyHandlers.UpdateKey)
		adminRouter.Handle("POST", "/-/keys/{key_id}/credits", s.keyHandlers.AddCredits)
	}

	// Per-org config admin endpoints (multi-tenant).
	{
		orgHandlers := NewOrgConfigHandlers(tenantStore, cfg.Admin.Token, orgProviderCache)
		orgHandlers.SetAdminAuth(s.matchAdminBearer)
		s.orgHandlers = orgHandlers
		orgHandlers.SetCapLedgerStatus(s.admissionCapLedgerStatus)
		if onOrgConfigChange != nil {
			orgHandlers.SetOnConfigChange(onOrgConfigChange)
		}
		adminRouter.Handle("PUT", "/-/orgs/{org_id}/config", orgHandlers.SetOrgConfig)
		adminRouter.Handle("GET", "/-/orgs/{org_id}/config", orgHandlers.GetOrgConfig)
		adminRouter.Handle("GET", "/-/orgs/{org_id}/ratelimits/usage", s.adminOrgRateLimitUsage)
		adminRouter.Handle("GET", "/-/orgs/{org_id}/budgets/tags", s.adminOrgTagBudgets)
		runGuards := newAdminRunGuardHandlers(orgHandlers, redisClient, cfg.Redis.Prefix)
		adminRouter.handleEscapedParam("GET", "/-/orgs/{org_id}/runs/{run_id}/guard", "run_id", runGuards.handle(runGuardRead))
		adminRouter.handleEscapedParam("POST", "/-/orgs/{org_id}/runs/{run_id}/stop", "run_id", runGuards.handle(runGuardStop))
		adminRouter.handleEscapedParam("POST", "/-/orgs/{org_id}/runs/{run_id}/resume", "run_id", runGuards.handle(runGuardResume))
		adminRouter.Handle("GET", "/-/orgs/{org_id}/decisions/models", s.adminDecisionModels)
		adminRouter.Handle("GET", "/-/orgs/{org_id}/models", s.orgModelsHandler)
		adminRouter.Handle("DELETE", "/-/orgs/{org_id}/config", orgHandlers.DeleteOrgConfig)
		adminRouter.Handle("GET", "/-/orgs/configs", orgHandlers.ListOrgConfigs)
		adminRouter.Handle("POST", "/-/orgs/configs/bulk", orgHandlers.BulkLoadOrgConfigs)
	}

	// Per-concern routes, each in its own routes_<concern>.go file.
	// When a dedicated admin listener is configured, /-/ admin routes from
	// stubs register on adminRouter so they are served on admin.listen_addr
	// and never exposed on the public data-plane listener.
	if adminRouter != router {
		router.adminTarget = adminRouter
	}
	for _, rs := range routeStubs {
		rs.register(s, router)
	}
	router.adminTarget = nil
	// The internal service listener serves the main router, and managed
	// eligibility is the one /-/ route its credential may call, so that route
	// stays here too, for that credential only.
	if adminRouter != router && cfg.Security.InternalListenAddr != "" {
		router.Handle("POST", "/-/orgs/{org_id}/managed/eligibility", s.handleInternalManagedEligibility)
	}
	if s.mcp != nil {
		s.mcp.SetSearchEmbeddingRoute(&mcpSearchEmbeddingRoute{handlers: handlers, admit: searchAdmission(redisClient)})
	}

	// Key rotation admin endpoints: each config.yaml provider with
	// rotation.enabled, with its own drain_period; a promote validates the
	// new key upstream, then swaps the provider's instance (admin_rotation.go).
	{
		s.rotation = newRotationManager(cfg, registry)
		rotHandlers := NewRotationHandlers(s.rotation, cfg.Admin.Token)
		rotHandlers.SetAdminAuth(s.matchAdminBearer)
		adminRouter.Handle("POST", "/-/admin/providers/{id}/rotate", rotHandlers.StartRotation)
		adminRouter.Handle("GET", "/-/admin/providers/{id}/rotation", rotHandlers.GetRotationStatus)
		adminRouter.Handle("POST", "/-/admin/providers/{id}/rotate/promote", rotHandlers.PromoteRotation)
		adminRouter.Handle("POST", "/-/admin/providers/{id}/rotate/rollback", rotHandlers.RollbackRotation)
	}

	// Video administration uses the existing admin token and /-/admin prefix.
	adminRouter.Handle("GET", "/-/admin/video/capabilities", s.adminVideoCapabilities)
	adminRouter.Handle("POST", "/-/admin/video/killswitch", s.adminVideoKillSwitch)
	adminRouter.Handle("POST", "/-/admin/video/jobs/{id}/attach", s.adminVideoAttach)
	adminRouter.Handle("GET", "/-/admin/video/unsettled", s.adminVideoUnsettled)
	// The operator's re-seed of the start-up spend seed (budget_seed_hold.go).
	adminRouter.Handle("POST", "/-/admin/budgets/reseed", s.adminBudgetReseed)
	// Dual-mode OSS routing flip, demand-readiness telemetry, bundle usage
	// readback, and promo freeze — strictly gated behind hosted/EE activation
	// (cfg.IsHosted() or explicit routing.oss_bundle.enabled: true) so
	// self-hosted OSS installs keep them completely off by default.
	if cfg.OSSBundleActive() {
		s.initBundleRuntime(cfg, stateRedis)
		s.registerBundleRoutes(router)
		s.registerBundleAdminRoutes(adminRouter)
	}
	// Cluster admin endpoint.
	if s.clusterMgr != nil {
		clusterHandlers := NewClusterHandlers(s.clusterMgr, cfg.Admin.Token)
		clusterHandlers.SetAdminAuth(s.matchAdminBearer)
		adminRouter.Handle("GET", "/-/cluster/nodes", clusterHandlers.ListNodes)
	}

	// Edge config endpoint — generates CF Worker script.
	if cfg.Edge.Enabled {
		edgeCfg := cfg.Edge
		adminRouter.Handle("GET", "/-/admin/edge/config", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			script := edge.Generate(edgeCfg)
			w.Header().Set("Content-Type", "application/javascript")
			w.WriteHeader(http.StatusOK)
			w.Write([]byte(script))
		})
	}

	// A2A protocol.
	if cfg.A2A.Enabled {
		// Build agent configs for the registry.
		agentConfigs := make(map[string]a2a.AgentConfig, len(cfg.A2A.Agents))
		for name, agentCfg := range cfg.A2A.Agents {
			skills := make([]a2a.Skill, 0, len(agentCfg.Skills))
			for _, s := range agentCfg.Skills {
				skills = append(skills, a2a.Skill{
					ID: s.ID, Name: s.Name, Description: s.Description,
				})
			}
			agentConfigs[name] = a2a.AgentConfig{
				URL: agentCfg.URL,
				Auth: a2a.A2AAuth{
					Type:   agentCfg.Auth.Type,
					Token:  agentCfg.Auth.Token,
					Header: agentCfg.Auth.Header,
					Key:    agentCfg.Auth.Key,
				},
				Description: agentCfg.Description,
				Skills:      skills,
			}
		}

		a2aRegistry := a2a.NewRegistry(agentConfigs)
		// A task's chat request passes the RequestID middleware, as every
		// request the HTTP server receives does: its run gets a request id of
		// its own, and carries the trace id of the A2A request that started
		// the task (x-agentcc-trace-id below), else one of its own.
		a2aChat := middleware.RequestID(http.HandlerFunc(handlers.ChatCompletion))
		a2aExecutor := func(ctx context.Context, authHeader string, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			body, err := json.Marshal(req)
			if err != nil {
				return nil, err
			}

			httpReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body)).WithContext(ctx)
			httpReq.Header.Set("Content-Type", "application/json")
			if authHeader != "" {
				httpReq.Header.Set("Authorization", authHeader)
			}
			if traceID := models.GetTraceID(ctx); traceID != "" {
				httpReq.Header.Set("x-agentcc-trace-id", traceID)
			}

			own, done := answer.WithOwnMemory(ctx, ctx) // a task can last longer than its request
			defer done()
			rec := httptest.NewRecorder()
			a2aChat.ServeHTTP(rec, httpReq.WithContext(own))

			if rec.Code >= http.StatusBadRequest {
				var errResp models.ErrorResponse
				if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err == nil && errResp.Error.Message != "" {
					if errResp.Error.Code != "" {
						return nil, fmt.Errorf("%s: %s", errResp.Error.Code, errResp.Error.Message)
					}
					return nil, errors.New(errResp.Error.Message)
				}
				return nil, fmt.Errorf("chat completion failed with status %d", rec.Code)
			}

			var resp models.ChatCompletionResponse
			if err := answer.Unmarshal(ctx, rec.Body.Bytes(), &resp); err != nil {
				return nil, err
			}
			return &resp, nil
		}

		a2aOpts := []a2a.ServerOption{
			a2a.WithPipeline(engine, registry),
			a2a.WithChatCompletionExecutor(a2aExecutor),
			a2a.WithCaller(handlers.a2aCaller),
			a2a.WithMaxBodySize(cfg.Server.MaxRequestBodySize),
		}
		if stateRedis != nil {
			a2aOpts = append(a2aOpts, a2a.WithRedisTasks(stateRedis, redisPrefix+"a2a:v1:"))
		}
		a2aServer := a2a.NewServer(a2a.CardConfig{
			Name:        cfg.A2A.Card.Name,
			Description: cfg.A2A.Card.Description,
			Version:     cfg.A2A.Card.Version,
		}, a2aRegistry, a2aOpts...)
		s.a2aServer = a2aServer
		s.registerInternalInspection("internal.a2a.chat", "delegates to authenticated chat HTTP dispatch; outer A2A selected blocking operations are unsupported")

		// Fetch agent cards in background.
		go a2aRegistry.FetchCards(context.Background())

		// Register A2A agents as a provider so "a2a/<agent-name>" models resolve.
		if a2aRegistry.Count() > 0 {
			a2aProvider := a2a.NewProvider(a2aRegistry)
			agentModels := make([]string, 0, a2aRegistry.Count())
			for _, name := range a2aRegistry.Names() {
				agentModels = append(agentModels, "a2a/"+name)
			}
			registry.RegisterProvider("a2a", a2aProvider, agentModels)
		}

		router.Handle("GET", "/.well-known/agent.json", a2aServer.HandleAgentCard)
		router.Handle("GET", "/v1/.well-known/agent.json", a2aServer.HandleAgentCard)
		router.Handle("POST", "/a2a", a2aServer.HandleMessage)
		router.Handle("POST", "/v1/a2a", a2aServer.HandleMessage)
		router.Handle("GET", "/v1/agents", a2aServer.ListAgents)

		slog.Info("a2a protocol enabled", "agents", len(cfg.A2A.Agents))
	}

	// Shadow testing admin endpoints.
	adminRouter.Handle("GET", "/-/shadow/stats", func(w http.ResponseWriter, r *http.Request) {
		if !s.checkAdminAuth(w, r) {
			return
		}
		m := s.handlers.mirror.Load()
		if m == nil || m.Store == nil {
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(map[string]string{"status": "disabled"})
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(m.Store.Stats())
	})

	// The credentials sent to A2A agents and upstream MCP servers are removed
	// from every error text the gateway records, as the provider credentials
	// are at startup.
	models.AddConfigSecrets(cfg.AgentCredentials()...)

	// API surfaces outside /v1. KeyAuth gates each of these roots, and every
	// path and method under it, exactly as it gates /v1. The native Google
	// API and the speech vendors' relayed APIs are always served (their
	// routes above), so they are always gated.
	keyGatedRoots := append([]string{middleware.GenAIRoot, middleware.GenAIV1AlphaRoot, "/agentcc/account-pools"}, middleware.SpeechRelayRoots()...)
	if cfg.MCP.Enabled {
		keyGatedRoots = append(keyGatedRoots, mcpEndpoint(cfg))
	}
	if cfg.A2A.Enabled {
		keyGatedRoots = append(keyGatedRoots, "/a2a")
	}

	// Apply middleware: outermost wraps first.
	var handler http.Handler = capAdmissionGuard(tenantStore, cfg.Server.MaxRequestBodySize, router)
	if cfg.OSSBundleActive() {
		handler = bundleEndpointGuard(handlers, handler)
	}
	s.router = router
	s.adminRouter = adminRouter
	if handlers.scheduledStore != nil {
		s.scheduler = scheduled.NewCredentialScheduler(
			handlers.scheduledStore, s.executeScheduled,
			cfg.Routing.Scheduled.ResultTTL,
			cfg.Routing.Scheduled.RetryBackoff,
			cfg.Routing.Scheduled.WorkerCount,
			cfg.OrgProviders.AllowPrivateURLs,
		)
		s.scheduler.SetSecretProvider(func(job *scheduled.ScheduledJob) []string {
			if job == nil {
				return nil
			}
			var secrets []string
			if handlers.tenantStore != nil && job.Submitter.OrgID != "" {
				if orgCfg := handlers.tenantStore.Get(job.Submitter.OrgID); orgCfg != nil {
					secrets = append(secrets, orgCfg.ProviderSecrets()...)
				}
			}
			for name, val := range job.Headers {
				if val == "" {
					continue
				}
				if strings.EqualFold(name, "Authorization") || strings.EqualFold(name, "X-Api-Key") {
					secrets = append(secrets, val)
				}
			}
			return secrets
		})
		slog.Info("scheduled completions enabled", "workers", cfg.Routing.Scheduled.WorkerCount)
	}
	sessionStreams := newSessionStreamRoutes(cfg)
	s.bodyLine = newBodyLine(cfg.Server)
	handler = answersTakeTurns(s.bodyLine)(handler)
	s.bodyBudget = middleware.NewBodyBudget(cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes, cfg.Server.MaxBodyBytesOfOneOrg(), cfg.Server.MaxInFlight)
	s.bodyBudget.ResultsMayUse(cfg.BatchResultsBytes())
	handler = answersTakeMemory(newAnswerMemory(cfg, s.bodyBudget))(handler)
	handler = enforceCallerMetadataLimits(cfg.Server.MaxRequestBodySize)(handler)
	bodies := s.bodyLine
	if cfg.Server.MaxWaitingBodies <= 0 {
		bodies = nil
	}
	handler = waitToDecode(bodies, cfg.Server.MaxRequestBodySize, checksOfCaller(engine))(handler)
	// Bound total and per-org in-flight request body bytes after key auth has
	// resolved the org identity and before any middleware reads r.Body.
	handler = s.bodyBudget.Limit(cfg.Server.ReadTimeout, sessionStreams.match)(handler)
	handler = middleware.WaitForHalfOfTheTime(handler)
	// One ceiling, server.max_request_timeout, on every route, chat
	// completions included. The MCP endpoint and its OAuth metadata are the
	// exception: the GET stream sets its own write deadline on every write,
	// and each tool call has its own timeout (mcp.tool_call_timeout), so a
	// request deadline would only cut the stream.
	handler = middleware.TimeoutSkipping(cfg.Server.MaxRequestTimeout, nil, mcpTimeoutPrefixes(cfg))(handler)
	// KeyAuth applies the pipeline's IP rules on every gated path, with its
	// own ip_acl instance (keyGateIPACL). It also applies a scoped key's
	// scope on every route (key_scope.go).
	// The per-org share runs right after KeyAuthScoped so one organization's
	// slow or retrying upstream cannot shut the others out of a full gateway.
	handler = middleware.MaxInFlightPerOrg(cfg.Server.EffectiveMaxInFlightPerOrg(), cfg.Server.MaxInFlight, cfg.Server.MaxInFlightPerOrg > 0, sessionStreams.match)(handler)
	s.keyScopes = newKeyScopeState(cfg)
	handler = s.trustedAccountPoolAdminMiddleware(handler)
	handler = middleware.KeyAuthScoped(authKeyStore, authEnabled, keyGateIPACL(cfg, tenantStore), s.keyScopes.gate(), keyGatedRoots...)(handler)
	// Requests the key gate refuses never reach the pipeline; the tracing
	// plugin, when there is one, still exports a span for each.
	handler = middleware.ObserveGateRefusals(gateRefusalObserver(engine))(handler)
	// The gate counts neither the /-/ control plane nor the session streams'
	// GETs (session_streams.go). It admits up to the ceiling: only the per-org
	// gate behind it knows which organizations may use the slots past
	// MaxInFlight.
	handler = middleware.MaxInFlight(cfg.Server.MaxInFlightCeiling(), sessionStreams.match)(handler)
	// Every IP rule (KeyAuth's and the pipeline's, through ClientIP) reads the
	// client IP this resolves: the TCP peer, or with server.trusted_proxies
	// the X-Forwarded-For entry its trusted proxies vouch for. With neither
	// server setting, every route reads ip_acl.trusted_proxies hops.
	// Load's Validate refused a config it cannot parse; a config built
	// without Load and refused here trusts no proxy, on every route.
	clientIPs, err := middleware.NewClientIPResolver(cfg.Server)
	if err != nil {
		slog.Error("client IP: trusting no proxy", "error", err)
		clientIPs = nil
	} else {
		clientIPs.ReadIPACLTrustedProxies(cfg.IPACL.TrustedProxies)
	}
	middleware.LogTrustedProxyWarnings(cfg)
	handler = middleware.LicenseAuth(cfg.LicenseAuth, redisstate.NewLicenseStore(redisClient), authEnabled)(handler)
	if cfg.OSSBundleActive() {
		// Verify HS256 TUI/CLI session JWTs before LicenseAuth so license-auth
		// deployments do not misclassify valid TUI JWTs as invalid RS256 license
		// tokens on /v1/* (unverified/RS256 tokens fall through to LicenseAuth).
		handler = s.tuiJWTAuthMiddleware(cfg)(handler)
	}
	handler = middleware.TrustedClientIP(clientIPs)(handler)
	// In front of every reader of a gateway key. The internal service gate is
	// further out and still sees the header as it was sent.
	handler = middleware.CanonicalBearerScheme(handler)
	handler = s.runtimeTokenMiddleware(handler) // runs before license auth
	handler = s.connectorTriggerDispatcher(handler, clientIPs)
	serviceAuth, serviceErr := middleware.NewInternalServiceAuth(cfg.Security.InternalListenAddr, tenantStore)
	s.internalInitErr = serviceErr
	if serviceErr != nil {
		// A directly constructed Config must fail closed too, before Start.
		handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			models.WriteError(w, models.ErrServiceUnavailable("Internal service configuration invalid"))
		})
	}
	// Outside every reader of the body: handlers, license auth, the trigger
	// ingress and the guards above.
	handler = hideBodyReadAddresses(handler)
	handler = middleware.RequestID(handler)
	if cfg.CORS.Enabled {
		handler = middleware.CORS(cfg.CORS)(handler)
	} else {
		handler = rejectDisabledCORSPreflight(handler)
	}
	if serviceAuth != nil {
		handler = serviceAuth.Observe(handler)
	}
	handler = router.preserveEscapedRoutePath(handler)
	handler = serveGoogleV1(handler)
	s.reqBaseCtx, s.cancelRequests = context.WithCancelCause(context.Background())

	handler = middleware.SecurityHeaders(cfg.Server.SecurityHeaders)(handler)
	handler = middleware.Recovery(handler)
	handler = s.trackInFlight(handler)

	s.httpServer = &http.Server{
		Addr:              cfg.Addr(),
		Handler:           handler,
		ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
		ReadTimeout:       cfg.Server.ReadTimeout,
		WriteTimeout:      cfg.Server.WriteTimeout,
		IdleTimeout:       cfg.Server.IdleTimeout,
		// 0 leaves net/http's default (1MB).
		MaxHeaderBytes: cfg.Server.MaxHeaderBytes,
		ConnContext:    answer.ToClient,
	}
	if cfg.Server.TLS.Enabled {
		s.certs = newCertReloader(cfg.Server.TLS.CertFile, cfg.Server.TLS.KeyFile, cfg.Server.TLS.ReloadInterval)
		minVersion, _ := config.ParseTLSMinVersion(cfg.Server.TLS.MinVersion)
		s.httpsServer = &http.Server{
			Addr:              cfg.TLSAddr(),
			Handler:           handler,
			ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
			ReadTimeout:       cfg.Server.ReadTimeout,
			WriteTimeout:      cfg.Server.WriteTimeout,
			IdleTimeout:       cfg.Server.IdleTimeout,
			MaxHeaderBytes:    cfg.Server.MaxHeaderBytes,
			ConnContext:       answer.ToClient,
			TLSConfig:         serverTLSConfig(minVersion, s.certs.GetCertificate),
		}
	}
	s.configureInternalListener(handler)
	if adminAddr != "" {
		var adminHandler http.Handler = adminRouter
		adminHandler = answersTakeTurns(s.bodyLine)(adminHandler)
		adminHandler = s.trustedAccountPoolAdminMiddleware(adminHandler)
		adminHandler = middleware.CanonicalBearerScheme(adminHandler)
		adminHandler = middleware.Timeout(cfg.Server.MaxRequestTimeout)(adminHandler)
		adminHandler = hideBodyReadAddresses(adminHandler)
		adminHandler = middleware.RequestID(adminHandler)
		adminHandler = middleware.Recovery(adminHandler)
		adminHandler = middleware.SecurityHeaders(cfg.Server.SecurityHeaders)(adminHandler)
		adminHandler = s.trackInFlight(adminHandler)
		s.adminServer = &http.Server{
			Addr:              adminAddr,
			Handler:           adminHandler,
			ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
			ReadTimeout:       cfg.Server.ReadTimeout,
			WriteTimeout:      cfg.Server.WriteTimeout,
			IdleTimeout:       cfg.Server.IdleTimeout,
			MaxHeaderBytes:    cfg.Server.MaxHeaderBytes,
		}
	}

	return s
}

// AdminHandler returns the HTTP handler serving admin endpoints (/-/*).
// When admin.listen_addr is set, this is the dedicated admin listener's
// handler; otherwise it is the main gateway handler.
func (s *Server) AdminHandler() http.Handler {
	if s.adminServer != nil {
		return s.adminServer.Handler
	}
	return s.httpServer.Handler
}

// Start begins listening for HTTP requests. Blocks until the server stops.
func (s *Server) Start() (err error) {
	// New may already have connected MCP children. On a failed Start the
	// caller can exit immediately, without ever entering Shutdown.
	defer func() {
		if err != nil {
			if s.earlyHTTP != nil {
				_ = s.earlyHTTP.Close()
			}
			if s.mcp != nil {
				s.mcp.Close()
			}
		}
	}()
	if s.internalInitErr != nil {
		return s.internalInitErr
	}
	if s.videoInitErr != nil {
		return fmt.Errorf("video initialization failed: %w", s.videoInitErr)
	}
	if s.accountPoolInitErr != nil {
		return fmt.Errorf("account pool initialization failed: %w", s.accountPoolInitErr)
	}
	if s.videoWorker != nil {
		s.videoWorker.Start()
	}
	if s.accountPoolMgr != nil {
		s.accountPoolMgr.EnableUsageProbes()
	}
	s.ready.Store(true)
	s.keyScopes.start()
	defer s.ready.Store(false)

	// Start cluster heartbeat if enabled.
	if s.clusterMgr != nil {
		s.clusterMgr.Start()
	}

	slog.Info("agentcc gateway starting",
		"addr", s.httpServer.Addr,
		"providers", s.registry.ProviderCount(),
		"plugins", s.engine.PluginCount(),
	)

	if err := s.serveListeners(); err != nil && err != http.ErrServerClosed {
		return fmt.Errorf("server error: %w", err)
	}
	return nil
}

// Shutdown gracefully stops the server. It is safe to call more than once;
// later calls return the first call's result.
func (s *Server) Shutdown(ctx context.Context) error {
	s.shutdownOnce.Do(func() { s.shutdownErr = s.shutdown(ctx) })
	return s.shutdownErr
}

func (s *Server) shutdown(ctx context.Context) error {
	slog.Info("shutting down gateway...")
	s.ready.Store(false)

	// Drain and deregister cluster node.
	if s.clusterMgr != nil {
		s.clusterMgr.Drain()
		s.clusterMgr.Stop()
	}

	// Stop starting batch items now. Let in-flight items write to Redis while
	// the listeners and other workers stop, but not past the shutdown deadline.
	if s.batchProcessor != nil {
		s.batchProcessor.StopWithin(ctx)
	}
	if s.scheduler != nil {
		s.scheduler.BeginStop()
	}
	drainBatches := func() error {
		if s.batchProcessor == nil {
			return nil
		}
		return s.batchProcessor.Drain(ctx)
	}
	drainAsync := func() error {
		if s.asyncWorker == nil {
			return nil
		}
		return s.asyncWorker.Drain(ctx)
	}
	drainA2A := func() error {
		if s.a2aServer == nil {
			return nil
		}
		return s.a2aServer.Drain(ctx)
	}
	drainScheduled := func() error {
		if s.scheduler == nil {
			return nil
		}
		return s.scheduler.Drain(ctx)
	}

	// Stop video calls and release leases before closing shared Redis.
	if s.videoWorker != nil {
		if err := s.videoWorker.Stop(ctx); err != nil {
			return errors.Join(err, drainBatches(), drainAsync(), drainA2A(), drainScheduled())
		}
	}
	// Stop async workers from claiming new jobs while listeners shut down.
	if s.asyncWorker != nil {
		s.asyncWorker.Stop()
	}
	if s.accountPoolMgr != nil {
		s.accountPoolMgr.Stop()
	}
	if s.copilotPoolCache != nil {
		s.copilotPoolCache.CloseAll()
	}
	if s.bundleQuota != nil {
		s.bundleQuota.Close()
	}

	// Drain active hijacked WebSocket realtime sessions: net/http's
	// Server.Shutdown does not close hijacked connections.
	if s.realtimeTracker != nil {
		s.realtimeTracker.ShutdownAll("server_shutdown")
	}

	err := s.shutdownListeners(ctx)
	// The items of batches that still run may use what is closed below.
	err = errors.Join(err, drainBatches())
	// Close the MCP server's upstream clients, so each stdio child runs its
	// shutdown ladder instead of being orphaned in its own process group
	// Clients close in parallel within ctx.
	if s.mcp != nil {
		if mcpErr := s.mcp.Shutdown(ctx); mcpErr != nil {
			slog.Warn("mcp upstreams not all closed before the shutdown deadline", "error", mcpErr)
		}
	}
	// Send the shadow results captured so far with what is left of ctx; if
	// the requests used it all, this logs how many were not sent.
	if s.shadowFlusher != nil {
		s.shadowFlusher.Close(ctx)
	}
	// Send the scoped-key refusals still pending to the audit log.
	s.keyScopes.stop(ctx)
	// A listener or worker drain that ran out of time is reported, but never
	// skips the closes below: they release what the process still holds.
	shutdownErr := errors.Join(err, drainAsync(), drainA2A(), drainScheduled(), s.stopCleaningResponses(ctx))
	if shutdownErr != nil {
		slog.Warn("shutdown: listeners or the batch drain did not finish in time; closing the remaining resources")
	}

	for _, step := range s.closeSteps() {
		step.run()
		if s.onCloseStep != nil {
			s.onCloseStep(step.name)
		}
	}
	s.releaseRegistries()

	if shutdownErr != nil {
		return fmt.Errorf("shutdown error: %w", shutdownErr)
	}
	s.closeStateDir()
	slog.Info("gateway shut down cleanly")
	return nil
}

type closeStep struct {
	name string
	run  func()
}

// closeSteps are the closes that follow the listener stop and the batch drain,
// in order. Each one is independent: a failure is logged and the next still runs.
func (s *Server) closeSteps() []closeStep {
	return []closeStep{
		{"video_audit", func() {
			if s.videoAudit != nil {
				s.videoAudit.Close()
			}
		}},
		{"video_exporter", func() {
			if s.videoExporter != nil {
				if exportErr := s.videoExporter.Shutdown(); exportErr != nil {
					slog.Warn("video trace exporter shutdown failed")
				}
			}
		}},
		{"video_service", func() {
			if s.handlers.videoService != nil {
				if closeErr := s.handlers.videoService.Close(); closeErr != nil {
					slog.Warn("video artifact store close failed")
				}
			}
		}},
		{"registry", func() {
			if err := s.registry.Close(); err != nil {
				slog.Warn("error closing registry", "error", err)
			}
		}},
	}
}

// Health/ready handlers.

func (s *Server) healthHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write([]byte(`{"status":"ok"}`))
}

// MarkInitialSyncDone signals that the initial control-plane key and org sync
// has completed so shared async workers may claim queued jobs safely.
func (s *Server) MarkInitialSyncDone() {
	s.initialSyncDone.Store(true)
}

// SetStateStoreDurability records the startup Redis durability probe result so
// the admin's GET /-/health can show it without querying Redis again.
func (s *Server) SetStateStoreDurability(report *redisstate.DurabilityReport) {
	if report == nil {
		s.stateStoreDurability.Store(nil)
		return
	}
	cp := *report
	cp.Stores = append([]string(nil), report.Stores...)
	s.stateStoreDurability.Store(&cp)
}

// readyHandler answers /readyz, which the readiness probe reads: a replica
// that answers 200 is sent traffic. One whose control plane syncs keys is not
// ready until its first key sync has loaded them: before that it knows only
// its config.yaml keys, and would answer every key made in the app 401.
// Until a list loads, the control plane's answer that its database has no key
// table yet (AppHasNoKeyTable: no key made in the app) counts as one, so a
// new install whose migrations run after the gateway is ready (the Helm
// chart's post-install bootstrap job under `helm install --wait`) can finish.
// In the same way it is not ready until its first load of the org configs was
// applied (tenant.Store.OrgConfigsLoaded): before that it refuses the keys of
// every org. An org whose config could not be built does not hold it back.
// A ready replica whose control plane is pre-733 says so
// ("control_plane": "pre-733", auth.KeyStore.ControlPlanePre733) until the
// first 733 answer latches 733 key semantics, so ops can see it.
// Liveness (/healthz, /livez) does not wait.
// Anyone can read the answer, so it has neither what the start-up probe found
// of Redis's settings nor the text of an account pool error: the admin's
// /-/health has both.
// Every 503 it answers carries Retry-After, as the early listener's does
// while the connector catalog loads, so a caller can tell a gateway that is
// starting from one that failed (OME-1643).
func (s *Server) readyHandler(w http.ResponseWriter, r *http.Request) {
	w = notReadyRetryAfter{w}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	writeBody := func(code int, body map[string]any) {
		w.WriteHeader(code)
		_ = json.NewEncoder(w).Encode(body)
	}
	if !s.ready.Load() {
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte(`{"status":"not_ready"}`))
		return
	}
	// Redis is reported, not gated on. /readyz is the Kubernetes readiness probe
	// (and the GKE Gateway health check when that is on), and every replica shares
	// the same Redis, so answering 503 here would take every gateway pod out of
	// service at once during a Redis blip, including requests that do not need
	// Redis. The Redis-backed stores already answer 503 on their own routes while
	// Redis is down. The Ping still goes through the circuit breaker so the probe
	// keeps driving its half-open recovery; a failed Ping adds "redis":"degraded"
	// to a ready answer and does not skip the not-ready checks below.
	redisDegraded := false
	if s.redisClient != nil && !s.hosted && !s.hasCapBudgetPlugin() {
		ctx, cancel := context.WithTimeout(r.Context(), 500*time.Millisecond)
		redisDegraded = s.redisClient.Ping(ctx) != nil
		cancel()
	}
	usageStateHold, usageStateDegraded := s.usageStateReady(r.Context())
	switch {
	case s.accountPoolInitErr != nil:
		writeBody(http.StatusServiceUnavailable, map[string]any{
			"status": "not_ready",
			"reason": "account_pool_vault_unavailable",
		})
	case s.hosted && !s.hostedDependenciesReady(r.Context()):
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte(`{"status":"not_ready","reason":"hosted_dependencies"}`))
	case s.delegated != nil && s.cfg.Admin.Token != "" && !s.delegated.Ready(time.Now()):
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte(`{"status":"not_ready","reason":"delegated nonce epoch warming"}`))
	case s.waitForKeyList && !s.keyStore.KeyListLoaded() && !s.keyStore.AppHasNoKeyTable():
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte(`{"status":"not_ready","reason":"waiting for the first key sync from the control plane"}`))
	case s.waitForKeyList && !s.TenantStore.OrgConfigsLoaded() && !s.keyStore.AppHasNoKeyTable():
		writeBody(http.StatusServiceUnavailable, map[string]any{
			"status": "not_ready",
			"reason": "waiting for the first org config load from the control plane",
		})
	case usageStateHold:
		writeBody(http.StatusServiceUnavailable, map[string]any{
			"status": "not_ready",
			"reason": "waiting for the first answer of the Redis in AGENTCC_QUOTA_REDIS_URL",
		})
	case s.waitForKeyList && s.keyStore != nil && s.keyStore.ControlPlanePre733():
		body := map[string]any{
			"status":               "ready",
			"control_plane":        "pre-733",
			"admission_cap_ledger": s.admissionCapLedgerStatus(r.Context()),
		}
		s.addBudgetHold(body)
		if redisDegraded {
			body["redis"] = "degraded"
		}
		s.addUsageState(body, usageStateDegraded)
		writeBody(http.StatusOK, body)
	default:
		// A saturated provider entry (admission) does not make the replica
		// unready: its other entries still serve, and every replica would
		// drop out together under a gateway-wide surge. The count is the
		// signal; GET /-/health/providers names the entries.
		//
		// A hold of the blocking budgets by the start-up spend seed
		// does not make the replica unready either: calls held
		// to no blocking budget are still served, every blocking budget
		// already fails closed (503 budget_state_unavailable) on its own,
		// and every replica of one control plane would drop out together.
		// /readyz names the hold and its reason instead ("budgets_held",
		// "budgets"; addBudgetHold).
		body := map[string]any{
			"status":               "ready",
			"admission_cap_ledger": s.admissionCapLedgerStatus(r.Context()),
		}
		if n := admission.SaturatedEntries(); n > 0 {
			body["saturated_provider_entries"] = n
		}
		s.addBudgetHold(body)
		if redisDegraded {
			body["redis"] = "degraded"
		}
		s.addUsageState(body, usageStateDegraded)
		writeBody(http.StatusOK, body)
	}
}

// readyzRetryAfter is the Retry-After, in seconds, of a not-ready /readyz:
// the same as the early listener's (startup_listener.go).
const readyzRetryAfter = "1"

// notReadyRetryAfter adds Retry-After to a 503 that does not set one.
type notReadyRetryAfter struct{ http.ResponseWriter }

func (w notReadyRetryAfter) WriteHeader(code int) {
	if code == http.StatusServiceUnavailable && w.Header().Get("Retry-After") == "" {
		w.Header().Set("Retry-After", readyzRetryAfter)
	}
	w.ResponseWriter.WriteHeader(code)
}

// OnConfigReload registers fn to run with the new config after a reload is
// applied (the managed tool credentials swap their keys here).
func (s *Server) OnConfigReload(fn func(*config.Config)) {
	s.reloadHooks = append(s.reloadHooks, fn)
}

var errStaleReload = errors.New("config changed during reload")

func (s *Server) applyReload(base, next *config.Config) error {
	s.adminMu.Lock()
	defer s.adminMu.Unlock()
	if s.cfg != base {
		return errStaleReload
	}
	if err := s.handlers.ReloadRouting(next, s.registry); err != nil {
		return err
	}
	s.cfg = next
	return nil
}

func (s *Server) reloadHandler(w http.ResponseWriter, r *http.Request) {
	base := s.currentConfig()
	if !s.checkAdminAuth(w, r) {
		return
	}

	w.Header().Set("Content-Type", "application/json")

	if s.configPath == "" {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "error",
			"error":  "no config file path configured; reload requires a config file",
		})
		return
	}

	// Re-read config from disk.
	// A config error can quote a URL as written (an OTLP or other endpoint),
	// credential and all; the answer keeps the rest of the text.
	newCfg, err := config.Load(s.configPath)
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "validation_failed",
			"errors": []string{models.RedactCredentials(err.Error())},
		})
		return
	}

	// Catalogue activation is a startup policy, not a routing hot reload.
	// Refuse before changing anything so /-/config cannot claim it was applied.
	if base.Managed.CAT2Enabled() != newCfg.Managed.CAT2Enabled() {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "restart_required",
			"errors": []string{"managed.catalogue_families changed; restart every gateway replica"},
		})
		return
	}
	// The sync, auth and shared-state machinery is constructed once. Hosted
	// reload must not pretend to replace it; only changes that are hot-applied
	// by ReloadRouting are permitted.
	if (s.hosted || newCfg.IsHosted()) && !hostedReloadCompatible(base, newCfg) {
		w.WriteHeader(http.StatusBadRequest)
		w.Write([]byte(`{"status":"validation_failed","errors":["hosted infrastructure changes require restart"]}`))
		return
	}

	// Reload routing components and publish newCfg atomically under adminMu.
	if err := s.applyReload(base, newCfg); err != nil {
		if errors.Is(err, errStaleReload) {
			w.WriteHeader(http.StatusConflict)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"status": "reload_conflict",
				"errors": []string{err.Error()},
			})
			return
		}
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "reload_failed",
			"errors": []string{models.RedactCredentials(err.Error())},
		})
		return
	}
	for _, hook := range s.reloadHooks {
		hook(newCfg)
	}

	slog.Info("config reloaded successfully", "config_path", s.configPath)

	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"status": "reloaded",
		"changes": map[string]interface{}{
			"routing_strategy":   newCfg.Routing.DefaultStrategy,
			"conditional_routes": len(newCfg.Routing.ConditionalRoutes),
			"model_fallbacks":    nodeFallbackCount(&newCfg.Routing),
			"targets":            len(newCfg.Routing.Targets),
		},
	})
}

// currentConfig returns the active config pointer under adminMu.
func (s *Server) currentConfig() *config.Config {
	s.adminMu.RLock()
	defer s.adminMu.RUnlock()
	return s.cfg
}

// configHandler answers GET /-/config: this node's settings the console
// shows, never a secret, and the org config sections it
// enforces.
func (s *Server) configHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	cfg := s.currentConfig()

	contentMode := cfg.Privacy.DefaultContentMode
	if contentMode == "" {
		contentMode = "full"
	}
	serverInfo := map[string]interface{}{
		"port":                   cfg.Server.Port,
		"scheme":                 "http",
		"host":                   cfg.Server.Host,
		"http_enabled":           cfg.Server.HTTPOn(),
		"http_port":              cfg.Server.Port,
		"tls_enabled":            cfg.Server.TLS.Enabled,
		"read_timeout_ms":        cfg.Server.ReadTimeout.Milliseconds(),
		"write_timeout_ms":       cfg.Server.WriteTimeout.Milliseconds(),
		"idle_timeout_ms":        cfg.Server.IdleTimeout.Milliseconds(),
		"max_request_timeout_ms": cfg.Server.MaxRequestTimeout.Milliseconds(),
	}
	if cfg.Server.TLS.Enabled {
		serverInfo["tls_port"] = cfg.Server.TLS.Port
		if !cfg.Server.HTTPOn() {
			serverInfo["port"] = cfg.Server.TLS.Port
			serverInfo["scheme"] = "https"
		}
	}
	if addr := strings.TrimSpace(cfg.Admin.ListenAddr); addr != "" {
		serverInfo["admin_listen_addr"] = addr
	}
	body := map[string]interface{}{
		"server": serverInfo,
		"logging": map[string]interface{}{
			"level":           cfg.Logging.Level,
			"request_logging": cfg.Logging.RequestLogging.Enabled,
			"include_bodies":  cfg.Logging.RequestLogging.IncludeBodies,
			"content_mode":    contentMode,
		},
		// Batches live in this node's memory, or in its state folder, or, on
		// a cluster node with Redis, in Redis, where every replica reads
		// them. A submission's own
		// max_concurrency wins; 10 is what an unset one gets
		// (batch.Processor), and 10 MiB is the submit body cap
		// (submitBatchHandler).
		"batch": map[string]interface{}{
			"storage":                 s.batchStorage(),
			"default_max_concurrency": 10,
			"max_body_bytes":          10485760,
			"result_retention_s":      int(s.batchProcessor.Retention().Seconds()),
		},
		// The node's defaults for an organization's guardrail checks: without
		// guardrails.enabled no org check runs; fail_open is the node's
		// guardrails.fail_open (false, fail closed, unless the operator set
		// it true), which an org that set none follows; mode is
		// the one an org that set none gets, its checks in turn with the
		// first block stopping the rest ("sequential"). An org's own stored
		// fail_open and pipeline_mode apply when set; the console shows the
		// org's stored value, or these when it set none.
		"guardrail_pipeline": map[string]interface{}{
			"enabled":         cfg.Guardrails.Enabled,
			"fail_open":       cfg.Guardrails.FailOpen,
			"mode":            "sequential",
			"operator_checks": operatorGuardrailChecks(cfg),
		},
		// Which delegated calls this gateway serves, so the console offers
		// only those: the playground calls (Try it, the Guardrail test) on
		// a single gateway, or on a cluster whose replicas share a nonce
		// store; a delegated batch on a single gateway, or on a cluster
		// whose replicas share both the nonce store and the batch store
		// (any replica gets, lists and cancels a batch).
		"delegated": map[string]interface{}{
			"playground": s.delegated != nil && (!cfg.Cluster.Enabled || s.delegated.Shared()),
			"batch":      s.delegated != nil && (!cfg.Cluster.Enabled || (s.delegated.Shared() && s.batchProcessor.Shared())),
			"cluster":    cfg.Cluster.Enabled,
		},
		"deployment_profile": cfg.DeploymentProfile(),
		"mcp": map[string]interface{}{
			"enabled":                 cfg.MCP.Enabled,
			"virtual_servers_enabled": cfg.MCP.VirtualServersEnabled,
			"catalog_enabled":         cfg.MCP.CatalogEnabled,
			"upstream_oauth_enabled":  cfg.MCP.UpstreamOAuthEnabled,
			"client_oauth_enabled":    s.mcpClientSignIn, // served, not only switched on
			"k2_apps_enabled":         cfg.MCP.K2AppsEnabled,
			"managed_servers_count":   len(cfg.MCP.ManagedServers),
		},
		"tools": map[string]interface{}{
			"enabled": cfg.Tools.Enabled,
		},
		"triggers": map[string]interface{}{
			"enabled": cfg.ConnectorTriggersConfigured(),
		},
		"providers_count": s.registry.ProviderCount(),
		"models_count":    len(cfg.ModelMap),
		"plugins_count":   s.engine.PluginCount(),
	}
	// The control plane uses these IDs to validate an omitted base_url for
	// custom operator aliases. Expose names only, never credentials or URLs.
	providerIDs := make([]string, 0, len(cfg.Providers))
	for id, pcfg := range cfg.Providers {
		if pcfg.BaseURL != "" {
			providerIDs = append(providerIDs, id)
		}
	}
	sort.Strings(providerIDs)
	body["provider_ids"] = providerIDs
	body["public_price_feed"] = s.pricePublicationReport()
	if s.orgSectionsEnforced != nil {
		body["org_sections_enforced"] = s.orgSectionsEnforced
	}
	if len(s.orgSectionsNotEnforced) > 0 {
		body["org_sections_not_enforced"] = s.orgSectionsNotEnforced
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(body)
}

// batchStorage is where this node keeps its batches: "redis" with a shared
// batch store, "disk" with a state folder, else "memory".
func (s *Server) batchStorage() string {
	switch {
	case s.batchProcessor.Shared():
		return "redis"
	case s.batchProcessor.OnDisk():
		return "disk"
	default:
		return "memory"
	}
}

func (s *Server) catalogueSourceHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	if s.catalogue == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		json.NewEncoder(w).Encode(map[string]string{"error": "no model catalogue is managed"})
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(s.catalogue.Info())
}

func (s *Server) metricsHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	w.Write([]byte(s.metricsRegistry.Render()))
}

// Batch API handlers.

func (s *Server) submitBatchHandler(w http.ResponseWriter, r *http.Request) {
	// A delegated submit answers only a source the gateway's ip_acl allows.
	if delegatedBatchMode(r) && !s.batchNetworkAdmission(w, r) {
		return
	}
	if s.refuseDelegatedBatchOnCluster(w) {
		return
	}
	// Verifying the request reads its body, and its organization is known only then.
	if s.bodyBudget.RefusedBatch(w, r) {
		return
	}
	var ok bool
	r, ok = s.verifyDelegatedRequest(w, r)
	if !ok {
		return
	}
	// No admin bearer or automatically minted key can submit a batch.
	caller, apiErr := s.batchProcessor.CallerFor(r)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	if !s.batchOrgNetworkAdmission(w, r, caller.OrgID) {
		return
	}
	idempotencyKey := r.Header.Get(batchIdempotencyKeyHeader)
	if idempotencyKey != "" && !validBatchIdempotencyKey(idempotencyKey) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": batchIdempotencyKeyRule,
		})
		return
	}
	limited := io.LimitReader(r.Body, maxBatchBodySize+1)

	var body struct {
		Requests       []batchItem `json:"requests"`
		MaxConcurrency int         `json:"max_concurrency"`
	}
	if err := json.NewDecoder(limited).Decode(&body); err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": "invalid JSON: " + models.RedactCredentials(err.Error()),
		})
		return
	}

	if len(body.Requests) == 0 {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": "requests array is required and must not be empty",
		})
		return
	}

	for _, item := range body.Requests {
		if item.request == nil {
			models.WriteError(w, models.ErrBadRequest("invalid_request", "requests must not contain null items"))
			return
		}
	}
	if refusal := capGateBatchSubmit(r); refusal != nil {
		models.WriteError(w, refusal)
		return
	}

	caller, requests, refusal := s.roomForBatch(r.Context(), caller, auth.Identity{OrgID: caller.OrgID, KeyID: caller.KeyID}, idempotencyKey, body.Requests, body.MaxConcurrency)
	if refusal != nil {
		models.WriteError(w, refusal)
		return
	}

	// Each item's run carries this request's trace id: the caller's
	// x-agentcc-trace-id, or the one the RequestID middleware made for it.
	var (
		b   *batch.Batch
		err error
	)
	if idempotencyKey != "" || s.batchProcessor.KeepsUnkeyedInReplicatedStore() {
		// Owned by the caller's org (or its key id when it has none); each item
		// runs as the caller, as SubmitFor's do.
		b, err = s.batchProcessor.SubmitWithKeyAs(r.Context(), caller, idempotencyKey, w.Header().Get("x-agentcc-trace-id"), requests, body.MaxConcurrency)
		if errors.Is(err, batch.ErrIdempotencyKeyReused) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnprocessableEntity)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"error": batchIdempotencyKeyHeader + " was already used for a different batch request",
			})
			return
		}
		if errors.Is(err, batch.ErrIdempotencyKeyExpired) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusConflict)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"error": batchIdempotencyKeyHeader + " was already used for a batch that is no longer stored; nothing was submitted",
			})
			return
		}
		if writeBatchOutcomeUnknown(w, err) {
			return
		}
		if errors.Is(err, batch.ErrCallerRefused) {
			rejectDelegated(w)
			return
		}
		if err != nil {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"error": "batch store unavailable, try again",
			})
			return
		}
	} else {
		b, err = s.batchProcessor.SubmitFor(requests, body.MaxConcurrency, w.Header().Get("x-agentcc-trace-id"), caller)
		if writeBatchOutcomeUnknown(w, err) {
			return
		}
		if err != nil {
			writeBatchStateUnavailable(w, "the batch could not be stored, so none of it ran; submit it again shortly")
			return
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"batch_id":        b.ID,
		"org_id":          b.OrgID,
		"key_id":          b.KeyID,
		"status":          b.GetStatus(),
		"total":           b.Total,
		"max_concurrency": b.MaxConc,
		"created_at":      b.CreatedAt,
	})
}

// GET /-/batches/{id} and POST /-/batches/{id}/cancel take the listing's
// selection rule (delegatedBatchMode): an envelope or grant header selects the
// verified principal's org; the admin token alone keeps
// admin mode, scoped by ?org_id=.
func (s *Server) getBatchHandler(w http.ResponseWriter, r *http.Request) {
	if delegatedBatchMode(r) {
		s.getDelegatedBatch(w, r)
		return
	}
	if !s.checkAdminAuth(w, r) {
		return
	}
	// Batch results belong to the administrator, not an API-key organization.
	if err := s.handlers.resultNetworkAdmission(r, nil); err != nil {
		models.WriteError(w, err)
		return
	}
	batchID := r.URL.Query().Get("batch_id")
	if batchID == "" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": "batch_id is required",
		})
		return
	}

	// Only the batch's own org (org_id; none for a batch without a key)
	// finds it: another org's batch is not found.
	orgID := r.URL.Query().Get("org_id")
	if orgID == "" && s.batchProcessor.HasReplicatedStore() {
		orgID = r.Header.Get(batchOwnerHeader)
	}
	b, err := s.batchProcessor.GetForContext(r.Context(), batchID, orgID)
	if writeBatchLookupError(w, err) {
		return
	}
	writeBatch(w, r, b, nil, writeBatchLookupError)
}

const batchOwnerLostText = "The gateway that ran this batch stopped before the batch had ended. " +
	"Items without a result may have run all the same, and have been charged; they are not run again."

// writeBatch is get's answer for the batch's own org: identity, state, extra,
// how many of its items have ended while it runs, and once it has ended
// (completed, cancelled, or failed when its owner was lost) its results and
// summary. The results go out as they are read, in the JSON that is stored.
// refuse answers an error before the first of them; after it the connection
// ends, so that a part never looks like the whole answer. all is true when the last item
// had ended and every result went out.
func writeBatch(w http.ResponseWriter, r *http.Request, b *batch.Batch, extra map[string]interface{}, refuse func(http.ResponseWriter, error) bool) (all bool) {
	snapshot := b.Snapshot()
	resp := map[string]interface{}{
		"batch_id":        snapshot.ID,
		"org_id":          snapshot.OrgID,
		"key_id":          snapshot.KeyID,
		"max_concurrency": snapshot.MaxConc,
		"created_at":      snapshot.CreatedAt,
	}
	maps.Copy(resp, extra)
	if snapshot.ErrorCode != "" {
		resp["error_code"] = snapshot.ErrorCode
	}
	if snapshot.ErrorCode == batch.OwnerLost {
		resp["error"] = batchOwnerLostText
	}
	if snapshot.CompletedAt != nil {
		resp["completed_at"] = snapshot.CompletedAt
	}
	if snapshot.ExpiresAt != nil {
		resp["expires_at"] = snapshot.ExpiresAt
	}
	if snapshot.Status != "completed" && snapshot.Status != "cancelled" && snapshot.Status != "failed" {
		resp["status"], resp["total"], resp["counts"] = snapshot.Status, snapshot.Total, b.Counts()
		writeBatchJSON(w, resp)
		return false
	}

	head, err := json.Marshal(resp) // its keys sort before "results"
	if err != nil {
		refuse(w, err)
		return false
	}
	head = append(head[:len(head)-1], `,"results":[`...)
	begun := false
	// The time of the request is the limit until the first byte. After it the
	// write deadline is, which is later, as for an answer that is written at once.
	ctx, cancel := context.WithCancel(context.WithoutCancel(r.Context()))
	defer cancel()
	begin := context.AfterFunc(r.Context(), cancel)
	status, summary, err := b.EachResult(ctx, func(text []byte) error {
		before := []byte{','}
		if !begun {
			w.Header().Set("Content-Type", "application/json")
			before, begun = head, true
			begin()
		}
		if _, err := w.Write(before); err != nil {
			return err
		}
		_, err := w.Write(text)
		return err
	})
	var tail []byte
	if err == nil {
		tail, err = json.Marshal(struct {
			Status  string        `json:"status"`
			Summary batch.Summary `json:"summary"`
			Total   int           `json:"total"`
		}{status, summary, snapshot.Total})
	}
	switch {
	case err == nil:
		if !begun {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(head)
		}
		_, err = w.Write(append(append([]byte("],"), tail[1:]...), '\n'))
		return err == nil && snapshot.CompletedAt != nil
	case !begun:
		refuse(w, err)
	default:
		slog.Warn("the results of a batch were not sent to the end", "batch_id", snapshot.ID, "error", err)
		panic(http.ErrAbortHandler)
	}
	return false
}

func writeBatchJSON(w http.ResponseWriter, resp map[string]interface{}) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

// batchIdempotencyKeyRule is what a batch submit answers a key that
// validBatchIdempotencyKey refuses.
var batchIdempotencyKeyRule = fmt.Sprintf("%s must be printable ASCII of at most %d characters",
	batchIdempotencyKeyHeader, batch.IdempotencyKeyMaxLen)

// validBatchIdempotencyKey accepts a key of printable ASCII, at most
// batch.IdempotencyKeyMaxLen bytes long. The service hooks take a narrower
// set (validIdempotencyKey).
func validBatchIdempotencyKey(key string) bool {
	if len(key) > batch.IdempotencyKeyMaxLen {
		return false
	}
	for i := 0; i < len(key); i++ {
		if key[i] < 0x20 || key[i] > 0x7e {
			return false
		}
	}
	return true
}

// writeBatchNotFound is the one answer for a batch that does not exist and
// for another org's batch, so neither reveals the other.
func writeBatchNotFound(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusNotFound)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"error": "batch not found",
	})
}

// batchStateUnreadable is the answer to a lookup the shared batch state
// could not serve.
const batchStateUnreadable = "the batch state could not be read right now; ask again shortly"

// writeBatchOutcomeUnknown answers a submit whose batch may have been accepted
// (err is a *batch.UnknownOutcomeError) with 202 outcome_unknown and the batch
// id, so the caller reads the batch before ever submitting it again. It
// reports whether it answered.
func writeBatchOutcomeUnknown(w http.ResponseWriter, err error) bool {
	var unknown *batch.UnknownOutcomeError
	if !errors.As(err, &unknown) {
		return false
	}
	slog.Warn("batch submission outcome unknown")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"batch_id": unknown.ID,
		"status":   "outcome_unknown",
		"error":    "the batch may have been accepted; read it with this batch_id before submitting again",
	})
	return true
}

// writeBatchStateUnavailable answers 503 with message (batch_state_unavailable)
// when the shared batch state cannot be read or written, never not found: a
// caller must not take a batch it could not see for gone.
func writeBatchStateUnavailable(w http.ResponseWriter, message string) {
	apiErr := models.ErrServiceUnavailable(message)
	apiErr.Code, apiErr.RetryAfterSec = "batch_state_unavailable", 5
	models.WriteError(w, apiErr)
}

// writeBatchLookupError answers a get or cancel that err failed: not found
// (also for another org's batch), else unavailable. It reports whether it
// answered.
func writeBatchLookupError(w http.ResponseWriter, err error) bool {
	switch {
	case err == nil:
		return false
	case errors.Is(err, batch.ErrNotFound):
		writeBatchNotFound(w)
	case errors.Is(err, batch.ErrReadsBusy):
		apiErr := models.ErrServiceUnavailable("the gateway is reading other large batches; ask again shortly")
		apiErr.Code, apiErr.RetryAfterSec = "batch_state_unavailable", 5
		models.WriteError(w, apiErr)
	default:
		writeBatchStateUnavailable(w, batchStateUnreadable)
	}
	return true
}

func (s *Server) cancelBatchHandler(w http.ResponseWriter, r *http.Request) {
	if delegatedBatchMode(r) {
		s.cancelDelegatedBatch(w, r)
		return
	}
	if !s.checkAdminAuth(w, r) {
		return
	}
	// Batch results belong to the administrator, not an API-key organization.
	if err := s.handlers.resultNetworkAdmission(r, nil); err != nil {
		models.WriteError(w, err)
		return
	}
	batchID := r.URL.Query().Get("batch_id")
	if batchID == "" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": "batch_id is required",
		})
		return
	}

	orgID := r.URL.Query().Get("org_id")
	if orgID == "" && s.batchProcessor.HasReplicatedStore() {
		orgID = r.Header.Get(batchOwnerHeader)
	}
	b, err := s.batchProcessor.CancelFor(batchID, orgID)
	if writeBatchLookupError(w, err) {
		return
	}
	writeBatchJSON(w, batchCancelResponse(b))
}

// batchCancelResponse is cancel's answer: identity and state, never results.
func batchCancelResponse(b *batch.Batch) map[string]interface{} {
	snapshot := b.Snapshot()
	resp := map[string]interface{}{
		"batch_id": snapshot.ID,
		"org_id":   snapshot.OrgID,
		"status":   snapshot.Status,
	}
	if snapshot.ErrorCode != "" {
		resp["error_code"] = snapshot.ErrorCode
	}
	return resp
}

func (s *Server) providerHealthHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)

	health := s.handlers.healthMonitor.GetAllHealth()
	json.NewEncoder(w).Encode(map[string]interface{}{
		"providers":  health,
		"saturation": liveSaturation(),
	})
}

// liveSaturation is the upstream slots of every provider entry with a live
// instance (admission): in flight, max_concurrent, queued, busy refusals
// since start, and whether the entry is saturated now.
func liveSaturation() []admission.EntryState {
	all := admission.Snapshot()
	out := make([]admission.EntryState, 0, len(all))
	for _, st := range all {
		if st.Live {
			out = append(out, st)
		}
	}
	return out
}

func (s *Server) orgModelsHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := r.URL.Query().Get("org_id")
	if orgID == "" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]string{"error": "org_id is required"})
		return
	}
	writeModelList(w, s.handlers.OrgModelObjectsForOrg(r, orgID))
}

func (s *Server) orgProviderHealthHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}

	orgID := r.URL.Query().Get("org_id")
	if orgID == "" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]string{"error": "org_id is required"})
		return
	}

	if s.TenantStore == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		json.NewEncoder(w).Encode(map[string]string{"error": "tenant store not configured"})
		return
	}

	orgCfg := s.TenantStore.Get(orgID)
	if orgCfg == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		json.NewEncoder(w).Encode(map[string]string{"error": "org config not found"})
		return
	}

	orgProviderIDs := make([]string, 0, len(orgCfg.Providers))
	for id := range orgCfg.Providers {
		orgProviderIDs = append(orgProviderIDs, id)
	}

	allHealth := s.handlers.healthMonitor.GetAllHealthWithProviders(orgProviderIDs)

	orgSet := make(map[string]bool, len(orgProviderIDs))
	for _, id := range orgProviderIDs {
		orgSet[id] = true
	}

	filtered := make([]interface{}, 0, len(orgProviderIDs))
	for _, ph := range allHealth {
		if orgSet[ph.ProviderID] {
			filtered = append(filtered, ph)
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"org_id":    orgID,
		"providers": filtered,
	})
}

// ConvertModelOverrides converts config overrides to modeldb overrides.
func ConvertModelOverrides(cfgOverrides map[string]config.ModelOverrideConfig) map[string]modeldb.ModelOverride {
	if len(cfgOverrides) == 0 {
		return nil
	}
	out := make(map[string]modeldb.ModelOverride, len(cfgOverrides))
	for id, co := range cfgOverrides {
		mo := modeldb.ModelOverride{
			Provider:        co.Provider,
			Mode:            co.Mode,
			MaxInputTokens:  co.MaxInputTokens,
			MaxOutputTokens: co.MaxOutputTokens,
			DeprecationDate: co.DeprecationDate,
			Regions:         co.Regions,
		}
		if co.Pricing != nil {
			mo.Pricing = &modeldb.PricingOverride{
				InputPerToken:       co.Pricing.InputPerToken,
				OutputPerToken:      co.Pricing.OutputPerToken,
				CachedInputPerToken: co.Pricing.CachedInputPerToken,
				BatchInputPerToken:  co.Pricing.BatchInputPerToken,
				BatchOutputPerToken: co.Pricing.BatchOutputPerToken,
				InputPerSecond:      co.Pricing.InputPerSecond,
				InputPerCharacter:   co.Pricing.InputPerCharacter,
				InputPerQuery:       co.Pricing.InputPerQuery,
				PerPage:             co.Pricing.PerPage,
				OutputPerImage:      co.Pricing.OutputPerImage,
				OutputPerSecond:     co.Pricing.OutputPerSecond,
			}
		}
		if co.Capabilities != nil {
			mo.Capabilities = &modeldb.CapOverride{
				FunctionCalling:   co.Capabilities.FunctionCalling,
				ParallelToolCalls: co.Capabilities.ParallelToolCalls,
				Vision:            co.Capabilities.Vision,
				AudioInput:        co.Capabilities.AudioInput,
				AudioOutput:       co.Capabilities.AudioOutput,
				PDFInput:          co.Capabilities.PDFInput,
				Streaming:         co.Capabilities.Streaming,
				ResponseSchema:    co.Capabilities.ResponseSchema,
				SystemMessages:    co.Capabilities.SystemMessages,
				PromptCaching:     co.Capabilities.PromptCaching,
				Reasoning:         co.Capabilities.Reasoning,
			}
		}
		out[id] = mo
	}
	return out
}

// checkAdminAuth validates the admin token (current or previous during rotation)
// using constant-time comparison against the active config snapshot.
// Returns true if authorized, false if rejected (and writes 401 response).
func (s *Server) checkAdminAuth(w http.ResponseWriter, r *http.Request) bool {
	configured, ok := s.matchAdminBearer(r.Header.Get("Authorization"))
	if !configured {
		// No token configured — deny all admin requests for safety.
		slog.Warn("admin request denied: AGENTCC_ADMIN_TOKEN not configured")
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"admin token not configured"}`))
		return false
	}
	if !ok {
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"unauthorized"}`))
		return false
	}
	return true
}

// a2aCaller is the A2A server's CallerFunc: the A2A caller is the key KeyAuth
// authenticated, so an A2A task belongs to the same org as that key's jobs,
// files and stored responses.
func (h *Handlers) a2aCaller(r *http.Request) (a2a.Caller, bool) {
	id, ok := h.callerIdentity(r)
	return a2a.Caller{KeyID: id.KeyID, OrgID: id.OrgID}, ok
}

// mcpKeyAuth adapts auth.KeyStore to the mcp.KeyAuthenticator interface.
type mcpKeyAuth struct {
	keyStore *auth.KeyStore
}

// AuthenticateKey returns the key's identity, which owns the MCP sessions it
// opens, and its tool lists.
func (a *mcpKeyAuth) AuthenticateKey(rawKey string) (mcp.KeyGrant, bool) {
	grant, valid, _ := a.AuthenticateKeyContext(context.Background(), rawKey)
	return grant, valid
}

// AuthenticateKeyContext is AuthenticateKey that reports a key store that
// could not answer (auth.ErrAuthStoreUnavailable), so MCP answers 503.
func (a *mcpKeyAuth) AuthenticateKeyContext(ctx context.Context, rawKey string) (mcp.KeyGrant, bool, error) {
	authed, err := a.keyStore.AuthenticateContext(ctx, rawKey)
	if err != nil {
		return mcp.KeyGrant{}, false, err
	}
	key := a.keyStore.Snapshot(authed)
	if key == nil || !key.IsActive() {
		return mcp.KeyGrant{}, false, nil
	}
	id := a.keyStore.Identity(key)
	// The key's MCP lists: mcp_allowed_tools / mcp_denied_tools,
	// or allowed_tools / denied_tools only when both MCP lists are absent.
	allowed, denied := key.MCPToolLists()
	return mcp.KeyGrant{
		KeyID:        id.KeyID,
		OrgID:        id.OrgID,
		AllowedTools: allowed,
		DeniedTools:  denied,
	}, true, nil
}

// metricsPath is where the Prometheus metrics endpoint is served:
// prometheus.path, with a leading slash, or /-/metrics when unset. It needs
// the admin token wherever it is; a path under /v1 would also need an API key
// (KeyAuth gates /v1), so pick one outside it.
func metricsPath(cfg *config.Config) string {
	p := cfg.Prometheus.Path
	if p == "" {
		return "/-/metrics"
	}
	if p[0] != '/' {
		p = "/" + p
	}
	return p
}

// assistantsSwitch returns the wrapper for the assistants, threads and vector
// stores routes: the handler itself with assistants.enabled on, else one that
// answers 404 naming the switch.
func assistantsSwitch(enabled bool) func(http.HandlerFunc) http.HandlerFunc {
	if enabled {
		return func(h http.HandlerFunc) http.HandlerFunc { return h }
	}
	return func(http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			models.WriteError(w, models.ErrNotFound("assistants_disabled",
				"The Assistants API (assistants, threads, vector stores) is turned off on this gateway: assistants.enabled is false in its config."))
		}
	}
}

// releaseRegistries removes this server's entries from the package-level
// registries keyed by the server or its handlers, so a server that has shut
// down is not kept reachable through them. Batch items reach the handlers
// directly and can still start, so a released run budget fails closed: the
// flag is set before the entry goes, and runBudgetCap refuses once it is.
func (s *Server) releaseRegistries() {
	outcomeStores.Delete(s)
	spendGuards.Delete(s)
	if s.handlers != nil {
		capabilityCores.Delete(s.handlers)
		if _, had := runBudgets.Load(s.handlers); had {
			s.handlers.runBudgetReleased.Store(true)
			runBudgets.Delete(s.handlers)
		}
		globalRoutings.Delete(s.handlers)
	}
}

// SetTelemetryDropSources wires live dropped-record counters for /-/telemetry-drops
// so drop counts remain inspectable even when Prometheus scraping is off.
func (s *Server) SetTelemetryDropSources(logFlusherDropped func() int64) {
	s.logFlusherDroppedFn = logFlusherDropped
}

// SetOTelDropSource wires the trace exporter's dropped-span counter into
// /-/telemetry-drops, so spans the exporter could not deliver (collector busy,
// queue full, retries exhausted, shutdown) are visible outside the logs.
func (s *Server) SetOTelDropSource(otelDropped func() int64) {
	s.otelDroppedFn = otelDropped
}

func (s *Server) telemetryDropsHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	var logDropped, otelDropped int64
	if s.logFlusherDroppedFn != nil {
		logDropped = s.logFlusherDroppedFn()
	}
	if s.otelDroppedFn != nil {
		otelDropped = s.otelDroppedFn()
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(map[string]int64{
		"log_flusher_dropped_records": logDropped,
		"otel_spans_dropped":          otelDropped,
	})
}

// operatorGuardrailChecks returns a secret-free summary of node-level
// guardrails configured in config.yaml for GET /-/config.
func operatorGuardrailChecks(cfg *config.Config) []map[string]interface{} {
	checks := make([]map[string]interface{}, 0)
	if cfg == nil {
		return checks
	}
	for _, r := range cfg.Guardrails.Rules {
		if r.Name == "" {
			continue
		}
		stage := r.Stage
		if stage == "" {
			stage = "pre"
		}
		action := r.Action
		if action == "" {
			action = "block"
		}
		checks = append(checks, map[string]interface{}{
			"name":    r.Name,
			"stage":   stage,
			"action":  action,
			"enabled": cfg.Guardrails.Enabled,
		})
	}
	return checks
}

func logMCPConnectError(serverID string, err error, secrets ...string) {
	slog.Error("failed to connect to MCP server",
		"server", serverID,
		"error", models.RedactSecrets(err.Error(), secrets...),
	)
}

// gateRefusalObserver is the pipeline plugins that see key-gate refusals:
// the otel plugin, which traces each, and the prometheus plugin, which
// counts each. It is nil when the engine has neither.
func gateRefusalObserver(engine *pipeline.Engine) middleware.GateRefusalObserver {
	if engine == nil {
		return nil
	}
	var observers gateRefusalObservers
	for _, name := range []string{"otel", "prometheus"} {
		if observer, ok := engine.Plugin(name).(middleware.GateRefusalObserver); ok {
			observers = append(observers, observer)
		}
	}
	switch len(observers) {
	case 0:
		return nil
	case 1:
		return observers[0]
	}
	return observers
}

// gateRefusalObservers tells each of its observers about a refusal.
type gateRefusalObservers []middleware.GateRefusalObserver

func (o gateRefusalObservers) ObserveGateRefusal(r *http.Request, traceID string, err *models.APIError) {
	for _, observer := range o {
		observer.ObserveGateRefusal(r, traceID, err)
	}
}
