package modeldb

import (
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Catalogue sources, as reported by CatalogueInfo.Source.
const (
	SourceBundled   = "bundled"
	SourceFetched   = "fetched"
	SourceRefreshed = "refreshed" // the list an admin refresh installed
	SourceNone      = "none"      // a fallback catalogue before its first good fetch
)

// CatalogueInfo says which catalogue the gateway prices from.
type CatalogueInfo struct {
	Source    string    `json:"source"`
	URL       string    `json:"url,omitempty"`
	Entries   int       `json:"entries"`                   // models in the live catalogue: bundled, fetched and config overrides
	Fetched   int       `json:"fetched_entries,omitempty"` // models the last good fetch held
	LoadedAt  time.Time `json:"loaded_at"`
	LastError string    `json:"last_error,omitempty"` // newest failed fetch; cleared by the next good one
}

// Catalogue owns the layers under the live ModelDB: bundled, overlaid by
// fetched (fetched wins on matching keys), then the managed providers' own
// models (withManaged), then config overrides. A bundled
// model the fetch lacks stays, so a fetch cannot remove a bundled model. Each
// accepted fetch replaces the previous one, so a model only an earlier fetch
// held goes when the next accepted fetch lacks it. It is the only writer of
// the shared ModelDB pointer once the gateway runs, so a fetch, a managed
// catalog refresh and a config reload each rebuild from the others' latest
// input.
type Catalogue struct {
	mu        sync.Mutex
	base      map[string]*ModelInfo // what a fetch is laid over: the bundled models, or none
	baseZero  priceDeclarations
	models    map[string]*ModelInfo // base overlaid by the last good fetch
	fetched   map[string]bool       // the ids that this fetch, or an admin refresh, prices
	managed   map[string]*ModelInfo // SetManaged
	overrides map[string]ModelOverride
	zero      priceDeclarations
	info      CatalogueInfo
	target    *atomic.Pointer[ModelDB]
}

// NewCatalogue starts from the bundled models and stores the first ModelDB in target.
func NewCatalogue(target *atomic.Pointer[ModelDB], overrides map[string]ModelOverride) *Catalogue {
	return newCatalogue(target, BundledModels, bundledZero, overrides, SourceBundled)
}

// NewFallbackCatalogue starts empty and holds only what its Syncer fetches: a
// second price list, kept apart from the live one so that no key of its own
// changes which row a model matches there. The cost plugin reads it when the
// live one has no price for a model (cost.Plugin.SetFallbackModelDB).
func NewFallbackCatalogue(target *atomic.Pointer[ModelDB]) *Catalogue {
	return newCatalogue(target, nil, nil, nil, SourceNone)
}

func newCatalogue(target *atomic.Pointer[ModelDB], base map[string]*ModelInfo, baseZero priceDeclarations, overrides map[string]ModelOverride, source string) *Catalogue {
	c := &Catalogue{
		base:      base,
		baseZero:  baseZero,
		models:    base,
		zero:      baseZero,
		overrides: overrides,
		info:      CatalogueInfo{Source: source, LoadedAt: time.Now()},
		target:    target,
	}
	c.rebuild()
	return c
}

// SetOverrides swaps the config overrides and keeps the last good catalogue.
func (c *Catalogue) SetOverrides(overrides map[string]ModelOverride) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.overrides = overrides
	c.rebuild()
}

// SetManaged swaps the managed providers' models (catalog.ModelInfos) and
// keeps the last good catalogue.
func (c *Catalogue) SetManaged(models map[string]*ModelInfo) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.managed = models
	c.rebuild()
}

// UseRefreshed replaces the catalogue with the table an admin refresh
// installed (ApplyRuntimeLiteLLM), until the next good fetch.
func (c *Catalogue) UseRefreshed() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.models, c.zero = baseTable()
	c.fetched = nil
	if t := runtimeBase.Load(); t != nil {
		c.fetched = t.priced
	}
	c.info = CatalogueInfo{Source: SourceRefreshed, LoadedAt: time.Now()}
	c.rebuild()
}

// Overlay lays fetched over the base models, under the overrides.
func (c *Catalogue) Overlay(fetched map[string]*ModelInfo, url string) {
	c.overlay(fetched, nil, url)
}

