package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/audit"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/contentmod"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/hallucination"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/indirect"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/injection"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/language"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/leakage"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/sysprompt"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/topic"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/validation"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/logredact"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	alertplugin "github.com/futureagi/agentcc-gateway/internal/plugins/alerting"
	auditplugin "github.com/futureagi/agentcc-gateway/internal/plugins/audit"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	promplugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	toolpolicyplugin "github.com/futureagi/agentcc-gateway/internal/plugins/toolpolicy"
	validationplugin "github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/rotation"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	secretspkg "github.com/futureagi/agentcc-gateway/internal/secrets"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// checkConditionalRoutes compiles the config file's conditional routes with
// the router's own parser, so a route list the router refuses stops the start
// and -check-config with the router's sentence, which names the route's
// position and the condition's path.
func checkConditionalRoutes(cfg *config.Config) error {
	if _, err := routing.NewConditionalRouter(cfg.Routing.ConditionalRoutes); err != nil {
		return fmt.Errorf("routing.%w", err)
	}
	return nil
}

func main() {
	applyAutoGOMEMLIMIT()
	configPath := flag.String("config", "", "Path to config file (YAML/JSON)")
	checkConfig := flag.Bool("check-config", false, "Validate effective local configuration without resolving secrets or contacting services")
	requireDurableStateStore := flag.Bool("require-durable-state-store", false, "Fail startup unless the shared Redis state store has maxmemory-policy noeviction and AOF persistence enabled")
	flag.Parse()

	// Also check env var for config path.
	if *configPath == "" {
		*configPath = os.Getenv("AGENTCC_CONFIG_FILE")
	}

	// Load configuration.
	cfg, err := config.Load(*configPath)
	if err == nil {
		err = checkConditionalRoutes(cfg)
	}
	if err == nil && cfg.Redis.QuotaURL != "" {
		_, err = quotaRedisOptions(cfg.Redis.QuotaURL)
	}
	if err != nil {
		// initLogger has not run: the built-in handler does not redact.
		slog.Error("failed to load config", "error", models.RedactCredentials(err.Error()))
		os.Exit(1)
	}

	if *checkConfig {
		return
	}

	// Resolve provider API keys from secret managers (if any use secret URIs).
	if err := secretspkg.ResolveProviderSecrets(cfg); err != nil {
		models.AddConfigSecrets(cfg.ProviderCredentials()...)
		slog.Error("failed to resolve secrets", "error", models.RedactSecrets(err.Error()))
		os.Exit(1)
	}
	// Configured provider credentials are removed from every error text the
	// gateway records, whichever path served the request.
	models.AddConfigSecrets(cfg.ProviderCredentials()...)

	// Initialize logger.
	initLogger(cfg.Logging.Level)
	warnUnbuiltOptions(cfg)

	slog.Info("agentcc gateway initializing",
		"version", "0.1.0",
		"config_file", *configPath,
	)

	// Create provider registry.
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		slog.Error("failed to create provider registry", "error", err)
		os.Exit(1)
	}

	// Managed providers' model catalogs, seeded from the bundled snapshot so
	// managed routing and pricing work before the first live fetch.
	catalogStore := catalog.NewStore()
	catalogSources := server.ManagedCatalogSources(registry)
	catalog.Seed(catalogStore, catalogSources)

	// Create tenant store (per-org config isolation).
	tenantStore := tenant.NewStore()
	tenantStore.SetOrgSyncMaxBytes(cfg.ControlPlane.EffectiveOrgSyncMaxBytes())

	// Initialize shared Redis client for multi-replica state (rate limits,
	// budgets, credits, run charges, batches, cluster) and run one durability
	// probe naming each dependent store. Defaults to warn-only unless
	// redis.require_durable / --require-durable-state-store is enabled.
	var redisClient *redisstate.Client
	var redisBudgetStore *redisstate.BudgetStore
	var redisCreditStore *redisstate.CreditStore
	var redisDurability *redisstate.DurabilityReport
	redisPrefix := redisKeyPrefix(cfg)
	requireDurable := cfg.Redis.RequireDurable || *requireDurableStateStore
	stores := redisstate.DependentStores(cfg.Video.Enabled)
	if !cfg.Redis.Enabled {
		if requireDurable {
			slog.Error("shared redis state initialization failed", "error", fmt.Sprintf("durable Redis state store required for [%s], but redis.enabled is false", joinComma(stores)))
			os.Exit(1)
		}
		_, _ = connectRedisState(cfg, redisstate.NewClient)
	} else if cfg.IsHosted() {
		rc, err := connectRedisState(cfg, redisstate.NewClient)
		if err != nil {
			slog.Error("hosted shared Redis initialization failed")
			os.Exit(1)
		}
		if rc != nil {
			report := redisstate.ProbeDurability(context.Background(), rc, stores)
			redisstate.LogDurability(report)
			if err := redisstate.EnforceDurability(report, requireDurable); err != nil {
				_ = rc.Close()
				slog.Error("shared redis state initialization failed", "error", err)
				os.Exit(1)
			}
			redisClient = rc
			redisBudgetStore = redisstate.NewBudgetStore(redisClient, redisPrefix+"budget:")
			redisCreditStore = redisstate.NewCreditStore(redisClient, redisPrefix+"credits:")
			redisDurability = &report
			slog.Info("redis state enabled", "address", cfg.Redis.Address, "prefix", redisPrefix)
		}
	} else if requireDurable {
		sharedRedis, err := initSharedRedisState(context.Background(), cfg, true, redisstate.NewClient)
		if err != nil {
			slog.Error("shared redis state initialization failed", "error", err)
			os.Exit(1)
		}
		redisClient = sharedRedis.client
		redisBudgetStore = sharedRedis.budgetStore
		redisCreditStore = sharedRedis.creditStore
		redisDurability = sharedRedis.durability
	} else {
		rc, connected, err := redisstate.NewResilientClient(redisstate.Config{
			Address:  cfg.Redis.Address,
			Password: cfg.Redis.Password,
			DB:       cfg.Redis.DB,
			PoolSize: cfg.Redis.PoolSize,
			Timeout:  cfg.Redis.Timeout,
		})
		if err != nil {
			slog.Warn("redis state misconfigured, running in single-instance mode", "error", err)
		} else {
			redisClient = rc
			redisBudgetStore = redisstate.NewBudgetStore(redisClient, redisPrefix+"budget:")
			redisCreditStore = redisstate.NewCreditStore(redisClient, redisPrefix+"credits:")
			if connected {
				report := redisstate.ProbeDurability(context.Background(), rc, stores)
				redisstate.LogDurability(report)
				redisDurability = &report
				slog.Info("redis state enabled", "address", cfg.Redis.Address, "prefix", redisPrefix)
			} else {
				slog.Warn("redis unavailable at startup; shared stores stay bound to Redis and will fail closed until Redis recovers", "address", cfg.Redis.Address, "prefix", redisPrefix)
			}
		}
	}
	// Open the HTTP listener before runWiring loads the connector
	// catalog so clients receive 503 + Retry-After instead of connection resets
	// while the catalog initializes. And before the wait for a state folder that
	// another gateway still uses, so that /healthz answers meanwhile.
	earlyHTTP, err := server.StartEarlyHTTPListener(cfg)
	if err != nil {
		slog.Error("failed to open early HTTP listener", "error", err)
		os.Exit(1)
	}

	// No signal is handled yet, so one ends the process and with it the wait.
	stateRoot := openStateDir(context.Background(), cfg, redisClient)
	if stateRoot != nil {
		// The last request logs are written after the server has shut down and
		// given up its own hold.
		stateRoot.Hold()
		defer stateRoot.Close()
	}
	// The request-log spool keeps the batches the control plane could not take
	// (logspool): in the gateway's Redis or its state folder, sealed with the
	// spool key.
	logSpool, logJournal, logRecovered, logSpoolKey := newLogSpool(cfg, redisClient, redisPrefix, stateRoot)

	// Create the keystore even when request auth is disabled. Admin key
	// lifecycle routes still need a store, while /v1 auth remains controlled
	// by cfg.Auth.Enabled.
	keyStore := auth.NewKeyStore(cfg.Auth, cfg.ControlPlane.SyncsKeys())
	keyStore.SetSyncGrace(cfg.ControlPlane.EffectiveKeySyncGrace())
	if redisCreditStore != nil {
		keyStore.SetLegacyConfigBalanceCheck(legacyConfigBalanceCheck(redisCreditStore))
	}
	var plugins []pipeline.Plugin

	// Every IP rule the pipeline applies (ip_acl and a key's allowed_ips)
	// reads the client IP off rc; this puts it there on the routes whose
	// handlers do not (priority 5: before ip_acl and auth).
	plugins = append(plugins, clientIPPlugin{})

	// Create IP ACL plugin (priority 10: runs before auth). The node's rules
	// need ip_acl.enabled; an org's ip_acl applies whenever org configs can
	// reach this node.
	ipaclPlugin := buildIPACLPlugin(cfg, tenantStore)
	if ipaclPlugin != nil {
		plugins = append(plugins, ipaclPlugin)
	}

	if cfg.Auth.Enabled {
		plugins = append(plugins, authplugin.New(keyStore, true))
		slog.Info("auth enabled", "config_keys", keyStore.Count())
	}

	// Control plane sync runs in the background (started below, next to the
	// periodic sync) and never blocks startup. Deployment config keys return
	// retriable 503 until the first list has checked persistent hash conflicts.
	// Django-managed keys and org configs load as soon as the backend is reachable.
	if cfg.ControlPlane.URL != "" {
		slog.Info("control plane sync enabled",
			"interval", cfg.ControlPlane.SyncInterval.String(),
			"startup_sync", cfg.ControlPlane.SyncOnStartup,
			"key_sync_grace", cfg.ControlPlane.EffectiveKeySyncGrace().String(),
			"org_sync_max_bytes", cfg.ControlPlane.EffectiveOrgSyncMaxBytes(),
		)
	}

	// Create RBAC plugin.
	var rbacPlugin *rbacplugin.Plugin
	if cfg.RBAC.Enabled {
		rbacStore := rbac.NewStore(cfg.RBAC)
		rbacPlugin = rbacplugin.New(rbacStore, true)
		plugins = append(plugins, rbacPlugin)
		slog.Info("rbac enabled",
			"roles", len(cfg.RBAC.Roles),
			"teams", len(cfg.RBAC.Teams),
			"default_role", cfg.RBAC.DefaultRole,
		)
	}

	// Create budget plugin. The node's budgets need budgets.enabled; an org's
	// budgets apply whenever org configs can reach this node.
	budgetPlugin, budgetTracker := buildBudgetPlugin(cfg, tenantStore, redisBudgetStore)
	// Background context for all sync + pub/sub goroutines (the spend seed
	// too). Cancelled on shutdown.
	syncCtxBg, syncCancelBg := context.WithCancel(context.Background())
	var spendSeed *spendSeeder
	if budgetPlugin != nil {
		plugins = append(plugins, budgetPlugin)
		// Seed budget counters from historical spend in Postgres (with retry).
		if cfg.ControlPlane.URL != "" {
			// Until the seed has read the recorded spend, an org budget level
			// fails closed (budget_state_unavailable) instead of counting
			// from zero: set before the first request can arrive.
			budgetPlugin.RequireSpendSeed()
			spendSeed = newSpendSeeder(cfg, tenantStore, budgetPlugin, budgetTracker, redisBudgetStore, logSpool, logSpoolKey).stopOn(syncCtxBg)
		}
	}

	// Create quota enforcement plugin (usage pauses and free tier gateway
	// request limits).
	quotaPlugin, err := newQuotaPlugin(cfg, redisClient)
	if err != nil {
		slog.Error("quota enforcement initialization failed", "error", err)
		os.Exit(1)
	}
	if quotaPlugin != nil {
		plugins = append(plugins, quotaPlugin)
	}

	// Create guardrail plugin.
	var grEngine *guardrails.Engine
	var policyStore *policy.Store
	var guardrailPlugin *guardrails.GuardrailPlugin
	if cfg.Guardrails.Enabled {
		guardrailRegistry := make(map[string]guardrails.Guardrail)

		// Register built-in guardrails.
		guardrailRegistry["pii-detection"] = pii.New(findRuleConfig(cfg.Guardrails.Rules, "pii-detection"))
		guardrailRegistry["content-moderation"] = contentmod.New(findRuleConfig(cfg.Guardrails.Rules, "content-moderation"))
		guardrailRegistry["keyword-blocklist"] = blocklist.New(findRuleConfig(cfg.Guardrails.Rules, "keyword-blocklist"))
		guardrailRegistry["input-validation"] = validation.New(findRuleConfig(cfg.Guardrails.Rules, "input-validation"))
		guardrailRegistry["prompt-injection"] = injection.New(findRuleConfig(cfg.Guardrails.Rules, "prompt-injection"))
		guardrailRegistry["secret-detection"] = secrets.New(findRuleConfig(cfg.Guardrails.Rules, "secret-detection"))
		guardrailRegistry["topic-restriction"] = topic.New(findRuleConfig(cfg.Guardrails.Rules, "topic-restriction"))
		guardrailRegistry["language-detection"] = language.New(findRuleConfig(cfg.Guardrails.Rules, "language-detection"))
		guardrailRegistry["system-prompt-protection"] = sysprompt.New(findRuleConfig(cfg.Guardrails.Rules, "system-prompt-protection"))
		guardrailRegistry["hallucination-detection"] = hallucination.New(findRuleConfig(cfg.Guardrails.Rules, "hallucination-detection"))
		guardrailRegistry["data-leakage-prevention"] = leakage.New(findRuleConfig(cfg.Guardrails.Rules, "data-leakage-prevention"))
		if g := newIndirectGuardrail(findRuleConfig(cfg.Guardrails.Rules, "indirect-prompt-injection")); g != nil {
			guardrailRegistry["indirect-prompt-injection"] = g
		}

		// Register dynamic guardrails: webhooks and expressions.
		for _, rule := range cfg.Guardrails.Rules {
			if _, exists := guardrailRegistry[rule.Name]; exists {
				continue
			}
			if webhook.IsWebhookConfig(rule.Config) {
				guardrailRegistry[rule.Name] = webhook.NewConfigFileRule(rule.Name, rule.Config)
				slog.Info("registered webhook guardrail", "name", rule.Name)
			} else if expression.IsExpressionConfig(rule.Config) {
				guardrailRegistry[rule.Name] = expression.New(rule.Name, rule.Config)
				slog.Info("registered expression guardrail", "name", rule.Name)
			} else if futureagi.IsFutureAGIConfig(rule.Config) {
				// A config-file rule is operator-trusted: the one place a
				// guardrail expands ${VAR} from the environment.
				guardrailRegistry[rule.Name] = futureagi.NewConfigFileRule(rule.Name, rule.Config)
				slog.Info("registered futureagi guardrail", "name", rule.Name)
			} else if toolperm.IsToolPermConfig(rule.Config) {
				guardrailRegistry[rule.Name] = toolperm.New(rule.Name, rule.Config)
				slog.Info("registered tool permission guardrail", "name", rule.Name)
			} else if mcpsec.IsMCPSecConfig(rule.Config) {
				guardrailRegistry[rule.Name] = mcpsec.New(rule.Name, rule.Config)
				slog.Info("registered MCP security guardrail", "name", rule.Name)
			} else if external.IsExternalProviderConfig(rule.Config) {
				guardrailRegistry[rule.Name] = external.NewConfigFileRule(rule.Name, rule.Config)
				slog.Info("registered external guardrail", "name", rule.Name, "provider", rule.Config["provider"])
			}
		}

		grEngine = guardrails.NewEngine(cfg.Guardrails, guardrailRegistry)

		// Build per-key guardrail policy store.
		policyStore = policy.NewStore()
		if keyStore != nil {
			registerConfigKeyPolicies(policyStore, keyStore, cfg.Auth.Keys)
		}

		// The guarded egress dialer for the callbacks an org config names (a
		// webhook or external guardrail endpoint, a FutureAGI eval base_url):
		// built from the operator list mcp.egress.private_allow, so a
		// self-hosted LAN service is reached only when the operator listed it,
		// and a loopback, private or cloud-metadata URL is refused. The config.yaml rules above are
		// operator-trusted and keep a plain client, as does a FutureAGI eval
		// call to the operator's own FI_BASE_URL.
		grEgress, err := egress.New(egress.Options{PrivateAllow: cfg.MCP.Egress.PrivateAllow})
		if err != nil {
			slog.Error("guardrail egress dialer", "error", err)
			os.Exit(1)
		}

		// Dynamic factory creates guardrails from org config for managed mode.
		// orgfactory.New(grEgress) is the one org-config construction path: it
		// treats an org config as caller-controlled, reads no gateway
		// environment variable (unlike the config.yaml registry loop above),
		// and dials every callback an org config names through grEgress.
		guardrailPlugin = guardrails.NewPlugin(grEngine, guardrailRegistry, orgfactory.New(grEgress), policyStore, tenantStore)
		plugins = append(plugins, guardrailPlugin)
		slog.Info("guardrails enabled",
			"pre_guardrails", grEngine.PreCount(),
			"post_guardrails", grEngine.PostCount(),
			"registry_size", len(guardrailRegistry),
		)
	}

	// Create tool policy plugin (priority 60: after guardrails, before
	// validation). The node's policy needs tool_policy.enabled; an org's
	// tool_policy applies whenever org configs can reach this node.
	if toolPolicyPlugin := buildToolPolicyPlugin(cfg, tenantStore); toolPolicyPlugin != nil {
		plugins = append(plugins, toolPolicyPlugin)
	}

	// Create cache plugin with pluggable backend.
	if cfg.Cache.Enabled {
		cacheBackend, err := cache.NewBackend(cfg.Cache)
		if err != nil {
			slog.Error("failed to create cache backend", "error", err)
			os.Exit(1)
		}
		cachePlugin := cacheplugin.New(cacheBackend, cfg.Cache.DefaultTTL)
		cachePlugin.SetTenantStore(tenantStore)
		if guardrailPlugin != nil {
			cachePlugin.SetKeyPolicySelection(guardrailPlugin)
		}
		if rbacPlugin != nil {
			cachePlugin.SetHitPermissionChecker(func(ctx context.Context, rc *models.RequestContext, servedModel, servedProvider string) bool {
				return rbacPlugin.CheckHop(ctx, rc, servedProvider, servedModel) == nil
			})
		}

		if cfg.Cache.Semantic.Enabled {
			semBackend, err := cache.NewSemanticBackend(cfg.Cache.Semantic)
			if err != nil {
				slog.Error("failed to create semantic cache backend", "error", err)
				os.Exit(1)
			}
			cachePlugin.SetSemanticStore(semBackend)
			slog.Info("semantic cache enabled",
				"backend", cfg.Cache.Semantic.Backend,
				"dims", cfg.Cache.Semantic.Dimensions,
			)
		}

		// Edge caching support.
		if cfg.Cache.Edge.Enabled {
			edgeHandler := cacheplugin.NewEdgeCacheHandler(cfg.Cache.Edge)
			cachePlugin.SetEdgeHandler(edgeHandler)
			slog.Info("edge cache enabled",
				"default_ttl", cfg.Cache.Edge.DefaultTTL,
				"cacheable_models", len(cfg.Cache.Edge.CacheableModels),
			)
		}

		plugins = append(plugins, cachePlugin)
		slog.Info("cache enabled", "backend", cfg.Cache.Backend, "ttl", cfg.Cache.DefaultTTL)
	}

	// Create rate limit plugin with optional Redis backend.
	var rateLimiter ratelimitplugin.Limiter
	localLimiter := ratelimitplugin.NewRateLimiter()
	if redisClient != nil {
		rateLimiter = redisstate.NewRateLimiter(redisClient, localLimiter, redisPrefix+"rl:")
	} else {
		rateLimiter = localLimiter
	}
	rlPlugin := ratelimitplugin.New(cfg.RateLimiting, keyStore, rateLimiter)
	rlPlugin.SetTenantStore(tenantStore)
	rlPlugin.SetOperatorProviderLimits(cfg.Providers)
	plugins = append(plugins, rlPlugin)

	// Create model metadata database (shared between plugins and server).
	var sharedModelDB atomic.Pointer[modeldb.ModelDB]
	catalogue := modeldb.NewCatalogue(&sharedModelDB, server.ConvertModelOverrides(cfg.ModelDatabase.Overrides))
	if catalogStore != nil {
		if mdb := server.BuildModelDB(server.ConvertModelOverrides(cfg.ModelDatabase.Overrides), catalogStore); mdb != nil {
			sharedModelDB.Store(mdb)
		}
	}
	slog.Info("model database initialized", "source", modeldb.SourceBundled, "models", sharedModelDB.Load().Count())
	modelDBGetter := func() *modeldb.ModelDB { return sharedModelDB.Load() }
	rlPlugin.SetModelDB(modelDBGetter)
	rlPlugin.LogStartup()

	// Create model validation plugin (priority 150: after auth, before cache).
	if cfg.ModelDatabase.IsValidationEnabled() {
		// The tenant store gives each org's Model Database overlay (limits and
		// capability switches) to its own requests.
		vp := validationplugin.New(true, modelDBGetter)
		vp.SetTenantStore(tenantStore)
		plugins = append(plugins, vp)
		slog.Info("model validation enabled")
	}

	// Create cost tracking plugin.
	costPlugin := costplugin.New(cfg.CostTracking.Enabled, modelDBGetter, tenantStore, cfg.CostTracking.AliasCostFactors)
	costPlugin.SetManagedMarkup(cfg.Managed.MarkupPercent)
	plugins = append(plugins, costPlugin)

	// Per-concern wiring (wiring_<concern>.go), in wiringOrder. Each init may
	// add the pipeline plugins it owns and register work for once the server
	// is built.
	// The state stores (files, responses, async jobs, MCP sessions, A2A
	// tasks) share one circuit breaker of their own on redisClient's pool, so
	// their failures do not open the breaker credits, budgets and rate limits
	// depend on.
	stateRedis := redisClient.WithOwnBreaker()
	wiring := &wiringDeps{
		cfg:            cfg,
		registry:       registry,
		redis:          redisClient,
		stateRedis:     stateRedis,
		keyStore:       keyStore,
		tenantStore:    tenantStore,
		catalogStore:   catalogStore,
		catalogSources: catalogSources,
		creditStore:    redisCreditStore,
		quota:          quotaPlugin,
		plugins:        plugins,
	}
	wiring.seedInjected(modelDBGetter)
	if err := runWiring(wiring, wiringOrder); err != nil {
		_ = earlyHTTP.Close()
		slog.Error("failed to wire the gateway", "error", err)
		os.Exit(1)
	}
	if err := configureConnectorTriggerControlPlane(wiring); err != nil {
		_ = earlyHTTP.Close()
		slog.Error("failed to configure connector trigger control plane", "error", err)
		os.Exit(1)
	}
	plugins = wiring.plugins

	// Create logging plugin.
	loggingPlugin := loggingplugin.New(cfg.Logging.RequestLogging, tenantStore)

	// Attach privacy redactor if enabled. Kept in scope because every sink
	// that exports request or response content redacts through it.
	var globalRedactor *privacy.Redactor
	if cfg.Privacy.Enabled {
		patterns := make([]privacy.PatternConfig, len(cfg.Privacy.Patterns))
		for i, p := range cfg.Privacy.Patterns {
			patterns[i] = privacy.PatternConfig{Name: p.Name, Pattern: p.Pattern}
		}
		globalRedactor = privacy.New(cfg.Privacy.Mode, patterns)
		loggingPlugin.SetRedactor(globalRedactor)
		slog.Info("privacy mode enabled", "mode", cfg.Privacy.Mode, "patterns", globalRedactor.PatternCount())
	}

	plugins = append(plugins, loggingPlugin)

	// Start log flusher if control plane URL is configured.
	var spoolingFlusher *loggingplugin.LogFlusher
	if cfg.ControlPlane.URL != "" && cfg.Logging.RequestLogging.Enabled {
		flushInterval := 5 * time.Second
		maxBuffered := 5000
		webhookURL := loggingplugin.FormatLogsWebhookURL(cfg.ControlPlane.LogsWebhookBase())
		logFlusher := loggingplugin.NewLogFlusher(webhookURL, cfg.ControlPlane.WebhookSecret, flushInterval, maxBuffered)
		logFlusher.SetSpool(logSpool, logSpoolKey)
		logFlusher.SetJournal(logJournal)
		logFlusher.CountRecovered(logRecovered)
		if spendSeed != nil {
			spendSeed.waiting.sendWith(logFlusher)
		}
		spoolingFlusher = logFlusher
		loggingPlugin.SetFlusher(logFlusher)
		if quotaPlugin != nil {
			quotaPlugin.TakePlaces(context.Background(), cfg.Server.MaxRequestTimeout)
		}
		wiring.events = logFlusher.EnqueueEvent
		go logFlusher.Run(context.Background())
		slog.Info("log flusher enabled",
			"flush_interval", flushInterval.String(),
			"max_buffered", maxBuffered,
			"webhook_url", webhookURL,
			"webhook_secret_set", cfg.ControlPlane.WebhookSecret != "",
		)
	}
	if spendSeed != nil {
		go spendSeed.run() // it first sends some of the waiting logs (waitingLogs.addTo)
	}

	// Create audit plugin.
	var auditPlugin *auditplugin.Plugin
	if cfg.Audit.Enabled {
		auditLogger := audit.NewLogger(cfg.Audit)
		auditPlugin = auditplugin.New(auditLogger, true)
		plugins = append(plugins, auditPlugin)
		slog.Info("audit logging enabled", "sinks", len(cfg.Audit.Sinks))
	}

	// Create alerting plugin. The node's rules need alerting.enabled; an
	// org's rules run whenever org configs can reach this node, and
	// its channels dial only through the guarded egress dialer.
	alertingPlugin, err := buildAlertingPlugin(cfg, tenantStore)
	if err != nil {
		slog.Error("alerting egress dialer", "error", err)
		os.Exit(1)
	}
	if alertingPlugin != nil {
		plugins = append(plugins, alertingPlugin)
	}

	// Called when an org config changes: each plugin drops what it cached for
	// that org. The logging plugin is deliberately absent here: its redactor
	// cache moved onto tenantStore, which invalidates itself on every config
	// change.
	var orgInvalidators []func(string)
	if guardrailPlugin != nil {
		orgInvalidators = append(orgInvalidators, guardrailPlugin.InvalidateDynamicCache)
	}
	if budgetPlugin != nil {
		orgInvalidators = append(orgInvalidators, budgetPlugin.InvalidateOrg)
		if cfg.ControlPlane.URL != "" {
			reseeder := newOrgReseeder(syncCtxBg, cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, budgetPlugin)
			reseeder.waiting, reseeder.seededInDoubt = spendSeed.waiting, spendSeed.seededInDoubt
			orgInvalidators = append(orgInvalidators, reseeder.orgChanged)
		}
	}
	if ipaclPlugin != nil {
		orgInvalidators = append(orgInvalidators, ipaclPlugin.InvalidateOrg)
	}
	if alertingPlugin != nil {
		orgInvalidators = append(orgInvalidators, alertingPlugin.InvalidateOrg)
	}
	onOrgConfigChange := chainOrgInvalidators(orgInvalidators)

	// Create Prometheus metrics registry and plugin.
	var metricsRegistry *metrics.Registry
	if cfg.Prometheus.Enabled {
		metricsRegistry = metrics.NewRegistry()
		rlPlugin.SetMetrics(metricsRegistry)
		plugins = append(plugins, promplugin.New(metricsRegistry, true))
		// Days until each loaded price card goes stale, set on every card load.
		metricsRegistry.SetCollector("price_card_expiry", sources.PriceCardExpiryFamilies)
		if spoolingFlusher != nil {
			// The telemetry_drops collector set below already reports the
			// flusher's dropped-records counter; skip it here so it renders once.
			metricsRegistry.SetCollector("logflusher", func() []metrics.Family {
				families := spoolingFlusher.FlusherMetrics()
				kept := make([]metrics.Family, 0, len(families))
				for _, family := range families {
					if family.Name != "agentcc_log_flusher_dropped_records_total" {
						kept = append(kept, family)
					}
				}
				return kept
			})
			if spoolingFlusher.Spool() != nil {
				metricsRegistry.SetCollector("logspool", spoolingFlusher.SpoolMetrics)
			}
		}
		if redisDurability != nil {
			metricsRegistry.RecordStateStoreDurability(redisDurability.Stores, string(redisDurability.Status), redisDurability.Durable)
		}
		slog.Info("prometheus metrics enabled")
	}

	// Create OTel plugin.
	var otelPlugin *otelplugin.Plugin
	if cfg.OTel.Enabled {
		otelPlugin = otelplugin.New(cfg.OTel)
		otelPlugin.SetTenantStore(tenantStore)
		otelPlugin.SetRedactor(globalRedactor)
		plugins = append(plugins, otelPlugin)
		wiring.otelPlugin = otelPlugin // MCP borrows this same exporter after server creation.
		slog.Info("otel enabled", "exporter", cfg.OTel.Exporter, "sample_rate", cfg.OTel.SampleRate)
	}

	// Create pipeline engine.
	engine := pipeline.NewEngine(plugins...)

	// Create and start server (shares the same ModelDB pointer for hot-reload).
	// Install the signal handler before the first MCP child can start. A
	// signal during discovery cancels the handshake; a signal after it is
	// remembered until the normal shutdown path owns the connected clients.
	lifetime, stopSignals := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stopSignals()
	if redisClient != nil && cfg.ControlPlane.URL != "" && cfg.ControlPlane.WebhookSecret != "" {
		authoring := loggingplugin.NewAuthoringOutbox(redisClient.Redis(), redisPrefix,
			loggingplugin.FormatLogsWebhookURL(cfg.ControlPlane.URL), cfg.ControlPlane.WebhookSecret)
		loggingPlugin.SetAuthoringOutbox(authoring)
		if metricsRegistry != nil {
			metricsRegistry.SetCollector("authoring_outbox", authoring.Metrics)
		}
		go authoring.Run(lifetime)
	}

	srv := server.NewWithStartupContext(lifetime, cfg, *configPath, registry, engine, keyStore, grEngine, policyStore, metricsRegistry, &sharedModelDB, tenantStore, onOrgConfigChange, redisClient, stateRedis)
	if stateRoot != nil {
		if err := srv.UseStateDir(stateRoot); err != nil {
			slog.Error(stateDirUnusable, "error", err)
			slog.Warn(stateInMemoryWarning)
		}
	}
	srv.SetCatalogue(catalogue)
	srv.SetTelemetryDropSources(func() int64 { return loggingPlugin.Dropped() })
	// otelPlugin is nil when OTel is off; (*Plugin).Dropped is nil-safe and
	// reports 0, so the endpoint and metric always carry the field.
	otelDropped := func() int64 { return otelPlugin.Dropped() }
	srv.SetOTelDropSource(otelDropped)
	if metricsRegistry != nil {
		metricsRegistry.RegisterCounterFunc(
			"agentcc_log_flusher_dropped_records_total",
			"Total request log records dropped by the webhook log flusher",
			func() int64 { return loggingPlugin.Dropped() },
		)
		metricsRegistry.RegisterCounterFunc(
			"agentcc_otel_spans_dropped_total",
			"Total OTel trace spans dropped by the gateway exporter",
			otelDropped,
		)
		metricsRegistry.RegisterCounterFunc(
			"agentcc_alerts_dropped_total",
			"Times an alert was not sent because too many were being sent; its rule tries again on the next request",
			alertingPlugin.Dropped,
		)
	}
	srv.SetEarlyHTTPListener(earlyHTTP)
	// Channel tests send through the alerting plugin's own egress dialer, so
	// a test is refused or delivered exactly as a real alert would be.
	if alertingPlugin != nil {
		srv.SetAlertEgress(alertingPlugin.Dialer())
	}
	if redisDurability != nil {
		srv.SetStateStoreDurability(redisDurability)
	}
	if cfg.Redis.QuotaURL != "" {
		srv.SetUsageState(quotaPlugin.Check)
	}
	usageState := newUsageStateWatch(quotaPlugin)
	tenantStore.OnUsageState(usageState.look)
	srv.SetUsageStateMissing(usageState.missing.Load)
	if spendSeed != nil {
		// The spend seed's hold on the blocking budgets, in /readyz,
		// /-/health and the metrics, and the operator's re-seed (OME-1159).
		srv.SetBudgetSeedHold(budgetPlugin.SpendSeedHold)
		srv.SetSpendReseed(spendSeed.Reseed)
		if metricsRegistry != nil {
			metricsRegistry.SetCollector("budget_spend_seed", budgetPlugin.SpendSeedMetrics)
		}
	}
	if budgetPlugin != nil {
		srv.SetBudgetLevelSpend(budgetPlugin.LevelSpend)
		srv.SetTagBudgetSpend(budgetPlugin.TagSpend)
		h := srv.Handlers()
		budgetPlugin.SetAdmissionEstimator(orgAdmissionEstimator(
			func(providerID, model, endpointID string) (models.PriceCard, bool) {
				return h.Deps().Prices(providerID, model, endpointID)
			},
			costPlugin.AdmissionPrice,
			func(providerID, model string) (maxIn, maxOut int) {
				db := h.ModelDB()
				if db == nil {
					return 0, 0
				}
				if in, out, ok := db.GetLimits(providerID + "/" + model); ok {
					return in, out
				}
				in, out, _ := db.GetLimits(model)
				return in, out
			},
			cfg.Managed.MarkupPercent, cfg.Managed.ReserveDefaultOutputTokens))
	}
	costPlugin.SetPriceTables(srv.PriceTableName)
	costPlugin.SetReportedCostVendors(srv.ReportedCostVendor)
	costPlugin.SetStatedCostProviders(srv.AcceptsStatedCost)
	// A cluster keeps delegated envelopes' nonces in Redis, so every replica
	// refuses an envelope another one served. A single replica keeps them in
	// process.
	if redisClient != nil && cfg.Cluster.Enabled {
		srv.SetEnvelopeNonceStore(redisstate.NewEnvelopeNonceStore(redisClient, redisPrefix+"envelope-nonce:"))
	}
	// GET /-/config reports the org config sections this node enforces,
	// read off the plugins the engine runs.
	srv.SetOrgSectionsEnforced(orgSectionsEnforced(plugins, cfg))
	// The daily cap counters are read from the same ledger admission writes.
	if redisBudgetStore != nil {
		srv.SetCapDailyReader(redisBudgetStore.CapHolds())
	}

	// Register onChange callback on tenantStore so that periodic sync (MergeBulk)
	// evicts the OrgProviderCache for any org whose config changed. Without this,
	// credential rotations recovered via periodic sync use stale cached providers.
	tenantStore.SetOnChange(func(orgID string) {
		srv.OrgProviderCache.Evict(orgID)
		if onOrgConfigChange != nil {
			onOrgConfigChange(orgID)
		}
	})

	// The wiring that needs the running server, in wiringOrder.
	if alertingPlugin != nil {
		wiring.alertSender = alertingPlugin.Sender()
	}
	wiring.metrics = metricsRegistry
	wiring.engine, wiring.server, wiring.handlers, wiring.ctx = engine, srv, srv.Handlers(), syncCtxBg
	if err := wiring.startServerWiring(); err != nil {
		_ = earlyHTTP.Close()
		slog.Error("failed to wire the gateway", "error", err)
		os.Exit(1)
	}
	// Every afterServer callback has run: hand the injected dependencies
	// over, once, so consumers see what the wiring set, never a default.
	srv.Handlers().SetInjectedDeps(wiring.injected())
	// Not earlier: its worker settles calls at once, with what the wiring set.
	if wiring.creditsPlugin != nil {
		wiring.creditsPlugin.StartLateCosts(syncCtxBg)
	}
	logUpstreamFees(cfg)

	// Fetch a newer pricing catalogue in the background; boot never waits on it.
	if syncer := modeldb.NewSyncer(catalogue, cfg.ModelDatabase.CatalogueURL, cfg.ModelDatabase.CatalogueSyncInterval); syncer != nil {
		go syncer.Run(syncCtxBg)
	} else {
		slog.Info("model catalogue sync off; pricing from the bundled catalogue")
	}
	if url := cfg.ModelDatabase.FallbackURL(); url != "" {
		var fallbackDB atomic.Pointer[modeldb.ModelDB]
		fallback := modeldb.NewFallbackCatalogue(&fallbackDB)
		costPlugin.SetFallbackModelDB(fallbackDB.Load)
		go modeldb.NewSyncer(fallback, url, cfg.ModelDatabase.CatalogueSyncInterval).Run(syncCtxBg)
	}

	// Pub/sub accelerates local invalidation; durable identity checks enforce
	// revocation even after a missed message or transparent reconnect.
	// Bind before serving, including an unavailable initial Redis connection.
	// Historical ID markers stay authoritative during and after hash migration.
	if cfg.Redis.Enabled && keyStore != nil {
		broadcaster := redisstate.NewKeyRevocationBroadcaster(redisClient)
		keyStore.SetRevocationIdentityCheck(broadcaster.CheckCredentialRevocation)
		srv.SetKeyRevocationPublisher(broadcaster)
		if redisClient != nil {
			go broadcaster.Subscribe(syncCtxBg, func(message string) {
				keyStore.ApplyRevocation(message)
			})
			slog.Info("key revocation delivery and authoritative checks enabled")
		}
	}

	// Provider key rotation reaches every replica: a promote is broadcast
	// over Redis pub/sub (transient, the key sealed under the admin token)
	// and applied by the others.
	if redisClient != nil && cfg.Admin.Token != "" && rotationConfigured(cfg) {
		rotationBroadcaster, err := rotation.NewBroadcaster(redisClient.Redis(), cfg.Admin.Token, redisPrefix)
		if err != nil {
			slog.Error("provider key rotation broadcast", "error", err)
			os.Exit(1)
		}
		srv.SetRotationBroadcaster(rotationBroadcaster)
		go rotationBroadcaster.Subscribe(syncCtxBg, srv.ApplyRemoteRotation)
		slog.Info("provider key rotation pub/sub enabled", "channel", rotationBroadcaster.Channel())
	}

	// Control plane sync: the startup sync retries until the backend answers
	// (it can take minutes on a first boot), next to the periodic re-sync if
	// an interval is set. Do NOT add another ticker.
	if cfg.ControlPlane.URL != "" {
		// A key is taken only together with its organization's settings.
		tenantStore.AwaitSettings(cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken)
		keyStore.SetOnNewOrg(tenantStore.MeetOrg)
		go tenant.RunControlPlaneSyncWithReady(syncCtxBg, cfg.ControlPlane.SyncOnStartup, cfg.ControlPlane.SyncInterval,
			cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, tenantStore, keyStore, srv.MarkInitialSyncDone)
	}

	// Handle shutdown signals.
	shutdownDone := make(chan struct{})
	go func() {
		defer close(shutdownDone)
		<-lifetime.Done()
		stopSignals() // a second signal stops the process at once
		slog.Info("received shutdown signal")

		// Stop control plane sync and the spend seed.
		syncCancelBg()
		// From here on requests stop because the gateway does.
		if alertingPlugin != nil {
			alertingPlugin.StopQuiet()
		}

		shutdownCtx, cancel := context.WithTimeout(context.Background(), cfg.Server.ShutdownTimeout)
		defer cancel()

		drainTimeout := resolveShutdownDrainTimeout(cfg)

		targets := shutdownDrainTargets{
			stopServer:                 srv.Shutdown,
			drainMCPCredits:            wiring.mcpCreditsDrain,
			drainCapabilitySettlements: wiring.capabilitySettlementsDrain,
			closeLogging:               loggingPlugin.CloseContext,
			droppedLogs:                loggingPlugin.Dropped,
		}
		if wiring.creditsPlugin != nil {
			targets.drainCredits = wiring.creditsPlugin.Drain
		}
		if alertingPlugin != nil {
			targets.closeAlerts = alertingPlugin.Close
		} else if wiring.alertSender != nil {
			targets.closeAlerts = wiring.alertSender.Close
		}
		if auditPlugin != nil {
			targets.closeAudit = auditPlugin.Close
		}
		if otelPlugin != nil {
			targets.closeOTel = otelPlugin.Close
		}
		if redisClient != nil {
			targets.closeRedis = func() {
				if err := redisClient.Close(); err != nil {
					slog.Warn("shutdown: failed to close redis client", "error", err)
				}
			}
		}

		// When requests outlast shutdown_timeout, still flush buffered state
		// within a fresh post-shutdown drainTimeout window before closing Redis,
		// then exit 1.
		summary := executeGracefulShutdown(shutdownCtx, drainTimeout, targets)
		if summary.ServerErr != nil {
			os.Exit(1)
		}
	}()

	if err := srv.Start(); err != nil {
		slog.Error("server error", "error", err)
		os.Exit(1)
	}
	// Start returns as soon as the shutdown begins. Wait for the rest of it
	// (in-flight requests, the last request-log flush) before exiting.
	<-shutdownDone
}

