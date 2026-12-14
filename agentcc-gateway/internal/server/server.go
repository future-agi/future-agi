package server

import (
	"bytes"
	"context"
	"crypto/subtle"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/audit"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/cluster"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/edge"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/rotation"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

// Server is the Agentcc gateway HTTP server.
type Server struct {
	videoAudit           *audit.Logger
	videoAuditOnce       sync.Once
	cfg                  *config.Config
	adminMu              sync.RWMutex // snapshots the admin token pair across config reloads
	configPath           string
	httpServer           *http.Server
	registry             *providers.Registry
	engine               *pipeline.Engine
	handlers             *Handlers
	catalogue            *modeldb.Catalogue
	keyStore             *auth.KeyStore
	keyHandlers          *KeyHandlers
	metricsRegistry      *metrics.Registry
	logFlusherDroppedFn  func() int64
	otelDroppedFn        func() int64
	batchProcessor       *batch.Processor
	clusterMgr           *cluster.Manager
	TenantStore          *tenant.Store
	OrgProviderCache     *providers.OrgProviderCache
	asyncWorker          *async.Worker
	videoWorker          *lifecycle.Worker
	videoExporter        otel.SpanExporter
	videoInitErr         error
	shadowFlusher        *routing.ShadowFlusher
	scheduler            *scheduled.Scheduler
	closeMCP             func()
	onCloseStep          func(name string) // tests: called after each close step of Shutdown
	router               *Router
	adminRouter          *Router
	adminServer          *http.Server
	internalInspections  []RouteInspection
	ready                atomic.Bool
	stateStoreDurability atomic.Pointer[redisstate.DurabilityReport]

	// httpsServer serves the same handler over TLS when server.tls is on;
	// certs feeds it the certificate and reloads it when its files change.
	httpsServer    *http.Server
	certs          *certReloader
	stopCertReload context.CancelFunc
	// lifecycle orders Start's setup against a Shutdown that arrives while
	// it runs (a signal during startup); shuttingDown records that one did.
	lifecycle    sync.Mutex
	shuttingDown bool
	// listenAddrs is each open listener's address by name ("http",
	// "https"), set before ready.
	listenAddrs map[string]string
}

// ServedPriceTableName is the name the price table keys the models of the
// provider that served rc under; see Handlers.servedPriceTableName.
func (s *Server) ServedPriceTableName(rc *models.RequestContext) string {
	return s.handlers.servedPriceTableName(rc)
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
	if p, ok := rc.ServedBy.(providers.Provider); ok && p != nil {
		return providers.ReportedCostVendor(p, rc.Provider)
	}
	if s.handlers == nil {
		return ""
	}
	p, ok := s.handlers.servingProvider(rc)
	if !ok {
		return ""
	}
	return providers.ReportedCostVendor(p, rc.Provider)
}

// SetKeyRevocationPublisher attaches a pub/sub broadcaster for multi-replica
// key revocation. Call after New() and before Start().
func (s *Server) SetKeyRevocationPublisher(pub KeyRevocationPublisher) {
	if s.keyHandlers != nil {
		s.keyHandlers.SetRevocationPublisher(pub)
	}
}

// New creates a new gateway server.
func New(cfg *config.Config, configPath string, registry *providers.Registry, engine *pipeline.Engine, keyStore *auth.KeyStore, guardrailEngine *guardrails.Engine, policyStore *policy.Store, metricsRegistry *metrics.Registry, modelDBPtr *atomic.Pointer[modeldb.ModelDB], tenantStore *tenant.Store, onOrgConfigChange func(string), redisClients ...*redisstate.Client) *Server {
	return NewWithStartupContext(context.Background(), cfg, configPath, registry, engine, keyStore, guardrailEngine, policyStore, metricsRegistry, modelDBPtr, tenantStore, onOrgConfigChange, redisClients...)
}

// NewWithStartupContext lets shutdown interrupt an in-progress MCP handshake.
// Accepted sessions are owned by the server, not by the handshake context.
func NewWithStartupContext(startup context.Context, cfg *config.Config, configPath string, registry *providers.Registry, engine *pipeline.Engine, keyStore *auth.KeyStore, guardrailEngine *guardrails.Engine, policyStore *policy.Store, metricsRegistry *metrics.Registry, modelDBPtr *atomic.Pointer[modeldb.ModelDB], tenantStore *tenant.Store, onOrgConfigChange func(string), redisClients ...*redisstate.Client) *Server {
	var redisClient *redisstate.Client
	if len(redisClients) > 0 {
		redisClient = redisClients[0]
	}
	authEnabled := false
	if cfg != nil {
		authEnabled = cfg.Auth.Enabled
	}
	if cfg != nil && keyStore == nil {
		keyStore = auth.NewKeyStore(cfg.Auth)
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
	if cfg.OrgProviders.AllowPrivateURLs {
		slog.Warn("org provider base URLs may point at private/LAN addresses; do not enable this on a gateway shared by untrusted orgs",
			"env", config.EnvAllowPrivateProviderURLs)
	}

	s := &Server{
		cfg:              cfg,
		configPath:       configPath,
		registry:         registry,
		engine:           engine,
		keyStore:         keyStore,
		metricsRegistry:  metricsRegistry,
		TenantStore:      tenantStore,
		OrgProviderCache: orgProviderCache,
	}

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
	var modelFallbacks *routing.ModelFallbacks
	if len(cfg.Routing.ModelFallbacks) > 0 {
		modelFallbacks = routing.NewModelFallbacks(cfg.Routing.ModelFallbacks)
		slog.Info("model fallbacks configured",
			"models", len(cfg.Routing.ModelFallbacks),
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
		mirrorLookup := func(providerID string) (routing.MirrorProvider, bool) {
			return registry.GetProvider(providerID)
		}
		mirror = routing.NewMirror(cfg.Routing.Mirror, mirrorLookup)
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
	handlers.videoIPACL = cfg.IPACL
	handlers.trustedProxies = cfg.IPACL.TrustedProxies
	s.handlers = handlers

	// Set up Files API store.
	fileStore := files.NewStore()
	handlers.fileStore = fileStore

	// Set up Responses API store.
	responsesStore := responses.NewStore(responses.DefaultResponseTTL)
	handlers.responsesStore = responsesStore

	// Video routes stay unconfigured when disabled (pin N2).
	if cfg.Video.Enabled {
		s.videoInitErr = s.configureVideo(redisClient)
	}
	// Shared through Redis when there is one, so the pod that sees a run
	// finish can charge it whichever pod started it.
	if redisClient != nil {
		handlers.runCharges = &redisRunCharges{client: redisClient}
	} else {
		handlers.runCharges = newMemoryRunCharges()
	}

	// Set up async inference support.
	asyncStore := async.NewStore()
	handlers.asyncStore = asyncStore
	handlers.asyncKeyRequired = !authEnabled && cfg.LicenseAuth.Enabled
	handlers.resultIPACL = cfg.IPACL

	asyncInspection := s.registerInternalInspection("internal.async", "queued executor inspection is unsupported")
	asyncProviderFn := func(ctx context.Context, req *models.ChatCompletionRequest, metadata map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		rc := models.AcquireRequestContext()
		// Never restore HTTP inspection receipts or creator verdicts from job
		// metadata. Selected blocking policies refuse this unqualified executor.
		rc.Inspection = models.NewInspectionState(asyncInspection)
		rc.Model = req.Model
		rc.Request = req
		rc.IsStream = false
		for k, v := range metadata {
			rc.Metadata[k] = v
		}
		rc.CustomMetadataKeys = append(rc.CustomMetadataKeys[:0], async.CallerMetadataKeysFromContext(ctx)...)

		var provider providers.Provider
		if handlers.orgProvidersOnly(ctx, rc) {
			// The queuing key is limited to its org's own providers, so the job
			// is resolved by the same rules as the request that queued it. A
			// managed key's accepted lock may name a configured provider; the
			// credits plugin in engine.Process below checks its balance first.
			p, upstreamModel, err := handlers.queuedOrgProvider(ctx, rc, req.Model)
			if err != nil {
				rc.Release()
				return nil, nil, err
			}
			if upstreamModel != req.Model {
				queued := *req
				queued.Model = upstreamModel
				rc.Model, rc.Request = upstreamModel, &queued
			}
			provider = p
		} else {
			p, err := registry.Resolve(req.Model)
			if err != nil {
				rc.Release()
				return nil, nil, fmt.Errorf("no provider for model %q: %w", req.Model, err)
			}
			rc.Provider = p.ID()
			provider = p
		}

		providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
			noteRouteDrops(nil, callRC, provider, callRC.Request)
			resp, err := provider.ChatCompletion(callCtx, callRC.Request)
			if err != nil {
				return err
			}
			recordServedBy(callRC, provider)
			callRC.Response = resp
			callRC.ResolvedModel = resp.Model
			return nil
		}

		err := engine.Process(ctx, rc, providerCall)
		meta := make(map[string]string, len(rc.Metadata))
		for k, v := range rc.Metadata {
			meta[k] = v
		}
		resp := rc.Response
		rc.Release()
		return resp, meta, err
	}

	asyncWorker := async.NewWorker(asyncStore, asyncProviderFn, async.DefaultMaxWorkers)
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

	// Fastest-response (race) mode.
	if cfg.Routing.DefaultStrategy == "fastest" || cfg.Routing.Fastest.MaxConcurrent > 0 {
		handlers.raceExecutor = routing.NewRaceExecutor(
			cfg.Routing.Fastest.MaxConcurrent,
			cfg.Routing.Fastest.CancelDelay,
			cfg.Routing.Fastest.ExcludedProviders,
		)
		slog.Info("fastest-response (race) mode enabled",
			"max_concurrent", cfg.Routing.Fastest.MaxConcurrent,
		)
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
	router.configureInspection(engine, authKeyStore, cfg.IPACL, tenantStore)

	// Text support is declared at registration, not guessed from an endpoint
	// label later in the pipeline. Actual complete projections remain required.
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
	router.handleInspected("GET", "/v1/decisions/models", handlers.DecisionModels, RouteInspection{Auth: inspectionAuthMiddleware})
	router.HandleInspected("POST", "/v1/responses", handlers.CreateResponse, textInspection("responses.create"))
	router.Handle("GET", "/v1/responses/{id}", handlers.GetResponse)
	router.Handle("DELETE", "/v1/responses/{id}", handlers.DeleteResponse)
	// Files API.
	router.Handle("POST", "/v1/files", handlers.UploadFile)
	router.Handle("GET", "/v1/files", handlers.ListFiles)
	router.Handle("GET", "/v1/files/{file_id}", handlers.GetFile)
	router.Handle("DELETE", "/v1/files/{file_id}", handlers.DeleteFile)
	router.Handle("GET", "/v1/files/{file_id}/content", handlers.GetFileContent)

	// Native Anthropic Messages API.
	router.Handle("POST", "/v1/messages/count_tokens", handlers.AnthropicCountTokens) // count_tokens before /v1/messages
	router.HandleInspected("POST", "/v1/messages", handlers.AnthropicMessages, textInspection("messages.create"))

	router.handleInspected("POST", "/v1/count_tokens", handlers.CountTokens, RouteInspection{Auth: inspectionAuthMiddleware})
	modelCatalogInspection := RouteInspection{Auth: inspectionAuthCatalog, Contract: models.InspectionContract{
		Input: models.InspectionNotApplicable, Output: models.InspectionNotApplicable,
		Reason: "exact model catalog operation emits only configured model identifiers, owner, numeric limits/pricing and capability flags; it neither reads nor returns inference content",
	}}
	router.handleInspected("GET", "/v1/models", handlers.ListModels, modelCatalogInspection)
	router.handleInspected("GET", "/v1/models/{model...}", handlers.GetModel, modelCatalogInspection)

	// Assistants API.
	router.Handle("POST", "/v1/assistants", handlers.CreateAssistant)
	router.Handle("GET", "/v1/assistants", handlers.ListAssistants)
	router.Handle("GET", "/v1/assistants/{assistant_id}", handlers.GetAssistant)
	router.Handle("POST", "/v1/assistants/{assistant_id}", handlers.UpdateAssistant)
	router.Handle("DELETE", "/v1/assistants/{assistant_id}", handlers.DeleteAssistant)

	// Threads.
	router.Handle("POST", "/v1/threads", handlers.CreateThread)
	// NOTE: /v1/threads/runs must be before /v1/threads/{thread_id} to avoid "runs" matching as thread_id.
	router.Handle("POST", "/v1/threads/runs", handlers.CreateThreadAndRun)
	router.Handle("GET", "/v1/threads/{thread_id}", handlers.GetThread)
	router.Handle("POST", "/v1/threads/{thread_id}", handlers.UpdateThread)
	router.Handle("DELETE", "/v1/threads/{thread_id}", handlers.DeleteThread)

	// Messages.
	router.Handle("POST", "/v1/threads/{thread_id}/messages", handlers.CreateMessage)
	router.Handle("GET", "/v1/threads/{thread_id}/messages", handlers.ListMessages)
	router.Handle("GET", "/v1/threads/{thread_id}/messages/{message_id}", handlers.GetMessage)
	router.Handle("POST", "/v1/threads/{thread_id}/messages/{message_id}", handlers.UpdateMessage)
	router.Handle("DELETE", "/v1/threads/{thread_id}/messages/{message_id}", handlers.DeleteMessage)

	// Runs.
	router.Handle("POST", "/v1/threads/{thread_id}/runs", handlers.CreateRun)
	router.Handle("GET", "/v1/threads/{thread_id}/runs", handlers.ListRuns)
	// NOTE: cancel and submit_tool_outputs must be before /v1/threads/{thread_id}/runs/{run_id}.
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}/cancel", handlers.CancelRun)
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}/submit_tool_outputs", handlers.SubmitToolOutputs)
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}", handlers.GetRun)
	router.Handle("POST", "/v1/threads/{thread_id}/runs/{run_id}", handlers.UpdateRun)

	// Run Steps.
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}/steps", handlers.ListRunSteps)
	router.Handle("GET", "/v1/threads/{thread_id}/runs/{run_id}/steps/{step_id}", handlers.GetRunStep)

	// Vector Stores API.
	router.Handle("POST", "/v1/vector_stores", handlers.CreateVectorStore)
	router.Handle("GET", "/v1/vector_stores", handlers.ListVectorStores)
	// NOTE: Specific sub-resource routes before generic {vector_store_id} routes.
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/search", handlers.SearchVectorStore)
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/files", handlers.CreateVectorStoreFile)
	router.Handle("GET", "/v1/vector_stores/{vector_store_id}/files", handlers.ListVectorStoreFiles)
	router.Handle("DELETE", "/v1/vector_stores/{vector_store_id}/files/{file_id}", handlers.DeleteVectorStoreFile)
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}/file_batches", handlers.CreateVectorStoreFileBatch)
	router.Handle("GET", "/v1/vector_stores/{vector_store_id}", handlers.GetVectorStore)
	router.Handle("POST", "/v1/vector_stores/{vector_store_id}", handlers.UpdateVectorStore)
	router.Handle("DELETE", "/v1/vector_stores/{vector_store_id}", handlers.DeleteVectorStore)

	// Native Google GenAI API.
	genaiInspection := RouteInspection{Auth: inspectionAuthGenAI, Discriminator: "genai-action", Variants: []models.InspectionContract{
		textInspection("generateContent"), textInspection("streamGenerateContent"),
		{Operation: "countTokens", Reason: "native count input and response shape are not completely inspected"},
		{Operation: "embedContent", Reason: "native embedding input and response shape are not completely inspected"},
	}}
	router.handleInspected("POST", "/v1beta/models/{model_action}", handlers.GenAIHandler, genaiInspection)
	router.handleInspected("POST", "/v1beta/models/{provider}/{model_action}", handlers.GenAIHandler, genaiInspection)

	// Search API.
	router.Handle("POST", "/v1/search", handlers.Search)

	// OCR API.
	router.Handle("POST", "/v1/ocr", handlers.OCR)

	// Realtime WebSocket API.
	realtimeTracker := realtime.NewSessionTracker(5)
	realtimeHandler := NewRealtimeHandler(realtimeTracker, registry, authKeyStore, realtimeHandlerConfig{
		MaxSessionDuration: 3600 * time.Second,
		PingInterval:       30 * time.Second,
		PongTimeout:        10 * time.Second,
		ReadBufferSize:     32768,
		WriteBufferSize:    32768,
		MaxMessageSize:     16 * 1024 * 1024,
		AllowedOrigins:     cfg.CORS.AllowedOrigins,
	})
	router.handleInspected("GET", "/v1/realtime", realtimeHandler.HandleRealtime, RouteInspection{Auth: inspectionAuthRealtime})

	// GET routes that hold their connection for a whole session. They bypass
	// the in-flight request gate (see middleware.InFlightLimit).
	sessionStreams := sessionStreamRoutes{}

	// Speech vendors' own streaming APIs (Deepgram, Cartesia), each under the vendor's name.
	for _, ep := range speech.Endpoints() {
		path := "/" + ep.Vendor + ep.Path
		router.handleInspected("GET", path, handlers.SpeechRelay(ep.Vendor, ep.Path), RouteInspection{Auth: inspectionAuthSpeech})
		sessionStreams.add(path)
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
	router.handleInspected("POST", "/v1/scheduled", handlers.SubmitScheduled, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("GET", "/v1/scheduled", handlers.ListScheduledJobs, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("GET", "/v1/scheduled/{job_id}", handlers.GetScheduledJob, RouteInspection{Auth: inspectionAuthMiddleware})
	router.handleInspected("DELETE", "/v1/scheduled/{job_id}", handlers.CancelScheduledJob, RouteInspection{Auth: inspectionAuthMiddleware})

	// Async inference endpoints.
	router.handleInspected("GET", "/v1/async/{job_id}", handlers.GetAsyncJob, RouteInspection{Auth: inspectionAuthStored})
	router.handleInspected("DELETE", "/v1/async/{job_id}", handlers.DeleteAsyncJob, RouteInspection{Auth: inspectionAuthStored})

	// Health endpoints.
	router.Handle("GET", "/healthz", s.healthHandler)
	router.Handle("GET", "/readyz", s.readyHandler)
	router.Handle("GET", "/livez", s.healthHandler)

	adminAddr := strings.TrimSpace(cfg.Admin.ListenAddr)
	adminRouter := router
	if adminAddr != "" {
		adminRouter = NewRouter()
	}

	// Admin endpoints (core).
	adminRouter.Handle("POST", "/-/reload", s.reloadHandler)
	adminRouter.Handle("GET", "/-/config", s.configHandler)
	adminRouter.Handle("GET", "/-/model-catalogue/source", s.catalogueSourceHandler)
	adminRouter.Handle("GET", "/-/health/providers", s.providerHealthHandler)
	adminRouter.Handle("GET", "/-/health/providers/{org_id}", s.orgProviderHealthHandler)

	// Prometheus metrics endpoint.
	if metricsRegistry != nil {
		adminRouter.Handle("GET", "/-/metrics", s.metricsHandler)
	}
	router.Handle("GET", "/-/telemetry-drops", s.telemetryDropsHandler)

	// Batch API endpoints.
	batchInspection := s.registerInternalInspection("internal.batch", "batch executor has no authenticated inspection context")
	batchHandler := func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		rc := models.AcquireRequestContext()
		rc.Inspection = models.NewInspectionState(batchInspection)
		// One request id per (batch, item), the same on every replica: the item's
		// request log is stored once per request id downstream, so a record of the
		// same item is never stored or metered twice.
		rc.RequestID = batch.ItemRequestID(ctx)
		rc.Model = req.Model
		rc.Request = req
		rc.IsStream = false // batch requests are non-streaming

		provider, err := registry.Resolve(req.Model)
		if err != nil {
			rc.Release()
			return nil, nil, fmt.Errorf("no provider for model %q: %w", req.Model, err)
		}
		rc.Provider = provider.ID()

		providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
			noteRouteDrops(nil, callRC, provider, callRC.Request)
			resp, err := provider.ChatCompletion(callCtx, callRC.Request)
			if err != nil {
				return err
			}
			recordServedBy(callRC, provider)
			callRC.Response = resp
			callRC.ResolvedModel = resp.Model
			return nil
		}

		err = engine.Process(ctx, rc, providerCall)
		meta := make(map[string]string, len(rc.Metadata))
		for k, v := range rc.Metadata {
			meta[k] = v
		}
		resp := rc.Response
		rc.Release()
		return resp, meta, err
	}
	if redisClient != nil {
		// Batches live in Redis, so a request that reaches another replica still finds them.
		batchPrefix := cfg.Redis.Prefix
		if batchPrefix == "" {
			batchPrefix = "agentcc:"
		}
		s.batchProcessor = batch.NewSharedProcessor(batchHandler, batch.NewRedisStore(redisClient, batchPrefix+"batch:v1:"))
	} else {
		s.batchProcessor = batch.NewProcessor(batchHandler)
		slog.Info("batches are kept in this replica's memory; enable redis so every replica can read and cancel them")
	}
	adminRouter.Handle("POST", "/-/batches", s.submitBatchHandler)
	adminRouter.Handle("GET", "/-/batches/{batch_id}", s.getBatchHandler)
	adminRouter.Handle("POST", "/-/batches/{batch_id}/cancel", s.cancelBatchHandler)

	// Warn at startup if admin token is not configured.
	if cfg.Admin.Token == "" {
		slog.Warn("AGENTCC_ADMIN_TOKEN is not set — all admin endpoints (/-/keys, /-/orgs, /-/config, /-/metrics, /-/batches) will return 401. Set admin.token in config.yaml or AGENTCC_ADMIN_TOKEN env var.")
	}

	// Admin key management endpoints.
	if keyStore != nil {
		s.keyHandlers = NewKeyHandlers(keyStore, s.matchAdminBearer)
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
		orgHandlers := NewOrgConfigHandlers(tenantStore, s.matchAdminBearer, orgProviderCache)
		if onOrgConfigChange != nil {
			orgHandlers.SetOnConfigChange(onOrgConfigChange)
		}
		adminRouter.Handle("PUT", "/-/orgs/{org_id}/config", orgHandlers.SetOrgConfig)
		adminRouter.Handle("GET", "/-/orgs/{org_id}/config", orgHandlers.GetOrgConfig)
		adminRouter.Handle("DELETE", "/-/orgs/{org_id}/config", orgHandlers.DeleteOrgConfig)
		adminRouter.Handle("GET", "/-/orgs/configs", orgHandlers.ListOrgConfigs)
		adminRouter.Handle("POST", "/-/orgs/configs/bulk", orgHandlers.BulkLoadOrgConfigs)
	}

	// Key rotation admin endpoints.
	{
		drainPeriod := 30 * time.Second                 // default
		rotMgr := rotation.NewManager(drainPeriod, nil) // onRotate callback not wired for now

		// Register each provider that has rotation enabled.
		for name, pCfg := range cfg.Providers {
			if pCfg.Rotation.Enabled {
				if d := pCfg.Rotation.DrainPeriod; d > 0 {
					drainPeriod = d
				}
				rotMgr.RegisterProvider(name, pCfg.APIKey)
			}
		}

		rotHandlers := NewRotationHandlers(rotMgr, s.matchAdminBearer)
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
	// Cluster admin endpoint.
	if cfg.Cluster.Enabled {
		clusterMgr := cluster.NewManager(cfg.Cluster, cfg.ServingAddr(), "0.1.0")
		s.clusterMgr = clusterMgr
		clusterHandlers := NewClusterHandlers(clusterMgr, s.matchAdminBearer)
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

	// The credentials sent to A2A agents and upstream MCP servers are removed
	// from every error text the gateway records, as the provider credentials
	// are at startup.
	models.AddConfigSecrets(cfg.AgentCredentials()...)

	// MCP gateway.
	if cfg.MCP.Enabled {
		endpoint := cfg.MCP.Endpoint
		if endpoint == "" {
			endpoint = "/mcp"
		}
		mcpServer := mcp.NewServer(mcp.ServerConfig{
			MaxAgentDepth:   cfg.MCP.MaxAgentDepth,
			ToolCallTimeout: cfg.MCP.ToolCallTimeout,
			SessionTTL:      cfg.MCP.SessionTTL,
			Separator:       cfg.MCP.Separator,
		})

		s.closeMCP = sync.OnceFunc(mcpServer.Close)

		// Attach per-key tool filtering if auth is configured.
		if authEnabled && authKeyStore != nil {
			mcpServer.SetKeyAuth(&mcpKeyAuth{keyStore: authKeyStore})
			slog.Info("mcp per-key tool filtering enabled")
		}

		// Attach MCP tool call guardrail if configured.
		if cfg.MCP.Guardrails.Enabled {
			guardCfg := map[string]interface{}{
				"blocked_tools":    cfg.MCP.Guardrails.BlockedTools,
				"allowed_servers":  cfg.MCP.Guardrails.AllowedServers,
				"validate_inputs":  cfg.MCP.Guardrails.ValidateInputs,
				"validate_outputs": cfg.MCP.Guardrails.ValidateOutputs,
				"custom_patterns":  cfg.MCP.Guardrails.CustomPatterns,
				"tool_rate_limits": cfg.MCP.Guardrails.ToolRateLimits,
			}
			mcpServer.SetGuard(mcpsec.NewToolGuard(guardCfg))
			slog.Info("mcp guardrails enabled",
				"blocked_tools", len(cfg.MCP.Guardrails.BlockedTools),
				"allowed_servers", len(cfg.MCP.Guardrails.AllowedServers),
				"custom_patterns", len(cfg.MCP.Guardrails.CustomPatterns),
				"tool_rate_limits", len(cfg.MCP.Guardrails.ToolRateLimits),
			)
		}

		// Set tool version/deprecation info from config.
		if len(cfg.MCP.ToolVersions) > 0 {
			versions := make(map[string]mcp.ToolVersionInfo, len(cfg.MCP.ToolVersions))
			for name, vc := range cfg.MCP.ToolVersions {
				versions[name] = mcp.ToolVersionInfo{
					Version:            vc.Version,
					Deprecated:         vc.Deprecated,
					DeprecationMessage: vc.DeprecationMessage,
					ReplacedBy:         vc.ReplacedBy,
				}
			}
			mcpServer.Registry().SetToolVersions(versions)
			slog.Info("mcp tool versions configured", "count", len(versions))
		}

		// Connect to upstream MCP servers.
		for id, serverCfg := range cfg.MCP.Servers {
			client := mcp.NewClient(mcp.ClientConfig{
				ServerID:      id,
				URL:           serverCfg.URL,
				Command:       serverCfg.Command,
				Args:          serverCfg.Args,
				TransportType: serverCfg.Transport,
				Auth: mcp.AuthConfig{
					Type:   serverCfg.Auth.Type,
					Token:  serverCfg.Auth.Token,
					Header: serverCfg.Auth.Header,
					Key:    serverCfg.Auth.Key,
				},
				ToolsCacheTTL: serverCfg.ToolsCacheTTL,
			})
			if startup.Err() != nil {
				break
			}
			ctx, cancel := context.WithTimeout(startup, 30*time.Second)
			if err := client.Connect(ctx); err != nil {
				slog.Error("failed to connect to MCP server", "server", id, "error", models.RedactSecrets(err.Error()))
				cancel()
				continue
			}
			cancel()
			mcpServer.RegisterClient(client)
		}

		router.handleInspected("POST", endpoint, mcpServer.HandlePost, RouteInspection{Auth: inspectionAuthMCP})
		router.handleInspected("GET", endpoint, mcpServer.HandleSSE, RouteInspection{Auth: inspectionAuthMiddleware})
		sessionStreams.add(endpoint)

		// Admin endpoints for MCP.
		adminRouter.Handle("GET", "/-/mcp/status", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			status := map[string]interface{}{
				"enabled":   true,
				"sessions":  mcpServer.SessionCount(),
				"tools":     mcpServer.Registry().ToolCount(),
				"resources": mcpServer.Registry().ResourceCount(),
				"prompts":   mcpServer.Registry().PromptCount(),
				"servers":   mcpServer.ClientStatuses(),
			}
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(status)
		})
		adminRouter.Handle("GET", "/-/mcp/tools", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			tools := mcpServer.Registry().ListToolsJSON()
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(tools)
		})

		// Tool execution playground endpoint.
		adminRouter.Handle("POST", "/-/mcp/test", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			var req struct {
				Name      string                 `json:"name"`
				Arguments map[string]interface{} `json:"arguments"`
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(map[string]string{"error": "invalid request body"})
				return
			}
			if req.Name == "" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(map[string]string{"error": "tool name is required"})
				return
			}
			result := mcpServer.TestTool(r.Context(), req.Name, req.Arguments)
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(result)
		})

		// Admin endpoints for MCP resources and prompts.
		adminRouter.Handle("GET", "/-/mcp/resources", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			resources := mcpServer.Registry().ListResources()
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(resources)
		})
		adminRouter.Handle("GET", "/-/mcp/prompts", func(w http.ResponseWriter, r *http.Request) {
			if !s.checkAdminAuth(w, r) {
				return
			}
			prompts := mcpServer.Registry().ListPrompts()
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(prompts)
		})

		slog.Info("mcp gateway enabled",
			"endpoint", endpoint,
			"servers", len(cfg.MCP.Servers),
			"max_depth", cfg.MCP.MaxAgentDepth,
		)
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
		s.registerInternalInspection("internal.a2a.chat", "delegates to authenticated chat HTTP dispatch; outer A2A selected blocking operations are unsupported")
		a2aExecutor := func(ctx context.Context, caller a2a.Caller, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			body, err := json.Marshal(req)
			if err != nil {
				return nil, err
			}

			httpReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body)).WithContext(ctx)
			httpReq.Header.Set("Content-Type", "application/json")
			if caller.Authorization != "" {
				httpReq.Header.Set("Authorization", caller.Authorization)
			}
			// The chat handler records client_ip from the peer and the
			// trusted X-Forwarded-For hops; give it the A2A caller's, not
			// httptest's placeholder address.
			httpReq.RemoteAddr = caller.RemoteAddr
			for _, v := range caller.ForwardedFor {
				httpReq.Header.Add("X-Forwarded-For", v)
			}

			rec := httptest.NewRecorder()
			// The executor is an internal HTTP caller, not an exemption from
			// registration admission, current-key binding or release decisions.
			router.ServeHTTP(rec, httpReq)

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
			if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
				return nil, err
			}
			return &resp, nil
		}

		a2aServer := a2a.NewServer(a2a.CardConfig{
			Name:        cfg.A2A.Card.Name,
			Description: cfg.A2A.Card.Description,
			Version:     cfg.A2A.Card.Version,
		}, a2aRegistry, a2a.WithPipeline(engine, registry), a2a.WithChatCompletionExecutor(a2aExecutor))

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
		router.handleInspected("GET", "/v1/.well-known/agent.json", a2aServer.HandleAgentCard, RouteInspection{Auth: inspectionAuthMiddleware})
		// All JSON-RPC methods remain opaque at dispatch. Do not parse/buffer a
		// body merely to exempt a method: historical task artifacts are content.
		a2aInspection := RouteInspection{Auth: inspectionAuthMiddleware, Discriminator: "opaque-a2a-method", Contract: models.InspectionContract{Reason: "A2A request and historical artifacts lack complete inspection"}}
		for _, method := range []string{a2a.MethodMessageSend, a2a.MethodTasksSend, a2a.MethodMessageStream, a2a.MethodTasksGet, a2a.MethodTasksCancel} {
			a2aInspection.Variants = append(a2aInspection.Variants, models.InspectionContract{Operation: method, Reason: a2aInspection.Contract.Reason})
		}
		router.handleInspected("POST", "/a2a", a2aServer.HandleMessage, a2aInspection)
		router.handleInspected("POST", "/v1/a2a", a2aServer.HandleMessage, a2aInspection)
		router.handleInspected("GET", "/v1/agents", a2aServer.ListAgents, RouteInspection{Auth: inspectionAuthMiddleware})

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
		slog.Info("scheduled completions enabled", "workers", cfg.Routing.Scheduled.WorkerCount)
	}

	// Apply middleware: outermost wraps first.
	var handler http.Handler = router
	handler = middleware.Timeout(cfg.Server.MaxRequestTimeout)(handler)
	handler = requireKeyForServedPaths(router, middleware.KeyAuth(authKeyStore, authEnabled), handler)
	handler = middleware.InFlightLimit(cfg.Server.MaxInFlight, sessionStreams.match)(handler)
	handler = middleware.LicenseAuth(cfg.LicenseAuth, redisstate.NewLicenseStore(redisClient), authEnabled)(handler)
	handler = middleware.RequestID(handler)
	if cfg.CORS.Enabled {
		handler = middleware.CORS(cfg.CORS)(handler)
	}
	handler = middleware.Recovery(handler)
	// Outermost, so every response carries them, including the ones the
	// middleware above writes itself.
	handler = middleware.SecurityHeaders(cfg.Server.SecurityHeaders)(handler)

	s.httpServer = &http.Server{
		Addr:              cfg.Addr(),
		Handler:           handler,
		ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
		ReadTimeout:       cfg.Server.ReadTimeout,
		WriteTimeout:      cfg.Server.WriteTimeout,
		IdleTimeout:       cfg.Server.IdleTimeout,
		// 0 leaves net/http's default (1MB).
		MaxHeaderBytes: cfg.Server.MaxHeaderBytes,
	}
	if cfg.Server.TLS.Enabled {
		s.certs = newCertReloader(cfg.Server.TLS.CertFile, cfg.Server.TLS.KeyFile, cfg.Server.TLS.ReloadInterval)
		minVersion, _ := config.ParseTLSMinVersion(cfg.Server.TLS.MinVersion) // Validate refused anything else
		s.httpsServer = &http.Server{
			Addr:              cfg.TLSAddr(),
			Handler:           handler,
			ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
			ReadTimeout:       cfg.Server.ReadTimeout,
			WriteTimeout:      cfg.Server.WriteTimeout,
			IdleTimeout:       cfg.Server.IdleTimeout,
			MaxHeaderBytes:    cfg.Server.MaxHeaderBytes,
			TLSConfig:         serverTLSConfig(minVersion, s.certs.GetCertificate),
		}
	}
	if adminAddr != "" {
		var adminHandler http.Handler = adminRouter
		adminHandler = middleware.Timeout(cfg.Server.MaxRequestTimeout)(adminHandler)
		adminHandler = middleware.RequestID(adminHandler)
		adminHandler = middleware.Recovery(adminHandler)
		adminHandler = middleware.SecurityHeaders(cfg.Server.SecurityHeaders)(adminHandler)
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

// tls12CipherSuites are the TLS 1.2 suites the gateway offers: ECDHE key
// exchange with an AEAD cipher only. TLS 1.3 suites are Go's own and not
// configurable.
var tls12CipherSuites = []uint16{
	tls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
	tls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
}

func serverTLSConfig(minVersion uint16, getCertificate func(*tls.ClientHelloInfo) (*tls.Certificate, error)) *tls.Config {
	return &tls.Config{
		MinVersion:     minVersion,
		CipherSuites:   tls12CipherSuites,
		GetCertificate: getCertificate,
	}
}

// gatewayListener is one open listener and how to serve it.
type gatewayListener struct {
	name  string
	ln    net.Listener
	serve func(net.Listener) error
}

// listen loads the TLS certificate and opens every enabled listener, so a
// bad certificate or a taken port fails startup before anything is served.
func (s *Server) listen() ([]gatewayListener, error) {
	if s.certs != nil {
		if err := s.certs.Load(); err != nil {
			return nil, err
		}
	}
	var lns []gatewayListener
	closeAll := func() {
		for _, l := range lns {
			l.ln.Close()
		}
	}
	if s.cfg.Server.HTTPOn() {
		ln, err := net.Listen("tcp", s.httpServer.Addr)
		if err != nil {
			return nil, fmt.Errorf("server: listening on %s: %w", s.httpServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"http", ln, s.httpServer.Serve})
	}
	if s.httpsServer != nil {
		ln, err := net.Listen("tcp", s.httpsServer.Addr)
		if err != nil {
			closeAll()
			return nil, fmt.Errorf("server.tls: listening on %s: %w", s.httpsServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"https", ln, func(ln net.Listener) error {
			return s.httpsServer.ServeTLS(ln, "", "")
		}})
	}
	if s.adminServer != nil {
		ln, err := net.Listen("tcp", s.adminServer.Addr)
		if err != nil {
			closeAll()
			return nil, fmt.Errorf("admin: listening on %s: %w", s.adminServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"admin", ln, s.adminServer.Serve})
	}
	if len(lns) == 0 {
		return nil, fmt.Errorf("server: no listener is on")
	}
	return lns, nil
}

// Start begins listening for HTTP requests. Blocks until the server stops.
func (s *Server) Start() (err error) {
	// New may already have connected MCP children. On a failed Start the
	// caller can exit immediately, without ever entering Shutdown.
	defer func() {
		if err != nil && s.closeMCP != nil {
			s.closeMCP()
		}
	}()
	if s.videoInitErr != nil {
		return fmt.Errorf("video initialization failed: %w", s.videoInitErr)
	}
	lns, err := s.listen()
	if err != nil {
		return err
	}
	s.lifecycle.Lock()
	if s.shuttingDown {
		s.lifecycle.Unlock()
		for _, l := range lns {
			l.ln.Close()
		}
		return nil
	}
	s.listenAddrs = make(map[string]string, len(lns))
	for _, l := range lns {
		s.listenAddrs[l.name] = l.ln.Addr().String()
	}
	if s.videoWorker != nil {
		s.videoWorker.Start()
	}
	if s.certs != nil {
		ctx, cancel := context.WithCancel(context.Background())
		s.stopCertReload = cancel
		go s.certs.Run(ctx)
	}
	s.ready.Store(true)
	s.lifecycle.Unlock()

	// Start cluster heartbeat if enabled.
	if s.clusterMgr != nil {
		s.clusterMgr.Start()
	}

	attrs := []any{
		"providers", s.registry.ProviderCount(),
		"plugins", s.engine.PluginCount(),
	}
	for _, l := range lns {
		attrs = append(attrs, l.name+"_addr", s.listenAddrs[l.name])
	}
	slog.Info("agentcc gateway starting", attrs...)

	// Each server returns ErrServerClosed once Shutdown begins; Start returns
	// then, as it always has, or on the first listener that fails.
	errs := make(chan error, len(lns))
	for _, l := range lns {
		go func() { errs <- l.serve(l.ln) }()
	}
	if err := <-errs; err != nil && err != http.ErrServerClosed {
		return fmt.Errorf("server error: %w", err)
	}
	return nil
}

// Shutdown gracefully stops the server.
func (s *Server) Shutdown(ctx context.Context) error {
	slog.Info("shutting down gateway...")
	s.ready.Store(false)
	// Let active requests drain, but also reap children on an early return.
	if s.closeMCP != nil {
		defer s.closeMCP()
	}

	// Drain and deregister cluster node.
	if s.clusterMgr != nil {
		s.clusterMgr.Drain()
		s.clusterMgr.Stop()
	}

	// Stop starting batch items now. Let in-flight items write to Redis while
	// the listeners and other workers stop, but not past the shutdown deadline.
	if s.batchProcessor != nil && s.batchProcessor.Shared() {
		s.batchProcessor.Stop()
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
	drainScheduled := func() error {
		if s.scheduler == nil {
			return nil
		}
		return s.scheduler.Drain(ctx)
	}

	// Stop video calls and release leases before closing shared Redis.
	if s.videoWorker != nil {
		if err := s.videoWorker.Stop(ctx); err != nil {
			return errors.Join(err, drainBatches(), drainScheduled())
		}
	}
	// Stop async workers.
	if s.asyncWorker != nil {
		s.asyncWorker.Stop()
	}

	s.lifecycle.Lock()
	s.shuttingDown = true
	stopCertReload := s.stopCertReload
	s.lifecycle.Unlock()
	if stopCertReload != nil {
		stopCertReload()
	}
	err := s.shutdownListeners(ctx)
	// Send the shadow results captured so far with what is left of ctx; if
	// the requests used it all, this logs how many were not sent.
	if s.shadowFlusher != nil {
		s.shadowFlusher.Close(ctx)
	}
	// A listener or batch drain that ran out of time is reported, but never
	// skips the closes below: they release what the process still holds.
	shutdownErr := errors.Join(err, drainBatches(), drainScheduled())
	if shutdownErr != nil {
		slog.Warn("shutdown: listeners or the batch drain did not finish in time; closing the remaining resources")
	}

	for _, step := range s.closeSteps() {
		step.run()
		if s.onCloseStep != nil {
			s.onCloseStep(step.name)
		}
	}

	if shutdownErr != nil {
		return fmt.Errorf("shutdown error: %w", shutdownErr)
	}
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

// servingInfo describes the listeners for /-/config: port and scheme are the
// active listener's (the HTTP one while it is on, as before), with both
// listeners' own settings beside them.
func servingInfo(cfg *config.Config) map[string]interface{} {
	info := map[string]interface{}{
		"port":         cfg.Server.Port,
		"scheme":       "http",
		"host":         cfg.Server.Host,
		"http_enabled": cfg.Server.HTTPOn(),
		"http_port":    cfg.Server.Port,
		"tls_enabled":  cfg.Server.TLS.Enabled,
	}
	if cfg.Server.TLS.Enabled {
		info["tls_port"] = cfg.Server.TLS.Port
		if !cfg.Server.HTTPOn() {
			info["port"] = cfg.Server.TLS.Port
			info["scheme"] = "https"
		}
	}
	if addr := strings.TrimSpace(cfg.Admin.ListenAddr); addr != "" {
		info["admin_listen_addr"] = addr
	}
	return info
}

// shutdownListeners shuts down all active listeners at once, within ctx.
func (s *Server) shutdownListeners(ctx context.Context) error {
	servers := []*http.Server{s.httpServer}
	if s.httpsServer != nil {
		servers = append(servers, s.httpsServer)
	}
	if s.adminServer != nil {
		servers = append(servers, s.adminServer)
	}
	errs := make(chan error, len(servers))
	for _, srv := range servers {
		go func() { errs <- srv.Shutdown(ctx) }()
	}
	var first error
	for range servers {
		if err := <-errs; err != nil && first == nil {
			first = err
		}
	}
	return first
}

// Health/ready handlers.

func (s *Server) healthHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write([]byte(`{"status":"ok"}`))
}

// SetStateStoreDurability records the startup Redis durability probe result so
// GET /readyz can include it without querying Redis on each readiness poll.
func (s *Server) SetStateStoreDurability(report *redisstate.DurabilityReport) {
	if report == nil {
		s.stateStoreDurability.Store(nil)
		return
	}
	cp := *report
	cp.Stores = append([]string(nil), report.Stores...)
	s.stateStoreDurability.Store(&cp)
}

func (s *Server) readyHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	status := "not_ready"
	code := http.StatusServiceUnavailable
	if s.ready.Load() {
		status = "ready"
		code = http.StatusOK
	}
	report := s.stateStoreDurability.Load()
	w.WriteHeader(code)
	if report == nil {
		if code == http.StatusOK {
			w.Write([]byte(`{"status":"ready"}`))
		} else {
			w.Write([]byte(`{"status":"not_ready"}`))
		}
		return
	}
	_ = json.NewEncoder(w).Encode(struct {
		Status     string                       `json:"status"`
		StateStore *redisstate.DurabilityReport `json:"state_store"`
	}{
		Status:     status,
		StateStore: report,
	})
}

func (s *Server) reloadHandler(w http.ResponseWriter, r *http.Request) {
	s.reloadConfig(w, r, config.Load)
}

func (s *Server) reloadConfig(w http.ResponseWriter, r *http.Request, load func(string) (*config.Config, error)) {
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
	newCfg, err := load(s.configPath)
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "validation_failed",
			"errors": []string{err.Error()},
		})
		return
	}

	// Key and organization sync both keep the effective token from startup.
	if subtle.ConstantTimeCompare([]byte(base.ControlPlane.AdminToken), []byte(newCfg.ControlPlane.AdminToken)) != 1 {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "validation_failed",
			"errors": []string{"changing the control-plane token requires a gateway restart"},
		})
		return
	}

	if err := s.applyReload(base, newCfg); err != nil {
		status := http.StatusBadRequest
		if errors.Is(err, errStaleReload) {
			status = http.StatusConflict
		}
		w.WriteHeader(status)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": "reload_failed",
			"errors": []string{err.Error()},
		})
		return
	}

	slog.Info("config reloaded successfully", "config_path", s.configPath)

	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"status": "reloaded",
		"changes": map[string]interface{}{
			"routing_strategy":   newCfg.Routing.DefaultStrategy,
			"conditional_routes": len(newCfg.Routing.ConditionalRoutes),
			"model_fallbacks":    len(newCfg.Routing.ModelFallbacks),
			"targets":            len(newCfg.Routing.Targets),
		},
	})
}

