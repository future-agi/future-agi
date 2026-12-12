package cost

import (
	"context"
	"fmt"
	"log/slog"
	"math"
	"slices"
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
	// the model database has no price for the model. The request is recorded
	// without a cost. Budgets price requests from their own table, so this flag
	// says nothing about whether a budget counted the request.
	CostSourceUnpriced = "unpriced"

	// CostSourceOrgCustom marks a cost priced from the org's own custom
	// pricing, which wins over every other source.
	CostSourceOrgCustom = "org_custom"

	// CostSourceProviderReported marks a cost the vendor stated in its own
	// response (see reported.go), recorded in place of the catalogue price.
	CostSourceProviderReported = "provider_reported"

	// CostSourceCatalogue marks a cost priced from the model database.
	CostSourceCatalogue = "catalogue"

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
)

// Where an operator sets a missing price, by the unit the endpoint is billed
// in. The budget plugin does not read the model database: it prices chat
// tokens from cost_tracking.custom_pricing, so every hint names that key too,
// or an operator who sets one of the two would think the gap is closed.
const (
	tokenPriceHint     = "set model_database.overrides.<model>.pricing (input_per_token / output_per_token, USD per token)"
	audioPriceHint     = "set model_database.overrides.<model>.pricing.input_per_second (USD per second of audio)"
	characterPriceHint = "set model_database.overrides.<model>.pricing.input_per_character (USD per character of text)"
	imagePriceHint     = "set model_database.overrides.<model>.pricing.output_per_image (USD per image)"
	queryPriceHint     = "set model_database.overrides.<model>.pricing.input_per_query (USD per query)"
	pagePriceHint      = "set model_database.overrides.<model>.pricing.per_page (USD per page)"
	budgetPriceHint    = "; budgets price chat tokens separately, from cost_tracking.custom_pricing.<model> (input_per_mtok / output_per_mtok, USD per million tokens)"
)

// Decision prices are read only from "decision:" keys (see
// modeldb.DecisionPricing), never from the chat override of the same name.
const decisionPriceHint = "set model_database.overrides.\"decision:<model>\".pricing (input_per_token / output_per_token, USD per token)"

// Plugin is a post-response pipeline plugin that calculates per-request cost.
type Plugin struct {
	modelDB          func() *modeldb.ModelDB // getter for hot-reloadable model database
	enabled          bool
	tenantStore      *tenant.Store
	aliasCostFactors map[string]float64 // alias prefix → cost multiplier
	priceTables      func(rc *models.RequestContext) string
	reportedVendors  func(rc *models.RequestContext) string

	unpricedWarned      sync.Map     // price hint + model → struct{}: already warned about
	unpricedWarnedCount atomic.Int32 // size of unpricedWarned, for the cap

	reportedZeroWarned      sync.Map     // provider + model + streamed → struct{}
	reportedZeroWarnedCount atomic.Int32 // size of reportedZeroWarned, for the cap
}

// New creates a new cost tracking plugin.
func New(enabled bool, modelDBGetter func() *modeldb.ModelDB, tenantStore *tenant.Store, aliasCostFactors map[string]float64) *Plugin {
	return &Plugin{
		modelDB:          modelDBGetter,
		enabled:          enabled,
		tenantStore:      tenantStore,
		aliasCostFactors: aliasCostFactors,
	}
}

// SetPriceTables gives the plugin the name the price table keys the models of
// the provider that served rc under, as that provider states it.
func (p *Plugin) SetPriceTables(f func(rc *models.RequestContext) string) {
	p.priceTables = f
}

// SetReportedCostVendors gives the plugin, for a request, the vendor whose own
// statement of the request's cost it may record ("openrouter", "perplexity",
// "xai"), or "" to price the request from the catalogue. Unset, every request
// is priced from the catalogue.
func (p *Plugin) SetReportedCostVendors(f func(rc *models.RequestContext) string) {
	p.reportedVendors = f
}

func (p *Plugin) Name() string               { return "cost" }
func (p *Plugin) Priority() int              { return 500 }
func (p *Plugin) ShouldSkipOnCacheHit() bool { return true } // No cost to calculate on cache hits.