// legacyConfigBalanceCheck reports whether the credit store still holds a
// balance under id. A lookup that fails counts as held, so the key it guards
// stays refused rather than loading over a balance that may exist.
func legacyConfigBalanceCheck(store *redisstate.CreditStore) func(id string) bool {
	return func(id string) bool {
		exists, ok := store.HasBalance(id)
		return exists || !ok
	}
}

// registerConfigKeyPolicies registers each config key's guardrail policy under
// the id the keystore gave that key.
func registerConfigKeyPolicies(store *policy.Store, keyStore *auth.KeyStore, keys []config.AuthKeyConfig) {
	for _, k := range keyStore.List() {
		// Find the key config to get guardrail policy.
		for _, keyCfg := range keys {
			if keyCfg.Name == k.Name && keyCfg.Guardrails != nil {
				store.Register(k.ID, keyCfg.Guardrails)
			}
		}
	}
}

// findRuleConfig extracts the Config map for a named guardrail rule.
func findRuleConfig(rules []config.GuardrailRuleConfig, name string) map[string]interface{} {
	for _, r := range rules {
		if r.Name == name {
			return r.Config
		}
	}
	return nil
}

// newIndirectGuardrail builds the indirect-prompt-injection built-in, unless
// cfg is a custom rule's config: a custom rule that already uses this name
// keeps its implementation instead of being silently replaced.
func newIndirectGuardrail(cfg map[string]interface{}) guardrails.Guardrail {
	if isCustomGuardrailConfig(cfg) {
		slog.Warn("custom guardrail rule uses the built-in name indirect-prompt-injection; keeping the custom rule")
		return nil
	}
	g := indirect.New(cfg)
	if err := g.ValidateConfig(); err != nil {
		slog.Warn("indirect-prompt-injection config is invalid; the rule will fail as unavailable", "error", err)
	}
	return g
}

