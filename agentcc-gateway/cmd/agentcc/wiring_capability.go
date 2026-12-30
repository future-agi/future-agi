package main

import (
	"encoding/json"
	"fmt"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/capabilities"
	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/toolcatalog"
)

// initCapability builds the capability core when tools.enabled is
// set: the adapters the operator config registers, the tool price cards, the
// operator's managed vendor credentials and the orgs' BYOK ones, the credits plugin's
// managed-credit store and the tool markup. It installs the core for
// capability.Do, the publisher plugin that writes each call's attempts and
// billing after the cost plugin, the core's cells on the capability matrix,
// and the core on the server's REST capability handlers. With tools off,
// nothing is installed and every capability route answers 404.
//
// The tool catalog is loaded once and is the core's
// CardSource. With tools enabled, a dangling mcp.managed_servers price_card,
// a managed server that names a byok_only card, or a managed operator
// provider for a byok_only vendor fails startup. With tools off, the managed
// servers' price cards are still resolved, but operator providers are
// not judged as tool credentials: an LLM provider that shares a tool
// vendor's id (replicate) stays a model provider until a provider kind
// tells the two apart.
func initCapability(d *wiringDeps) error {
	if !d.cfg.Tools.Enabled {
		if len(d.cfg.MCP.ManagedServers) == 0 {
			return nil
		}
		servers := *d.cfg
		servers.Providers = nil
		_, _, err := toolcatalog.LoadForConfig(&servers)
		return err
	}
	cat, _, err := toolcatalog.LoadForConfig(d.cfg)
	if err != nil {
		return err
	}
	d.toolCatalog = cat
	reg := capability.NewRegistry()
	if err := capability.RegisterConfigured(reg, d.cfg); err != nil {
		return err
	}
	cards, err := cardSourceOf(cat)
	if err != nil {
		return err
	}

	var ledger billing.Ledger
	if d.orgLedger != nil {
		ledger = d.orgLedger.Ledger()
	}
	var guard capability.SpendGuard
	if d.spendGuard != nil { // a nil *Guard in the interface would not be nil
		guard = d.spendGuard
	}
	m := d.cfg.Managed
	creds := capability.NewRotatingCredentials(d.cfg.Providers)
	// Only the echo test vendors (a fixture run) may be plain http on a local
	// address; every real vendor is https on a public address.
	core := capability.NewCore(capability.Options{
		PrivateVendorHosts:       capability.PrivateVendorHosts(d.cfg),
		Registry:                 reg,
		Cards:                    cards,
		Credentials:              creds,
		Ledger:                   ledger,
		SpendGuard:               guard,
		MarkupBps:                m.ToolMarkupBps(),
		ProcessingFeeBps:         m.ProcessingFeeBps,
		HoldTTL:                  m.HoldTTL,
		SettlementEmitOff:        !m.ToolSettlementEmitEnabled(),
		SettlementStore:          newSettlementSpool(d, "capability"),
		AccountMissingRetryAfter: m.AccountMissingRetryAfter,
		GrantOnlyCredits:         m.GrantOnlyCredits,
		ReserveDefaultUSD:        d.cfg.Tools.ReserveDefaultUSD,
		CacheTTL:                 time.Duration(d.cfg.Tools.CacheTTLSeconds) * time.Second,
		Timeouts:                 d.cfg.Capabilities.Timeout,
	})
	capability.Install(core)
	d.capabilitySettlementsDrain = core.DrainSettlements
	capabilities.SetToolSource(core.ToolCells)
	d.plugins = append(d.plugins, capability.NewPlugin())
	d.afterServer(func() error {
		d.server.SetCapabilityCore(core)
		core.StartSettlementReplay(d.ctx)
		// A config reload swaps the managed keys; the replaced ones stay in
		// memory for the overlap (calls in flight) and are then dropped.
		d.server.OnConfigReload(func(newCfg *config.Config) { rotateManagedKeys(creds, newCfg, keyOverlap) })
		// A config pushed by any path (PUT or bulk load,
		// not only Django's save) is checked against the catalog, so an org
		// cannot opt a byok_only vendor into managed use (the tenancy check).
		if h := d.server.OrgConfigHandlers(); h != nil {
			h.SetToolCatalog(d.toolCatalog)
		}
		return nil
	})
	return nil
}

// keyOverlap is how long a replaced managed key stays in memory after a
// reload: longer than any capability call, so calls in flight settle.
const keyOverlap = 5 * time.Minute

// rotateManagedKeys applies a reloaded config's operator providers to creds
// and drops the replaced keys when the overlap ends.
func rotateManagedKeys(creds *capability.RotatingCredentials, newCfg *config.Config, overlap time.Duration) {
	creds.Reload(newCfg.Providers)
	time.AfterFunc(overlap, creds.EndOverlap)
}

// cardSourceOf is the capability core's view of the loaded tool catalog.
// Both packages decode the same tool-price-card-v1 shape, so each
// card goes through its JSON form once, at startup, and the core never
// imports the catalog.
func cardSourceOf(cat *toolcatalog.Catalog) (*capability.StaticCards, error) {
	all := cat.Cards()
	cards := make([]*capability.Card, 0, len(all))
	for _, c := range all {
		raw, err := json.Marshal(c)
		if err != nil {
			return nil, fmt.Errorf("tool catalog: card %s/%s: %w", c.Capability, c.Vendor, err)
		}
		parsed, err := capability.CardsFromJSON(raw)
		if err != nil {
			return nil, fmt.Errorf("tool catalog: card %s/%s: %w", c.Capability, c.Vendor, err)
		}
		cards = append(cards, parsed...)
	}
	return capability.NewStaticCards(cards...), nil
}
