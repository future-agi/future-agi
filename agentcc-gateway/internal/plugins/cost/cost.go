package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// CostSourceUnpriced is written to Metadata["cost_source"] when the request
	// used something billable (tokens, seconds of audio, characters of text) but
	// the model database has no price for the model, or when a token-billed
	// provider response arrived without a usage object. The request is recorded
	// without a cost. Budgets price requests from their own table, so this flag
	// says nothing about whether a budget counted the request.
	CostSourceUnpriced = string(models.CostSourceUnpriced)

	// CostSourceOrgCustom marks a cost priced from the org's own custom
	// pricing, which wins over every other source.
	CostSourceOrgCustom = string(models.CostSourceOrgCustom)

	// CostSourceProviderReported marks a cost the vendor stated in its own
	// response (see reported.go), recorded in place of the catalogue price.
	CostSourceProviderReported = string(models.CostSourceProviderReported)

	// CostSourceCatalogue is the "cost_source" metadata of a request priced
	// from the model database: "catalogue", as production has always
	// returned it. The request's attempts and rc.Billing keep the precise
	// source, modeldb (models.PublicCostSource maps one to the other).
	CostSourceCatalogue = string(models.CostSourceCatalogue)

	// CostSourceCacheHit marks a response served from the gateway cache with
	// no upstream call and zero incurred cost.
	CostSourceCacheHit = "cache_hit"

	// maxUnpricedWarnings bounds the warn-once set so a caller cycling through
	// model names cannot grow it without limit.
	maxUnpricedWarnings = 1024

	// maxReportedZeroWarnings bounds the suspect-zero warn-once set the same way.
	maxReportedZeroWarnings = 1024
)

// Metadata keys the plugin writes beside "cost" and "cost_source" when a
// vendor's stated cost is involved. Callers cannot set them: the server
// blocks them in request metadata (isBlockedMetadataKey).
const (
	// MetadataReportedUnit is the unit the vendor stated the cost in.
	MetadataReportedUnit = "cost_reported_unit"
	// MetadataIsBYOK is "true" when OpenRouter ran the call on the caller's
	// own provider key, which changes which of its numbers is the cost.
	MetadataIsBYOK = "cost_is_byok"
	// MetadataCatalogue is what the catalogue would have charged for the same
	// usage, kept for audit when the vendor's stated cost was recorded.
	MetadataCatalogue = "cost_catalogue"
	// MetadataReportedZero is "true" when the vendor stated a cost of 0 for a
	// request that used tokens the catalogue prices above 0.
	MetadataReportedZero = "cost_reported_zero"
	// MetadataFallback says what priced a request the price list has no
	// price for: FallbackCatalogue (cost_source "catalogue") or
	// FallbackResponse (cost_source "provider_reported"). It is absent when
	// neither was needed.
	MetadataFallback = "cost_fallback"
)

// Where an operator sets a missing price, by the unit the endpoint is billed
// in. The budget plugin does not read the model database: it prices chat
// tokens from cost_tracking.custom_pricing, so every hint names that key too,
// or an operator who sets one of the two would think the gap is closed.
const (
	tokenPriceHint     = "set model_database.overrides.<model>.pricing (input_per_token / output_per_token, USD per token)"
	audioPriceHint     = "set model_database.overrides.<model>.pricing.input_per_second (USD per second of audio)"
	characterPriceHint = "set model_database.overrides.<model>.pricing.input_per_character (USD per character of text)"
	budgetPriceHint    = "; budgets price chat tokens separately, from cost_tracking.custom_pricing.<model> (input_per_mtok / output_per_mtok, USD per million tokens)"
)

// Decision prices are read only from "decision:" keys (see
// modeldb.DecisionPricing), never from the chat override of the same name.
const decisionPriceHint = "set model_database.overrides.\"decision:<model>\".pricing (input_per_token / output_per_token, USD per token)"