// isCustomGuardrailConfig reports whether cfg selects one of the config-typed
// guardrails the dynamic registry builds under any rule name.
func isCustomGuardrailConfig(cfg map[string]interface{}) bool {
	return webhook.IsWebhookConfig(cfg) || expression.IsExpressionConfig(cfg) ||
		futureagi.IsFutureAGIConfig(cfg) || toolperm.IsToolPermConfig(cfg) ||
		mcpsec.IsMCPSecConfig(cfg) || external.IsExternalProviderConfig(cfg)
}

func initLogger(level string) {
	var logLevel slog.Level
	switch strings.ToLower(level) {
	case "debug":
		logLevel = slog.LevelDebug
	case "warn":
		logLevel = slog.LevelWarn
	case "error":
		logLevel = slog.LevelError
	default:
		logLevel = slog.LevelInfo
	}

	handler := slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{
		Level: logLevel,
	})
	// An upstream error carries the URL it tried, credentials and all.
	slog.SetDefault(slog.New(logredact.NewHandler(handler)))
}

// logUpstreamFees logs the effective upstream fee of every managed or
// catalog-sourced provider at startup, so a fee left to its
// default is visible, and whether its resale terms are recorded.
func logUpstreamFees(cfg *config.Config) {
	names := make([]string, 0, len(cfg.Providers))
	for name, p := range cfg.Providers {
		if p.Managed || p.CatalogSource != "" {
			names = append(names, name)
		}
	}
	sort.Strings(names)
	for _, name := range names {
		p := cfg.Providers[name]
		slog.Info("provider upstream fee",
			"provider", name,
			"upstream_fee_bps", p.EffectiveUpstreamFeeBps(),
			"fee_configured", p.UpstreamFeeBps != nil,
			"catalog_source", p.CatalogSource,
			"resale_terms_cleared", p.ResaleTermsRef != "",
		)
	}
}

