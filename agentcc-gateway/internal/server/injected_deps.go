package server

import (
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// InjectedDeps are the dependencies a lane provides and other lanes consume
// without importing the provider. main fills them in
// the wiring and hands them over once with SetInjectedDeps.
type InjectedDeps struct {
	// Prices returns an endpoint's price card (the catalog first, then the
	// pricing sources; modeldb when none is wired).
	Prices models.PriceLookup
	// Priced reports whether a model can be priced on an API endpoint
	// ("chat", "embeddings"...): cost.Priced, modeldb when none is wired.
	Priced func(endpoint, model string) bool
	// ModelHealth is the per-model health; routing.NoModelHealth when none is
	// wired.
	ModelHealth routing.ModelHealthReader
	// Events is the log webhook's event sink (the flusher's EnqueueEvent).
	Events models.EventSink
}

// injectedDepsHolder is the late-bound holder of the injected dependencies,
// embedded in Handlers. It is seeded with safe defaults when the Handlers is
// built, so h.deps.Load() is never nil, and replaced once by main after the
// server wiring has run. Consumers read it at call time, never at
// construction, so a value the wiring overwrote is the value they see.
type injectedDepsHolder struct {
	deps atomic.Pointer[InjectedDeps]
}

// SetInjectedDeps installs d. A nil field keeps its default.
func (h *Handlers) SetInjectedDeps(d InjectedDeps) {
	def := h.defaultInjectedDeps()
	if d.Prices == nil {
		d.Prices = def.Prices
	}
	if d.Priced == nil {
		d.Priced = def.Priced
	}
	if d.ModelHealth == nil {
		d.ModelHealth = def.ModelHealth
	}
	if d.Events == nil {
		d.Events = def.Events
	}
	h.deps.Store(&d)
}

// Deps returns the injected dependencies in force now. Read it per call,
// never at construction. It is never nil: NewHandlers seeds the defaults, and
// a Handlers built without NewHandlers gets them on first use.
func (h *Handlers) Deps() *InjectedDeps {
	if d := h.deps.Load(); d != nil {
		return d
	}
	h.deps.CompareAndSwap(nil, h.defaultInjectedDeps())
	return h.deps.Load()
}

// defaultInjectedDeps are the safe defaults: prices from modeldb, no model
// health, and events dropped.
func (h *Handlers) defaultInjectedDeps() *InjectedDeps {
	return &InjectedDeps{
		Prices:      ModelDBPriceLookup(h.ModelDB, h.ConfigPriceTable),
		Priced:      ModelDBPriced(h.ModelDB),
		ModelHealth: routing.NoModelHealth,
		Events:      models.DiscardEvents,
	}
}

// ModelDBPriceLookup prices a model from the model database db returns at
// call time: the provider-qualified id first, then the bare model. A model
// with no non-zero price has no card. A model the price schedule dates is
// priced as of now (the managed reserve card is taken at admission, the
// request's start), with the schedule's reasoning price. tableOf, when given,
// names the price table of a provider by its id (ConfigPriceTable).
func ModelDBPriceLookup(db func() *modeldb.ModelDB, tableOf ...func(providerID string) string) models.PriceLookup {
	return func(providerID, model, endpointID string) (models.PriceCard, bool) {
		prices := db()
		for _, table := range tableOf {
			prices = prices.OnTable(table(providerID))
		}
		info := modelDBInfo(prices, providerID, model)
		if info == nil {
			return models.PriceCard{}, false
		}
		p := info.Pricing
		card := models.PriceCard{
			Prompt:     p.InputPerToken,
			Completion: p.OutputPerToken,
			CacheRead:  p.CachedInputPerToken,
			Image:      p.OutputPerImage,
			Reasoning:  p.ReasoningPerToken(),
			Source:     models.PriceSourceModelDB,
		}
		return card, card.Prompt > 0 || card.Completion > 0 || card.Image > 0
	}
}

// OwnKeyPrice is Deps().Prices for a call on an own key. A model whose listing
// has a price beyond text (PriceCard.BeyondText) is priced from the gateway's
// own table, when that has the model.
func (h *Handlers) OwnKeyPrice(providerID, model, endpointID string) (models.PriceCard, bool) {
	card, ok := h.Deps().Prices(providerID, model, endpointID)
	if card.BeyondText() {
		if text, found := h.tablePrice(providerID, model, endpointID); found {
			card, ok = text, true
		}
	}
	card.OwnKey = true
	return card, ok
}

// OwnKeyHoldPrice is OwnKeyPrice for a hold that refuses no model: a listed
// card no estimate can be made from, for its price per image, gives way to the
// text prices of the gateway's own table too.
func (h *Handlers) OwnKeyHoldPrice(providerID, model, endpointID string) (models.PriceCard, bool) {
	card, ok := h.OwnKeyPrice(providerID, model, endpointID)
	if ok && (!card.Billable() || card.Inclusive != nil) { // an inclusive card is always billable
		if text, found := h.tablePrice(providerID, model, endpointID); found {
			return text.WithoutImage(), true
		}
	}
	return card, ok
}

// tablePrice is a model's price in the gateway's own table.
func (h *Handlers) tablePrice(providerID, model, endpointID string) (models.PriceCard, bool) {
	table := func() *modeldb.ModelDB { return h.ModelDB().WithoutManaged() }
	return ModelDBPriceLookup(table, h.ConfigPriceTable)(providerID, model, endpointID)
}

// ConfigPriceTable is the price table of a provider in the gateway's own config,
// "" for another: a price lookup is given no org to know an org's own by.
func (h *Handlers) ConfigPriceTable(providerID string) string {
	return h.priceTableName("", providerID)
}

// ModelDBPriced reports whether the model database db returns at call time
// can price model. It knows no per-endpoint prices, so endpoint is not
// consulted.
func ModelDBPriced(db func() *modeldb.ModelDB) func(endpoint, model string) bool {
	lookup := ModelDBPriceLookup(db)
	return func(_, model string) bool {
		_, ok := lookup("", model, "")
		return ok
	}
}

func modelDBInfo(db *modeldb.ModelDB, providerID, model string) *modeldb.ModelInfo {
	if db == nil {
		return nil
	}
	if providerID != "" {
		if info, ok := db.Get(providerID + "/" + model); ok {
			return db.ConnectionPriced(info, providerID, model)
		}
	}
	if info, ok := db.Get(model); ok {
		return db.ConnectionPriced(info, providerID, model)
	}
	return nil
}
