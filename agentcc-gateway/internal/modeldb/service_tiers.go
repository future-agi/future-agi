package modeldb

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Service tiers as an answer names them. OpenAI calls one tier both "priority" and
// "fast". Anthropic states its speed ("fast") and where it ran the model ("us").
const (
	TierPriority  = "priority"
	TierFlex      = "flex"
	TierUltrafast = "ultrafast"
	TierFast      = "fast"
	TierUS        = "us"
)

// serviceTiers are the token prices of an entry at other service tiers.
type serviceTiers struct {
	// base is the pricing that the list states the tiers next to.
	base PricingInfo
	// named has the token prices of each tier that the list prices field by field.
	named map[string]PricingInfo
	// factor has the tiers that the list states as a multiple of every token price.
	factor map[string]float64
}

// parseServiceTiers reads the tier prices of a list entry with the pricing base, nil
// when it has none.
func parseServiceTiers(key string, raw json.RawMessage, base PricingInfo) *serviceTiers {
	s := &serviceTiers{base: base, named: map[string]PricingInfo{}, factor: map[string]float64{}}
	for _, tier := range []string{TierPriority, TierFlex, TierUltrafast} {
		if !bytes.Contains(raw, []byte("_"+tier+`"`)) {
			continue
		}
		var fields map[string]json.RawMessage
		if json.Unmarshal(raw, &fields) != nil {
			return nil
		}
		own := map[string]json.RawMessage{}
		for name, rate := range fields {
			if name, ok := strings.CutSuffix(name, "_"+tier); ok {
				own[name] = rate
			}
		}
		var entry liteLLMEntry
		data, err := json.Marshal(own)
		if err == nil {
			err = json.Unmarshal(data, &entry)
		}
		if err != nil || badRate(entry) {
			slog.Warn("a service tier of a litellm entry has an invalid rate and is not priced", "key", key, "tier", tier)
			continue
		}
		if entry.InputCostPerToken > 0 || entry.OutputCostPerToken > 0 {
			s.named[tier] = base.withTierRates(entry.tokenPricing())
		}
	}
	if bytes.Contains(raw, []byte(`"provider_specific_entry"`)) {
		var entry struct {
			Specific map[string]json.RawMessage `json:"provider_specific_entry"`
		}
		_ = json.Unmarshal(raw, &entry) // the entry was read before; another shape states no factor
		for _, tier := range []string{TierFast, TierUS} {
			var factor float64
			if json.Unmarshal(entry.Specific[tier], &factor) == nil && factor > 0 {
				s.factor[tier] = factor
			}
		}
	}
	if len(s.named)+len(s.factor) == 0 {
		return nil
	}
	return s
}

// tokenPricing is the part of an entry's pricing that a service tier changes.
func (e *liteLLMEntry) tokenPricing() PricingInfo {
	p := PricingInfo{InputPerToken: e.InputCostPerToken, OutputPerToken: e.OutputCostPerToken,
		writeRate: e.CacheWriteInputTokenCost, hourWriteRate: e.HourWriteInputTokenCost, tiers: e.promptTiers()}
	if p.hourWriteRate == nil {
		p.hourWriteRate = e.HalfDayWrite
	}
	if e.CacheReadInputTokenCost != nil {
		p.CachedInputPerToken, p.cachedInputSet = *e.CacheReadInputTokenCost, true
	}
	return p
}

// withTierRates is p at the rates of a tier. A rate that the tier does not name follows
// the named one of its kind: a long prompt's the short one's, a cache rate the input
// rate's. An output rate has no other to follow, so p's stays.
func (p PricingInfo) withTierRates(tier PricingInfo) PricingInfo {
	ratio := func(rate, of *float64, otherwise float64) float64 {
		if rate == nil || of == nil || *rate <= 0 || *of <= 0 {
			return otherwise
		}
		return *rate / *of
	}
	input := ratio(&tier.InputPerToken, &p.InputPerToken, 1)
	output := ratio(&tier.OutputPerToken, &p.OutputPerToken, 1)
	read := ratio(&tier.CachedInputPerToken, &p.CachedInputPerToken, input)
	write := ratio(tier.writeRate, p.writeRate, input)
	hourWrite := ratio(tier.hourWriteRate, p.hourWriteRate, write)

	rate := func(named, of *float64, factor float64) *float64 {
		if named != nil || of == nil {
			return named
		}
		scaled := *of * factor
		return &scaled
	}
	long := make(map[[2]float64]promptTier, len(tier.tiers))
	for _, t := range tier.tiers {
		long[t.Range] = t
	}
	out := p.scaled(input, output, read, write, hourWrite)
	for i, of := range p.tiers {
		t := long[of.Range]
		out.tiers[i] = promptTier{Range: of.Range, Input: rate(t.Input, of.Input, input), Output: rate(t.Output, of.Output, output),
			Read: rate(t.Read, of.Read, read), Write: rate(t.Write, of.Write, write), HourWrite: rate(t.HourWrite, of.HourWrite, hourWrite)}
	}
	// Exactly the named rates, not a product of a quotient.
	if tier.InputPerToken > 0 {
		out.InputPerToken = tier.InputPerToken
	}
	if tier.OutputPerToken > 0 {
		out.OutputPerToken = tier.OutputPerToken
	}
	if tier.cachedInputSet {
		out.CachedInputPerToken, out.cachedInputSet = tier.CachedInputPerToken, true
	}
	if tier.writeRate != nil {
		out.writeRate = tier.writeRate
	}
	if tier.hourWriteRate != nil {
		out.hourWriteRate = tier.hourWriteRate
	}
	return out
}

