package cost

import (
	"encoding/json"
	"log/slog"
	"math"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// attemptCost is what pricing one attempt found.
type attemptCost struct {
	managed, billable, priced, estimated bool
	upstream, billed, landed             int64
	upstreamFeeBps, processingFeeBps     int
	source                               models.CostSource
	// reportedUSD is the upstream's stated cost in USD, unrounded, when the
	// attempt was priced at it (source provider_reported).
	reportedUSD float64
	// unpricedTier is the service tier of the answer that the list has no price for.
	unpricedTier string
}

// FinalizeRequest prices every attempt of rc and fills rc.Billing.
//
// Each attempt is priced on its own (PriceAttempt) and its costs are written
// back with rc.UpdateAttempt. The attempt that served is billable; any other
// is billable only when the upstream reported tokens for it, since one that
// failed before the upstream counted anything charged nothing. A request
// whose attempts no one recorded, or whose recorded attempts were all
// skipped, is priced as the one attempt it made.
//
// A managed cache hit made no upstream call and is not billable. A BYOK
// cache hit is priced as the one attempt it made, on the cached usage, from
// the catalogue: the vendor's stated cost cached with the answer is never
// read for it (applyVendorCost).
//
// rc.Billing.BilledMicros is the sum of the billable managed attempts'
// billed micros, never re-rounded, and the request's "cost" metadata is
// exactly that amount for a managed request (the BYOK upstream sum for a BYOK
// one), so what the client is shown is what settles.
func isZeroCostCacheHit(rc *models.RequestContext) bool {
	if !rc.Flags.CacheHit {
		return false
	}
	if rc.Metadata["billing_mode"] == models.BillingModeManaged {
		return true
	}
	// OME-1525: BYOK exact/conditional cache hits made no upstream call and cost $0.
	status := rc.Metadata["cache_status"]
	return status == "" || status == "hit_exact" || status == "hit_semantic" || status == "hit_conditional"
}

func (p *Plugin) FinalizeRequest(rc *models.RequestContext) {
	delete(rc.Metadata, MetadataFallback)
	rc.Billing.InclusiveOutcomes = nil
	rc.Billing.Charge = models.ChargeEvidence{}
	if isZeroCostCacheHit(rc) {
		rc.Billing.Charge = models.ChargeEvidence{Finalized: true, Known: true}
		rc.Billing.UpstreamMicros = 0
		rc.Billing.BilledMicros = 0
		rc.Billing.MarkupMicros = 0
		rc.Billing.LandedMicros = 0
		rc.Metadata["cost_source"] = string(models.CostSourceCacheHit)
		if rc.Metadata["billing_mode"] != models.BillingModeManaged {
			rc.Metadata["cost"] = "0.000000"
		}
		rc.Billing.CostSource = logCostSource(models.CostSourceCacheHit, nil, -1)
		return
	}
	if rc.Metadata["billing_mode"] == models.BillingModeManaged && rc.Request != nil && !rc.Request.Stream && rc.Response != nil && rc.Response.Usage.NeedsTokenEstimate() {
		rc.Response.Usage = billing.CompleteUsage(rc.Response.Usage, billing.EstimateResponseUsage(rc.SentRequest(), rc.Response))
	}
	attempts := rc.AttemptsSnapshot()
	recorded := len(attempts) > 0
	if !recorded {
		if !served(rc) {
			return // the request failed before anything was served
		}
		attempts = []models.Attempt{implicitAttempt(rc)}
	}
	serving := servingIndex(rc, attempts)
	if recorded {
		markFallbackHops(rc, attempts, serving)
	}
	if serving < 0 && served(rc) {
		// Every recorded attempt was skipped, so the one that served is not
		// among them: price the request as the one attempt it made, as when
		// none was recorded, rather than charge a skipped entry or nothing.
		attempts = append(attempts, implicitAttempt(rc))
		serving = len(attempts) - 1
	}
	if serving >= 0 && rc.Response != nil && rc.Response.UpstreamProvider != "" {
		attempts[serving].ServedUpstreamProvider = rc.Response.UpstreamProvider
		rc.Billing.ServedUpstreamProvider = rc.Response.UpstreamProvider
	}
	costs := make([]attemptCost, len(attempts))
	for i := range attempts {
		costs[i] = p.priceAttempt(rc, &attempts[i], i == serving)
		p.warnUnpricedTier(rc, &attempts[i], costs[i])
		if recorded {
			c := costs[i]
			rc.UpdateAttempt(attempts[i].AttemptID, func(a *models.Attempt) {
				c.applyTo(a)
				if i == serving {
					a.ServedUpstreamProvider = attempts[i].ServedUpstreamProvider
					if u := attemptUsage(rc, &attempts[i], true); u != nil {
						a.PromptTokens, a.CompletionTokens = u.PromptTokens, u.CompletionTokens
					}
				}
			})
		}
	}
	p.writeRequestBilling(rc, costs, serving)
	finalizeChargeEvidence(rc, attempts, costs)
}

// applyTo records c on its attempt.
func (c attemptCost) applyTo(a *models.Attempt) {
	a.Billable = c.billable
	a.UsageEstimated = a.UsageEstimated || c.estimated
	if !c.billable {
		return
	}
	a.UpstreamCostMicros, a.BilledCostMicros, a.CostSource = c.upstream, c.billed, c.source
	if c.managed {
		a.LandedCostMicros, a.UpstreamFeeBps, a.ProcessingFeeBps = c.landed, c.upstreamFeeBps, c.processingFeeBps
	}
}

// priceAttempt prices a, which served the request when serving is true.
func (p *Plugin) priceAttempt(rc *models.RequestContext, a *models.Attempt, serving bool) attemptCost {
	c := attemptCost{managed: a.CredentialType == models.CredentialManaged, estimated: a.UsageEstimated}
	if serving {
		c.estimated = a.UsageEstimated || rc.Metadata["usage_estimated"] == "true"
	}
	usage := attemptUsage(rc, a, serving)
	setPricedTier(rc, a, usage, serving)
	if result, ok := p.priceOwned(rc, a, usage, serving); ok {
		return result
	}
	if usage != nil {
		c.estimated = c.estimated || usage.Estimated
	}
	_, reported := reportedCost(usage)
	if !serving && !reported && (usage == nil || usage.PromptTokens+usage.CompletionTokens == 0) {
		return c // failed before the upstream counted anything
	}
	c.billable = true

	fees := p.fees()
	if c.managed {
		c.upstreamFeeBps, c.processingFeeBps = fees.UpstreamFeeBps[a.Provider], fees.ProcessingFeeBps
	}
	priced := *a
	priced.ProcessingFeeBps = c.processingFeeBps

	var orgPricingSnapshot *tenant.CostTrackingConfig
	if !c.managed && p.tenantStore != nil {
		if oc := p.tenantStore.Get(rc.Metadata[tenant.MetadataKeyOrgID]); oc != nil && oc.CostTracking != nil && oc.CostTracking.Enabled {
			orgPricingSnapshot = oc.CostTracking
		}
	}

	var usd float64
	var ok, modality bool
	// listSource is the source of the org's own price or the price list's:
	// unpriced when neither has one, "" when they were not asked.
	var listSource models.CostSource
	if serving {
		usd, c.source, ok, modality = p.priceEndpoint(rc, a)
		listSource = c.source
	}
	switch {
	case modality:
		if ok {
			c.upstream = usdToMicros(usd)
			c.billed, c.landed = billedAndLanded(c.upstream, c.managed, p.markupBps, c.upstreamFeeBps, c.processingFeeBps)
		}
	case usage == nil:
		ok = false // the response carried no usage to price
	case rc.EndpointType == "decision" && !decisionMetered(usage):
		// A successful decision with incomplete metering is not a measured
		// zero-cost call, even when a decision price card is available.
		ok = false
	default:
		if serving && !c.managed {
			// The trust rule for a vendor's own statement of the cost
			// (SetReportedCostVendors): the BYOK attempt that served is
			// priced at a trusted vendor's stated cost, else from the
			// catalogue. With no vendors set, only a request the
			// managed/BYOK split marked BYOK keeps the upstream's charge.
			p.applyVendorCost(rc, a, usage)
			_, reported = reportedCost(usage)
		}
		var card models.PriceCard
		card, listSource = p.cardFor(rc, a, serving, c.managed, usage)
		ok = p.priceTokens(rc, &priced, usage, card, listSource, reported, &c)
		if !ok && listSource == models.CostSourceCatalog && card.BeyondText() {
			listSource = models.CostSourceUnpriced // the gateway's own table lacks the model: the second list may have it
		}
	}
	if c.priced = ok; !ok {
		c.upstream, c.billed, c.landed, c.source = 0, 0, 0, models.CostSourceUnpriced
		if serving && !modality && usage == nil && (len(rc.Errors) > 0 || rc.Flags.Timeout || (rc.EndpointType != "genai_embed" && !responseMissingUsage(rc))) {
			// Failed or timed-out requests with no usage leave cost_source unset.
			c.source = ""
			return c
		}
		if serving && usedNothing(rc, usage, modality) {
			// The answer reported zero tokens, characters or seconds: there
			// was nothing to price, so the request is not flagged unpriced.
			c.source = ""
			return c
		}
		if !c.managed && serving && usage != nil && orgPricingSnapshot != nil && orgPricingSnapshot.CustomPricing[a.Model] != nil {
			// An explicit zero-rate org custom pricing entry leaves cost absent
			// without marking the request unpriced.
			c.source = ""
			return c
		}
		if !c.managed && serving && usage != nil && p.isStatedFree(rc, a, orgPricingSnapshot) {
			c.source = models.CostSourceModelDB
			return c
		}
		if !c.managed && !prepaidKey(rc) && p.priceAfterMiss(rc, &priced, usage, listSource, serving, modality, orgPricingSnapshot, &c) {
			return c
		}
		if !c.managed && !modality && usage != nil && listSource == models.CostSourceUnpriced && p.priceAtListPrice(rc, &priced, usage, serving, &c) {
			return c
		}
		if c.managed {
			countUnpricedManaged()
			slog.Warn("managed attempt has no price; it was not billed",
				"request_id", rc.RequestID, "provider", a.Provider, "model", a.Model, "endpoint", rc.EndpointType)
		} else if serving && usedBillable(rc, usage, modality) {
			// The operator hears once per model how to price it (a managed
			// attempt is logged above, every time, as it is not billed).
			p.warnUnpriced(rc, unpricedModel(rc, a), priceHintFor(rc.EndpointType))
		}
	}
	p.nativeHoldFloor(a, usage, serving, modality, &c)
	return c
}

// priceTokens prices usage on card, the card of source that cardFor found for
// a, into c. reported is whether usage carried an upstream's stated cost
// before cardFor read it. It returns false when nothing prices a.
func (p *Plugin) priceTokens(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, card models.PriceCard, source models.CostSource, reported bool, c *attemptCost) bool {
	var got string
	ok, skipFallback := false, false
	listed := card // the fee of a tool is not a price of the tier
	if !reported {
		card = p.cardAtTier(rc, a, usage, card, source, c)
	}
	if !c.managed && !reported && rc.EndpointType != "decision" && rc.EndpointType != "embedding" {
		if usd, priced, handled := p.priceBYOKModelDBOrOrg(rc, a, usage, card, source); handled {
			skipFallback = true
			if priced {
				c.upstream = usdToMicros(usd)
				c.billed, c.landed = billedAndLanded(c.upstream, false, p.markupBps, c.upstreamFeeBps, c.processingFeeBps)
				if source == "" || source == models.CostSourceUnpriced {
					c.source = models.CostSourceModelDB
				} else {
					c.source = source
				}
				ok = true
			}
		}
	}
	if !ok && !skipFallback {
		c.upstream, c.billed, c.landed, got, ok = PriceAttempt(a, usage, card, p.markupBps, c.upstreamFeeBps)
		c.source = source
		if got == string(models.CostSourceProviderReported) {
			c.source = models.CostSourceProviderReported
			c.reportedUSD, _ = reportedCost(usage)
		} else if !ok && !c.managed && source == models.CostSourceOrgCustom && usage != nil && validZeroOrgCard(card) {
			// Any valid finite non-negative org custom rate (including explicit zero)
			// is recorded as org_custom whenever the response carries usage.
			c.upstream, c.billed, c.landed = 0, 0, 0
			c.source = models.CostSourceOrgCustom
			ok = true
		}
	}
	p.addServerToolFees(rc, a, usage, listed, ok, c)
	return ok
}

// attemptUsage is the usage a is priced on, as its own copy: the response's
// for the attempt that served (every prompt token at the cached rate under
// the legacy cache_status "hit"), else the token counts recorded on a.
func attemptUsage(rc *models.RequestContext, a *models.Attempt, serving bool) *models.Usage {
	if !serving {
		if a.Usage != nil {
			copyUsage := *a.Usage
			return &copyUsage
		}
		if a.PromptTokens+a.CompletionTokens == 0 {
			return nil
		}
		return &models.Usage{PromptTokens: a.PromptTokens, CompletionTokens: a.CompletionTokens}
	}
	var u *models.Usage
	switch {
	case rc.EndpointType == "embedding":
		if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
			u = embeddingUsage(rc.EmbeddingResponse.Usage)
		} else if acc := rc.UsageForAccounting(); acc != nil {
			cp := *acc
			u = &cp
		}
		if u != nil && a.CredentialType == models.CredentialManaged && u.PromptTokens == 0 && u.TotalTokens == 0 && !u.HasReportedCost() {
			card := rc.Billing.ReservePrice
			if card == nil || (!card.ExplicitFree && card.Request == 0) {
				u = nil
			}
		}
	case rc.Response != nil && rc.Response.Usage != nil:
		cp := *rc.Response.Usage
		u = &cp
	default:
		if acc := rc.UsageForAccounting(); acc != nil {
			cp := *acc
			u = &cp
		}
	}
	if u != nil && rc.Metadata["cache_status"] == "hit" {
		u.ParseDetails()
		u.PromptDetails.CachedTokens = u.PromptTokens
		u.PromptDetails.CacheWriteTokens = 0
	} else if u != nil && (rc.Flags.CacheHit || rc.Metadata["cache_status"] == "hit_exact" || rc.Metadata["cache_status"] == "hit_semantic") {
		u.PromptDetails.CachedTokens = 0
		u.PromptTokensDetails = nil
	}
	return u
}