// currentConfig returns the active config pointer under adminMu. Handlers read
// the config only through it, so a reload cannot race with them.
func (s *Server) currentConfig() *config.Config {
	s.adminMu.RLock()
	defer s.adminMu.RUnlock()
	return s.cfg
}

var errStaleReload = errors.New("configuration changed during reload; retry")

func (s *Server) applyReload(base, next *config.Config) error {
	s.adminMu.Lock()
	defer s.adminMu.Unlock()
	// Each successful reload publishes a fresh pointer. Only apply a file
	// snapshot if the configuration from before the read is still current.
	if s.cfg != base {
		return errStaleReload
	}
	if err := s.handlers.ReloadRouting(next, s.registry); err != nil {
		return err
	}
	s.cfg = next
	return nil
}

func (s *Server) configHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}

	cfg := s.currentConfig()
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"server":          servingInfo(cfg),
		"providers_count": s.registry.ProviderCount(),
		"models_count":    len(cfg.ModelMap),
		"plugins_count":   s.engine.PluginCount(),
	})
}

// SetCatalogue gives the server the catalogue that config reloads rebuild
// from and the source endpoint reports on. Call it before serving.
func (s *Server) SetCatalogue(c *modeldb.Catalogue) {
	s.catalogue = c
	s.handlers.catalogue = c
}