// A search has no model: it is priced per query from the bundled
// "<search provider>/search" entry (modeldb.SearchPrice), which no
// model_database override prices.
const searchPriceHint = "add input_cost_per_query (USD per query) to the bundled price table's \"<search provider>/search\" entry"

// Plugin is a post-response pipeline plugin that prices every attempt of a
// request in integer micros and fills rc.Billing (FinalizeRequest).
type Plugin struct {
	modelDB          func() *modeldb.ModelDB // getter for hot-reloadable model database
	enabled          bool
	tenantStore      *tenant.Store
	aliasCostFactors map[string]float64 // alias prefix → cost multiplier

	// managedMarkupPercent (managed.markup_percent) is added to the upstream
	// cost of managed attempts, as markupBps basis points.
	managedMarkupPercent float64
	markupBps            int

	pricing  atomic.Pointer[Pricer]
	feesHeld atomic.Pointer[Fees]

	// priceTables names, for an org and a provider ID, the name the price
	// table keys that provider's models under (SetPriceTables).
	priceTables func(orgID, providerID string) string
	vendors     func(orgID, providerID string) string // SetVendors

	// reportedVendors names, for a request, the vendor whose own statement of
	// its cost may be recorded (SetReportedCostVendors).
	reportedVendors func(rc *models.RequestContext) string

	// fallbackDB and statedCost price a BYOK attempt the price list has no
	// price for (fallback.go); either may be nil.
	fallbackDB func() *modeldb.ModelDB
	statedCost func(rc *models.RequestContext) bool

	unpricedWarned      sync.Map     // price hint + model → struct{}: already warned about
	unpricedWarnedCount atomic.Int32 // size of unpricedWarned, for the cap

	unpricedTierWarned      sync.Map     // service tier + model → struct{}
	unpricedTierWarnedCount atomic.Int32 // size of unpricedTierWarned, for the cap

	reportedZeroWarned      sync.Map     // provider + model + streamed → struct{}
	reportedZeroWarnedCount atomic.Int32 // size of reportedZeroWarned, for the cap
}

// Fees are the landed-cost rates (decision 18).
type Fees struct {
	// ProcessingFeeBps is managed.processing_fee_bps: card processing as a
	// share of billed revenue.
	ProcessingFeeBps int
	// UpstreamFeeBps is each provider's effective
	// providers.<id>.upstream_fee_bps: what the upstream adds on top of
	// model prices (550 for OpenRouter, 0 for a direct source).
	UpstreamFeeBps map[string]int
}

// New creates a new cost tracking plugin. It prices from the model database
// until SetPricer installs the gateway's injected price lookup.
func New(enabled bool, modelDBGetter func() *modeldb.ModelDB, tenantStore *tenant.Store, aliasCostFactors map[string]float64) *Plugin {
	p := &Plugin{
		modelDB:          modelDBGetter,
		enabled:          enabled,
		tenantStore:      tenantStore,
		aliasCostFactors: aliasCostFactors,
	}
	p.pricing.Store(NewPricer(modelDBGetter, nil))
	p.feesHeld.Store(&Fees{})
	return p
}

// SetManagedMarkup sets the percentage added to managed requests' upstream
// cost (managed.markup_percent): 5 bills 10,500 micros for 10,000.
func (p *Plugin) SetManagedMarkup(percent float64) {
	p.managedMarkupPercent = percent
	p.markupBps = markupBpsOf(percent)
}

// SetFees sets the landed-cost rates. Call it before the gateway serves.
func (p *Plugin) SetFees(f Fees) { p.feesHeld.Store(&f) }

// SetPricer replaces the plugin's prices, for the gateway's injected lookup.
func (p *Plugin) SetPricer(pr *Pricer) {
	if pr != nil {
		p.pricing.Store(pr)
	}
}

// SetPriceTables gives the plugin the name the price table keys a provider's
// models under, as the provider that served the request states it. A BYOK
// attempt the model database cannot price under its provider's ID is priced
// under that name (tableCard): a Gemini provider named "vertex_ai_global"
// states "vertex_ai", where the table lists new Gemini models.
func (p *Plugin) SetPriceTables(f func(orgID, providerID string) string) {
	p.priceTables = f
}