// catalogueNames are the names the BYOK attempt a's model is looked up under,
// for its recorded cost and for the price a budget holds it at.
func catalogueNames(rc *models.RequestContext, a *models.Attempt) []string {
	if movesDownModelChain(a.Kind) {
		return []string{a.Model}
	}
	return modelCandidates(rc, a.Model)
}

func (p *Plugin) priceBYOKModelDBOrOrg(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, card models.PriceCard, source models.CostSource) (usd float64, priced bool, handled bool) {
	if usage == nil {
		return 0, false, false
	}
	fromCache := rc.Flags.CacheHit || rc.Metadata["cache_status"] == "hit_exact" || rc.Metadata["cache_status"] == "hit_semantic"
	opts := modeldb.CostOptions{
		Cached:      rc.Metadata["cache_status"] == "hit",
		ServiceTier: usage.ServiceTier,
	}
	if !fromCache {
		opts.ReadTokens = usage.CachedTokens()
		opts.WriteTokens = usage.CacheCreationInputTokens
		if opts.WriteTokens == 0 && !opts.Cached {
			opts.WriteTokens = usage.CacheWriteTokens() // a stream has them in the details only
		}
		if usage.CacheCreation != nil {
			opts.HourWriteTokens = usage.CacheCreation.OneHourTokens
		} else {
			opts.HourWriteTokens = usage.HalfDayWriteTokens
		}
		if !longWritePriced(rc, usage.CacheCreation != nil) {
			opts.HourWriteTokens = 0
		}
	}
	return p.priceBYOKTokens(rc, a, usage.PromptTokens, usage.CompletionTokens, opts, card, source)
}