// ProcessRequest is a no-op for the cost plugin.
func (p *Plugin) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// ProcessResponse calculates request cost from usage data and stores it in metadata.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}

	// Gateway cache hits make no upstream provider call, so incurred cost is
	// always zero even when the cached response carries token usage.
	if rc.Flags.CacheHit {
		rc.Metadata["cost"] = "0.000000"
		rc.Metadata["cost_source"] = CostSourceCacheHit
		return pipeline.ResultContinue()
	}

	// Video tariffs are pinned independently of the chat model database.
	switch rc.EndpointType {
	case "video":
		value, err := strconv.ParseFloat(rc.Metadata[models.MetadataVideoCostUSD], 64)
		if err == nil && value >= 0 && !math.IsNaN(value) && !math.IsInf(value, 0) {
			rc.Metadata["cost"] = fmt.Sprintf("%.6f", value)
		}
		return pipeline.ResultContinue()
	}
	if p.modelDB == nil {
		return pipeline.ResultContinue()
	}
	db := p.modelDB()
	if db == nil {
		return pipeline.ResultContinue()
	}

	// Try resolved model first (actual model used), then requested model.
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}

	// Check for per-org custom pricing. The org's config is read once, so the
	// served-key check below sees the same config as this one.
	var orgPricing *tenant.CostTrackingConfig
	if p.tenantStore != nil {
		if orgID := rc.Metadata[tenant.MetadataKeyOrgID]; orgID != "" {
			if orgCfg := p.tenantStore.Get(orgID); orgCfg != nil && orgCfg.CostTracking != nil && orgCfg.CostTracking.Enabled {
				orgPricing = orgCfg.CostTracking
			}
		}
	}
	if orgPricing != nil && len(orgPricing.CustomPricing) > 0 {
		if orgCost, found, record := p.tryOrgPricing(db, rc, model, orgPricing); found {
			if record {
				rc.Metadata["cost"] = fmt.Sprintf("%.6f", orgCost)
				rc.Metadata["cost_source"] = CostSourceOrgCustom
			}
			return pipeline.ResultContinue()
		}
	}

	// After org pricing, which is keyed by the name the org configured.
	served := model
	table := p.tableName(rc)
	model = db.PriceKey(model, rc.Provider, table)

	opts := modeldb.CostOptions{
		Cached: rc.Metadata["cache_status"] == "hit",
	}

	var cost float64
	var ok bool
	// source is where cost came from, when it was priced.
	source := CostSourceCatalogue
	// catalogue is the catalogue's price for a request whose vendor stated
	// its own; catalogueOK says the catalogue priced it.
	var catalogue float64
	var catalogueOK bool
	// billed is how much the request used, in the unit its endpoint is priced
	// by: tokens, seconds of audio, or characters of text. A positive amount
	// with no price is what goes unpriced.
	var billed float64
	var statedFree bool
	priceHint := tokenPriceHint

	switch rc.EndpointType {
	case "embedding":
		if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
			billed = float64(rc.EmbeddingResponse.Usage.PromptTokens)
			cost, ok = db.CalculateCost(model, rc.EmbeddingResponse.Usage.PromptTokens, 0, opts)
			if !ok && billed > 0 {
				statedFree = embeddingStatedFree(db, rc, orgPricing, served, table)
			}
		}
	case "image":
		priceHint = imagePriceHint
		cost, ok, billed = imageCost(db, model, rc)
		if !ok && rc.ResolvedModel != "" && rc.Model != "" && rc.ResolvedModel != rc.Model {
			altModel := db.PriceKey(rc.Model, rc.Provider, table)
			if altCost, altOK, altBilled := imageCost(db, altModel, rc); altOK {
				cost, ok, billed = altCost, altOK, altBilled
			}
		}
		if vendor := p.reportedVendor(rc); vendor != "" && rc.ImageResponse != nil {
			if extra := rc.ImageResponse.ReportedCostExtra(); len(extra) > 0 {
				reported, unit, byok, reportedOK := readReportedCost(vendor, extra)
				if reportedOK && reported > MaxReportedCostUSD {
					p.warnReportedCeiling(rc, model, vendor, reported)
					reportedOK = false
				}
				if byok {
					rc.Metadata[MetadataIsBYOK] = "true"
				}
				if reportedOK {
					catalogue, catalogueOK = cost, ok
					cost, ok = reported, true
					source = CostSourceProviderReported
					rc.Metadata[MetadataReportedUnit] = unit
					if reported == 0 && billed > 0 && catalogueOK && catalogue > 0 {
						rc.Metadata[MetadataReportedZero] = "true"
						p.warnReportedZero(rc, model, vendor)
					}
				}
			}
		}
	case "transcription", "translation", "transcription_relay":
		priceHint = audioPriceHint
		if seconds, err := strconv.ParseFloat(rc.Metadata["audio_seconds"], 64); err == nil {
			billed = seconds
			cost, ok = db.AudioCost(model, seconds)
		}
	case "speech", "speech_stream", "speech_relay":
		priceHint = characterPriceHint
		if characters, err := strconv.Atoi(rc.Metadata["input_characters"]); err == nil {
			billed = float64(characters)
			cost, ok = db.CharacterCost(model, characters)
		}
	case "rerank":
		priceHint = queryPriceHint
		if rc.RerankResponse != nil {
			units := searchUnits(rc.RerankResponse)
			billed = float64(units)
			cost, ok = db.QueryCost(model, units)
		}
	case "search":
		// A search has no model: the price table lists it under
		// "<search provider>/search", per request.
		priceHint = queryPriceHint
		if rc.SearchResponse != nil && rc.SearchRequest != nil {
			model = rc.SearchRequest.SearchProvider + "/search"
			billed = 1
			cost, ok = db.QueryCost(model, 1)
		}
	case "ocr":
		priceHint = pagePriceHint
		if pages := ocrPages(rc.OCRResponse); pages > 0 {
			billed = float64(pages)
			cost, ok = db.PageCost(model, pages)
		}
	case "genai_embed":
		// The response carries no usage, so a model priced per token cannot
		// be priced here; it is recorded as unpriced rather than as free.
		priceHint = characterPriceHint
		if characters, err := strconv.Atoi(rc.Metadata["input_characters"]); err == nil {
			billed = float64(characters)
			cost, ok = db.CharacterCost(model, characters)
		}
	case "decision":
		// Decision prices live under their own "decision:" keys: a decision
		// model can share a chat model's name at another price.
		if rc.Response == nil || rc.Response.Usage == nil {
			return pipeline.ResultContinue()
		}
		priceHint = decisionPriceHint
		usage := rc.Response.Usage
		// An unpriced decision model is marked unpriced like any other, never
		// recorded as free.
		billed = float64(usage.PromptTokens + usage.CompletionTokens)
		// Exact prices for every name first, then normalized Jev names, so an
		// override on any name the call goes by is never shadowed.
		cost, ok = db.CalculateDecisionCostAny(decisionModelNames(rc), usage.PromptTokens, usage.CompletionTokens)
	default: // "chat" or empty
		var consultRequested bool
		if rc.Response == nil || rc.Response.Usage == nil {
			return pipeline.ResultContinue()
		}
		usage := rc.Response.Usage
		billed = float64(usage.PromptTokens + usage.CompletionTokens)
		if !servedFromCache(rc) {
			opts = promptCacheOptions(usage)
		}
		cost, ok = db.CalculateProviderCost(served, rc.Provider, table, usage.PromptTokens, usage.CompletionTokens, opts)
		if !ok && rc.ResolvedModel != "" && rc.Model != "" {
			consultRequested = true
			cost, ok = db.CalculateProviderCost(rc.Model, rc.Provider, table, usage.PromptTokens, usage.CompletionTokens, opts)
		}
		// A trusted vendor's own statement of the cost wins over the
		// catalogue, operator overrides included; org custom pricing has
		// already won over both.
		if vendor := p.reportedVendor(rc); vendor != "" {
			reported, unit, byok, reportedOK := readReportedCost(vendor, usage.Extra)
			if reportedOK && reported > MaxReportedCostUSD {
				// Implausible for one request, and past what the micro-dollar
				// ledgers can hold: price it from the catalogue instead.
				p.warnReportedCeiling(rc, model, vendor, reported)
				reportedOK = false
			}
			if byok {
				rc.Metadata[MetadataIsBYOK] = "true"
			}
			if reportedOK {
				catalogue, catalogueOK = cost, ok
				cost, ok = reported, true
				source = CostSourceProviderReported
				rc.Metadata[MetadataReportedUnit] = unit
				if reported == 0 && billed > 0 && catalogueOK && catalogue > 0 {
					// Recorded as stated, since free tiers exist, but an
					// upstream that wrongly says 0 on every call would stop
					// budgets moving, so the row is flagged and the operator told.
					rc.Metadata[MetadataReportedZero] = "true"
					p.warnReportedZero(rc, model, vendor)
				}
			}
		}
		if !ok && billed > 0 {
			statedFree = db.StatedFree(served, rc.Provider, table) || (consultRequested && db.StatedFree(rc.Model, rc.Provider, table))
		}
	}

	if ok {
		// Apply alias-based cost factors from config.
		factor := p.aliasCostFactor(rc)
		cost *= factor
		rc.Metadata["cost"] = fmt.Sprintf("%.6f", cost)
		if source == CostSourceProviderReported && cost > 0 && rc.Metadata["cost"] == "0.000000" {
			// Six places would round the vendor's non-zero cost to "0.000000",
			// which every reader of "cost" takes for a vendor-stated $0.
			rc.Metadata["cost"] = strconv.FormatFloat(cost, 'f', -1, 64)
		}
		rc.Metadata["cost_source"] = source
		if catalogueOK {
			rc.Metadata[MetadataCatalogue] = fmt.Sprintf("%.6f", catalogue*factor)
		}
	} else if statedFree {
		// A stated zero corrects provenance only. Setting cost here would
		// change budget and header behavior for previously unpriced requests.
		rc.Metadata["cost_source"] = CostSourceCatalogue
	} else if billed > 0 {
		// The request used something billable but there is no price for this
		// model. Leaving this silent made the request look free in the request
		// log and analytics. Mark the request so they can surface it, and tell
		// the operator once per model.
		rc.Metadata["cost_source"] = CostSourceUnpriced
		p.warnUnpriced(rc, model, priceHint)
	}

	return pipeline.ResultContinue()
}