// SetReportedCostVendors gives the plugin, for a request, the vendor whose own
// statement of the request's cost it may record ("openrouter", "perplexity",
// "xai"), or "" to price the request from the catalogue. It applies to the
// BYOK attempt that served a chat-like request (applyVendorCost); a managed
// attempt keeps this line's managed accounting. Unset, such a BYOK attempt
// is priced from the catalogue unless the request is marked billing_mode
// "byok" (applyVendorCost).
func (p *Plugin) SetReportedCostVendors(f func(rc *models.RequestContext) string) {
	p.reportedVendors = f
}

// SetVendors gives the plugin the vendor whose own address a provider calls,
// or "" when it is none that is known (providers.Vendor). A price that the
// config gives for one vendor is used for a BYOK attempt at that vendor only
// (listFor).
func (p *Plugin) SetVendors(f func(orgID, providerID string) string) { p.vendors = f }

// Priced reports whether model can be priced on endpoint (see Pricer.Priced).
func (p *Plugin) Priced(endpoint, model string) bool { return p.pricer().Priced(endpoint, model) }

func (p *Plugin) pricer() *Pricer { return p.pricing.Load() }
func (p *Plugin) fees() *Fees     { return p.feesHeld.Load() }

func (p *Plugin) Name() string  { return "cost" }
func (p *Plugin) Priority() int { return 500 }

// PostPriority runs cost first among the post plugins: credits (510) charges
// the spend it computes, and budget (511) records what credits charged.
func (p *Plugin) PostPriority() int          { return 1 }
func (p *Plugin) ShouldSkipOnCacheHit() bool { return true } // No cost to calculate on cache hits.

// ProcessRequest is a no-op for the cost plugin.
func (p *Plugin) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// ProcessResponse prices the request (FinalizeRequest). It keeps the
// metadata keys every consumer reads: cost (billed for a managed request,
// the upstream cost for a BYOK one), cost_base and cost_markup_percent
// (managed), and cost_source. A video job is priced by its own pinned
// tariff: the video lifecycle settles the job and passes its cost as
// video_cost_usd, which becomes the request's cost.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}
	if rc.EndpointType == "video" {
		value, err := strconv.ParseFloat(rc.Metadata["video_cost_usd"], 64)
		if err == nil && value >= 0 && !math.IsNaN(value) && !math.IsInf(value, 0) {
			rc.Metadata["cost"] = fmt.Sprintf("%.6f", value)
		}
		return pipeline.ResultContinue()
	}
	p.FinalizeRequest(rc)
	return pipeline.ResultContinue()
}

// priceHintFor names the model-database price an operator sets for an
// endpoint, by the unit the endpoint is billed in.
func priceHintFor(endpoint string) string {
	switch {
	case isSpeechEndpoint(endpoint):
		return characterPriceHint
	case isAudioSecondsEndpoint(endpoint):
		return audioPriceHint
	case endpoint == "decision":
		return decisionPriceHint
	case endpoint == "search":
		return searchPriceHint
	default:
		return tokenPriceHint
	}
}

// warnUnpriced logs, once per model and price to set, that traffic is being
// recorded without a cost. priceHint names the model-database price to set for
// the endpoint. A decision model can share a chat model's name, so each warns
// with its own hint: the decision one is never swallowed by the chat one.
func (p *Plugin) warnUnpriced(rc *models.RequestContext, model, priceHint string) {
	if p.unpricedWarnedCount.Load() >= maxUnpricedWarnings {
		return
	}
	if _, seen := p.unpricedWarned.LoadOrStore(priceHint+"\x00"+model, struct{}{}); seen {
		return
	}
	p.unpricedWarnedCount.Add(1)
	slog.Warn("cost: no pricing for model; its requests are recorded without a cost",
		"model", model,
		"provider", rc.Provider,
		"request_id", rc.RequestID,
		"hint", priceHint+budgetPriceHint,
	)
}