// rotationConfigured reports whether any provider has key rotation on.
func rotationConfigured(cfg *config.Config) bool {
	for _, p := range cfg.Providers {
		if p.Rotation.Enabled {
			return true
		}
	}
	return false
}

// orgConfigsArrive reports whether org configs can reach this node: from the
// control plane's sync (control_plane.url) or through the admin API's
// PUT /-/orgs/{org_id}/config (admin.token). When they can, the plugins that
// read an org's ip_acl, budgets, tool_policy and alerting sections are built
// whatever the node's own switches say, so an org's saved section takes
// effect. A node that no org config can reach builds them only for
// its own switches, as before.
func orgConfigsArrive(cfg *config.Config) bool {
	return cfg.OrgConfigsArrive()
}

// buildIPACLPlugin builds the pipeline's IP ACL plugin: with the node's rules
// when ip_acl.enabled, and with none of them (orgs' ip_acl only) whenever org
// configs can arrive (middleware.OrgIPACLWithoutNodeSwitch, the rule the
// server's KeyAuth gate builds its ip_acl on too), with or without a proxy
// setting. With none (server.trusted_proxies, server.trusted_hops, the
// ip_acl.trusted_proxies hop count) an org's list is checked against the TCP
// peer, as a key's allowed_ips is; a start-up warning advises setting one
// behind a load balancer. nil on a node no org config can reach with its
// switch off. An org that sets no ip_acl is unaffected: the plugin reads the
// org's config and finds none.
func buildIPACLPlugin(cfg *config.Config, tenantStore *tenant.Store) *ipaclplugin.Plugin {
	switch {
	case cfg.IPACL.Enabled:
		p := ipaclplugin.New(cfg.IPACL, tenantStore)
		slog.Info("ip acl enabled", "scope", "node+org", "allow_rules", p.AllowCount(), "deny_rules", p.DenyCount())
		return p
	case middleware.OrgIPACLWithoutNodeSwitch(cfg):
		slog.Info("ip acl enabled", "scope", "org", "node_rules", false)
		return ipaclplugin.New(config.IPACLConfig{}, tenantStore)
	}
	return nil
}