func (c *Catalogue) overlay(fetched map[string]*ModelInfo, zero priceDeclarations, url string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.zero = make(priceDeclarations, len(c.baseZero)+len(zero))
	for k, v := range c.baseZero {
		c.zero[k] = v
	}
	// A regular entry wins over a skipped row with the same key.
	for k := range fetched {
		delete(c.zero, k)
	}
	for k, v := range zero {
		if fetched[k] == nil && c.base[k] != nil {
			continue
		}
		c.zero[k] = v
	}
	merged := make(map[string]*ModelInfo, len(c.base)+len(fetched))
	for id, m := range c.base {
		merged[id] = m
	}
	for id, m := range fetched {
		merged[id] = withBundledRates(m, c.base[id])
	}
	// A bundled copy (explicitly created via copyOf, or a bundled
	// "openai/<model>" duplicate not itself updated in fetched) keeps the
	// price of the fetched entry it mirrors.
	for id, m := range merged {
		if m.copyOf != "" {
			if plain := fetched[m.copyOf]; plain != nil && entryVendor(plain.Provider) == entryVendor(m.Provider) {
				own := *m
				own.Pricing = plain.Pricing
				merged[id] = &own
			}
			continue
		}
		if fetched[id] != nil || m.Provider != "openai" {
			continue
		}
		plainID, ok := strings.CutPrefix(id, "openai/")
		if !ok {
			continue
		}
		if plain := fetched[plainID]; plain != nil && plain.Provider == "openai" {
			own := *m
			own.Pricing = syncMirroredPricing(m.Pricing, plain.Pricing)
			merged[id] = &own
		}
	}
	c.models, c.fetched = merged, pricedIDs(fetched)
	c.info = CatalogueInfo{Source: SourceFetched, URL: url, Fetched: len(fetched), LoadedAt: time.Now()}
	c.rebuild()
}

// Info returns the loaded catalogue's source, size and load time.
func (c *Catalogue) Info() CatalogueInfo {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.info
}

func (c *Catalogue) recordFailure(err error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.info.LastError = err.Error()
}

// withBundledRates is the fetched entry with two of the bundled entry's prices, when
// the fetched one states none and is otherwise at the same price: that of a one-hour
// cache write, and Anthropic's for a long prompt. Without a price of its own such a
// write is counted at the five-minute price and a long prompt at the short one's,
// both less than the vendor charges. So a list that wants to end such a price states
// the new number; leaving the field out keeps the bundled one.
func withBundledRates(fetched, bundled *ModelInfo) *ModelInfo {
	if bundled == nil {
		return fetched
	}
	f, b := fetched.Pricing, bundled.Pricing
	if f.InputPerToken != b.InputPerToken || f.OutputPerToken != b.OutputPerToken ||
		f.writeRate == nil || b.writeRate == nil || *f.writeRate != *b.writeRate {
		return fetched
	}
	hour := f.hourWriteRate == nil && b.hourWriteRate != nil
	long := len(f.tiers) == 0 && len(b.tiers) > 0 && fetched.Provider == "anthropic" && bundled.Provider == "anthropic"
	if !hour && !long {
		return fetched
	}
	own := *fetched
	if hour {
		own.Pricing.hourWriteRate = b.hourWriteRate
	}
	if long {
		own.Pricing.tiers = b.tiers
	}
	return &own
}

// syncMirroredPricing updates a bundled "openai/<model>" row from the fetched
// "<model>" entry. When base token rates changed, the fetched pricing replaces
// the bundled pricing wholesale so stale rates never linger. When base rates
// are unchanged and the fetched row omits extended cache/tier fields that the
// bundled row already specifies, those bundled extended fields are preserved.
func syncMirroredPricing(bundled, fetched PricingInfo) PricingInfo {
	if bundled.InputPerToken != fetched.InputPerToken || bundled.OutputPerToken != fetched.OutputPerToken {
		return fetched
	}
	out := fetched
	if !out.cachedInputSet && bundled.cachedInputSet {
		out.CachedInputPerToken = bundled.CachedInputPerToken
		out.cachedInputSet = true
	}
	if out.writeRate == nil && bundled.writeRate != nil {
		out.writeRate = bundled.writeRate
	}
	if out.hourWriteRate == nil && bundled.hourWriteRate != nil {
		out.hourWriteRate = bundled.hourWriteRate
	}
	if len(out.tiers) == 0 && len(bundled.tiers) > 0 {
		out.tiers = bundled.tiers
	}
	if out.serviceTiers == nil {
		out.serviceTiers = bundled.serviceTiers
	}
	return out
}

// pricedIDs are the ids of the models that have a price.
func pricedIDs(models map[string]*ModelInfo) map[string]bool {
	ids := make(map[string]bool, len(models))
	for id, m := range models {
		if m != nil && m.Pricing.HasPricing() {
			ids[id] = true
		}
	}
	return ids
}

// rebuild must run with c.mu held.
func (c *Catalogue) rebuild() {
	db := newManagedDB(c.models, c.managed, c.overrides, c.zero)
	db.fetched = c.fetched
	if db.own != nil {
		db.own.fetched = c.fetched
	}
	c.info.Entries = db.Count()
	c.target.Store(db)
}
