package server

import (
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"sort"
	"strconv"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maxBlocksBody bounds a PUT /-/catalog/blocks body.
const maxBlocksBody = 1 << 20

// catalogModelView is one catalog model as the console lists it. Endpoints
// and benchmarks have their own routes; the two empty fields shadow the
// model's so the list stays small.
type catalogModelView struct {
	*catalog.Model
	Endpoints      *struct{} `json:"endpoints,omitempty"`
	Benchmarks     *struct{} `json:"benchmarks,omitempty"`
	EndpointsCount int       `json:"endpoints_count"`
	Provider       string    `json:"provider"`
	Vendor         string    `json:"vendor"`
	// Shadow every raw price as well as the per-MTok views. The stored model
	// keeps its billing card; a blocked listing must not serialize even a
	// zero price (which would advertise it as free).
	Prices            *catalog.Prices     `json:"prices,omitempty"`
	PriceTiers        []catalog.PriceTier `json:"price_tiers,omitempty"`
	InputPerToken     *float64            `json:"input_per_token,omitempty"`
	OutputPerToken    *float64            `json:"output_per_token,omitempty"`
	CacheReadPerToken *float64            `json:"cache_read_per_token,omitempty"`
	InputPerMTok      *float64            `json:"input_per_mtok,omitempty"`
	OutputPerMTok     *float64            `json:"output_per_mtok,omitempty"`
	CacheReadPerMTok  *float64            `json:"cache_read_per_mtok,omitempty"`

	Inclusive *models.InclusivePrice `json:"inclusive_price,omitempty"`
	// Billed prices match the provider list price (zero markup; retained for
	// compatibility until UI callers read input_per_mtok/output_per_mtok only).
	BilledInputPerMTok  *float64 `json:"billed_input_per_mtok,omitempty"`
	BilledOutputPerMTok *float64 `json:"billed_output_per_mtok,omitempty"`
}

// catalogFreshness is the version and freshness every catalog read reports.
type catalogFreshness struct {
	SnapshotID string  `json:"snapshot_id"`
	Stale      bool    `json:"stale"`
	AgeSeconds float64 `json:"age_seconds"`
}

func freshness(store *catalog.Store) catalogFreshness {
	return catalogFreshness{SnapshotID: store.Load().ID(), Stale: store.Stale(), AgeSeconds: math.Round(store.Age().Seconds())}
}

// handleCatalog serves GET /-/catalog: every managed provider's models, with
// their state, endpoint count, and provider list prices.
func (s *Server) handleCatalog(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	cat := s.managed.Catalog.Load()
	now := s.managed.Catalog.Now()
	type providerView struct {
		Provider  string    `json:"provider"`
		Source    string    `json:"source"`
		FetchedAt time.Time `json:"fetched_at"`
		Models    int       `json:"models"`
		Endpoints int       `json:"endpoints"`
	}
	resp := struct {
		catalogFreshness
		Providers []providerView     `json:"providers"`
		Models    []catalogModelView `json:"models"`
		// PriceCardExpiry is every loaded price card's freshness, so the
		// console can warn 14 days before a card goes stale.
		PriceCardExpiry []sources.PriceCardExpiryStatus `json:"price_card_expiry"`
	}{catalogFreshness: freshness(s.managed.Catalog),
		Providers: []providerView{}, Models: []catalogModelView{},
		PriceCardExpiry: sources.PriceCardExpiries(now)}
	for _, snap := range cat.Snapshots() {
		pv := providerView{Provider: snap.ProviderID, Source: snap.Source, FetchedAt: snap.FetchedAt, Models: len(snap.Models)}
		for _, m := range snap.Sorted() {
			pv.Endpoints += len(m.Endpoints)
			v := catalogModelView{Model: m, EndpointsCount: len(m.Endpoints), Provider: snap.ProviderID, Vendor: m.Vendor()}
			shutdown, retired := s.handlers.deprecations.ShutDown(s.handlers.deprecationHost(nil, snap.ProviderID), m.ID, now)
			available := cat.ServesManaged(snap.ProviderID, m.ID) && m.Servable(now) && !retired
			if !available {
				unavailable := *m
				unavailable.State = catalog.StateBlocked
				unavailable.StateReason = "Not available on Future AGI credits: supported pricing is unavailable. Use your own provider key."
				if !m.Servable(now) {
					unavailable.StateReason = m.StateReason
					if m.ExpirationDate != "" {
						unavailable.StateReason = "Not available on Future AGI credits: expires:" + m.ExpirationDate
					}
				}
				if retired {
					unavailable.StateReason = shutdown.Reason()
				}
				v.Model = &unavailable
			}
			if available {
				v.Prices = &m.Prices
				v.PriceTiers = promptSizeTiers(m.PriceTiers)
				v.InputPerToken = &m.InputPerToken
				v.OutputPerToken = &m.OutputPerToken
				if m.CacheReadPerToken != 0 {
					v.CacheReadPerToken = &m.CacheReadPerToken
				}
				v.Inclusive = m.InclusivePrice(snap.CatalogSource)
				listIn := roundPrice(m.InputPerToken * 1e6)
				listOut := roundPrice(m.OutputPerToken * 1e6)
				v.InputPerMTok = ptr(listIn)
				v.OutputPerMTok = ptr(listOut)
				if m.CacheReadPerToken > 0 {
					v.CacheReadPerMTok = ptr(roundPrice(m.CacheReadPerToken * 1e6))
				}
				v.BilledInputPerMTok = ptr(listIn)
				v.BilledOutputPerMTok = ptr(listOut)
			}
			resp.Models = append(resp.Models, v)
		}
		resp.Providers = append(resp.Providers, pv)
	}
	sort.SliceStable(resp.Models, func(i, j int) bool { return resp.Models[i].ID < resp.Models[j].ID })
	writeJSON(w, http.StatusOK, resp)
}

// promptSizeTiers is tiers without those for a time of day only: a reader of
// this list shows every tier as a price above a prompt size.
func promptSizeTiers(tiers []catalog.PriceTier) (out []catalog.PriceTier) {
	for _, t := range tiers {
		if t.MinPromptTokens > 0 {
			out = append(out, t)
		}
	}
	return out
}

// handleCatalogEndpoints serves GET /-/catalog/endpoints?model=[&provider=]:
// the model's endpoints (catalog-endpoints-v1, with each endpoint's upstream
// fee), re-read from the upstream first when they are over 30 minutes old.
func (s *Server) handleCatalogEndpoints(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	model := r.URL.Query().Get("model")
	if model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "the model query parameter is required"))
		return
	}
	provider, m, ok := s.managed.Catalog.ModelEndpoints(r.Context(), r.URL.Query().Get("provider"), model)
	if !ok {
		models.WriteError(w, models.ErrNotFound("model_not_found", "no managed catalog lists model '"+model+"'"))
		return
	}
	doc := m.EndpointsDocument(true)
	if !s.catalogCreditAvailable(s.managed.Catalog.Load(), provider, m, s.managed.Catalog.Now()) {
		// The endpoint schema requires a price on each endpoint. An unavailable
		// listing therefore exposes no endpoints, not a fabricated zero price.
		doc.Data.Endpoints = []catalog.EndpointView{}
	}
	writeJSON(w, http.StatusOK, doc)
}