// scaled is p with each kind of token rate multiplied, on its own copies.
func (p PricingInfo) scaled(input, output, read, write, hourWrite float64) PricingInfo {
	times := func(rate *float64, factor float64) *float64 {
		if rate == nil {
			return nil
		}
		scaled := *rate * factor
		return &scaled
	}
	p.InputPerToken *= input
	p.OutputPerToken *= output
	p.reasoningRate *= output
	p.CachedInputPerToken *= read
	p.writeRate, p.hourWriteRate = times(p.writeRate, write), times(p.hourWriteRate, hourWrite)
	tiers := make([]promptTier, len(p.tiers))
	for i, t := range p.tiers {
		tiers[i] = promptTier{Range: t.Range, Input: times(t.Input, input), Output: times(t.Output, output),
			Read: times(t.Read, read), Write: times(t.Write, write), HourWrite: times(t.HourWrite, hourWrite)}
	}
	p.tiers = tiers
	return p
}

// pricedAsListed reports whether p has service tiers and the prices next to which the
// list states them.
func (p PricingInfo) pricedAsListed() bool {
	s := p.serviceTiers
	return s != nil && p.InputPerToken == s.base.InputPerToken && p.OutputPerToken == s.base.OutputPerToken &&
		p.CachedInputPerToken == s.base.CachedInputPerToken
}

// AtServiceTier is p at the tier that an answer names, or p and false when the list has
// no price for it. Tiers that apply together are joined by "+", as in "fast+us". The
// tiers belong to the prices that the list states next to them: a price that an
// operator or the price schedule set in their place stays as it is.
func (p PricingInfo) AtServiceTier(tier string) (PricingInfo, bool) {
	if !p.pricedAsListed() {
		return p, false
	}
	s, out := p.serviceTiers, p
	for _, name := range strings.Split(tier, "+") {
		factor, isFactor := s.factor[name]
		if name == TierFast && !isFactor {
			name = TierPriority
		}
		named, isNamed := s.named[name]
		switch {
		case isFactor:
			out = out.scaled(factor, factor, factor, factor, factor)
		case isNamed:
			out.InputPerToken, out.OutputPerToken = named.InputPerToken, named.OutputPerToken
			out.CachedInputPerToken, out.cachedInputSet = named.CachedInputPerToken, named.cachedInputSet
			out.writeRate, out.hourWriteRate, out.tiers = named.writeRate, named.hourWriteRate, named.tiers
			if p.OutputPerToken > 0 {
				out.reasoningRate = p.reasoningRate * named.OutputPerToken / p.OutputPerToken
			}
		default:
			return p, false
		}
	}
	return out, true
}

// shareServiceTiers gives a vendor's "<vendor>/<id>" entry the service tiers of its own
// "<id>" entry, when the two have the same prices and only the latter lists tiers. A
// direct call is priced from the prefixed entry (PriceKey).
func shareServiceTiers(models map[string]*ModelInfo) {
	for id, m := range models {
		plain := models[strings.TrimPrefix(id, m.Provider+"/")]
		if m.Pricing.serviceTiers != nil || plain == nil || plain.Provider != m.Provider || plain.Pricing.serviceTiers == nil {
			continue
		}
		shared := m.Pricing
		shared.serviceTiers = plain.Pricing.serviceTiers
		if shared.pricedAsListed() {
			m.Pricing = shared
		}
	}
}

// CardAtServiceTier is card, built from p, at the tier that an answer names, or card and
// false when the list has no price for it.
func (p PricingInfo) CardAtServiceTier(card models.PriceCard, tier string) (models.PriceCard, bool) {
	at, ok := p.AtServiceTier(tier)
	if !ok {
		return card, false
	}
	times := func(line *float64, rate, of float64) {
		if of > 0 {
			*line *= rate / of
		}
	}
	times(&card.Prompt, at.InputPerToken, p.InputPerToken)
	times(&card.Completion, at.OutputPerToken, p.OutputPerToken)
	times(&card.Reasoning, at.OutputPerToken, p.OutputPerToken)
	times(&card.CacheRead, at.CachedInputPerToken, p.CachedInputPerToken)
	times(&card.CacheWrite, rateOr(at.writeRate, 0), rateOr(p.writeRate, 0))
	return card, true
}