// priceBYOKTokens is priceBYOKModelDBOrOrg for these token counts. The price before a
// call comes from it too (Admission.Written), so the two cannot differ.
func (p *Plugin) priceBYOKTokens(rc *models.RequestContext, a *models.Attempt, prompt, completion int, opts modeldb.CostOptions, card models.PriceCard, source models.CostSource) (usd float64, priced bool, handled bool) {
	db := p.listFor(rc, a, p.modelDBFor(rc))
	if db == nil || card.Request > 0 || (card.Image > 0 && !card.InputImage) || card.WebSearch > 0 || card.Reasoning > 0 {
		return 0, false, false
	}
	table := p.priceTableName(rc, a.Provider)
	candidates := catalogueNames(rc, a)

	if (source == models.CostSourceModelDB || source == models.CostSourceUnpriced || source == "") && (card.Source == models.PriceSourceModelDB || card.Source == "") {
		for _, model := range candidates {
			if cost, ok := p.pricer().ownKeyDB(db, a.Provider, model, endpointID(rc, a)).CalculateProviderCostAt(model, a.Provider, table, prompt, completion, opts, billingTime(rc)); ok {
				return cost * p.aliasFactor(rc), true, true
			}
		}
		// If the modeldb card only had output pricing with zero input pricing,
		// CalculateProviderCost intentionally treats it as unpriced.
		if card.Source == models.PriceSourceModelDB && card.Prompt == 0 {
			return 0, false, true
		}
		return 0, false, false
	}
	if source == models.CostSourceOrgCustom && (opts.ReadTokens > 0 || opts.WriteTokens > 0) && card.Prompt > 0 {
		orgCandidates := candidates
		if !movesDownModelChain(a.Kind) {
			for _, extra := range []string{rc.RequestedModel, rc.Metadata["model_alias"]} {
				if extra != "" && !slices.Contains(orgCandidates, extra) {
					orgCandidates = append(append([]string(nil), orgCandidates...), extra)
				}
			}
		}
		for _, list := range []*modeldb.ModelDB{db, db.WithListPrices()} {
			for _, model := range orgCandidates {
				if cat, ok := list.ProviderPricingAt(model, a.Provider, table, billingTime(rc)); ok && cat.InputPerToken > 0 {
					input := cat.OrgPromptCost(prompt, opts, card.Prompt)
					output := float64(completion) * card.Completion
					return input + output, true, true
				}
			}
		}
	}
	return 0, false, false
}