// priceTableName is the name the price table keys providerID's models under
// for rc's org (SetPriceTables), or "" when none is set or stated. When rc
// records the serving provider instance for providerID (rc.ServedBy), that
// instance's price table wins over a post-hoc org or registry lookup.
func (p *Plugin) priceTableName(rc *models.RequestContext, providerID string) string {
	if rc != nil && rc.ServedBy != nil && providerID != "" && providerID == rc.Provider {
		if n, ok := rc.ServedBy.(interface{ PriceTableName() string }); ok {
			return n.PriceTableName()
		}
		return ""
	}
	if p.priceTables == nil || providerID == "" {
		return ""
	}
	return p.priceTables(rc.Metadata[tenant.MetadataKeyOrgID], providerID)
}

// listFor is db as attempt a reads it: for one on the org's own key without the
// prices that the config gives for another vendor than the one a calls
// (modeldb.ServedBy), and for any one as its price table reads it
// (modeldb.OnTable).
func (p *Plugin) listFor(rc *models.RequestContext, a *models.Attempt, db *modeldb.ModelDB) *modeldb.ModelDB {
	table := p.priceTableName(rc, a.Provider)
	if !db.NamesVendors() || a.CredentialType == models.CredentialManaged {
		return db.OnTable(table)
	}
	address := ""
	if p.vendors != nil && a.Provider != "" {
		address = p.vendors(rc.Metadata[tenant.MetadataKeyOrgID], a.Provider)
	}
	return db.ServedBy(address, table, a.Provider).OnTable(table)
}

// pricerFor is the pricer reading listFor.
func (p *Plugin) pricerFor(rc *models.RequestContext, a *models.Attempt) *Pricer {
	pr := p.pricer()
	db := pr.modelDB()
	list := p.listFor(rc, a, db)
	if list == db {
		return pr
	}
	return &Pricer{modelDB: func() *modeldb.ModelDB { return list }, lookup: pr.lookup}
}

// tableCard is the model database's card for model under the name the price
// table keys a's provider under (priceTableName), when that name is not the
// provider's ID: the table lists new Gemini models only as
// "vertex_ai/<model>" and "gemini/<model>", and a Gemini provider may be
// named "vertex_ai_global". cardFor tries it only after the provider's own
// lookup found no price, and only for a BYOK attempt: it reads the model
// database alone, never the injected lookup, which is keyed by provider ID
// and could return another provider's managed card for the table's name.
func (p *Plugin) tableCard(rc *models.RequestContext, a *models.Attempt, model string) (models.PriceCard, bool) {
	table := p.priceTableName(rc, a.Provider)
	if table == "" || table == a.Provider || model == "" || strings.HasPrefix(model, table+"/") {
		return models.PriceCard{}, false
	}
	prices, ok := p.pricerFor(rc, a).modelDB().PricesAt(table, model, billingTime(rc))
	if !ok {
		return models.PriceCard{}, false
	}
	return prices.Card, true
}

// reportedVendor is the vendor whose stated cost the plugin may record for
// rc, or "" when rc is priced from the catalogue.
//
// A cache hit never has one. Its response still carries the usage the vendor
// reported for the request that filled the cache, but no vendor served this
// one.
func (p *Plugin) reportedVendor(rc *models.RequestContext) string {
	if p.reportedVendors == nil || rc.Provider == "" || servedFromCache(rc) {
		return ""
	}
	return p.reportedVendors(rc)
}

// servedFromCache reports whether rc's response came from a cache or another
// short-circuiting plugin rather than from a provider.
func servedFromCache(rc *models.RequestContext) bool {
	return rc.Flags.CacheHit || rc.Flags.ShortCircuited || strings.HasPrefix(rc.Metadata["cache_status"], "hit")
}