// clientIPPlugin puts the client IP the HTTP layer resolved for the request
// (middleware.ClientIP: the address server.trusted_proxies or
// server.trusted_hops reports; with neither set, the one the
// ip_acl.trusted_proxies hop count reports; the TCP peer with all three
// unset) on rc.Metadata["client_ip"] when the route's handler
// did not, so every IP rule the pipeline applies reads it: ip_acl, the node's
// and each org's, and a key's allowed_ips. Chat, completions, responses,
// messages, /v1beta and the assistants set it themselves; embeddings, images,
// the audio routes, rerank, OCR, search and the capability echo do not, and
// without it those rules refused every caller there, an address they allow
// included ("Client IP address could not be determined").
//
// It never replaces a value a handler set. Those handlers hand the pipeline
// their request's context (with a timeout), which carries the resolved
// address; a context without one (work that outlives its request) leaves the
// key unset, and the rules still refuse, as before.
type clientIPPlugin struct{}

func (clientIPPlugin) Name() string  { return "client_ip" }
func (clientIPPlugin) Priority() int { return 5 } // before ipacl (10) and auth (20)

func (clientIPPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Metadata["client_ip"] == "" {
		// middleware.ClientIP reads the address TrustedClientIP recorded on
		// the request's context; it is given that context alone, so with no
		// address recorded it falls back to an empty peer and returns "".
		if ip := middleware.ClientIP((&http.Request{}).WithContext(ctx)); ip != "" {
			rc.Metadata["client_ip"] = ip
		}
	}
	return pipeline.ResultContinue()
}