// handleCatalogStats serves GET /-/catalog/stats: the current version's
// counts, per source.
func (s *Server) handleCatalogStats(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	writeJSON(w, http.StatusOK, struct {
		catalogFreshness
		catalog.Stats
	}{freshness(s.managed.Catalog), s.managed.Catalog.Stats()})
}

// handleCatalogHistory serves GET /-/catalog/history?limit=: the catalog
// versions, newest first, each with how it changed.
func (s *Server) handleCatalogHistory(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	limit := 0
	if raw := r.URL.Query().Get("limit"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 1 {
			models.WriteError(w, models.ErrBadRequest("invalid_limit", "limit must be a positive integer"))
			return
		}
		limit = n
	}
	writeJSON(w, http.StatusOK, map[string]any{"data": s.managed.Catalog.History(limit)})
}

// handleCatalogSnapshot serves GET /-/catalog/snapshots/{id}: a kept catalog
// version with unavailable prices hidden at the HTTP boundary.
func (s *Server) handleCatalogSnapshot(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	id := r.URL.Query().Get("id")
	snap, ok := s.managed.Catalog.Snapshot(id)
	if !ok {
		models.WriteError(w, models.ErrNotFound("snapshot_not_found", "no kept catalog snapshot '"+id+"'"))
		return
	}
	writeJSON(w, http.StatusOK, s.catalogSnapshotResponse(snap))
}

// handleCatalogRefresh serves POST /-/catalog/refresh[?provider=]: it starts
// a model-list refresh of the provider (every managed provider when none is
// named), at most once a minute per provider, and answers 202 with the
// snapshot id the refresh starts from. GET /-/catalog/history shows the
// version it produces.
func (s *Server) handleCatalogRefresh(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	var providers []string
	if p := r.URL.Query().Get("provider"); p != "" {
		providers = []string{p}
	}
	store := s.managed.Catalog
	from := store.Load().ID()
	started, retryAfter, err := store.RequestRefresh(providers)
	switch {
	case errors.Is(err, catalog.ErrUnknownProvider):
		models.WriteError(w, models.ErrNotFound("unknown_provider", "no managed provider '"+providers[0]+"'"))
		return
	case err != nil:
		models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
			Code: "catalog_refresh_unavailable", Message: "the catalog refresher is not running"})
		return
	case len(started) == 0:
		models.WriteError(w, &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit,
			Code: "catalog_refresh_rate_limited", Message: "each provider's catalog refreshes at most once a minute",
			RetryAfterSec: int(math.Ceil(retryAfter.Seconds()))})
		return
	}
	writeJSON(w, http.StatusAccepted, map[string]any{"snapshot_id": from, "providers": started})
}

// handleCatalogBlocks serves PUT /-/catalog/blocks {models, reason}: it
// replaces the runtime blocks (model ids, or globs with "*") and returns
// every block in force. Blocks persist in catalog.snapshot_dir.
func (s *Server) handleCatalogBlocks(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	var req struct {
		Models *[]string `json:"models"`
		Reason string    `json:"reason"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBlocksBody)).Decode(&req); err != nil || req.Models == nil {
		models.WriteError(w, models.ErrBadRequest("invalid_blocks", `the body must be {"models": [...], "reason": "..."}`))
		return
	}
	blocks, err := s.managed.Catalog.SetBlocks(*req.Models, req.Reason)
	if err != nil {
		models.WriteError(w, &models.APIError{Status: http.StatusInternalServerError, Type: models.ErrTypeServer,
			Code: "catalog_blocks_not_saved", Message: "the blocks could not be saved: " + err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"blocks": blocks})
}
