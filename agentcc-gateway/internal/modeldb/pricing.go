package modeldb

import (
	"reflect"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// PricingInfo contains a model's pricing in USD: per token, and for speech models per second of
// audio transcribed or per character synthesised.
type PricingInfo struct {
	InputPerToken       float64 `json:"input_per_token"`
	OutputPerToken      float64 `json:"output_per_token"`
	CachedInputPerToken float64 `json:"cached_input_per_token,omitempty"`
	BatchInputPerToken  float64 `json:"batch_input_per_token,omitempty"`
	BatchOutputPerToken float64 `json:"batch_output_per_token,omitempty"`
	InputPerImage       float64 `json:"input_per_image,omitempty"`
	OutputPerImage      float64 `json:"output_per_image,omitempty"`
	InputPerSecond      float64 `json:"input_per_second,omitempty"`
	InputPerCharacter   float64 `json:"input_per_character,omitempty"`

	// Presence matters: a declared zero is a price, not a missing rate.
	cachedInputSet                                  bool
	inputPerQuerySet, perPageSet, outputPerImageSet bool
	writeRate                                       *float64
	hourWriteRate                                   *float64
	tiers                                           []promptTier
	// reasoningRate is the reasoning-token price a dated row sets; 0 when
	// no row is in force.
	reasoningRate float64
	serviceTiers  *serviceTiers // the prices at other service tiers (AtServiceTier)

	// Prices in the units the non-token endpoints are billed in.
	InputPerQuery       float64 `json:"input_per_query,omitempty"`   // rerank: per search unit
	PerPage             float64 `json:"per_page,omitempty"`          // OCR
	OutputPerSecond     float64 `json:"output_per_second,omitempty"` // video generation
	InputPerPixel       float64 `json:"input_per_pixel,omitempty"`
	OutputPerPixel      float64 `json:"output_per_pixel,omitempty"`
	InputPerImageToken  float64 `json:"input_per_image_token,omitempty"`
	OutputPerImageToken float64 `json:"output_per_image_token,omitempty"`
}

// above200kRates are replacement per-token rates, not marginal rates: the
// full inclusive prompt selects the tier for the entire request.
type above200kRates struct {
	Input     *float64 `json:"input_cost_per_token_above_200k_tokens"`
	Output    *float64 `json:"output_cost_per_token_above_200k_tokens"`
	Read      *float64 `json:"cache_read_input_token_cost_above_200k_tokens"`
	Write     *float64 `json:"cache_creation_input_token_cost_above_200k_tokens"`
	HourWrite *float64 `json:"cache_creation_input_token_cost_above_1hr_above_200k_tokens"`
}

func rateOr(rate *float64, fallback float64) float64 {
	if rate != nil {
		return *rate
	}
	return fallback
}

// A tier applies to the whole request when lower < inclusive prompt <= upper.
// Flat above-threshold fields are normalized with an unbounded upper limit.
type promptTier struct {
	Range     [2]float64 `json:"range"`
	Input     *float64   `json:"input_cost_per_token"`
	Output    *float64   `json:"output_cost_per_token"`
	Read      *float64   `json:"cache_read_input_token_cost"`
	Write     *float64   `json:"cache_creation_input_token_cost"`
	HourWrite *float64   `json:"cache_creation_input_token_cost_above_1hr"`
}

func (p PricingInfo) forPrompt(tokens int) PricingInfo {
	for _, t := range p.tiers {
		if (t.Range[0] != 0 && float64(tokens) <= t.Range[0]) || float64(tokens) > t.Range[1] {
			continue
		}
		p.InputPerToken = rateOr(t.Input, p.InputPerToken)
		p.OutputPerToken = rateOr(t.Output, p.OutputPerToken)
		if t.Read != nil {
			p.CachedInputPerToken, p.cachedInputSet = *t.Read, true
		}
		if t.Write != nil {
			p.writeRate = t.Write
			// The one-hour price of a shorter prompt is not this step's. Where the step
			// states none, such a write costs no less than its five-minute one.
			if p.hourWriteRate != nil && *p.hourWriteRate < *t.Write {
				p.hourWriteRate = nil
			}
		}
		if t.HourWrite != nil {
			p.hourWriteRate = t.HourWrite
		}
	}
	return p
}

// CostOptions controls which pricing tier to use.
type CostOptions struct {
	Cached bool // use cached input rate
	Batch  bool // use batch rates

	// Subsets of the inclusive input count. HourWriteTokens is part of WriteTokens.
	ReadTokens, WriteTokens, HourWriteTokens int

	// For a call that is not sent yet. Most prices the dearest prompt of up to that
	// many tokens: one can cost more below the end of a price step than above it.
	// HalfDay says that HourWriteTokens are kept for 12 hours, which costs
	// models.HalfDayWrites writes, also where the list has no such price.
	Most, HalfDay bool

	// ServiceTier is the tier that an answer named, whose prices apply where the list
	// has them (AtServiceTier).
	ServiceTier string
}

// most is the highest price of a prompt of up to tokens.
func (p PricingInfo) most(tokens int, price func(tokens int) float64) float64 {
	usd := price(tokens)
	for _, t := range p.tiers {
		for _, end := range t.Range {
			if end > 0 && end < float64(tokens) {
				usd = max(usd, price(int(end)))
			}
		}
	}
	return usd
}

// Calculate returns the total cost for the given token counts.
func (p PricingInfo) Calculate(inputTokens, outputTokens int, opts CostOptions) float64 {
	if opts.Most {
		opts.Most = false
		return p.most(inputTokens, func(tokens int) float64 { return p.Calculate(tokens, outputTokens, opts) })
	}
	p = p.forPrompt(inputTokens)
	inputRate := p.InputPerToken
	outputRate := p.OutputPerToken

	if opts.Cached {
		inputRate = p.readRate()
	}
	if opts.Batch {
		if p.BatchInputPerToken > 0 {
			inputRate = p.BatchInputPerToken
		}
		if p.BatchOutputPerToken > 0 {
			outputRate = p.BatchOutputPerToken
		}
	}

	inputCost := float64(inputTokens) * inputRate
	if !opts.Cached && !opts.Batch && (opts.ReadTokens > 0 || opts.WriteTokens > 0) {
		inputCost = p.promptCost(inputTokens, opts)
	}
	return inputCost + float64(outputTokens)*outputRate
}

func (p PricingInfo) readRate() float64 {
	if p.CachedInputPerToken > 0 || (p.cachedInputSet && p.CachedInputPerToken == 0) {
		return min(p.InputPerToken, p.CachedInputPerToken)
	}
	return p.InputPerToken
}

// promptCost partitions the inclusive count before multiplying. A missing
// write lifetime uses the default creation rate; an unpriced write uses input.
func (p PricingInfo) promptCost(tokens int, opts CostOptions) float64 {
	reads := min(max(0, opts.ReadTokens), max(0, tokens))
	writes := min(max(0, opts.WriteTokens), max(0, tokens-reads))
	hour := min(max(0, opts.HourWriteTokens), writes)
	write := rateOr(p.writeRate, p.InputPerToken)
	hourWrite := rateOr(p.hourWriteRate, write)
	if opts.HalfDay && p.writeRate != nil {
		hourWrite = max(hourWrite, models.HalfDayWrites*write)
	}
	return float64(tokens-reads-writes)*p.InputPerToken + float64(reads)*p.readRate() +
		float64(writes-hour)*write + float64(hour)*hourWrite
}

// OrgPromptCost applies the tier's cache/input ratios to the org input rate.
func (p PricingInfo) OrgPromptCost(tokens int, opts CostOptions, orgRate float64) float64 {
	if opts.Most {
		opts.Most = false
		return p.most(tokens, func(tokens int) float64 { return p.OrgPromptCost(tokens, opts, orgRate) })
	}
	p = p.forPrompt(tokens)
	if p.InputPerToken <= 0 {
		return float64(tokens) * orgRate
	}
	return p.promptCost(tokens, opts) / p.InputPerToken * orgRate
}

// InputPerMTok returns the input price per million tokens (for display).
func (p *PricingInfo) InputPerMTok() float64 {
	return p.InputPerToken * 1_000_000
}

// CachedInputPerMTok distinguishes a published free rate from an absent one.
func (p *PricingInfo) CachedInputPerMTok() *float64 {
	if !p.cachedInputSet && p.CachedInputPerToken == 0 {
		return nil
	}
	rate := p.CachedInputPerToken * 1_000_000
	return &rate
}

// OutputPerMTok returns the output price per million tokens (for display).
func (p *PricingInfo) OutputPerMTok() float64 {
	return p.OutputPerToken * 1_000_000
}

// HasPricing returns true if this model has non-zero pricing.
func (p *PricingInfo) HasPricing() bool {
	return p.InputPerToken > 0 || p.OutputPerToken > 0
}

// HasRate reports whether p states any nonzero rate, in any unit or tier. A
// declared zero rate, such as a free cache read, is not one.
func (p PricingInfo) HasRate() bool {
	rates := []*float64{p.writeRate, p.hourWriteRate}
	for _, t := range p.tiers {
		rates = append(rates, t.Input, t.Output, t.Read, t.Write, t.HourWrite)
	}
	for _, r := range rates {
		if rateOr(r, 0) != 0 {
			return true
		}
	}
	p.cachedInputSet, p.writeRate, p.hourWriteRate, p.tiers, p.serviceTiers = false, nil, nil, nil, nil
	return !reflect.ValueOf(p).IsZero()
}