func (clientIPPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// buildBudgetPlugin builds the budget plugin and, with budgets.enabled, the
// node's tracker: with the node's budgets when budgets.enabled, and with orgs'
// budgets only (no tracker) when org configs can arrive. nil, nil when
// neither applies. An org that sets no budgets makes no budget call, local or
// Redis: the plugin reads the org's config and finds none.
func buildBudgetPlugin(cfg *config.Config, tenantStore *tenant.Store, redisBudgetStore *redisstate.BudgetStore) (*budgetplugin.Plugin, *budgetpkg.Tracker) {
	if !cfg.Budgets.Enabled && !orgConfigsArrive(cfg) {
		return nil, nil
	}
	var tracker *budgetpkg.Tracker
	if cfg.Budgets.Enabled {
		tracker = budgetpkg.NewTracker(cfg.Budgets)
		tracker.SetMaxCallTime(longestCall(cfg))
	}
	pricing := budgetplugin.NewPricingLookup(cfg.CostTracking.CustomPricing)
	p := budgetplugin.New(tracker, pricing, cfg.Budgets.Enabled, tenantStore)
	p.SetMaxCallTime(cfg.Server.MaxRequestTimeout)
	p.SetDefaultHold(cfg.Budgets.DefaultHoldUSD)
	sharedGlobal := false
	if redisBudgetStore != nil {
		p.SetRedisBudget(redisBudgetStore)
		// Global levels join the shared ledger only when video is on, so
		// video reservations and ordinary spend count against one ceiling.
		// Without video, global levels stay pod-local as before. Global
		// levels exist only with the node's budgets on.
		if cfg.Budgets.Enabled && cfg.Video.Enabled {
			p.ShareGlobalBudgets()
			sharedGlobal = true
		}
	}
	if cfg.Budgets.Enabled {
		slog.Info("budgets enabled", "scope", "node+org", "default_period", cfg.Budgets.DefaultPeriod, "redis", redisBudgetStore != nil, "shared_global_levels", sharedGlobal)
	} else {
		slog.Info("budgets enabled", "scope", "org", "node_rules", false, "redis", redisBudgetStore != nil)
	}
	return p, tracker
}

// longestCall is how long a call may run: a request or an async job.
func longestCall(cfg *config.Config) time.Duration {
	return max(cfg.Server.MaxRequestTimeout, server.MaxAsyncJobTimeout(cfg))
}

// seedBudgetSpend runs the start-up spend seed (spendSeeder.run) to the end,
// with no shutdown to stop it.
func seedBudgetSpend(cfg *config.Config, tenantStore *tenant.Store, budgetPlugin *budgetplugin.Plugin, tracker *budgetpkg.Tracker, redisBudgetStore *redisstate.BudgetStore, spool logspool.Spool, spoolKey []byte) {
	newSpendSeeder(cfg, tenantStore, budgetPlugin, tracker, redisBudgetStore, spool, spoolKey).run()
}

// spendSeeder is the start-up spend seed. run seeds the budget counters;
// Reseed is the operator's trigger to try again now (POST
// /-/admin/budgets/reseed) instead of after the current backoff. Its ctx
// (stopOn) is the server's shutdown: when it ends, the attempts, the
// background retry and the alarm all stop, and the hold stays.
type spendSeeder struct {
	cfg              *config.Config
	tenantStore      *tenant.Store
	budgetPlugin     *budgetplugin.Plugin
	tracker          *budgetpkg.Tracker
	redisBudgetStore *redisstate.BudgetStore
	waiting          *waitingLogs
	ctx              context.Context
	// background counts the goroutines run started (goBackground).
	background sync.WaitGroup
	// reading holds the periods whose read has started. Only look uses it.
	reading map[string]bool

	mu sync.Mutex
	// wake is closed, and made anew, to cut every wait before a next attempt
	// short (Reseed).
	wake chan struct{}
	// late are the orgs that HoldLateOrg holds; ended is set once the seed is
	// over, from when on nothing may be held anew.
	late  map[string]*lateOrg
	ended bool
	// recounting is set while recountUntilSettled runs.
	recounting bool
	// The constants of the same name, but in tests.
	recountFirst, recountEvery, recountHold time.Duration
}

func newSpendSeeder(cfg *config.Config, tenantStore *tenant.Store, budgetPlugin *budgetplugin.Plugin, tracker *budgetpkg.Tracker, redisBudgetStore *redisstate.BudgetStore, spool logspool.Spool, spoolKey []byte) *spendSeeder {
	waiting := newWaitingLogs(spool, spoolKey, longestCall(cfg))
	waiting.doubts.shared = redisBudgetStore != nil
	return &spendSeeder{cfg: cfg, tenantStore: tenantStore, budgetPlugin: budgetPlugin, tracker: tracker,
		redisBudgetStore: redisBudgetStore, ctx: context.Background(),
		waiting: waiting,
		reading: map[string]bool{}, wake: make(chan struct{}), late: map[string]*lateOrg{},
		recountFirst: recountFirst, recountEvery: recountEvery, recountHold: recountHold}
}

// stopOn makes the seed stop when ctx ends (the server's shutdown): an
// attempt in flight is cut off without counting as a failure, no further
// attempt runs, the background retry and the alarm return, and the blocking
// budgets stay held. Call it before run.
func (s *spendSeeder) stopOn(ctx context.Context) *spendSeeder {
	s.ctx = ctx
	return s
}

// goBackground runs f in a goroutine counted in s.background.
func (s *spendSeeder) goBackground(f func()) {
	s.background.Add(1)
	go func() {
		defer s.background.Done()
		f()
	}()
}

// stopped reports whether the seed's shutdown has come, and logs that the
// seed stops when it has.
func (s *spendSeeder) stopped() bool {
	if s.ctx.Err() == nil {
		return false
	}
	slog.Info("spend seed stopped: shutting down; org budgets stay held")
	return true
}

// Reseed makes a seed that still holds the blocking budgets try again now,
// and reports whether it did: false when nothing is held (the seed has
// succeeded). The hold lifts only once an attempt has read the summary; an
// attempt that fails again keeps it, fails closed and logs why.
func (s *spendSeeder) Reseed() bool {
	if s.budgetPlugin == nil {
		return false
	}
	if held, _ := s.budgetPlugin.SpendSeedHold(); !held {
		return false
	}
	s.mu.Lock()
	close(s.wake)
	s.wake = make(chan struct{})
	s.mu.Unlock()
	slog.Info("spend seed: re-seed requested; the next attempt runs now")
	return true
}

// awake is closed by the next Reseed. An attempt asks for it when it starts, so
// that a Reseed during the attempt counts for the wait after it.
func (s *spendSeeder) awake() <-chan struct{} {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.wake
}

// sleep waits d before the period's next attempt, or less if Reseed is called,
// or was during the last attempt, or the seed's shutdown comes.
func (s *spendSeeder) sleep(d time.Duration, l *seedRetryLog) {
	wake := l.wake
	if wake == nil {
		wake = s.awake()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-wake:
	case <-s.ctx.Done():
	}
}

// failed logs and records one failed attempt: the retry log line, and the
// reason class in the plugin's hold status and failure metric.
func (s *spendSeeder) failed(retryLog *seedRetryLog, attempt int, next time.Duration, err error) {
	if s.budgetPlugin != nil {
		s.budgetPlugin.NoteSpendSeedFailure(retryLog.period, seedFailureReason(err))
	}
	retryLog.failed(attempt, next, err)
}

// seedPeriod is one attempt to read the recorded spend of a period and to seed
// it, opened by its INFO "spend seed started (attempt N)". Then the hold of the
// budgets of that period ends, but for the orgs whose settings are not here yet.
func (s *spendSeeder) seedPeriod(attempt int, l *seedRetryLog) error {
	l.wake = s.awake()
	l.attemptStarted(attempt)
	period := l.period
	if l.reader == nil {
		l.reader = tenant.NewSpendReader(s.cfg.ControlPlane.URL, s.cfg.ControlPlane.AdminToken, period, "", nil)
	}
	summary, err := s.fetch(l.reader, period)
	if err != nil {
		return err
	}
	if s.tracker == nil {
		// Only orgs whose config enables budgets are seeded, so wait (bounded)
		// for the org configs: the spend summary can arrive before the
		// control plane's first org config sync has loaded them.
		waitForOrgConfigs(s.tenantStore, 2*time.Minute)
	}
	// After the wait: the day, week or month can have ended since the read.
	if summary == nil || summary.Period != period || !summary.CurrentAt(time.Now()) {
		return errSpendOfAnotherPeriod
	}
	late := seedSummary(s.cfg, s.tenantStore, s.budgetPlugin, s.tracker, s.redisBudgetStore, period, summary)
	s.seededInDoubt(summary)
	s.periodSeeded(period, summary, late)
	l.succeeded(attempt, len(summary.Orgs))
	return nil
}

// fetch reads the spend the control plane recorded in a period, with that of the
// request logs that wait to be delivered to it. Each page has its own timeout
// (tenant.SpendSummaryPageTimeout); seedAttemptTimeout bounds the whole read,
// and the seed's shutdown cuts it off. The reader is the same for each attempt:
// one goes on where the last one was cut off (tenant.SpendReader).
func (s *spendSeeder) fetch(reader *tenant.SpendReader, period string) (*tenant.SpendSummary, error) {
	ctx, cancel := context.WithTimeout(s.ctx, seedAttemptTimeout)
	defer cancel()
	return s.waiting.addTo(ctx, spendQuery{period: period, holds: func() bool { return true },
		read: func(ctx context.Context) (*tenant.SpendSummary, error) { return reader.Read(ctx, s.waiting.recorded) }})
}

// seedAttemptTimeout bounds one attempt to read the spend summary, all its
// pages and pieces together.
const seedAttemptTimeout = 10 * time.Minute

// run seeds the budget counters from the spend the control plane
// recorded (with retry), so a restart does not forget what an org has spent.
// With the node's budgets off it seeds only the orgs whose config enables
// budgets: an org that set none gets no counter, in memory or in Redis.
//
// It never gives up (OME-1159): after the first seedQuickAttempts attempts it
// keeps retrying in the background with capped exponential backoff, and until
// the summary has been seeded every org budget level fails closed with 503
// budget_state_unavailable (budgetplugin.Plugin.RequireSpendSeed). A gateway
// that starts before the control plane, as after an upgrade, so never admits
// a call against an exhausted budget whose counters start at zero.
//
// Every attempt is loud and visible (OME-1159): an INFO "spend seed started
// (attempt N)" as it starts; an ERROR "spend seed failed: <reason>" at the
// first failure, and every seedWarnEvery while the budgets are held, from the
// seed's start, even while one attempt runs (seedRetryLog, spendSeeder.alarm),
// so at least every ten minutes with minutes to spare; a count by reason in
// agentcc_budget_spend_seed_failures_total, agentcc_budget_held_seconds, and
// the reason in /readyz and /-/health (budgetplugin.HoldSummary). It stays
// fail closed: no attempt count or hold time ever lifts the hold, only a
// summary read; Reseed runs the next attempt at once. The seed's shutdown
// (stopOn) stops it, the hold still on.
//
// All of that holds for each period that a budget counts over. The periods are
// read side by side, so one that cannot be read holds only its own budgets (look,
// readOtherPeriod); run returns once each one it knows of was tried.
func (s *spendSeeder) run() {
	if s.cfg.ControlPlane.URL == "" {
		// No control plane to read: nothing was recorded to seed.
		markSpendSeeded(s.budgetPlugin, 0, 1)
		return
	}
	s.budgetPlugin.RequireSpendSeed()
	// The default period is read whatever the budgets are, as every org's spend
	// is counted in it (Plugin.seedPeriod): the default of the node's own
	// budgets, or monthly when it has none.
	period := "monthly"
	if s.tracker != nil {
		period = budgetpkg.CanonicalPeriod(s.cfg.Budgets.DefaultPeriod)
	}
	s.reading[period] = true
	tried, _ := s.look()
	s.goBackground(s.keepLooking)
	defer func() {
		for _, first := range tried {
			<-first
		}
	}()

	backoff := seedFirstBackoff
	retryLog := newSeedRetryLog(time.Now)
	retryLog.about(period, false, s.budgetPlugin)
	s.goBackground(func() { s.alarm(retryLog) })
	for attempt := 1; ; attempt++ {
		if s.stopped() {
			return
		}
		err := s.seedPeriod(attempt, retryLog)
		if err == nil || s.stopped() {
			return
		}
		if attempt == seedQuickAttempts {
			// The background retry waits one step longer first.
			backoff = nextSeedBackoff(backoff)
			s.failed(retryLog, attempt, backoff, err)
			if waiting := s.waiting.alone(s.ctx, period); waiting != nil {
				// Seed what the spool holds now, and the full spend once the
				// control plane answers: the plugin keeps the larger of a
				// counter and its seed, and the full spend is never less.
				slog.Info("spend seed still failing: seeding the spooled spend alone, retrying the summary in the background; org budgets fail closed until it succeeds")
				// Not into Redis: a Redis counter is set only when missing, so
				// this would hold back the full seed that follows.
				seedSummary(s.cfg, s.tenantStore, s.budgetPlugin, s.tracker, nil, period, waiting)
			} else {
				slog.Info("spend seed still failing: retrying in the background; org budgets fail closed until it succeeds")
			}
			s.goBackground(func() { s.retrySeedSummary(backoff, attempt+1, retryLog) })
			return
		}
		s.failed(retryLog, attempt, backoff, err)
		s.sleep(backoff, retryLog)
		backoff = nextSeedBackoff(backoff)
	}
}

// The start-up spend seed's retry schedule: seedQuickAttempts attempts in the
// foreground from seedFirstBackoff, growing by half each time, then in the
// background, the wait capped at seedMaxBackoff. It never gives up.
const (
	seedQuickAttempts = 5
	seedFirstBackoff  = 2 * time.Second
	seedMaxBackoff    = 30 * time.Second
)

func nextSeedBackoff(b time.Duration) time.Duration {
	return min(time.Duration(float64(b)*1.5), seedMaxBackoff)
}

// seedWarnEvery is the spend seed's ERROR period while it holds the
// blocking budgets: after the first failure's ERROR, failures log at ERROR at
// most this often (the others at INFO), and the alarm logs one whenever none
// has come for this long, counted from the seed's start. With the alarm's
// tick, an ERROR so comes at least every seedWarnEvery + seedAlarmTick
// (5.5 minutes), however long one attempt runs: the promised ten minutes with
// four and a half to spare.
const seedWarnEvery = 5 * time.Minute

// seedNotReadYet is the alarm's reason while no attempt has failed yet (the
// first is still running).
const seedNotReadYet = "summary not read yet"

// seedRetryLog logs the start-up spend seed's attempts without repeating an
// ERROR every retry (OME-1159): each attempt's start at INFO ("spend seed
// started (attempt N)"); the first failure, and then one every seedWarnEvery,
// at ERROR as "spend seed failed: <reason>" (the value-free reason class,
// seedFailureReason), the other failures at INFO, each naming the attempt and
// the wait before the next. A line is value-free: the reason, the error's
// class and the control plane's HTTP status only, never its response body.
// Each period has a seedRetryLog of its own, which its attempts share (not
// concurrently); make it with newSeedRetryLog when the period's seed starts.
type seedRetryLog struct {
	now     func() time.Time
	period  string      // the budgets it is about
	budgets string      // their name in the log
	blocks  func() bool // whether a call can be held for them; nil is yes
	// wake ends the wait after the running attempt (spendSeeder.awake).
	wake <-chan struct{}
	// reader reads the period's spend, for all attempts.
	reader *tenant.SpendReader

	mu       sync.Mutex // the seed and its alarm (spendSeeder.alarm) both log
	started  time.Time  // when the seed started: the alarm counts from it
	warned   bool       // an ERROR has been logged, last at lastWarn
	lastWarn time.Time
	reason   string // the last failure's reason class; "" before the first
	over     bool   // the period is seeded
	// attempt is the attempt running since attemptAt; 0 between attempts.
	attempt   int
	attemptAt time.Time
}

func newSeedRetryLog(now func() time.Time) *seedRetryLog {
	return &seedRetryLog{now: now, started: now(), period: "monthly", budgets: "org budgets"}
}

// about makes the log about the budgets of a period, named by it when it is not
// the default one. Its failures are errors only while a call can be held for it.
func (l *seedRetryLog) about(period string, named bool, p *budgetplugin.Plugin) {
	l.period = period
	if named {
		l.budgets = period + " budgets"
	}
	l.blocks = func() bool { return p.SpendSeedHolds(period) }
}

func (l *seedRetryLog) blocking() bool { return l.blocks == nil || l.blocks() }

// succeeded logs that the period is seeded, with counts only, never spend.
func (l *seedRetryLog) succeeded(attempts, orgs int) {
	l.mu.Lock()
	l.over = true
	l.mu.Unlock()
	logSpendSeeded(l.budgets, orgs, attempts)
}

// attemptStarted logs "spend seed started (attempt N)" at INFO.
func (l *seedRetryLog) attemptStarted(attempt int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.attempt, l.attemptAt = attempt, l.now()
	slog.Info(fmt.Sprintf("spend seed started (attempt %d)", attempt), "attempt", attempt, "budgets", l.budgets)
}

// seedAlarmTick is how often spendSeeder.alarm looks whether an ERROR is due.
const seedAlarmTick = 30 * time.Second

// alarm logs the ERROR of a seed still holding the blocking budgets when none
// has been logged for seedWarnEvery (stillFailing), so an ERROR comes at
// least every seedWarnEvery + seedAlarmTick, however long one attempt (all
// its pages) or its wait takes, the first one included. It returns once
// the seed is over, or when its shutdown comes.
func (s *spendSeeder) alarm(l *seedRetryLog) {
	t := time.NewTicker(seedAlarmTick)
	defer t.Stop()
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-t.C:
		}
		if l.done() || !s.budgetPlugin.SpendSeeding() {
			return
		}
		l.stillFailing()
	}
}