func (p *Plugin) isStatedFree(rc *models.RequestContext, a *models.Attempt, orgPricing *tenant.CostTrackingConfig) bool {
	db := p.listFor(rc, a, p.modelDB())
	if db == nil {
		return false
	}
	table := p.priceTableName(rc, a.Provider)
	if rc.EndpointType == "embedding" {
		alias := a.Model
		wire := rc.EmbeddingServedModel
		targetPriced := func(name string) bool {
			if orgPricing != nil && orgPricing.CustomPricing[name] != nil {
				return true
			}
			_, priced := db.CalculateCost(db.PriceKey(name, a.Provider, table), 0, 0, modeldb.CostOptions{})
			return priced || db.StatedNonzero(name, a.Provider, table)
		}
		if req := rc.EmbeddingRequest; req != nil && req.Model != "" && req.Model != wire && targetPriced(req.Model) {
			return false
		}
		if wire != "" && targetPriced(wire) {
			return false
		}
		if wire == "" || a.Provider == "" {
			if freeKey, ok := db.StatedFreeKey(alias, a.Provider, table); ok {
				return orgPricing == nil || orgPricing.CustomPricing[freeKey] == nil
			}
			return false
		}
		if db.StatedNonzero(alias, a.Provider, table) {
			return false
		}
		wireTable := table
		if rc.EmbeddingPriceTable != "" {
			wireTable = rc.EmbeddingPriceTable
			if db.StatedNonzero(wire, a.Provider, wireTable) {
				return false
			}
		}
		if freeKey, ok := db.StatedFreeKey(alias, a.Provider, table); ok {
			if orgPricing == nil || orgPricing.CustomPricing[freeKey] == nil {
				return true
			}
		}
		var freeKey string
		var ok bool
		if wireTable == "azure" || a.Provider == "azure" {
			freeKey, ok = db.StatedFreeForProvider(wire, a.Provider, wireTable)
		} else {
			freeKey, ok = db.StatedFreeKey(wire, a.Provider, wireTable)
		}
		if !ok {
			return false
		}
		return orgPricing == nil || orgPricing.CustomPricing[freeKey] == nil
	}
	switch rc.EndpointType {
	case "", "chat", "responses", "messages", "completion", "completions", "anthropic_messages", "genai_generate", "genai_stream":
	default:
		return false
	}
	if db.StatedFree(a.Model, a.Provider, table) {
		return true
	}
	if movesDownModelChain(a.Kind) {
		return false // rc.Model is a model that failed, not the one that served
	}
	if rc.ResolvedModel != "" && rc.Model != "" && rc.Model != a.Model && db.StatedFree(rc.Model, a.Provider, table) {
		return true
	}
	return false
}

