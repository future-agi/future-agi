package modeldb

import (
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
// keeps the last good catalogue. models is read under the lock, so of two
// refreshes at once the later one reads the newer models.
func (c *Catalogue) SetManaged(models func() map[string]*ModelInfo) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.managed = models()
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
		merged[id] = m
	}
	// A bundled copy keeps the price of the entry it copies.
	for id, m := range merged {
		if m.copyOf == "" {
			continue
		}
		if plain := fetched[m.copyOf]; plain != nil && plain.Provider == m.Provider {
			own := *m
			own.Pricing = plain.Pricing
			merged[id] = &own
		}
	}
	c.models = merged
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

// rebuild must run with c.mu held.
func (c *Catalogue) rebuild() {
	db := newWithZero(withManaged(c.models, c.managed), c.overrides, c.zero)
	c.info.Entries = db.Count()
	c.target.Store(db)
}