// catalogueSourceHandler reports which pricing catalogue is loaded.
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

// The control plane sets batchOwnerHeader to the organization it acts for.
// Direct admin clients can omit it on submit, read and cancel.
const batchOwnerHeader = "X-Agentcc-Batch-Owner"

// Called only after checkAdminAuth. These routes authenticate the gateway admin
// bearer, not a tenant API key. Scope the fallback to that exact credential
// without storing the bearer. NUL cannot appear in an HTTP header value, so an
// explicit owner cannot alias this namespace (or change existing keyed IDs).
func batchOwner(r *http.Request) string {
	if owner := r.Header.Get(batchOwnerHeader); owner != "" {
		return owner
	}
	return "\x00admin:" + auth.HashKey(r.Header.Get("Authorization"))
}

// batchIdempotencyKeyHeader optionally names a submit. A resubmit with the same
// key and owner returns the batch submitted first (same batch_id) and runs
// nothing new, on any replica, for 24 hours or while the batch is stored (with
// Redis; without it, while the replica holding the batch keeps it). The same
// key with other requests answers 422. Send it so that a submit whose
// answer was lost (a timeout, or 202 "outcome_unknown") can be resubmitted
// without the work running, or being charged, twice.
const batchIdempotencyKeyHeader = "Idempotency-Key"