// aliasCostFactor is the configured multiplier for rc's model alias, or 1.
func (p *Plugin) aliasCostFactor(rc *models.RequestContext) float64 {
	if alias := rc.Metadata["model_alias"]; alias != "" && len(p.aliasCostFactors) > 0 {
		for prefix, factor := range p.aliasCostFactors {
			if strings.HasPrefix(alias, prefix) {
				return factor
			}
		}
	}
	return 1
}

// embeddingStatedFree runs only after the alias could not be charged. Prices
// on the configured target or wire model veto either free declaration; they
// never supply a charge. Use the same org snapshot that was checked for the alias.
func embeddingStatedFree(db *modeldb.ModelDB, rc *models.RequestContext, orgPricing *tenant.CostTrackingConfig, alias, table string) bool {
	wire := rc.EmbeddingServedModel
	targetPriced := func(name string) bool {
		if orgPricing != nil && orgPricing.CustomPricing[name] != nil {
			return true
		}
		// Include the ordinary calculator's fallbacks, as on a direct call.
		_, priced := db.CalculateCost(db.PriceKey(name, rc.Provider, table), 0, 0, modeldb.CostOptions{})
		return priced || db.StatedNonzero(name, rc.Provider, table)
	}
	if req := rc.EmbeddingRequest; req != nil && req.Model != "" && req.Model != wire && targetPriced(req.Model) {
		return false
	}
	if wire != "" && targetPriced(wire) {
		return false
	}
	if wire == "" || rc.Provider == "" {
		return db.StatedFree(alias, rc.Provider, table)
	}
	if db.StatedNonzero(alias, rc.Provider, table) {
		return false
	}
	if m, ok := db.Get(db.PriceKey(alias, rc.Provider, table)); ok && m.Pricing.HasRate() {
		return false
	}
	wireTable := table
	if rc.EmbeddingPriceTable != "" {
		wireTable = rc.EmbeddingPriceTable
		if db.StatedNonzero(wire, rc.Provider, wireTable) {
			return false
		}
	}
	return db.StatedFree(alias, rc.Provider, table) || db.StatedFree(wire, rc.Provider, wireTable)
}

