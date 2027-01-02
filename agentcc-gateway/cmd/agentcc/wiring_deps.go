package main

import (
	"context"
	"fmt"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolcatalog"
)

// wiringDeps is what the per-concern wiring_<concern>.go files share. Each
// file's init runs once, in wiringOrder, while main is still assembling the
// pipeline: it may append the plugins it owns to plugins, and register work
// that needs the running server with afterServer. engine, server, handlers
// and ctx are set only once those callbacks run.
type wiringDeps struct {
	cfg            *config.Config
	registry       *providers.Registry
	redis          *redisstate.Client // nil without Redis
	stateRedis     *redisstate.Client // redis's pool with the state stores' own breaker; nil without Redis
	stateRoot      *statedir.Root     // nil when Redis keeps state or state_dir is unset/unusable
	keyStore       *auth.KeyStore
	tenantStore    *tenant.Store
	catalogStore   *catalog.Store
	catalogSources []catalog.Source
	creditStore    *redisstate.CreditStore // nil without Redis
	quota          *quotaplugin.Plugin     // nil without Redis

	// plugins is the pipeline being assembled; inits append to it.
	plugins []pipeline.Plugin

	// orgLedger holds the org balances managed requests draw on (credits).
	orgLedger *creditsplugin.OrgLedger
	// creditsPlugin owns managed-key credit buffers drained during graceful shutdown.
	creditsPlugin *creditsplugin.Plugin
	// mcpCreditsDrain flushes pending MCP settlements before Redis closes on shutdown.
	mcpCreditsDrain func(context.Context) (before, remaining int)
	// capabilitySettlementsDrain flushes pending capability settlements before Redis closes on shutdown.
	capabilitySettlementsDrain func(context.Context) (before, remaining int)
	// spendGuard is the managed spend velocity/anomaly guard (spendguard).
	spendGuard *spendguard.Guard
	// keyScopeSpend tracks scoped-key spend budgets (keyscope).
	keyScopeSpend *ks.Spend

	// toolCatalog is the tool catalog when tools.enabled is set, nil
	// otherwise: the capability step sets it, and later steps read it (the
	// org config handlers get it; the MCP billing step reuses it).
	toolCatalog *toolcatalog.Catalog

	// connectorCatalog is the connector catalog (the embedded bundle, or
	// connectors.catalog_dir): the connectors step sets it, the MCP pool and
	// the org config handlers place a catalog_ref server's credential by it.
	connectorCatalog    credtemplate.Catalog
	connectorManifest   *manifest.Catalog
	triggerControlPlane server.ConnectorTriggerControlPlane

	// Injected dependencies: seedInjected sets their
	// safe defaults before the inits run; the providing lane overwrites its
	// field in its init or an afterServer callback; main hands them to the
	// handlers once every afterServer callback has run. Consumers never
	// import the provider.
	prices      models.PriceLookup                // the catalog, then the pricing sources
	priced      func(endpoint, model string) bool // the cost plugin
	modelHealth routing.ModelHealthReader         // the routing health monitor
	events      models.EventSink                  // the log flusher

	// Set before the afterServer callbacks run. main remains the OTel shutdown owner.
	alertSender *alertpkg.Sender
	otelPlugin  *otelplugin.Plugin
	metrics     *metrics.Registry
	engine      *pipeline.Engine
	server      *server.Server
	handlers    *server.Handlers
	ctx         context.Context // cancelled when shutdown begins

	step    string // the init running now, for error messages
	pending []pendingWiring
}

type pendingWiring struct {
	step string
	fn   func() error
}

// seedInjected sets every injected dependency to its safe default: prices
// from the model database, no model health, and events dropped until the log
// flusher takes them.
func (d *wiringDeps) seedInjected(modelDB func() *modeldb.ModelDB) {
	d.prices = server.ModelDBPriceLookup(modelDB, func(providerID string) string {
		if d.handlers == nil {
			return ""
		}
		return d.handlers.ConfigPriceTable(providerID)
	})
	d.priced = server.ModelDBPriced(modelDB)
	d.modelHealth = routing.NoModelHealth
	d.events = models.DiscardEvents
}

// defaultRedisKeyPrefix is the Redis key prefix when redis.prefix is unset.
const defaultRedisKeyPrefix = "agentcc:"

// redisKeyPrefix is the prefix the gateway's Redis state keys carry:
// redis.prefix, else defaultRedisKeyPrefix. The budget, credit and
// rate-limit stores add their own segment after it; the agent-signal store
// uses it as is.
func redisKeyPrefix(cfg *config.Config) string {
	if cfg == nil || cfg.Redis.Prefix == "" {
		return defaultRedisKeyPrefix
	}
	return cfg.Redis.Prefix
}

// injected is what the handlers read the injected dependencies from.
func (d *wiringDeps) injected() server.InjectedDeps {
	return server.InjectedDeps{Prices: d.prices, Priced: d.priced, ModelHealth: d.modelHealth, Events: d.events}
}

// afterServer registers fn to run once the server is built.
func (d *wiringDeps) afterServer(fn func() error) {
	d.pending = append(d.pending, pendingWiring{d.step, fn})
}

// wiringStep is one wiring_<concern>.go file's init.
type wiringStep struct {
	name string
	init func(d *wiringDeps) error
}

// wiringOrder is the order main runs the wiring inits in. Each concern's lane
// owns its wiring_<concern>.go file; adding a concern here is an integrator
// change.
var wiringOrder = []wiringStep{
	{"catalog", initCatalog},
	{"modelhealth", initModelHealth},
	{"pricing", initPricing},
	{"credits", initCredits},
	{"outcomes", initOutcomes},
	{"agentbudget", initAgentBudget},
	{"keyscope", initKeyScope},
	{"spendguard", initSpendGuard},
	{"idempotency", initIdempotency},
	{"generation", initGeneration},
	{"telemetry", initTelemetry},
	{"promptcache", initPromptCache},
	{"selector", initSelector},
	{"runtimeauth", initRuntimeAuth},
	{"toolcallguard", initToolCallGuard},
	{"routing_options", initRoutingOptions},
	{"privacy", initPrivacy},
	{"capability", initCapability},
	{"connectors", initConnectors},
	{"mcp", initMCP},
	{"connector_triggers", initConnectorTriggers},
}

// runWiring runs each step's init once, in order, and stops at the first
// error.
func runWiring(d *wiringDeps, steps []wiringStep) error {
	for _, s := range steps {
		d.step = s.name
		if err := s.init(d); err != nil {
			return fmt.Errorf("wiring %s: %w", s.name, err)
		}
	}
	return nil
}

// startServerWiring runs the afterServer callbacks, in registration order,
// once engine, server, handlers and ctx are set. It stops at the first error.
func (d *wiringDeps) startServerWiring() error {
	for _, p := range d.pending {
		if err := p.fn(); err != nil {
			return fmt.Errorf("wiring %s: %w", p.step, err)
		}
	}
	d.pending = nil
	return nil
}