// validIdempotencyKey accepts a key of printable ASCII, at most
// batch.IdempotencyKeyMaxLen bytes long.
func validIdempotencyKey(key string) bool {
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

// writeBatchStoreUnavailable answers 503 when the shared batch store cannot be
// read or written. For a read or a cancel it must not look like "not found": the
// batch may exist. For a submit it is used only when the batch is known never to
// run: it was never confirmed (so it can never be claimed), or its discard was
// applied while it was still unaccepted. With an Idempotency-Key the first case
// is not enough (the key's id may name an earlier, accepted batch): a keyed
// submit gets this answer only when the discard was applied, or when its
// requests could not be encoded (nothing was written or read). The caller may then submit again without any
// item being sent twice; every other submit failure answers outcome_unknown
// with the batch id. The error text is logged but not returned, as it can name
// store internals.
func writeBatchStoreUnavailable(w http.ResponseWriter, err error) {
	slog.Warn("batch store unavailable", "error", err)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusServiceUnavailable)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"error": "batch store unavailable, try again",
	})
}

func (s *Server) submitBatchHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	// Batch results belong to the administrator, not an API-key organization.
	if err := s.handlers.resultNetworkAdmission(r, nil); err != nil {
		models.WriteError(w, err)
		return
	}
	idempotencyKey := r.Header.Get(batchIdempotencyKeyHeader)
	if !validIdempotencyKey(idempotencyKey) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": fmt.Sprintf("%s must be printable ASCII of at most %d characters",
				batchIdempotencyKeyHeader, batch.IdempotencyKeyMaxLen),
		})
		return
	}
	// Limit batch request body to 10MB to prevent OOM.
	const maxBatchBodySize = 10 << 20
	limited := io.LimitReader(r.Body, maxBatchBodySize+1)

	var body struct {
		Requests       []*models.ChatCompletionRequest `json:"requests"`
		MaxConcurrency int                             `json:"max_concurrency"`
	}
	if err := json.NewDecoder(limited).Decode(&body); err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"error": "invalid JSON: " + err.Error(),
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

	b, err := s.batchProcessor.SubmitWithKey(r.Context(), batchOwner(r), idempotencyKey, body.Requests, body.MaxConcurrency)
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
	var unknown *batch.UnknownOutcomeError
	if errors.As(err, &unknown) {
		// The batch may have been accepted and may run. Not a "try again": the
		// caller keeps the id and reads the batch first, so a resubmit cannot
		// run the work twice.
		slog.Warn("batch submission outcome unknown")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"batch_id": unknown.ID,
			"status":   "outcome_unknown",
			"error":    "the batch may have been accepted; read it with this batch_id before submitting again",
		})
		return
	}
	if err != nil {
		// Here the batch is known never to run: it was never confirmed (and, with
		// a key, its discard was applied), or the store ended it while it was
		// still unaccepted. A resubmit is safe.
		writeBatchStoreUnavailable(w, err)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"batch_id":        b.ID,
		"status":          b.GetStatus(),
		"total":           b.Total,
		"max_concurrency": b.MaxConc,
		"created_at":      b.CreatedAt,
	})
}