// reportedVendor is the vendor whose stated cost the plugin may record for
// rc, or "" when rc is priced from the catalogue.
//
// A cache hit never has one. Its response still carries the usage the vendor
// reported for the request that filled the cache, but no vendor served this
// one, so it is priced as cache hits were before vendor costs were read: from
// the catalogue, on the cached usage (an exact hit skips this plugin).
func (p *Plugin) reportedVendor(rc *models.RequestContext) string {
	if p.reportedVendors == nil || rc.Provider == "" || servedFromCache(rc) {
		return ""
	}
	return p.reportedVendors(rc)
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

// tableName is the name the price table keys rc's provider's models under, or
// "" when the provider states none.
func (p *Plugin) tableName(rc *models.RequestContext) string {
	if p.priceTables == nil || rc.Provider == "" {
		return ""
	}
	return p.priceTables(rc)
}

// imageCost prices an image call: by tokens when the upstream reported them,
// as the gpt-image models do, otherwise per image at the size and quality the
// request asked for. billed is what was used, priced or not.
func imageCost(db *modeldb.ModelDB, model string, rc *models.RequestContext) (cost float64, ok bool, billed float64) {
	resp := rc.ImageResponse
	if resp == nil {
		return 0, false, 0
	}
	if u := resp.Usage; u != nil && u.TotalTokens > 0 {
		textIn, imageIn := u.InputTokens, 0
		if d := u.InputTokensDetails; d != nil {
			textIn, imageIn = d.TextTokens, d.ImageTokens
		}
		cost, ok = db.ImageTokenCost(model, textIn, imageIn, u.OutputTokens)
		return cost, ok, float64(u.TotalTokens)
	}
	n := len(resp.Data)
	if n == 0 {
		return 0, false, 0
	}
	var size, quality string
	if req := rc.ImageRequest; req != nil {
		size, quality = req.Size, req.Quality
	}
	cost, ok = db.ImageCost(model, size, quality, n)
	return cost, ok, float64(n)
}

func promptCacheOptions(usage *models.Usage) modeldb.CostOptions {
	opts := modeldb.CostOptions{ReadTokens: usage.CachedTokens(), WriteTokens: usage.CacheCreationInputTokens}
	if usage.CacheCreation != nil {
		opts.HourWriteTokens = usage.CacheCreation.OneHourTokens
	}
	return opts
}

// searchUnits is how many search units a rerank call is billed for: the
// count the upstream reports, or one call when it reports none.
func searchUnits(resp *models.RerankResponse) int {
	if resp.Meta != nil {
		if units := resp.Meta.BilledUnits["search_units"]; units > 0 {
			return units
		}
	}
	return 1
}

// ocrPages is how many pages an OCR call read.
func ocrPages(resp *models.OCRResponse) int {
	if resp == nil {
		return 0
	}
	if resp.UsageInfo != nil && resp.UsageInfo.PagesProcessed > 0 {
		return resp.UsageInfo.PagesProcessed
	}
	return len(resp.Pages)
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

// tryOrgPricing checks per-org custom pricing for the model.
// A free cache rate on otherwise billable usage is a recorded price, unlike
// a request without usage or an org tariff with no billable rate at all.
func (p *Plugin) tryOrgPricing(db *modeldb.ModelDB, rc *models.RequestContext, model string, ct *tenant.CostTrackingConfig) (cost float64, found, record bool) {
	var pricing *tenant.CustomPricing
	if rc.EndpointType == "decision" {
		for _, m := range decisionOrgPriceNames(rc) {
			if pricing = ct.CustomPricing[m]; pricing != nil {
				break
			}
		}
	} else {
		pricing = ct.CustomPricing[model]
		if pricing == nil && model == rc.ResolvedModel && rc.Model != "" {
			pricing = ct.CustomPricing[rc.Model]
		}
	}
	if pricing == nil {
		return 0, false, false // No org pricing for this model, fall through to global.
	}

	var promptTokens, completionTokens int
	switch rc.EndpointType {
	case "embedding":
		if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
			promptTokens = rc.EmbeddingResponse.Usage.PromptTokens
		}
	default:
		if rc.Response == nil || rc.Response.Usage == nil {
			return 0, true, false
		}
		promptTokens = rc.Response.Usage.PromptTokens
		completionTokens = rc.Response.Usage.CompletionTokens
	}

	orgRate := pricing.InputPerMTok / 1_000_000
	input := float64(promptTokens) * orgRate
	output := float64(completionTokens) * pricing.OutputPerMTok / 1_000_000
	record = input+output > 0
	if rc.EndpointType != "embedding" && !servedFromCache(rc) {
		opts := promptCacheOptions(rc.Response.Usage)
		if opts.ReadTokens > 0 || opts.WriteTokens > 0 {
			table := p.tableName(rc)
			cat, ok := db.GetPricing(db.PriceKey(model, rc.Provider, table))
			if (!ok || cat.InputPerToken == 0) && rc.Model != "" && rc.Model != model {
				cat, ok = db.GetPricing(db.PriceKey(rc.Model, rc.Provider, table))
			}
			if !ok && rc.RequestedModel != "" && rc.RequestedModel != rc.Model && rc.RequestedModel != model {
				cat, ok = db.GetPricing(db.PriceKey(rc.RequestedModel, rc.Provider, table))
			}
			if ok {
				input = cat.OrgPromptCost(promptTokens, opts, orgRate)
			}
		}
	}
	return input + output, true, record
}

// decisionOrgPriceNames is the order an org's custom decision prices are
// looked up in. It does not depend on the form of the vendor's answer: a
// resolved name counts first only when it is a name of its own (a dated
// release such as "typesafe/jev-1.13-20260917"), not when the answer left the
// model out (ResolvedModel is then the upstream name) or echoed a name the
// call was sent as. Then GET /v1/decisions/models's order for the entry
// (newDecisionModel): the provider-qualified upstream name the listing shows
// as the id, then the upstream name. Only then the caller's own name, which
// for a call by the listed id or the configured name is one of those two;
// then the remaining names of decisionModelNames.
func decisionOrgPriceNames(rc *models.RequestContext) []string {
	names := make([]string, 0, 6)
	add := func(name string) {
		if name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	upstream := ""
	if rc.DecisionRequest != nil {
		upstream = rc.DecisionRequest.UpstreamModel
	}
	if rc.ResolvedModel != upstream && rc.ResolvedModel != rc.Model {
		add(rc.ResolvedModel)
	}
	if rc.Provider != "" && upstream != "" {
		// The listing's id is always the provider plus the name sent
		// upstream, even when that name starts with the provider's own
		// prefix ("openrouter/openrouter/auto").
		add(rc.Provider + "/" + upstream)
	}
	add(upstream)
	add(rc.Model)
	for _, name := range decisionModelNames(rc) {
		add(name)
	}
	return names
}

// decisionModelNames lists the names a decision call's model goes by: the
// model the vendor reports, the one it was sent, the one the caller named,
// and the provider-qualified id GET /v1/decisions/models lists and prices
// ("typesafe/jev-latest"), so a bare "jev-latest" is charged the price the
// listing shows.
func decisionModelNames(rc *models.RequestContext) []string {
	names := make([]string, 0, 5)
	add := func(name string) {
		if name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	add(rc.ResolvedModel)
	upstream := ""
	if rc.DecisionRequest != nil {
		upstream = rc.DecisionRequest.UpstreamModel
		add(upstream)
	}
	add(rc.Model)
	if rc.Provider != "" {
		for _, m := range []string{upstream, rc.Model} {
			if m != "" && !strings.HasPrefix(m, rc.Provider+"/") {
				add(rc.Provider + "/" + m)
			}
		}
	}
	return names
}

// servedFromCache reports whether rc's response came from a cache or another
// short-circuiting plugin rather than from a provider.
func servedFromCache(rc *models.RequestContext) bool {
	return rc.Flags.CacheHit || rc.Flags.ShortCircuited || strings.HasPrefix(rc.Metadata["cache_status"], "hit")
}
