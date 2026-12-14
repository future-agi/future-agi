package main

import (
	"context"
	"flag"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/audit"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/cache"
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
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/sysprompt"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/topic"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/validation"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	alertplugin "github.com/futureagi/agentcc-gateway/internal/plugins/alerting"
	auditplugin "github.com/futureagi/agentcc-gateway/internal/plugins/audit"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	promplugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	toolpolicyplugin "github.com/futureagi/agentcc-gateway/internal/plugins/toolpolicy"
	validationplugin "github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	secretspkg "github.com/futureagi/agentcc-gateway/internal/secrets"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func main() {
	configPath := flag.String("config", "", "Path to config file (YAML/JSON)")
	requireDurableStateStore := flag.Bool("require-durable-state-store", false, "Fail startup unless the shared Redis state store has maxmemory-policy noeviction and AOF persistence enabled")
	flag.Parse()

	// Also check env var for config path.
	if *configPath == "" {
		*configPath = os.Getenv("AGENTCC_CONFIG_FILE")
	}

	// Load configuration.
	cfg, err := config.Load(*configPath)
	if err != nil {
		slog.Error("failed to load config", "error", err)
		os.Exit(1)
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

	// Create tenant store (per-org config isolation).
	tenantStore := tenant.NewStore()

	// Initialize shared Redis client for multi-replica state (rate limits,
	// budgets, credits, run charges, batches, cluster) and run one durability
	// probe naming each dependent store. Defaults to warn-only unless
	// redis.require_durable / --require-durable-state-store is enabled.
	redisPrefix := cfg.Redis.Prefix
	if redisPrefix == "" {
		redisPrefix = "agentcc:"
	}
	requireDurable := cfg.Redis.RequireDurable || *requireDurableStateStore
	sharedRedis, err := initSharedRedisState(context.Background(), cfg, requireDurable, redisstate.NewClient)
	if err != nil {
		slog.Error("shared redis state initialization failed", "error", err)
		os.Exit(1)
	}
	redisClient := sharedRedis.client
	redisBudgetStore := sharedRedis.budgetStore
	redisCreditStore := sharedRedis.creditStore
	redisDurability := sharedRedis.durability

	// Create the keystore even when request auth is disabled. Admin key
	// lifecycle routes still need a store, while /v1 auth remains controlled
	// by cfg.Auth.Enabled.
	keyStore := auth.NewKeyStore(cfg.Auth)
	if redisCreditStore != nil {
		keyStore.SetLegacyConfigBalanceCheck(legacyConfigBalanceCheck(redisCreditStore))
	}
	var plugins []pipeline.Plugin

	// Create IP ACL plugin (priority 10: runs before auth). It is always
	// registered: an org's own ip_acl applies whether or not the global list
	// is enabled, and the plugin checks the global list only when it is.
	ipaclPlugin := ipaclplugin.New(cfg.IPACL, tenantStore)
	plugins = append(plugins, ipaclPlugin)
	if cfg.IPACL.Enabled {
		slog.Info("ip acl enabled", "allow_rules", ipaclPlugin.AllowCount(), "deny_rules", ipaclPlugin.DenyCount())
	}

	if cfg.Auth.Enabled {
		plugins = append(plugins, authplugin.New(keyStore, true))
		slog.Info("auth enabled", "config_keys", keyStore.Count())
	}

	// Control plane sync runs in the background (started below, next to the
	// periodic sync) and never blocks startup. The gateway serves immediately
	// with config.yaml keys, then picks up Django-managed keys and org configs
	// as soon as the backend is reachable.
	if cfg.ControlPlane.URL != "" {
		slog.Info("control plane sync enabled",
			"interval", cfg.ControlPlane.SyncInterval.String(),
			"startup_sync", cfg.ControlPlane.SyncOnStartup,
		)
	}

	// Create RBAC plugin.
	if cfg.RBAC.Enabled {
		rbacStore := rbac.NewStore(cfg.RBAC)
		plugins = append(plugins, rbacplugin.New(rbacStore, true))
		slog.Info("rbac enabled",
			"roles", len(cfg.RBAC.Roles),
			"teams", len(cfg.RBAC.Teams),
			"default_role", cfg.RBAC.DefaultRole,
		)
	}

	// Create budget plugin. It is always registered: an org's own budgets
	// apply whether or not the global budgets are enabled, and the plugin
	// checks the global levels only when they are.
	var budgetPlugin *budgetplugin.Plugin
	var startupRestore *budgetplugin.StartupRestore
	{
		tracker := budgetpkg.NewTracker(cfg.Budgets)
		pricing := budgetplugin.NewPricingLookup(cfg.CostTracking.CustomPricing)
		budgetPlugin = budgetplugin.New(tracker, pricing, cfg.Budgets.Enabled, tenantStore)
		sharedGlobal := false
		if redisBudgetStore != nil {
			budgetPlugin.SetRedisBudget(redisBudgetStore)
			// Global levels join the shared ledger only when video is on, so
			// video reservations and ordinary spend count against one ceiling.
			// Without video, global levels stay pod-local as before.
			if cfg.Budgets.Enabled && cfg.Video.Enabled {
				budgetPlugin.ShareGlobalBudgets()
				sharedGlobal = true
			}
		}
		plugins = append(plugins, budgetPlugin)
		if cfg.Budgets.Enabled {
			slog.Info("budgets enabled", "default_period", cfg.Budgets.DefaultPeriod, "redis", redisBudgetStore != nil, "shared_global_levels", sharedGlobal)
		}

		// Seed budget counters from historical spend in Postgres (with retry).
		// Org budgets need it even when global budgets are off.
		if cfg.ControlPlane.URL != "" {
			startupRestore = budgetPlugin.NewStartupRestore()
			startupRestore.SetReseedLoader(func(period string) *tenant.SpendSummary {
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				summary, err := tenant.SyncSpendFromControlPlane(ctx, cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, period)
				if err != nil {
					slog.Warn("org budget startup reseed failed", "period", period, "error", err)
					return nil
				}
				return summary
			})
			go func() {
				period := budgetpkg.CanonicalPeriod(cfg.Budgets.DefaultPeriod)
				load := func(period string) *tenant.SpendSummary {
					return loadSpendSummary(cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, period)
				}
				// loadSpendSummary retries with backoff and returns nil once
				// retries are exhausted; Restore(nil) then releases the waiting
				// orgs with counters at zero. Restore runs once, before any
				// second load, so tenant restores are not delayed by it.
				summary := load(period)
				// Tenant counters (including Redis) wait for config in startupRestore.
				startupRestore.Restore(summary)
				// The global levels are seeded only when they are enabled, so
				// no second summary is loaded for them otherwise.
				if !cfg.Budgets.Enabled {
					return
				}
				// The global org level is one counter for all orgs: seed it with
				// their summed spend over its own period. seedGlobalOrgSpend skips
				// a nil summary and one that is not for the current window.
				if org := cfg.Budgets.Org; org != nil {
					globalPeriod, globalSummary := period, summary
					if org.Period != "" && budgetpkg.CanonicalPeriod(org.Period) != period {
						globalPeriod = budgetpkg.CanonicalPeriod(org.Period)
						globalSummary = load(globalPeriod)
					}
					// The tracker keys the org level by its configured period
					// name, with the same fallbacks as NewTracker.
					levelPeriod := org.Period
					if levelPeriod == "" {
						levelPeriod = cfg.Budgets.DefaultPeriod
					}
					if levelPeriod == "" {
						levelPeriod = "monthly"
					}
					seedGlobalOrgSpend(tracker, globalPeriod, levelPeriod, globalSummary)
				}
			}()
		}
	}

	// Create quota enforcement plugin (free tier gateway request limits).
	if redisClient != nil {
		plugins = append(plugins, quotaplugin.New(redisClient.Redis(), true))
		slog.Info("quota enforcement enabled")
	}

	// Create guardrail plugin.
	var grEngine *guardrails.Engine
	var policyStore *policy.Store
	var onOrgConfigChange func(string) // called when an org config changes (e.g. invalidate guardrail cache)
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
				guardrailRegistry[rule.Name] = webhook.New(rule.Name, rule.Config)
				slog.Info("registered webhook guardrail", "name", rule.Name)
			} else if expression.IsExpressionConfig(rule.Config) {
				guardrailRegistry[rule.Name] = expression.New(rule.Name, rule.Config)
				slog.Info("registered expression guardrail", "name", rule.Name)
			} else if futureagi.IsFutureAGIConfig(rule.Config) {
				guardrailRegistry[rule.Name] = futureagi.New(rule.Name, rule.Config)
				slog.Info("registered futureagi guardrail", "name", rule.Name)
			} else if toolperm.IsToolPermConfig(rule.Config) {
				guardrailRegistry[rule.Name] = toolperm.New(rule.Name, rule.Config)
				slog.Info("registered tool permission guardrail", "name", rule.Name)
			} else if mcpsec.IsMCPSecConfig(rule.Config) {
				guardrailRegistry[rule.Name] = mcpsec.New(rule.Name, rule.Config)
				slog.Info("registered MCP security guardrail", "name", rule.Name)
			} else if external.IsExternalProviderConfig(rule.Config) {
				guardrailRegistry[rule.Name] = external.New(rule.Name, rule.Config)
				slog.Info("registered external guardrail", "name", rule.Name, "provider", rule.Config["provider"])
			}
		}

		grEngine = guardrails.NewEngine(cfg.Guardrails, guardrailRegistry)

		// Build per-key guardrail policy store.
		policyStore = policy.NewStore()
		if keyStore != nil {
			registerConfigKeyPolicies(policyStore, keyStore, cfg.Auth.Keys)
		}

		// Dynamic factory creates guardrails from org config for managed mode.
		// Org config is not the operator's: checks that call out are built
		// with the ForOrg constructors, which read nothing from the gateway's
		// environment and connect only to addresses netguard allows. Private
		// addresses follow the org provider setting
		// (AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS); loopback never passes.
		orgAllowPrivate := cfg.OrgProviders.AllowPrivateURLs
		// The platform's own evaluation API, which the control plane names in
		// an organization's Future AGI check (see OrgProvidersConfig).
		platformEvalOrigins := append([]string{cfg.ControlPlane.URL}, cfg.OrgProviders.PlatformEvalOrigins...)
		dynamicFactory := func(name string, cfg map[string]interface{}) guardrails.Guardrail {
			switch name {
			case "pii-detection":
				return pii.New(cfg)
			case "content-moderation":
				return contentmod.New(cfg)
			case "keyword-blocklist":
				return blocklist.New(cfg)
			case "input-validation":
				return validation.New(cfg)
			case "prompt-injection":
				return injection.New(cfg)
			case "secret-detection":
				return secrets.New(cfg)
			case "topic-restriction":
				return topic.New(cfg)
			case "language-detection":
				return language.New(cfg)
			case "system-prompt-protection":
				return sysprompt.New(cfg)
			case "hallucination-detection":
				return hallucination.New(cfg)
			case "data-leakage-prevention":
				return leakage.New(cfg)
			case "indirect-prompt-injection":
				if g := newIndirectGuardrail(cfg); g != nil {
					return g
				}
			}
			if futureagi.IsFutureAGIConfig(cfg) {
				return futureagi.NewForOrg(name, cfg, orgAllowPrivate, platformEvalOrigins...)
			}
			if webhook.IsWebhookConfig(cfg) {
				return webhook.NewForOrg(name, cfg, orgAllowPrivate)
			}
			if expression.IsExpressionConfig(cfg) {
				return expression.New(name, cfg)
			}
			if toolperm.IsToolPermConfig(cfg) {
				return toolperm.New(name, cfg)
			}
			if mcpsec.IsMCPSecConfig(cfg) {
				return mcpsec.New(name, cfg)
			}
			if external.IsExternalProviderConfig(cfg) {
				return external.NewForOrg(name, cfg, orgAllowPrivate)
			}
			return nil
		}

		guardrailPlugin = guardrails.NewPlugin(grEngine, guardrailRegistry, dynamicFactory, policyStore, tenantStore)
		plugins = append(plugins, guardrailPlugin)
		onOrgConfigChange = func(orgID string) {
			guardrailPlugin.InvalidateDynamicCache(orgID)
			if budgetPlugin != nil {
				budgetPlugin.InvalidateOrg(orgID)
			}
		}
		slog.Info("guardrails enabled",
			"pre_guardrails", grEngine.PreCount(),
			"post_guardrails", grEngine.PostCount(),
			"registry_size", len(guardrailRegistry),
		)
	}

	// Ensure budget invalidation is wired even when guardrails are disabled.
	if onOrgConfigChange == nil && budgetPlugin != nil {
		onOrgConfigChange = func(orgID string) {
			budgetPlugin.InvalidateOrg(orgID)
		}
	}

	// Create tool policy plugin (priority 140: after auth, before validation).
	if cfg.ToolPolicy.Enabled {
		plugins = append(plugins, toolpolicyplugin.New(cfg.ToolPolicy, tenantStore))
		slog.Info("tool policy enabled",
			"allow", len(cfg.ToolPolicy.Allow),
			"deny", len(cfg.ToolPolicy.Deny),
			"max_tools", cfg.ToolPolicy.MaxToolsPerRequest,
		)
	}

	// Create cache plugin with pluggable backend.
	if cfg.Cache.Enabled {
		cacheBackend, err := cache.NewBackend(cfg.Cache)
		if err != nil {
			slog.Error("failed to create cache backend", "error", err)
			os.Exit(1)
		}
		cachePlugin := cacheplugin.New(cacheBackend, cfg.Cache.DefaultTTL)
		// Requests on keys with guardrail key policies get their own entries.
		cachePlugin.SetTenantStore(tenantStore)
		if guardrailPlugin != nil {
			// Key policies are also read from the org revision the
			// guardrails serve each request, which can lag the store.
			cachePlugin.SetKeyPolicySelection(guardrailPlugin)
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
				"threshold", cfg.Cache.Semantic.Threshold,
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
	plugins = append(plugins, ratelimitplugin.New(cfg.RateLimiting, keyStore, rateLimiter))

	// Create model metadata database (shared between plugins and server).
	var sharedModelDB atomic.Pointer[modeldb.ModelDB]
	catalogue := modeldb.NewCatalogue(&sharedModelDB, server.ConvertModelOverrides(cfg.ModelDatabase.Overrides))
	slog.Info("model database initialized", "source", modeldb.SourceBundled, "models", sharedModelDB.Load().Count())
	modelDBGetter := func() *modeldb.ModelDB { return sharedModelDB.Load() }

	// Create model validation plugin (priority 150: after auth, before cache).
	if cfg.ModelDatabase.IsValidationEnabled() {
		plugins = append(plugins, validationplugin.New(true, modelDBGetter))
		slog.Info("model validation enabled")
	}

	// Create cost tracking plugin.
	costPlugin := costplugin.New(cfg.CostTracking.Enabled, modelDBGetter, tenantStore, cfg.CostTracking.AliasCostFactors)
	plugins = append(plugins, costPlugin)

	// Create credits plugin for managed keys with optional Redis backend.
	if keyStore != nil {
		creditsPlugin := creditsplugin.New(true, keyStore)
		if redisCreditStore != nil {
			creditsPlugin.SetRedisCredit(redisCreditStore)

			// Seed Redis credit balances from local keystore (Postgres-sourced).
			// Uses SETNX so it won't overwrite if another replica already seeded.
			seeded := 0
			for _, k := range keyStore.List() {
				if !k.IsManaged() {
					continue
				}
				micros := k.BalanceMicros()
				if micros <= 0 {
					continue
				}
				if redisCreditStore.SeedBalance(k.ID, micros) {
					seeded++
				}
			}
			if seeded > 0 {
				slog.Info("seeded credit balances into redis", "count", seeded)
			}
		}
		plugins = append(plugins, creditsPlugin)
	}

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
	if cfg.ControlPlane.URL != "" && cfg.Logging.RequestLogging.Enabled {
		flushInterval := 5 * time.Second
		if cfg.Logging.RequestLogging.FlushInterval > 0 {
			flushInterval = cfg.Logging.RequestLogging.FlushInterval
		}
		maxBuffered := 5000
		webhookURL := loggingplugin.FormatLogsWebhookURL(cfg.ControlPlane.URL)
		logFlusher := loggingplugin.NewLogFlusher(webhookURL, cfg.ControlPlane.WebhookSecret, flushInterval, maxBuffered)
		loggingPlugin.SetFlusher(logFlusher)
		go logFlusher.Run(context.Background())
		slog.Info("log flusher enabled",
			"flush_interval", flushInterval.String(),
			"max_buffered", maxBuffered,
			"webhook_url", webhookURL,
			"webhook_secret_set", cfg.ControlPlane.WebhookSecret != "",
		)
	}

	// Create audit plugin.
	var auditPlugin *auditplugin.Plugin
	if cfg.Audit.Enabled {
		auditLogger := audit.NewLogger(cfg.Audit)
		auditPlugin = auditplugin.New(auditLogger, true)
		plugins = append(plugins, auditPlugin)
		slog.Info("audit logging enabled", "sinks", len(cfg.Audit.Sinks))
	}

	// Create alerting plugin.
	var alertingPlugin *alertplugin.Plugin
	if cfg.Alerting.Enabled {
		alertManager := alertpkg.NewManager(cfg.Alerting)
		alertingPlugin = alertplugin.New(alertManager, true, tenantStore)
		alertingPlugin.AllowPrivateURLs(cfg.OrgProviders.AllowPrivateURLs)
		plugins = append(plugins, alertingPlugin)
		slog.Info("alerting enabled", "rules", alertManager.RuleCount())
	}

	// The logging plugin is deliberately absent here: its redactor cache moved
	// onto tenantStore, which invalidates itself on every config change. The
	// ip_acl plugin is always registered, so its cached org lists are dropped
	// whichever of guardrails, budgets and alerting are enabled.
	prevOnOrgConfigChange := onOrgConfigChange
	onOrgConfigChange = func(orgID string) {
		if prevOnOrgConfigChange != nil {
			prevOnOrgConfigChange(orgID)
		}
		ipaclPlugin.InvalidateOrg(orgID)
		if alertingPlugin != nil {
			alertingPlugin.InvalidateOrg(orgID)
		}
		if startupRestore != nil {
			seededPeriod, restored := startupRestore.ConfigChangedWithRestoreState(orgID)
			if restored && cfg.ControlPlane.URL != "" {
				go budgetPlugin.ReseedOrg(orgID, seededPeriod, func(period string) *tenant.SpendSummary {
					ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
					defer cancel()
					summary, err := tenant.SyncSpendFromControlPlane(ctx, cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, period)
					if err != nil {
						slog.Warn("org budget reseed failed", "org_id", orgID, "period", period, "error", err)
						return nil
					}
					return summary
				})
			}
		}
	}

	// Create Prometheus metrics registry and plugin.
	var metricsRegistry *metrics.Registry
	if cfg.Prometheus.Enabled {
		metricsRegistry = metrics.NewRegistry()
		reg := metricsRegistry
		budgetpkg.SetUnknownPeriodObserver(func(level string) {
			// Only known scope levels become label values, so the series stay bounded.
			switch level {
			case "org", "team", "user", "key", "tag", "global_org", "global_team", "global_user", "global_key", "global_tag":
			default:
				level = "other"
			}
			reg.CounterInc("agentcc_budget_unknown_period_total", "Budget counter accesses whose period name was not recognised and was treated as monthly", map[string]string{"level": level})
		})
		plugins = append(plugins, promplugin.New(metricsRegistry, true))
		slog.Info("prometheus metrics enabled")
		// Before the server starts and before the change callback is
		// registered, so no request or reload runs while it is set.
		if guardrailPlugin != nil {
			guardrailPlugin.SetMetrics(metricsRegistry)
		}
		if redisDurability != nil {
			metricsRegistry.RecordStateStoreDurability(redisDurability.Stores, string(redisDurability.Status), redisDurability.Durable)
		}
	}

	// Create OTel plugin.
	var otelPlugin *otelplugin.Plugin
	if cfg.OTel.Enabled {
		otelPlugin = otelplugin.New(cfg.OTel)
		otelPlugin.SetTenantStore(tenantStore)
		otelPlugin.SetRedactor(globalRedactor)
		plugins = append(plugins, otelPlugin)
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
	srv := server.NewWithStartupContext(lifetime, cfg, *configPath, registry, engine, keyStore, grEngine, policyStore, metricsRegistry, &sharedModelDB, tenantStore, onOrgConfigChange, redisClient)
	costPlugin.SetPriceTables(srv.ServedPriceTableName)
	costPlugin.SetReportedCostVendors(srv.ReportedCostVendor)
	srv.SetCatalogue(catalogue)
	srv.SetTelemetryDropSources(func() int64 { return loggingPlugin.Dropped() })
	if metricsRegistry != nil {
		metricsRegistry.RegisterCounterFunc(
			"agentcc_log_flusher_dropped_records_total",
			"Total request log records dropped by the webhook log flusher",
			func() int64 { return loggingPlugin.Dropped() },
		)
	}
	if redisDurability != nil {
		srv.SetStateStoreDurability(redisDurability)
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

	// Background context for all sync + pub/sub goroutines. Cancelled on shutdown.
	syncCtxBg, syncCancelBg := context.WithCancel(context.Background())

	// Fetch a newer pricing catalogue in the background; boot never waits on it.
	if syncer := modeldb.NewSyncer(catalogue, cfg.ModelDatabase.CatalogueURL, cfg.ModelDatabase.CatalogueSyncInterval); syncer != nil {
		go syncer.Run(syncCtxBg)
	} else {
		slog.Info("model catalogue sync off; pricing from the bundled catalogue")
	}

	// Set up Redis pub/sub for multi-replica key revocation.
	// When one replica revokes a key, all others revoke it immediately
	// instead of waiting for the next periodic sync (up to 15s).
	if redisClient != nil && keyStore != nil {
		broadcaster := redisstate.NewKeyRevocationBroadcaster(redisClient)
		srv.SetKeyRevocationPublisher(broadcaster)

		// Start subscriber goroutine — listens for revocations from other replicas.
		go broadcaster.Subscribe(syncCtxBg, func(keyID string) {
			keyStore.Revoke(keyID)
		})
		slog.Info("key revocation pub/sub enabled")
	}

	// Control plane sync: the startup sync retries until the backend answers
	// (it can take minutes on a first boot), next to the periodic re-sync if
	// an interval is set. Do NOT add another ticker.
	if cfg.ControlPlane.URL != "" {
		go tenant.RunControlPlaneSync(syncCtxBg, cfg.ControlPlane.SyncOnStartup, cfg.ControlPlane.SyncInterval,
			cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken, tenantStore, keyStore)
	}

	// Handle shutdown signals.
	shutdownDone := make(chan struct{})
	go func() {
		defer close(shutdownDone)
		<-lifetime.Done()
		stopSignals() // restore default handling for the next signal
		slog.Info("received shutdown signal")

		// Stop control plane sync.
		syncCancelBg()

		shutdownCtx, cancel := context.WithTimeout(context.Background(), cfg.Server.ShutdownTimeout)
		defer cancel()

		// When requests outlast shutdown_timeout, still deliver what is
		// buffered below, then exit 1.
		shutdownErr := srv.Shutdown(shutdownCtx)
		if shutdownErr != nil {
			slog.Error("shutdown error", "error", shutdownErr)
		}

		// Drain buffered trace records and deliver the buffered request logs.
		loggingPlugin.Close()
		if auditPlugin != nil {
			auditPlugin.Close()
		}
		if otelPlugin != nil {
			otelPlugin.Close()
		}
		if redisClient != nil {
			redisClient.Close()
		}
		if shutdownErr != nil {
			os.Exit(1)
		}
	}()

	if lifetime.Err() == nil {
		if err := srv.Start(); err != nil {
			slog.Error("server error", "error", err)
			os.Exit(1)
		}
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
	slog.SetDefault(slog.New(handler))
}