func (s *Server) getBatchHandler(w http.ResponseWriter, r *http.Request) {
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

	b, err := s.batchProcessor.Lookup(r.Context(), batchOwner(r), batchID)
	if err != nil {
		if errors.Is(err, batch.ErrNotFound) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"error": "batch not found",
			})
			return
		}
		writeBatchStoreUnavailable(w, err)
		return
	}

	resp := map[string]interface{}{
		"batch_id":        b.ID,
		"status":          b.GetStatus(),
		"total":           b.Total,
		"max_concurrency": b.MaxConc,
		"created_at":      b.CreatedAt,
	}
	if ct := b.GetCompletedAt(); ct != nil {
		resp["completed_at"] = ct
	}

	status := b.GetStatus()
	if status == "completed" || status == "cancelled" {
		resp["results"] = b.GetResults()
		summary := b.Summary()
		resp["summary"] = map[string]interface{}{
			"total_cost":          summary.TotalCost,
			"total_input_tokens":  summary.TotalInputTokens,
			"total_output_tokens": summary.TotalOutputTokens,
			"completed":           summary.Completed,
			"failed":              summary.Failed,
			"cancelled":           summary.Cancelled,
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) cancelBatchHandler(w http.ResponseWriter, r *http.Request) {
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

	b, err := s.batchProcessor.CancelByID(r.Context(), batchOwner(r), batchID)
	if err != nil {
		if errors.Is(err, batch.ErrNotFound) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			json.NewEncoder(w).Encode(map[string]interface{}{
				"error": "batch not found",
			})
			return
		}
		writeBatchStoreUnavailable(w, err)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"batch_id": b.ID,
		"status":   b.GetStatus(),
	})
}