// embeddingUsage is an embedding's usage with both dimensions measured: its
// input as reported, and the zero output an embedding never has. Without the
// presence flags every embedding would read as incomplete native usage.
func embeddingUsage(e *models.EmbeddingUsage) *models.Usage {
	prompt, zero := e.PromptTokens, 0
	u := models.NewUsage(&prompt, &zero)
	u.TotalTokens = e.TotalTokens
	if extra := e.ReportedCostExtra(); len(extra) > 0 {
		cleanExtra := make(map[string]json.RawMessage, len(extra))
		for k, v := range extra {
			cleanExtra[k] = v
		}
		if raw, err := json.Marshal(cleanExtra); err == nil {
			var vendor models.Usage
			if json.Unmarshal(raw, &vendor) == nil {
				if vendor.Cost != nil && (*vendor.Cost < 0 || math.IsNaN(*vendor.Cost) || math.IsInf(*vendor.Cost, 0) || *vendor.Cost > MaxReportedCostUSD) {
					vendor.Cost = nil
					delete(cleanExtra, "cost")
				}
				u.Cost, u.CostDecimal, u.IsByok, u.CostDetails = vendor.Cost, vendor.CostDecimal, vendor.IsByok, vendor.CostDetails
			}
		}
		if len(cleanExtra) > 0 {
			u.Extra = cleanExtra
		}
	}
	return u
}