// readsReportedCost reports whether a request on endpoint may be priced at a
// vendor's stated cost: only chat-like routes are.
func readsReportedCost(endpoint string) bool {
	switch endpoint {
	case "embedding", "image", "transcription", "translation", "transcription_relay",
		"speech", "speech_stream", "speech_relay", "rerank", "search", "ocr",
		"genai_embed", "decision", "video":
		return false
	}
	return true
}

// applyVendorCost applies the trust rule for a vendor's stated cost to u, the
// usage the BYOK attempt a that served rc is priced on (the attempt's own
// copy), before PriceAttempt reads u.Cost.
//
// With SetReportedCostVendors unset no vendor is trusted, so u carries no
// cost and the catalogue prices it, except on a request the managed/BYOK
// split marked BYOK (billing_mode "byok"), which keeps that split's own
// accounting: the upstream's stated charge, unless the answer came from a
// cache. Otherwise, unless the
// org's own price wins (cardFor), u carries the cost the trusted vendor
// stated (OpenRouter's usage.cost, or cost_details.upstream_inference_cost
// on its BYOK calls; Perplexity's cost.total_cost; xAI's
// cost_in_usd_ticks), or no cost at all, so the catalogue prices it: for an
// untrusted provider, a cache hit, a statement that cannot be read, or one
// above MaxReportedCostUSD. A recorded statement also records its unit and
// the catalogue's price for audit, and a stated 0 for tokens the catalogue
// prices above 0 is flagged and the operator told.
func (p *Plugin) applyVendorCost(rc *models.RequestContext, a *models.Attempt, u *models.Usage) {
	for _, k := range []string{MetadataReportedUnit, MetadataIsBYOK, MetadataCatalogue, MetadataReportedZero} {
		delete(rc.Metadata, k)
	}
	if u == nil || !readsReportedCost(rc.EndpointType) {
		return
	}
	if p.reportedVendors == nil {
		if rc.Metadata["billing_mode"] != models.BillingModeBYOK || servedFromCache(rc) {
			u.Cost, u.CostDecimal = nil, "" // no vendor is trusted: the catalogue prices it
		}
		return
	}
	if _, ok := p.orgCard(rc, a, endpointID(rc, a)); ok {
		return // the org's own price wins over any stated cost
	}
	vendor := p.reportedVendor(rc)
	var usd float64
	var unit string
	var byok, ok bool
	if vendor != "" {
		usd, unit, byok, ok = readReportedCost(vendor, reportedExtra(u))
		if ok && usd > MaxReportedCostUSD {
			// Implausible for one request, and past what the micro-dollar
			// ledgers can hold: price it from the catalogue instead.
			p.warnReportedCeiling(rc, a.Model, vendor, usd)
			ok = false
		}
	}
	if byok {
		rc.Metadata[MetadataIsBYOK] = "true"
	}
	if !ok {
		u.Cost, u.CostDecimal = nil, ""
		return
	}
	probe := *u
	probe.Cost, probe.CostDecimal = nil, ""
	card, _ := p.cardFor(rc, a, true, false, &probe)
	catalogue, catalogueOK := tokenCost(tokensOf(a, &probe), card)

	// The alias cost factor multiplies a stated cost as it does a catalogue
	// one (the card cardFor returned is already scaled); the ceiling and the
	// suspect-zero check read the vendor's own figure.
	stated := usd * p.aliasFactor(rc)
	u.Cost, u.CostDecimal = &stated, strconv.FormatFloat(stated, 'f', -1, 64)
	rc.Metadata[MetadataReportedUnit] = unit
	if catalogueOK {
		rc.Metadata[MetadataCatalogue] = formatMicros(usdToMicros(catalogue))
		if usd == 0 && catalogue > 0 && u.PromptTokens+u.CompletionTokens > 0 {
			// Recorded as stated, since free tiers exist, but an upstream
			// that wrongly says 0 on every call would stop budgets moving,
			// so the row is flagged and the operator told.
			rc.Metadata[MetadataReportedZero] = "true"
			p.warnReportedZero(rc, a.Model, vendor)
		}
	}
}

