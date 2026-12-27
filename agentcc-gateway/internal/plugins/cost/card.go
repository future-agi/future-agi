package cost

import (
	"encoding/json"
	"math"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/dimensional"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// cardFor returns the card a token-priced attempt is priced on, and the cost
// source it records when the upstream reported no charge: the
// served endpoint's card, else the reserve card when the served endpoint of
// an endpoint set is unknown (catalog_max), else the provider's price for
// the model. A BYOK attempt with the org's own price for the model
// (orgCard: custom_pricing, then the model_database override) is priced on
// it, ahead of any reported charge: that price is the org's own accounting.
// A managed attempt never is: it stays on FutureAGI's card. An empty card
// leaves the attempt unpriced.
//
// A BYOK hop down a model fallback chain (movesDownModelChain) is looked up
// in the catalog under its own model only, so it takes its own listed price
// or none. modelCandidates would add the model asked for when the hop's host
// answers naming the id it was sent, which makes the hop's model the
// resolved one: the hop, another model than the one asked for, would take
// that model's listed price. A managed attempt's lookup is not changed here.
func (p *Plugin) cardFor(rc *models.RequestContext, a *models.Attempt, serving, managed bool, usage *models.Usage) (models.PriceCard, models.CostSource) {
	if rc.EndpointType == "decision" {
		// Only a decision price prices a decision call, never a chat card of
		// the same name (decisionCard).
		return p.decisionCard(rc, a, usage)
	}
	if !managed {
		if card, ok := p.orgCard(rc, a, endpointID(rc, a)); ok {
			if usage != nil {
				usage.Cost = nil // usage is the attempt's own copy
			}
			return withoutUnusedImageLine(rc, card, usage, serving), models.CostSourceOrgCustom
		}
	}
	if managed {
		if card, source, ok := endpointSetCard(rc, a, serving); ok {
			return card, source
		}
		if a.Pricing != nil && a.Pricing.ReservePrice != nil {
			card := a.Pricing.ReservePrice
			return *card, costSourceOf(card.Source)
		}
		if a.Pricing == nil && serving && rc.Billing.ReservePrice != nil {
			return *rc.Billing.ReservePrice, costSourceOf(rc.Billing.ReservePrice.Source)
		}
	}
	var candidates []string
	if !managed && movesDownModelChain(a.Kind) {
		candidates = []string{a.Model}
	} else {
		candidates = modelCandidates(rc, a.Model)
	}
	pr := p.pricer()
	if !managed {
		pr = p.pricerFor(rc, a)
	}
	for _, model := range candidates {
		if card, source, ok := pr.CardAt(a.Provider, model, endpointID(rc, a), managed, billingTime(rc)); ok {
			if !managed {
				card = withoutUnusedImageLine(rc, scaleCard(card, p.aliasFactor(rc)), usage, serving)
			}
			return card, source
		}
	}
	if !managed {
		// The provider's own ID priced nothing: try the name the price table
		// keys its models under (SetPriceTables), "vertex_ai" for a Gemini
		// provider named "vertex_ai_global".
		for _, model := range candidates {
			if card, ok := p.tableCard(rc, a, model); ok {
				return withoutUnusedImageLine(rc, scaleCard(card, p.aliasFactor(rc)), usage, serving), models.CostSourceModelDB
			}
		}
	}
	return models.PriceCard{}, models.CostSourceUnpriced
}

// billingTime is the instant a request's prices are read at: its start, so a
// stream that crosses a price change bills at the price it started under.
// A request with no recorded start is priced by the pricing clock.
func billingTime(rc *models.RequestContext) time.Time {
	if !rc.StartTime.IsZero() {
		return rc.StartTime
	}
	return modeldb.Now()
}

// withoutUnusedImageLine is a BYOK attempt's card without its per-image
// price when the call is known to have no image that price charges, so the
// tokens price the call: the bundled table lists such a price for some chat
// models (an input one for OpenRouter's Claude, an output one for Vertex AI's
// gemini-3.1-pro-preview). A price per input image (PriceCard.InputImage)
// goes when the request carried no image (carriesNoImage), a price per output
// image when the attempt served the request and its answer holds none (answersNoImage).
// Any other card is returned as it is, so a call with an image, or one whose
// images are not known, stays unpriced rather than have its image price
// dropped (tokenCharges), as does a card whose image price is not a positive
// number.
func withoutUnusedImageLine(rc *models.RequestContext, card models.PriceCard, usage *models.Usage, serving bool) models.PriceCard {
	if !(card.Image > 0) || math.IsInf(card.Image, 1) || card.Inclusive != nil {
		return card
	}
	if !card.InputImage && !(serving && answersNoImage(rc, usage)) {
		return card
	}
	if (card.InputImage || card.AlsoInputImage) && !carriesNoImage(rc) {
		return card
	}
	return card.WithoutImage()
}

// answersNoImage reports whether the answer to rc, which reported usage, is
// known to hold no image. The Gemini adapter and the native Gemini routes
// record what they saw of the answer (Usage.Media); a stream that was cut is
// judged on what arrived, as its tokens are. Else a non-streamed chat answer
// is read. Any other answer is not known: what rc.Response holds of a stream,
// or of a route that passes the provider's bytes through (rc.PassThrough), is
// its usage and at most its text, assembled for the checks.
func answersNoImage(rc *models.RequestContext, usage *models.Usage) bool {
	if usage != nil && usage.Media != nil {
		return usage.Media.ObservedImageParts == 0 && !usage.Media.InvalidImage
	}
	if rc.IsStream || rc.PassThrough != nil || rc.Response == nil || len(rc.Response.Choices) == 0 {
		return false
	}
	for _, choice := range rc.Response.Choices {
		if len(choice.Message.Images) != 0 || !holdsOnlyText(choice.Message.Content) {
			return false
		}
	}
	return true
}

// holdsOnlyText reports whether a message's content is absent, a text, or
// parts that are all text, with no image written into the text.
func holdsOnlyText(content json.RawMessage) bool {
	var text *string // nil for null
	if len(content) == 0 || json.Unmarshal(content, &text) == nil {
		return text == nil || !holdsImageURL(*text)
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(content, &parts) != nil {
		return false
	}
	for _, part := range parts {
		if part.Type != "text" || holdsImageURL(part.Text) {
			return false
		}
	}
	return true
}

// holdsImageURL reports whether text holds an image as a data URL: some
// OpenAI-compatible hosts answer with an image that way.
func holdsImageURL(text string) bool {
	return strings.Contains(strings.ToLower(text), "data:image/")
}

// carriesNoImage reports whether rc's request is known to carry no image: a
// chat-shaped request (a chat, Messages or completions call) whose messages
// hold no image part and no image of an earlier answer, every part of a kind
// dimensional.InputImageOccurrences reads; or a Responses request whose
// input is one string and that names no state stored at the provider
// (previous_response_id, conversation, a stored prompt), which could hold
// images the body does not show.
func carriesNoImage(rc *models.RequestContext) bool {
	if req := rc.Request; req != nil {
		for _, msg := range req.Messages {
			if len(msg.Images) != 0 {
				return false
			}
		}
		images, err := dimensional.InputImageOccurrences(req)
		return err == nil && images == 0
	}
	body, ok := rc.PassThrough.(interface{ Body() []byte })
	if !ok || rc.EndpointType != "responses" {
		return false
	}
	var top map[string]json.RawMessage
	if json.Unmarshal(body.Body(), &top) != nil {
		return false
	}
	for _, stored := range []string{"previous_response_id", "conversation", "prompt"} {
		if raw, ok := top[stored]; ok && string(raw) != "null" {
			return false
		}
	}
	var input string
	return json.Unmarshal(top["input"], &input) == nil
}

// endpointSetCard prices a managed attempt inside an endpoint set: the card
// of the endpoint that served (the set's only endpoint when the upstream
// names none), or, when that is unknown, the reserve card (the highest in the
// set), recorded as catalog_max.
func endpointSetCard(rc *models.RequestContext, a *models.Attempt, serving bool) (models.PriceCard, models.CostSource, bool) {
	set, reserve := rc.Billing.EndpointSet, rc.Billing.ReservePrice
	if a.Pricing != nil {
		set, reserve = a.Pricing.EndpointSet, a.Pricing.ReservePrice
	}
	if len(set) == 0 {
		return models.PriceCard{}, "", false
	}
	served := a.ServedUpstreamProvider
	if served == "" && serving && a.Pricing == nil {
		served = rc.Billing.ServedUpstreamProvider
	}
	if served != "" {
		var matched *models.PriceCard
		ambiguous := false
		for _, ref := range set {
			if strings.EqualFold(strings.TrimSpace(ref.UpstreamProvider), strings.TrimSpace(served)) ||
				(ref.ProviderName != "" && strings.EqualFold(strings.TrimSpace(ref.ProviderName), strings.TrimSpace(served))) {
				if matched != nil && !reflect.DeepEqual(*matched, ref.Price) {
					ambiguous = true
				}
				card := ref.Price
				matched = &card
			}
		}
		if matched != nil && !ambiguous {
			return *matched, costSourceOf(matched.Source), true
		}
	} else if len(set) == 1 {
		// A set of one endpoint names the endpoint that served when the
		// upstream does not say: a direct price-card source reports no served
		// provider, and its route's set is its card's one endpoint (the
		// eligibility endpoint sets on direct managed routes).
		return set[0].Price, costSourceOf(set[0].Price.Source), true
	}
	if reserve != nil {
		return *reserve, models.CostSourceCatalogMax, true
	}
	return models.PriceCard{}, "", false
}

// orgCard is the org's own price for the model a called (orgdb's
// precedence), tried on orgCardModels in order: its
// cost_tracking.custom_pricing entry while cost tracking is on; else its
// model_database override's prices merged field by field on top of the
// price the model database has for that model (an override that prices only
// input keeps the database's output price). Either is recorded as
// org_custom.
func (p *Plugin) orgCard(rc *models.RequestContext, a *models.Attempt, endpoint string) (models.PriceCard, bool) {
	if p.tenantStore == nil {
		return models.PriceCard{}, false
	}
	orgCfg := p.tenantStore.Get(rc.Metadata[tenant.MetadataKeyOrgID])
	if orgCfg == nil || !orgHasPrices(orgCfg) {
		return models.PriceCard{}, false
	}
	candidates := orgCardModels(rc, a)
	for _, m := range candidates {
		if cp := orgdb.CustomPrice(orgCfg, a.Provider, m); cp != nil {
			return orgdb.CustomCard(cp), true
		}
	}
	for _, m := range candidates {
		if ov := orgdb.Override(orgCfg, a.Provider, m); orgdb.HasPrice(ov) {
			base, _, _ := p.pricerFor(rc, a).CardAt(a.Provider, m, endpoint, false, billingTime(rc))
			return orgdb.PriceCard(ov, base)
		}
	}
	return models.PriceCard{}, false
}

// orgHasPrices reports whether orgCfg holds any own price orgCard reads: a
// custom_pricing entry while cost tracking is on, or a model_database
// override. Without one, orgCard looks nothing up (and builds no candidates).
func orgHasPrices(orgCfg *tenant.OrgConfig) bool {
	ct := orgCfg.CostTracking
	if ct != nil && ct.Enabled && len(ct.CustomPricing) > 0 {
		return true
	}
	return orgCfg.ModelDatabase != nil && len(orgCfg.ModelDatabase.Overrides) > 0
}

// orgCardModels are the models a BYOK attempt is looked up under in the org's
// own prices. An org's provider serves "<provider>/<id>" when the org
// registered <id> for it, and is sent <id>, so the attempt
// records <id>, or "<provider>/<id>" for an adapter that cuts the prefix
// itself from an id with a slash of its own, while the org may have priced
// either the id asked, which the request log records as model, or the id it
// registered. In order:
//
//   - the model the client asked for, when it names a's model on a's
//     provider: with both ids priced, the asked id's price wins, as it did
//     when the attempt recorded the asked id;
//   - a's model;
//   - a's model in the other form an org provider match accepts
//     (otherModelForm), which is how a model fallback hop, whose asked id
//     the request does not keep, finds its own price in either form;
//   - the model the client asked for when a called the resolved one
//     (modelCandidates): an alias the org priced. Never for a hop down a
//     model fallback chain (movesDownModelChain): the hop is another model
//     than the one asked for, and when its host answers naming the id it was
//     sent, the hop's model is the resolved one, so this step would price the
//     hop at the primary's price.
func orgCardModels(rc *models.RequestContext, a *models.Attempt) []string {
	out := make([]string, 0, 4)
	add := func(m string) {
		if m != "" && !slices.Contains(out, m) {
			out = append(out, m)
		}
	}
	if namesModel(rc.Model, a.Provider, a.Model) {
		add(rc.Model)
	}
	add(a.Model)
	add(otherModelForm(a.Provider, a.Model))
	if !movesDownModelChain(a.Kind) {
		for _, m := range modelCandidates(rc, a.Model) {
			add(m)
		}
		if alias := rc.Metadata["model_alias"]; alias != "" {
			add(alias)
			add(otherModelForm(a.Provider, alias))
		}
	}
	return out
}

// movesDownModelChain reports whether an attempt of kind moved down a model
// fallback chain (the server's fallbackKind): a configured model fallback
// hop, a hop down the caller's own models[] (request_fallback), or an
// auto-routed request's runner-up, whose rc.Model is the candidate chosen
// first. The three are priced alike: each hop is another model than the one
// asked for.
func movesDownModelChain(kind models.AttemptKind) bool {
	switch kind {
	case models.AttemptModelFallback, models.AttemptRequestFallback, models.AttemptAutoFallback:
		return true
	}
	return false
}

// markFallbackHops gives the attempts at the fallback model that served rc the
// kind of a hop down the chain, on the copies pricing reads, so that every
// reader of movesDownModelChain sees one. Their recorded kind need not say it:
// a hop's own retry is a retry, and a fallback chosen because no provider
// serves the model asked for is the primary. An attempt at another model or
// provider keeps its kind: it may be one at the model asked for.
func markFallbackHops(rc *models.RequestContext, attempts []models.Attempt, serving int) {
	if serving < 0 || rc.Metadata["fallback_model"] == "" {
		return
	}
	served := attempts[serving]
	for i := range attempts {
		a := &attempts[i]
		if a.Provider == served.Provider && a.Model == served.Model && !movesDownModelChain(a.Kind) {
			a.Kind = models.AttemptModelFallback
		}
	}
}

// namesModel reports whether asked names model on provider the way an org
// provider match does (the server's orgModelMatches): asked is model, or
// "<provider>/<model>" with the prefix in any case.
func namesModel(asked, provider, model string) bool {
	if asked == model {
		return true
	}
	prefix, rest, ok := strings.Cut(asked, "/")
	return ok && provider != "" && strings.EqualFold(prefix, provider) && rest == model
}

// otherModelForm is model's other form on provider: model without its
// "<provider>/" prefix when it has one, else "<provider>/<model>". It is ""
// when provider is unknown.
func otherModelForm(provider, model string) string {
	if provider == "" || model == "" {
		return ""
	}
	if prefix, rest, ok := strings.Cut(model, "/"); ok && strings.EqualFold(prefix, provider) {
		return rest
	}
	return provider + "/" + model
}

// aliasFactor is the configured cost factor of the request's model alias,
// or 1.
func (p *Plugin) aliasFactor(rc *models.RequestContext) float64 {
	alias := rc.Metadata["model_alias"]
	if alias == "" {
		return 1
	}
	for prefix, factor := range p.aliasCostFactors {
		if strings.HasPrefix(alias, prefix) {
			return factor
		}
	}
	return 1
}

func scaleCard(c models.PriceCard, f float64) models.PriceCard {
	if f == 1 {
		return c
	}
	c.Prompt, c.Completion, c.CacheRead, c.CacheWrite = c.Prompt*f, c.Completion*f, c.CacheRead*f, c.CacheWrite*f
	c.Request, c.Image, c.WebSearch, c.Reasoning = c.Request*f, c.Image*f, c.WebSearch*f, c.Reasoning*f
	c.CacheWrite1h, c.Audio, c.AudioCache = c.CacheWrite1h*f, c.Audio*f, c.AudioCache*f
	c.ImageToken, c.ImageOutput, c.AudioOutput = c.ImageToken*f, c.ImageOutput*f, c.AudioOutput*f
	if c.Steps != nil {
		steps := slices.Clone(c.Steps.List)
		for i := range steps {
			steps[i].Card = scaleCard(steps[i].Card, f)
		}
		c.Steps = &models.PriceSteps{List: steps}
	}
	return c
}

// modelCandidates are the models an attempt's price is looked up under: the
// model it called, then the model the client asked for when the attempt
// called the resolved one (an alias the price table does not know).
func modelCandidates(rc *models.RequestContext, model string) []string {
	if model == rc.ResolvedModel && rc.Model != "" && rc.Model != model {
		return []string{model, rc.Model}
	}
	return []string{model}
}

func endpointID(rc *models.RequestContext, a *models.Attempt) string {
	if a.EndpointID != "" {
		return a.EndpointID
	}
	return rc.Billing.EndpointID
}