// implicitAttempt is the one attempt a request made when no attempt was
// recorded for it. A managed one is priced on the id it was sent upstream
// as, the id its hold was priced on, whatever model the upstream names in
// its answer: a routing variant keeps its own card.
func implicitAttempt(rc *models.RequestContext) models.Attempt {
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	credType := models.CredentialBYOK
	if rc.Metadata["billing_mode"] == models.BillingModeManaged {
		credType = models.CredentialManaged
		switch {
		case rc.Request != nil && rc.Request.Model != "":
			model = rc.Request.Model
		case rc.DecisionRequest != nil && rc.DecisionRequest.UpstreamModel != "":
			model = rc.DecisionRequest.UpstreamModel
		case rc.EmbeddingRequest != nil && rc.EmbeddingRequest.Model != "":
			model = rc.EmbeddingRequest.Model
		case rc.ImageRequest != nil && rc.ImageRequest.Model != "":
			model = rc.ImageRequest.Model
		case rc.SpeechRequest != nil && rc.SpeechRequest.Model != "":
			model = rc.SpeechRequest.Model
		case rc.TranscriptionReq != nil && rc.TranscriptionReq.Model != "":
			model = rc.TranscriptionReq.Model
		case rc.TranslationReq != nil && rc.TranslationReq.Model != "":
			model = rc.TranslationReq.Model
		case rc.RerankRequest != nil && rc.RerankRequest.Model != "":
			model = rc.RerankRequest.Model
		case rc.RoutedModel != "":
			model = rc.RoutedModel
		}
	}
	return models.Attempt{
		Provider: rc.Provider, Model: model, CredentialType: credType, Outcome: models.OutcomeSuccess,
		EndpointID: rc.Billing.EndpointID, ServedUpstreamProvider: rc.Billing.ServedUpstreamProvider,
		Pricing: models.NewAttemptPricing(&rc.Billing),
	}
}

// servingIndex is the attempt that served the request: the last that
// succeeded, else the last one that was sent, or -1 when nothing was served
// or no recorded attempt was sent. It never picks a skipped attempt or one of
// a provider that could not be set up: neither was dispatched, so it cannot
// have served, and pricing the answer on
// it would charge its card (and its billing mode) for another attempt's
// usage.
func servingIndex(rc *models.RequestContext, attempts []models.Attempt) int {
	if !served(rc) {
		return -1
	}
	for i := len(attempts) - 1; i >= 0; i-- {
		if attempts[i].Outcome == models.OutcomeSuccess {
			return i
		}
	}
	for i := len(attempts) - 1; i >= 0; i-- {
		if attempts[i].Outcome != models.OutcomeSkipped && !attempts[i].NotSent {
			return i
		}
	}
	return -1
}