// reportedExtra is u's usage object as the vendor sent it, for the readers in
// reported.go: u.Extra plus the keys models.Usage names itself (cost,
// is_byok, cost_details), which never reach Extra. cost is the wire value
// (CostDecimal), so a cost object or a string stays what the vendor sent.
func reportedExtra(u *models.Usage) map[string]json.RawMessage {
	extra := make(map[string]json.RawMessage, len(u.Extra)+3)
	for k, v := range u.Extra {
		extra[k] = v
	}
	if u.CostDecimal != "" {
		extra["cost"] = json.RawMessage(u.CostDecimal)
	} else if u.Cost != nil {
		if raw, err := json.Marshal(*u.Cost); err == nil {
			extra["cost"] = raw
		}
	}
	if u.IsByok != nil {
		extra["is_byok"] = json.RawMessage(strconv.FormatBool(*u.IsByok))
	}
	if u.CostDetails != nil {
		if raw, err := json.Marshal(u.CostDetails); err == nil {
			extra["cost_details"] = raw
		}
	}
	return extra
}

// warnReportedZero logs, once per provider, model and whether the request
// was streamed, that a vendor stated a cost of 0 for a request the catalogue
// prices above 0. The cost stays 0; the warning names the switch that
// prices the provider from the catalogue instead.
func (p *Plugin) warnReportedZero(rc *models.RequestContext, model, vendor string) {
	if p.reportedZeroWarnedCount.Load() >= maxReportedZeroWarnings {
		return
	}
	key := rc.Provider + "\x00" + model + "\x00" + strconv.FormatBool(rc.IsStream)
	if _, seen := p.reportedZeroWarned.LoadOrStore(key, struct{}{}); seen {
		return
	}
	p.reportedZeroWarnedCount.Add(1)
	slog.Warn("cost: provider reported a cost of 0 for a request the catalogue prices above 0; recording 0",
		"provider", rc.Provider,
		"vendor", vendor,
		"model", model,
		"stream", rc.IsStream,
		"request_id", rc.RequestID,
		"hint", "if this provider should not be trusted for cost, set ignore_provider_cost: true on it in config.yaml",
	)
}

// warnReportedCeiling logs, once per provider, model and stream mode, that a
// stated cost above MaxReportedCostUSD was ignored. It shares the bounded
// warn-once set with warnReportedZero.
func (p *Plugin) warnReportedCeiling(rc *models.RequestContext, model, vendor string, reported float64) {
	if p.reportedZeroWarnedCount.Load() >= maxReportedZeroWarnings {
		return
	}
	key := "ceiling\x00" + rc.Provider + "\x00" + model + "\x00" + strconv.FormatBool(rc.IsStream)
	if _, seen := p.reportedZeroWarned.LoadOrStore(key, struct{}{}); seen {
		return
	}
	p.reportedZeroWarnedCount.Add(1)
	slog.Warn("cost: provider reported a cost above the per-request ceiling; using the catalogue",
		"provider", rc.Provider,
		"vendor", vendor,
		"model", model,
		"reported_usd", reported,
		"ceiling_usd", MaxReportedCostUSD,
		"request_id", rc.RequestID,
	)
}

// responseMissingUsage reports whether rc holds a successful token-billed
// provider response without a usage object. Requests that errored, timed out,
// or never received a response return false so they are not labeled unpriced.
func responseMissingUsage(rc *models.RequestContext) bool {
	if len(rc.Errors) > 0 || rc.Flags.Timeout {
		return false
	}
	switch rc.EndpointType {
	case "embedding":
		return rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage == nil
	case "image", "transcription", "translation", "transcription_relay",
		"speech", "speech_stream", "speech_relay", "rerank", "search",
		"ocr", "genai_embed", "video":
		return false
	default:
		return rc.Response != nil && rc.Response.Usage == nil
	}
}
