package server

import (
	"math"
	"net/http"
	"reflect"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Managed models: providers FutureAGI holds the credentials for (config.yaml
// providers with managed: true). A customer key may use one only when its org
// has opted in (org config managed_models.enabled); those requests are billed
// with billing_mode "managed" — upstream cost plus the managed markup, drawn
// from the org's managed-credit balance. A request an org's own provider
// serves is billing_mode "byok". Every other global provider stays reserved
// for internal keys.

const (
	billingManaged = "managed"
	billingBYOK    = "byok"
	// billingBYOS is what a client is told of a call on a connected account
	// (servedBillingMode); a request's own billing_mode is byok then.
	billingBYOS = "byos"
)

// ManagedSettings is what the server needs to offer managed models.
type ManagedSettings struct {
	Catalog        *catalog.Store
	Ledger         *creditsplugin.OrgLedger
	MarkupPercent  float64
	RequireCredits bool
}

// EnableManaged turns on managed models. Call after New and before Start.
func (s *Server) EnableManaged(ms ManagedSettings) {
	s.managed = ms
	s.handlers.catalog = ms.Catalog
	s.handlers.managedMarkupPercent = ms.MarkupPercent
	s.handlers.orgLedger = ms.Ledger
	s.handlers.requireManagedCredits = ms.RequireCredits
	s.handlers.managedUpstreamKeyMode = s.cfg.Managed.UpstreamKeyMode
	if s.handlers.videoService != nil {
		s.handlers.videoService.SetManagedCredits(ms.Ledger, ms.RequireCredits, int(math.Round(ms.MarkupPercent*100)))
	}
	overrides := ConvertModelOverrides(s.cfg.ModelDatabase.Overrides)
	s.handlers.modelOverrides.Store(&overrides)
}

// ManagedCatalogSources lists the managed providers whose catalogs the
// gateway keeps current.
func ManagedCatalogSources(registry *providers.Registry) []catalog.Source {
	mps := registry.ManagedProviders()
	out := make([]catalog.Source, 0, len(mps))
	for _, mp := range mps {
		out = append(out, catalog.Source{ProviderID: mp.ID, Type: mp.Type, URL: mp.CatalogURL})
	}
	return out
}

func (h *Handlers) catalogHas(providerID, model string) bool {
	return h.catalog.Load().Has(providerID, model)
}

// ManagedContextLength is a catalog model's context in tokens, 0 when unknown.
func (h *Handlers) ManagedContextLength(providerID, model string) int {
	if m, ok := h.catalog.Load().Get(providerID, model); ok {
		return m.ContextLength
	}
	return 0
}

// ManagedNoFiles reports whether the catalog lists a model's inputs, and a file is
// none of them.
func (h *Handlers) ManagedNoFiles(providerID, model string) bool {
	m, ok := h.catalog.Load().Get(providerID, model)
	return ok && len(m.InputModalities) > 0 && !m.Accepts("file")
}

func roundPrice(f float64) float64 { return math.Round(f*1e6) / 1e6 }

// --- Admin endpoints -------------------------------------------------------

// managedRoute wraps an admin handler that needs managed models configured.
func (s *Server) managedRoute(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if s.managed.Catalog == nil || s.managed.Ledger == nil {
			if !s.checkAdminAuth(w, r) {
				return
			}
			models.WriteError(w, models.ErrNotFound("managed_models_disabled",
				"this gateway has no managed providers (config.yaml providers with managed: true)"))
			return
		}
		h(w, r)
	}
}

func ptr[T any](v T) *T { return &v }

// errProviderNotPermitted refuses a global provider to a key that may not use it.
var errProviderNotPermitted = models.ErrForbidden("provider is not available for this API key")

type buildModelDBKey struct {
	basePtr     uintptr
	baseLen     int
	catID       string
	pricedCount int
}

var (
	buildModelDBMu    sync.Mutex
	buildModelDBCache = make(map[buildModelDBKey]*modeldb.ModelDB, 8)
)

// BuildModelDB is the model database: the active base pricing table (runtime-
// refreshed or bundled), the managed providers' catalogs, and config.yaml's
// overrides on top.
func BuildModelDB(overrides map[string]modeldb.ModelOverride, cat *catalog.Store) *modeldb.ModelDB {
	return buildModelDB(overrides, cat.Load())
}

func buildModelDB(overrides map[string]modeldb.ModelOverride, c *catalog.Catalog) *modeldb.ModelDB {
	bundled := modeldb.BaseModels()
	if c == nil {
		return modeldb.New(bundled, overrides)
	}
	if len(overrides) == 0 {
		priced := 0
		for _, snap := range c.Snapshots() {
			for _, m := range snap.Models {
				if m.Priced() {
					priced++
				}
			}
		}
		key := buildModelDBKey{
			basePtr:     reflect.ValueOf(bundled).Pointer(),
			baseLen:     len(bundled),
			catID:       c.ID(),
			pricedCount: priced,
		}
		buildModelDBMu.Lock()
		if cached, ok := buildModelDBCache[key]; ok {
			buildModelDBMu.Unlock()
			return cached
		}
		buildModelDBMu.Unlock()

		db := modeldb.NewWithExtra(bundled, c.ModelInfos(), nil)

		buildModelDBMu.Lock()
		if len(buildModelDBCache) >= 8 {
			clear(buildModelDBCache)
		}
		buildModelDBCache[key] = db
		buildModelDBMu.Unlock()
		return db
	}
	return modeldb.NewWithExtra(bundled, c.ModelInfos(), overrides)
}

// RefreshModelDB rebuilds the model database after a catalog refresh, keeping
// the last fetched price list and the overrides of the config last loaded.
func (s *Server) RefreshModelDB() {
	s.handlers.refreshModelDB(s.handlers.catalog.Load)
}

// refreshModelDB is RefreshModelDB with the managed catalog that load returns.
// It calls load with modelDBMu held: a catalog that it read before another
// refresh published must not be published after that one.
func (h *Handlers) refreshModelDB(load func() *catalog.Catalog) {
	if h.modelDB == nil {
		return
	}
	h.modelDBMu.Lock()
	defer h.modelDBMu.Unlock()
	if h.catalogue != nil {
		h.catalogue.SetManaged(load().ModelInfos())
		return
	}
	var overrides map[string]modeldb.ModelOverride
	if ov := h.modelOverrides.Load(); ov != nil {
		overrides = *ov
	}
	h.modelDB.Store(buildModelDB(overrides, load()))
}

// errDeferredRunUnavailable refuses a deferred run (async, scheduled) to a key
// limited to its org's providers: the run resolves its provider from the
// global registry, which such a key may not use.
func errDeferredRunUnavailable(what string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusBadRequest,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "deferred_run_unavailable",
		Message: what + " is not available for organization API keys in this release; send the request synchronously",
	}
}
