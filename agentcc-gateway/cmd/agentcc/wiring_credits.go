package main

import (
	"context"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// initCredits builds the managed-credit ledger managed requests are held on
// and the credits plugin that holds, settles and voids them (and debits
// managed keys' own balances), and installs the plugin as the request path's
// billing hooks once the server is built.
func initCredits(d *wiringDeps) error {
	// Built here, not in an afterServer callback: initCatalog's callback,
	// registered earlier, hands d.orgLedger to EnableManaged.
	d.orgLedger = newOrgLedger(d)

	if d.keyStore == nil {
		return nil
	}
	plugin := creditsplugin.New(true, d.keyStore)
	d.creditsPlugin = plugin
	if spool := newSettlementSpool(d, "managed_credits"); spool != nil {
		plugin.SetSettlementStore(spool)
	}
	if d.redis != nil && len(d.catalogSources) > 0 && strings.TrimSpace(os.Getenv(envSettlementSpoolDir)) == "" {
		slog.Warn("settlements that Redis did not take are kept in the temporary folder: set " + envSettlementSpoolDir +
			" to a folder that outlives the gateway")
	}
	m := d.cfg.Managed
	plugin.SetSettings(creditsplugin.Settings{
		MarkupPercent:              m.MarkupPercent,
		HoldTTL:                    m.HoldTTL,
		ReserveDefaultOutputTokens: m.ReserveDefaultOutputTokens,
		DefaultMaxOutputTokens:     m.DefaultMaxOutputTokens,
		UnpricedReserveUSD:         m.UnpricedReserveUSD,
		AccountMissingRetryAfter:   m.AccountMissingRetryAfter,
		GrantOnlyCredits:           m.GrantOnlyCredits,
	})
	plugin.SetMaxCallTime(longestCall(d.cfg))
	plugin.SetOrgLedger(d.orgLedger, d.cfg.Managed.RequireCredits)
	if d.creditStore != nil {
		plugin.SetRedisCredit(d.creditStore)
		plugin.SeedKeyBalances()
	} else {
		warnBalancesInMemory(d.keyStore)
	}
	d.plugins = append(d.plugins, plugin)

	d.afterServer(func() error {
		h := d.handlers
		// Read per call: main installs the injected prices only after every
		// afterServer callback has run.
		plugin.SetPrices(func(providerID, model, endpointID string) (models.PriceCard, bool) {
			return h.Deps().Prices(providerID, model, endpointID)
		})
		plugin.SetOwnKeyPrices(h.OwnKeyHoldPrice)
		plugin.SetMaxOutput(func(providerID, model string) int {
			return maxOutputOf(h.ModelDB(), providerID, model)
		})
		plugin.SetOrgMaxTokens(h.OrgDefaultMaxTokensEstimate)
		plugin.SetContextLength(h.ManagedContextLength)
		plugin.SetNoFiles(h.ManagedNoFiles)
		h.SetBilling(plugin)
		plugin.StartSettlementReplay(d.ctx)
		if d.redis != nil && len(d.catalogSources) > 0 { // else no stream waits for its cost
			plugin.SetLateCosts(lateCosts(d)) // main starts its worker
		}
		if len(d.catalogSources) > 0 {
			slog.Info("managed models enabled", "providers", len(d.catalogSources),
				"markup_percent", m.MarkupPercent, "require_credits", m.RequireCredits, "ledger", ledgerName(d.orgLedger))
		}
		return nil
	})
	return nil
}

// lateCosts is how a stream that ended before its provider told the cost waits for it.
// Call it when every plugin that counts a call after credits exists.
func lateCosts(d *wiringDeps) creditsplugin.LateCosts {
	s := d.cfg.Managed.StoppedStreams
	late := creditsplugin.LateCosts{
		Store:   redisstate.NewFinalCostStore(d.redis, ""),
		Limits:  finalcost.Limits{Pending: s.MaxPending, PendingPerOrg: s.MaxPendingPerOrg},
		Lookups: s.CostLookups, MaxLookups: s.MaxLookups,
		Cost: func(ctx context.Context, rec finalcost.Record) (int64, error) {
			return d.registry.GenerationCost(ctx, rec.Provider, models.CostLookup{GenerationID: rec.GenerationID, Credential: rec.Credential})
		},
		Payer: d.handlers.LateCostPayer, Log: d.handlers.LogLateCost,
		Marks: redisstate.NewCallMarkStore(d.redis, ""), Connections: d.redis.PoolSize(),
	}
	for _, p := range d.plugins {
		if pricer, ok := p.(interface {
			FinalizeRequest(*models.RequestContext)
		}); ok {
			late.Price = pricer.FinalizeRequest
		}
		if b, ok := p.(finalcost.Booker); ok {
			late.Bookers = append(late.Bookers, b)
		}
	}
	return late
}

// newOrgLedger chooses the managed-credit ledger once, at startup: Redis
// when it is configured (keys mc:{<org>}:..., which the drain reads, with no
// prefix); the in-memory ledger only with managed.require_redis=false
// (tests); otherwise a ledger that fails closed, so managed traffic gets 503
// managed_billing_unavailable (decision 6). Nothing falls back silently.
func newOrgLedger(d *wiringDeps) *creditsplugin.OrgLedger {
	switch {
	case d.redis != nil:
		checkSettlementRedisEviction(d.redis)
		store := redisstate.NewManagedCreditStore(d.redis, "")
		store.SetMaxOverdraftMicros(billing.USDToMicros(d.cfg.Managed.MaxOverdraftUSD))
		return creditsplugin.NewOrgLedger(store)
	case !d.cfg.Managed.RequireRedis:
		mem := billing.NewMemoryLedger()
		mem.SetMaxOverdraftMicros(billing.USDToMicros(d.cfg.Managed.MaxOverdraftUSD))
		slog.Warn("managed credits are held in this replica's memory (managed.require_redis=false): for tests only")
		return creditsplugin.NewOrgLedger(mem)
	default:
		if len(d.catalogSources) > 0 {
			slog.Error("managed billing has no Redis and managed.require_redis is on: managed requests will get 503 managed_billing_unavailable")
		}
		return creditsplugin.NewUnavailableOrgLedger()
	}
}

func ledgerName(l *creditsplugin.OrgLedger) string {
	if k := l.Kind(); k != "" {
		return k
	}
	return "unavailable"
}

// warnBalancesInMemory says, on a gateway without Redis, that its prepaid keys forget
// what they spent.
func warnBalancesInMemory(keys *auth.KeyStore) {
	prepaid := 0
	for _, key := range keys.List() {
		if key.IsManaged() && key.BalanceMicros() > 0 {
			prepaid++
		}
	}
	if prepaid > 0 {
		slog.Warn("Prepaid keys without Redis start again at credit_balance after every restart, and top-ups are lost. "+
			"Set AGENTCC_REDIS_ADDRESS to keep their balances.", "prepaid_keys", prepaid)
	}
}

const envSettlementSpoolDir = "AGENTCC_SETTLEMENT_SPOOL_DIR"

// newSettlementSpool returns a local-disk durable spool for failed settlements.
// Uses AGENTCC_SETTLEMENT_SPOOL_DIR when configured, or a default temp spool
// path when running with Redis so failed settlements survive both Redis
// outages and gateway restarts without colliding across in-memory unit tests.
func newSettlementSpool(d *wiringDeps, subdir string) billing.PendingSettlementStore {
	base := strings.TrimSpace(os.Getenv(envSettlementSpoolDir))
	if base == "" {
		if d == nil || d.redis == nil {
			return nil
		}
		base = filepath.Join(os.TempDir(), "agentcc-gateway-settlement-spool")
	}
	spool, err := billing.NewFileSettlementSpool(filepath.Join(base, subdir))
	if err != nil {
		slog.Warn("settlement spool unavailable; falling back to in-memory retry queue",
			"component", subdir, "dir", base, "error", err)
		return nil
	}
	return spool
}

// warnEvictableSettlementRedis warns when the settlement Redis may evict the
// managed-credit outbox or dead-letter keys: an allkeys-* maxmemory-policy
// can drop an unacknowledged settlement record, which no replay can bring
// back. policy reads CONFIG GET maxmemory-policy; an error (managed Redis
// often denies CONFIG) never warns, and startup needs no administrative
// privilege. volatile-* only evicts keys with a TTL, which the outbox and
// dead-letter keys do not have.
func warnEvictableSettlementRedis(policy func() (string, error), warn func(string)) {
	p, err := policy()
	if err != nil || !strings.HasPrefix(p, "allkeys-") {
		return
	}
	warn("the managed-credit outbox and dead-letter keys can be evicted under maxmemory-policy " + p +
		": set maxmemory-policy noeviction on the settlement Redis, or settled tool and model spend can be lost")
}

// checkSettlementRedisEviction reads the settlement Redis's eviction policy once, at start-up.
func checkSettlementRedisEviction(client *redisstate.Client) {
	if client == nil {
		return
	}
	warnEvictableSettlementRedis(func() (string, error) {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		return client.MaxMemoryPolicy(ctx)
	}, func(msg string) { slog.Warn(msg) })
}

// maxOutputOf is a model's most output tokens, 0 when unknown: its entry for
// the provider, else its own.
func maxOutputOf(db *modeldb.ModelDB, providerID, model string) int {
	if db == nil {
		return 0
	}
	for _, id := range []string{providerID + "/" + model, model} {
		if info, ok := db.Get(id); ok && info.MaxOutputTokens > 0 {
			return info.MaxOutputTokens
		}
	}
	return 0
}