func (l *seedRetryLog) done() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.over
}

// stillFailing logs "spend seed failed: <reason>" at ERROR when no ERROR has
// been logged for seedWarnEvery (since the seed started, when none has):
// the last failure's reason, or seedNotReadYet while the first attempt runs. It
// logs nothing while no call can be held for the period.
func (l *seedRetryLog) stillFailing() {
	if !l.blocking() {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	since := l.started
	if l.warned {
		since = l.lastWarn
	}
	if since.IsZero() || now.Sub(since) < seedWarnEvery {
		return
	}
	l.warned, l.lastWarn = true, now
	reason := l.reason
	if reason == "" {
		reason = seedNotReadYet
	}
	running := ""
	if l.attempt > 0 {
		running = fmt.Sprintf("; attempt %d running for %s", l.attempt, now.Sub(l.attemptAt).Round(time.Second))
	}
	slog.Log(context.Background(), slog.LevelError, fmt.Sprintf(
		"spend seed failed: %s; %s fail closed until it succeeds (held for %s%s; POST /-/admin/budgets/reseed retries now)",
		reason, l.budgets, now.Sub(l.started).Round(time.Second), running),
		"reason", strings.NewReplacer(" ", "_", "-", "_").Replace(reason))
}

func (l *seedRetryLog) failed(attempt int, next time.Duration, err error) {
	blocking := l.blocking()
	l.mu.Lock()
	defer l.mu.Unlock()
	reason := seedFailureReason(err)
	first := l.reason == ""
	l.reason, l.attempt = reason, 0
	class, status := seedErrorClass(err)
	attrs := []any{"attempt", attempt, "next_retry", next.String(), "error_class", class, "reason", strings.NewReplacer(" ", "_", "-", "_").Replace(reason)}
	if status != 0 {
		attrs = append(attrs, "status", status)
	}
	if !blocking {
		slog.Info(fmt.Sprintf("spend seed failed, retrying; no blocking budget waits for the %s spend (attempt %d, next retry in %s)", l.period, attempt, next), attrs...)
		return
	}
	if now := l.now(); first || !l.warned || now.Sub(l.lastWarn) >= seedWarnEvery {
		l.warned, l.lastWarn = true, now
		slog.Log(context.Background(), slog.LevelError, fmt.Sprintf(
			"spend seed failed: %s; %s fail closed until it succeeds (attempt %d, next retry in %s; POST /-/admin/budgets/reseed retries now)", reason, l.budgets, attempt, next), attrs...)
		return
	}
	slog.Log(context.Background(), slog.LevelInfo, fmt.Sprintf(
		"spend seed failed, retrying; %s fail closed until it succeeds (attempt %d, next retry in %s)", l.budgets, attempt, next), attrs...)
}

// seedFailureReason names why a spend summary read failed, without its
// values: "summary timeout", "summary too large" (one response over the
// 10 MiB bound: a control plane that does not page), "control-plane auth
// refused" (401/403: the admin token), "control plane unreachable" (no
// answer, or 502/503/504), "summary of another period" (its day, week or month
// ended during the read), "request logs being delivered" (during every read, so
// it is not known which of them the answer counts) or "bad response" (any other
// answer the gateway cannot use).
func seedFailureReason(err error) string {
	var statusErr *tenant.SpendSyncStatusError
	var timeout interface{ Timeout() bool }
	switch {
	case errors.Is(err, tenant.ErrSpendSummaryTooLarge):
		return "summary too large"
	case errors.Is(err, errSpendOfAnotherPeriod):
		return "summary of another period"
	case errors.Is(err, errLogsBeingDelivered):
		return "request logs being delivered"
	case errors.As(err, &statusErr):
		switch statusErr.StatusCode {
		case http.StatusUnauthorized, http.StatusForbidden:
			return "control-plane auth refused"
		case http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
			return "control plane unreachable"
		}
		return "bad response"
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &timeout) && timeout.Timeout():
		return "summary timeout"
	case errors.As(err, new(*url.Error)):
		return "control plane unreachable"
	case strings.HasPrefix(err.Error(), "building spend sync request"):
		return "control plane unreachable"
	default:
		return "bad response"
	}
}

// seedErrorClass names a failed spend summary read without its values: the
// class, and the HTTP status when the control plane answered one.
func seedErrorClass(err error) (class string, status int) {
	var statusErr *tenant.SpendSyncStatusError
	switch {
	case errors.As(err, &statusErr):
		return "status", statusErr.StatusCode
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout", 0
	case errors.As(err, new(*url.Error)):
		return "unreachable", 0
	case strings.HasPrefix(err.Error(), "spend sync: parsing response") || strings.HasSuffix(err.Error(), "status=false"):
		return "bad_response", 0
	default:
		return "other", 0
	}
}

// markSpendSeeded lifts the fail-closed hold on org and node budgets when there
// is no spend to read. It logs counts only, never spend.
func markSpendSeeded(budgetPlugin *budgetplugin.Plugin, orgs, attempts int) {
	if budgetPlugin != nil {
		budgetPlugin.MarkSpendSeeded()
	}
	logSpendSeeded("org budgets", orgs, attempts)
}

func logSpendSeeded(budgets string, orgs, attempts int) {
	if attempts > 1 {
		slog.Info(fmt.Sprintf("spend seed succeeded after %d attempts", attempts), "attempts", attempts, "orgs", orgs, "budgets", budgets)
		return
	}
	slog.Info("spend seed succeeded; "+budgets+" are checked against the recorded spend", "orgs", orgs)
}

// retrySeedSummary tries a period again until its spend is read and seeded,
// which lifts the hold of its budgets; for the default period, once the start-up
// seed's foreground attempts all failed. The wait starts at backoff and grows
// to seedMaxBackoff, cut short by Reseed. It returns when the seed's shutdown
// comes, the hold still on, or when nothing is left to seed: each org's spend
// was then read on its own.
func (s *spendSeeder) retrySeedSummary(backoff time.Duration, attempt int, retryLog *seedRetryLog) {
	for ; ; attempt++ {
		s.sleep(backoff, retryLog)
		if s.stopped() || !s.budgetPlugin.SpendSeeding() {
			return
		}
		err := s.seedPeriod(attempt, retryLog)
		if err == nil || s.stopped() {
			return
		}
		backoff = nextSeedBackoff(backoff)
		s.failed(retryLog, attempt, backoff, err)
	}
}