// served reports whether the request got an answer to price.
func served(rc *models.RequestContext) bool {
	switch rc.EndpointType {
	case "embedding":
		return rc.EmbeddingResponse != nil || rc.ProviderUsage != nil
	case "image":
		return rc.ImageResponse != nil
	case "speech", "speech_stream", "speech_relay", "genai_embed":
		return rc.Metadata["input_characters"] != "" // set once the audio came back, or the relay closed
	case "transcription":
		return rc.TranscriptionResp != nil || rc.Metadata["audio_seconds"] != ""
	case "transcription_relay":
		return rc.Metadata["audio_seconds"] != "" // set when the relay closed
	case "translation":
		return rc.TranslationResp != nil || rc.Metadata["audio_seconds"] != ""
	case "rerank":
		return rc.RerankResponse != nil
	case "ocr":
		return rc.OCRResponse != nil
	case "search":
		return rc.SearchRequest != nil && rc.SearchResponse != nil
	default:
		return rc.Response != nil || rc.WithheldUsage != nil || rc.ProviderUsage != nil
	}
}

// decisionMetered reports whether a decision call's usage measured both
// token dimensions. The vendor's answer (models.DecisionResponse.TokenUsage)
// flags each dimension it reported, so a missing one leaves the call
// unpriced. A usage set in process with neither flag but a positive count
// (&models.Usage{PromptTokens: n}) carries no wire provenance to be
// incomplete against: it is priced on its counts as written, as a chat
// call's is. Negative counts, a partial output floor or a total alone never
// are.
func decisionMetered(usage *models.Usage) bool {
	if usage.HasPromptTokens() && usage.HasCompletionTokens() {
		return true
	}
	return !usage.HasPromptTokens() && !usage.HasCompletionTokens() && !usage.Estimated &&
		usage.CompletionTokenFloor() == 0 && usage.PromptTokens >= 0 && usage.CompletionTokens >= 0 &&
		usage.PromptTokens+usage.CompletionTokens > 0
}

// usedNothing reports whether the serving attempt's answer reported that it
// used nothing: zero tokens, zero characters of speech, or a measured zero
// seconds of audio. An answer with no usage at all, or audio whose length
// could not be read, did not report zero and stays unpriced.
func usedNothing(rc *models.RequestContext, usage *models.Usage, modality bool) bool {
	switch {
	case isSpeechEndpoint(rc.EndpointType):
		return speechCharacters(rc) == 0
	case isAudioSecondsEndpoint(rc.EndpointType):
		secs, measured := audioSeconds(rc)
		return measured && secs == 0
	case modality:
		return false
	default:
		return usage.HasPromptTokens() && usage.HasCompletionTokens() && usage.PromptTokens+usage.CompletionTokens == 0
	}
}

// usedBillable reports whether the serving attempt used something billable:
// tokens, or the units its endpoint is priced in (characters of speech,
// seconds of audio, images, pages, rerank searches).
func usedBillable(rc *models.RequestContext, usage *models.Usage, modality bool) bool {
	switch {
	case isSpeechEndpoint(rc.EndpointType):
		return speechCharacters(rc) > 0
	case isAudioSecondsEndpoint(rc.EndpointType):
		secs, measured := audioSeconds(rc)
		return measured && secs > 0
	case modality:
		return true
	default:
		return usage != nil && usage.PromptTokens+usage.CompletionTokens > 0
	}
}

// validZeroOrgCard reports whether card carries valid finite non-negative token
// rates suitable for recording an explicit zero org_custom cost.
func validZeroOrgCard(card models.PriceCard) bool {
	return !math.IsNaN(card.Prompt) && !math.IsInf(card.Prompt, 0) && card.Prompt >= 0 &&
		!math.IsNaN(card.Completion) && !math.IsInf(card.Completion, 0) && card.Completion >= 0
}