func (s *Server) providerHealthHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)

	health := s.handlers.healthMonitor.GetAllHealth()
	json.NewEncoder(w).Encode(map[string]interface{}{
		"providers": health,
	})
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

// checkAdminAuth validates the admin token using constant-time comparison.
// Returns true if authorized, false if rejected (and writes 401 response).
func (s *Server) checkAdminAuth(w http.ResponseWriter, r *http.Request) bool {
	configured, authorized := s.matchAdminBearer(r.Header.Get("Authorization"))
	if !configured {
		// No token configured — deny all admin requests for safety.
		slog.Warn("admin request denied: AGENTCC_ADMIN_TOKEN not configured")
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"admin token not configured"}`))
		return false
	}
	if !authorized {
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"unauthorized"}`))
		return false
	}
	return true
}

// mcpKeyAuth adapts auth.KeyStore to the mcp.KeyAuthenticator interface.
type mcpKeyAuth struct {
	keyStore *auth.KeyStore
}

func (a *mcpKeyAuth) AuthenticateKey(rawKey string) (allowed []string, denied []string, valid bool) {
	key := a.keyStore.Authenticate(rawKey)
	if key == nil || !key.IsActive() {
		return nil, nil, false
	}
	return key.AllowedTools, key.DeniedTools, true
}

// SetTelemetryDropSources wires live dropped-record counters for /-/telemetry-drops
// so drop counts remain inspectable even when Prometheus scraping is off.
func (s *Server) SetTelemetryDropSources(logFlusherDropped, otelDropped func() int64) {
	s.logFlusherDroppedFn = logFlusherDropped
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
	json.NewEncoder(w).Encode(map[string]int64{
		"log_flusher_dropped_records": logDropped,
		"otel_spans_dropped":          otelDropped,
	})
}