// seedSummary seeds the budget counters from summary: the plugin's, the
// node tracker's and, when Redis holds the counters, Redis (which sets a
// counter only when it does not exist, so a counter real traffic already
// moved is never changed, and nothing is ever added to it). It returns the orgs
// whose config has not arrived: an org's key, user, team and tag levels are
// seeded from it, so they are seeded again once it does (seedLateOrgs).
func seedSummary(cfg *config.Config, tenantStore *tenant.Store, budgetPlugin *budgetplugin.Plugin, tracker *budgetpkg.Tracker, redisBudgetStore *redisstate.BudgetStore, period string, summary *tenant.SpendSummary) (late []string) {
	for orgID := range summary.Orgs {
		if tenantStore.Get(orgID) == nil {
			late = append(late, orgID)
		}
		if tracker == nil && !orgBudgetsEnabled(tenantStore, orgID) {
			continue
		}
		seedOrgSpend(budgetPlugin, redisBudgetStore, period, orgID, summary)
	}
	if tracker != nil {
		seedNodeTracker(tracker, period, summary)
	}
	return late
}

// seedOrgSpend seeds one org's counters from its summary: the plugin's and,
// when Redis holds the counters, Redis, under the keys the requests count by.
// The default period's spend is the one every org is counted in, with a budget or
// without; another period's is seeded where the org has a budget of that period.
func seedOrgSpend(budgetPlugin *budgetplugin.Plugin, redisBudgetStore *redisstate.BudgetStore, period, orgID string, summary *tenant.SpendSummary) {
	if !budgetPlugin.SeedsEveryOrgIn(period) {
		budgetPlugin.SeedOrgAtStart(orgID, summary)
		return
	}
	budgetPlugin.SeedDoubt(orgID, summary)
	orgSpend := summary.Certain().Orgs[orgID]
	budgetPlugin.SeedOrgSpend(orgID, budgetplugin.OrgSpendSummary{
		TotalSpend: orgSpend.TotalSpend,
		PerKey:     orgSpend.PerKey,
		PerUser:    orgSpend.PerUser,
		PerModel:   orgSpend.PerModel,
		PerTeam:    orgSpend.PerTeam,
		PerTag:     orgSpend.PerTag,
	})
	if redisBudgetStore != nil {
		// With the logs in doubt, which no other counter there may have. They stay in it.
		seedRedisSpend(redisBudgetStore.SeedSpend, period, orgID, summary.Orgs[orgID])
	}
}

// seedRedisSpend seeds the levels of an org's spend in Redis with seed.
func seedRedisSpend(seed func(org, level, key, period string, total float64, models map[string]float64) bool, period, orgID string, spend tenant.OrgSpendSummary) {
	seed(orgID, "org", "", period, spend.TotalSpend, spend.PerModel)
	for level, names := range spendLevels(spend) {
		for name, s := range names {
			seed(orgID, level, budgetplugin.RedisLevelKey(name), period, s, nil)
		}
	}
}

// spendLevels is the spend below the org level, by level and key.
func spendLevels(spend tenant.OrgSpendSummary) map[string]map[string]float64 {
	return map[string]map[string]float64{"key": spend.PerKey, "user": spend.PerUser, "team": spend.PerTeam, "tag": spend.PerTag}
}

// seedNodeTracker seeds the node's own budgets (budgets: in the gateway's
// config). They count every org's traffic on the node, so each level is
// seeded once with the spend summed over all the orgs in summary: the org
// level with the orgs' totals, the key, user, team and tag levels with their
// per-key (by name), per-user, per-team and per-tag spend.
//
// period is the period summary was read for: only the levels that count over
// it are seeded.
func seedNodeTracker(tracker *budgetpkg.Tracker, period string, summary *tenant.SpendSummary) {
	node := nodeSpend(summary.Certain())
	if summary.Sure != nil {
		all, now := nodeSpend(summary), time.Now().UTC()
		tracker.SeedDoubt(summary.Doubt, period, "org", "", now, budgetpkg.Spend{Total: all.TotalSpend, Models: all.PerModel})
		for level, spends := range spendLevels(all) {
			for name, spend := range spends {
				tracker.SeedDoubt(summary.Doubt, period, level, name, now, budgetpkg.Spend{Total: spend})
			}
		}
	}
	tracker.SeedSpendFor(period, "org", "", node.TotalSpend, node.PerModel)
	for level, spend := range spendLevels(node) {
		for name, s := range spend {
			tracker.SeedSpendFor(period, level, name, s, nil)
		}
	}
}

// nodeSpend is the spend of all the orgs in summary together.
func nodeSpend(summary *tenant.SpendSummary) tenant.OrgSpendSummary {
	node := tenant.OrgSpendSummary{PerModel: map[string]float64{}, PerKey: map[string]float64{},
		PerUser: map[string]float64{}, PerTeam: map[string]float64{}, PerTag: map[string]float64{}}
	levels := spendLevels(node)
	for _, orgSpend := range summary.Orgs {
		node.TotalSpend += orgSpend.TotalSpend
		for m, s := range orgSpend.PerModel {
			node.PerModel[m] += s
		}
		for level, spend := range spendLevels(orgSpend) {
			for name, s := range spend {
				levels[level][name] += s
			}
		}
	}
	return node
}

// waitForOrgConfigs returns once the tenant store holds an org config, or
// after max.
func waitForOrgConfigs(tenantStore *tenant.Store, max time.Duration) {
	for deadline := time.Now().Add(max); tenantStore.Count() == 0 && time.Now().Before(deadline); {
		time.Sleep(time.Second)
	}
}

// orgBudgetsEnabled reports whether orgID's config, as this node holds it,
// enables budgets.
func orgBudgetsEnabled(tenantStore *tenant.Store, orgID string) bool {
	orgCfg := tenantStore.Get(orgID)
	return orgCfg != nil && orgCfg.Budgets != nil && orgCfg.Budgets.Enabled
}

// buildToolPolicyPlugin builds the tool policy plugin: with the node's policy
// when tool_policy.enabled, and with none of it (orgs' tool_policy only) when
// org configs can arrive. nil when neither applies.
func buildToolPolicyPlugin(cfg *config.Config, tenantStore *tenant.Store) *toolpolicyplugin.Plugin {
	switch {
	case cfg.ToolPolicy.Enabled:
		slog.Info("tool policy enabled",
			"scope", "node+org",
			"allow", len(cfg.ToolPolicy.Allow),
			"deny", len(cfg.ToolPolicy.Deny),
			"max_tools", cfg.ToolPolicy.MaxToolsPerRequest,
		)
		return toolpolicyplugin.New(cfg.ToolPolicy, tenantStore)
	case orgConfigsArrive(cfg):
		slog.Info("tool policy enabled", "scope", "org", "node_rules", false)
		return toolpolicyplugin.New(config.ToolPolicyConfig{}, tenantStore)
	}
	return nil
}

// buildAlertingPlugin builds the alerting plugin: with the node's rules and
// channels when alerting.enabled, and with orgs' rules only when org configs
// can arrive. nil when neither applies. An organization's own channels dial
// through the guarded egress dialer built from mcp.egress.private_allow,
// so an org-set URL on a loopback, private or metadata address is
// refused unless the operator listed it; the operator's own channels are
// built from config.yaml and keep a plain client.
func buildAlertingPlugin(cfg *config.Config, tenantStore *tenant.Store) (*alertplugin.Plugin, error) {
	if !cfg.Alerting.Enabled && !orgConfigsArrive(cfg) {
		return nil, nil
	}
	alertEgress, err := egress.New(egress.Options{PrivateAllow: cfg.MCP.Egress.PrivateAllow})
	if err != nil {
		return nil, err
	}
	var alertManager *alertpkg.Manager
	if cfg.Alerting.Enabled {
		alertManager = alertpkg.NewManager(cfg.Alerting)
		slog.Info("alerting enabled", "scope", "node+org", "rules", alertManager.RuleCount())
	} else {
		slog.Info("alerting enabled", "scope", "org", "node_rules", false)
	}
	plugin := alertplugin.New(alertManager, cfg.Alerting.Enabled, tenantStore, alertEgress)
	// Without Redis this gateway is the only one, and counts every request.
	if !cfg.Redis.Enabled {
		plugin.WatchQuiet(alertplugin.QuietInterval)
	}
	return plugin, nil
}

// chainOrgInvalidators returns one org-config-change callback that runs each
// of fns in order, or nil when there are none.
func chainOrgInvalidators(fns []func(string)) func(string) {
	if len(fns) == 0 {
		return nil
	}
	return func(orgID string) {
		for _, fn := range fns {
			fn(orgID)
		}
	}
}

// orgSectionPlugins maps a pipeline plugin's name to the org config section it
// enforces.
var orgSectionPlugins = map[string]string{
	"alerting":   "alerting",
	"budget":     "budgets",
	"cache":      "cache",
	"ipacl":      "ip_acl",
	"ratelimit":  "rate_limiting",
	"toolpolicy": "tool_policy",
}

// orgSectionsEnforced names, sorted, the org config sections this node
// enforces, read off the plugins the engine runs: each is listed
// when the plugin that reads it is installed. cache is listed only on a node
// with a cache (the cache plugin exists only then), and rate_limiting only
// with the node's rate_limiting switch on, since the rate-limit plugin is
// always installed but applies nothing with the switch off.
func orgSectionsEnforced(plugins []pipeline.Plugin, cfg *config.Config) []string {
	seen := make(map[string]bool, len(orgSectionPlugins))
	for _, p := range plugins {
		section, ok := orgSectionPlugins[p.Name()]
		if !ok || (section == "rate_limiting" && !cfg.RateLimiting.Enabled) {
			continue
		}
		seen[section] = true
	}
	out := make([]string, 0, len(seen))
	for section := range seen {
		out = append(out, section)
	}
	sort.Strings(out)
	return out
}

// warnUnbuiltOptions logs one startup warning naming each configured option
// this build does not act on: an audit sink of type file or webhook (only the
// stdout sink is written), cluster.redis_url (cluster membership is per node
// and the URL is never read) and the ones config.UnappliedSettings names.
// Those configs still start; the warning names the option, never its value (a
// sink URL or a Redis URL can carry a credential). The ones that limit or
// protect something never get here: config.Validate refuses them.
func warnUnbuiltOptions(cfg *config.Config) {
	var unused []string
	for i, sink := range cfg.Audit.Sinks {
		if sink.Type == "file" || sink.Type == "webhook" {
			unused = append(unused, fmt.Sprintf("audit.sinks[%d] (type %s: only the stdout sink is written)", i, sink.Type))
		}
	}
	if cfg.Cluster.RedisURL != "" {
		unused = append(unused, "cluster.redis_url (cluster membership is per node; the URL is not read)")
	}
	unused = append(unused, cfg.UnappliedSettings()...)
	if len(unused) > 0 {
		slog.Warn("configured options not used by this build", "options", unused)
	}
}
