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
// fetched (fetched wins on matching keys, except as keepStated and keepBundled
// say), then the managed providers' own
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
	merged := make(map[string]*ModelInfo, len(c.base)+len(fetched))
	for id, m := range c.base {
		merged[id] = m
	}
	for k, v := range zero {
		// A model with a price does not become free, or lose the price, because
		// one list says so: it keeps the last good one.
		if last := c.models[k]; fetched[k] == nil && last != nil {
			merged[k] = last
			continue
		}
		c.zero[k] = v
	}
	for id, m := range fetched {
		merged[id] = keepStated(m, c.base[id])
	}
	// A bundled copy (explicitly created via copyOf, or a bundled
	// "openai/<model>" duplicate not itself updated in fetched) keeps the
	// price of the fetched entry it mirrors.
	for id, m := range merged {
		if m.copyOf != "" {
			if plain := fetched[m.copyOf]; plain != nil && plain.Provider == m.Provider {
				own := *m
				own.Pricing = merged[m.copyOf].Pricing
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
			own.Pricing = syncMirroredPricing(m.Pricing, merged[plainID].Pricing)
			merged[id] = &own
		}
	}
	c.models = merged
	c.info = CatalogueInfo{Source: SourceFetched, URL: url, Fetched: len(fetched), LoadedAt: time.Now()}
	c.rebuild()
}

// keepStated is the fetched entry m without what a list gets wrong about a
// bundled model. The bundled list carries corrections read from the vendors'
// pages (scripts/pricing_corrections.json).
//
//   - A validated capability the bundled entry has stays: on a no, the gateway
//     refuses a request that the vendor answers.
//   - An output price of 0 for a chat model whose output costs money is not
//     taken: the prices stay as they are bundled.
func keepStated(m, bundled *ModelInfo) *ModelInfo {
	if bundled == nil {
		return m
	}
	own := *m
	caps := &own.Capabilities
	for _, flag := range []struct {
		has             bool
		have, notStated *bool
	}{
		{bundled.Capabilities.FunctionCalling, &caps.FunctionCalling, &caps.FunctionCallingUnstated},
		{bundled.Capabilities.Vision, &caps.Vision, &caps.VisionUnstated},
		{bundled.Capabilities.ResponseSchema, &caps.ResponseSchema, &caps.ResponseSchemaUnstated},
	} {
		if flag.has {
			*flag.have, *flag.notStated = true, false
		}
	}
	if m.Mode == ModeChat && bundled.Mode == ModeChat && m.Pricing.OutputPerToken == 0 && bundled.Pricing.OutputPerToken > 0 {
		own.Pricing = bundled.Pricing
	}
	return &own
}

// keepBundled takes the bundled models out of an older list, so that it only
// adds the models the bundled one lacks.
func (c *Catalogue) keepBundled(fetched map[string]*ModelInfo, zero priceDeclarations) {
	for id := range c.base {
		delete(fetched, id)
		delete(zero, id)
	}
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
	return out
}

// rebuild must run with c.mu held.
func (c *Catalogue) rebuild() {
	db := newManagedDB(c.models, c.managed, c.overrides, c.zero)
	c.info.Entries = db.Count()
	c.target.Store(db)
}
