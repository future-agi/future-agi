package catalog

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"slices"
	"strconv"
	"sync"
	"time"
)

// openRouterSnapshot is OpenRouter's /api/v1/models, trimmed to the fields
// ParseOpenRouter reads, with the time it was fetched. It lets a managed
// OpenRouter provider route and price models before the first live fetch,
// and when OpenRouter is unreachable. Refresh it with
// scripts/update-openrouter-catalog.sh.
//
//go:embed openrouter_snapshot.json
var openRouterSnapshot []byte

var (
	bundledOpenRouterOnce      sync.Once
	bundledOpenRouterModels    map[string]*Model
	bundledOpenRouterFetchedAt time.Time
	bundledOpenRouterErr       error
)

// BundledOpenRouter parses the snapshot bundled with the gateway, and
// returns when it was fetched (zero when the file does not say).
// The embedded snapshot is decoded once and cloned per call so callers can
// attach endpoints or mutate returned entries safely without re-parsing JSON.
func BundledOpenRouter() (map[string]*Model, time.Time, error) {
	bundledOpenRouterOnce.Do(func() {
		models, err := ParseOpenRouter(openRouterSnapshot)
		if err != nil {
			bundledOpenRouterErr = err
			return
		}
		var head struct {
			FetchedAt time.Time `json:"fetched_at"`
		}
		_ = json.Unmarshal(openRouterSnapshot, &head) // parsed above: cannot fail
		bundledOpenRouterModels = models
		bundledOpenRouterFetchedAt = head.FetchedAt
	})
	if bundledOpenRouterErr != nil {
		return nil, time.Time{}, bundledOpenRouterErr
	}
	out := make(map[string]*Model, len(bundledOpenRouterModels))
	for id, m := range bundledOpenRouterModels {
		cpy := *m
		if m.Inclusive != nil {
			inc := *m.Inclusive
			cpy.Inclusive = &inc
		}
		out[id] = &cpy
	}
	return out, bundledOpenRouterFetchedAt, nil
}

type openRouterModels struct {
	Data []struct {
		ID            string `json:"id"`
		CanonicalSlug string `json:"canonical_slug"`
		Name          string `json:"name"`
		Description   string `json:"description"`
		Created       int64  `json:"created"`
		ContextLength int    `json:"context_length"`
		Architecture  struct {
			Modality         string   `json:"modality"`
			InputModalities  []string `json:"input_modalities"`
			OutputModalities []string `json:"output_modalities"`
			Tokenizer        string   `json:"tokenizer"`
			InstructType     *string  `json:"instruct_type"`
		} `json:"architecture"`
		Pricing     map[string]any `json:"pricing"`
		TopProvider struct {
			MaxCompletionTokens *int `json:"max_completion_tokens"`
		} `json:"top_provider"`
		SupportedParameters []string        `json:"supported_parameters"`
		ExpirationDate      *string         `json:"expiration_date"`
		Benchmarks          json.RawMessage `json:"benchmarks"`
	} `json:"data"`
}

// ParseOpenRouter reads an OpenRouter /api/v1/models response.
func ParseOpenRouter(body []byte) (map[string]*Model, error) {
	var resp openRouterModels
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if err := decoder.Decode(&resp); err != nil {
		return nil, fmt.Errorf("parsing openrouter models: %w", err)
	}
	if len(resp.Data) == 0 {
		return nil, fmt.Errorf("openrouter models: empty catalog")
	}
	out := make(map[string]*Model, len(resp.Data))
	pricings := make([]map[string]any, 0, len(resp.Data))
	for _, d := range resp.Data {
		if d.ID == "" {
			continue
		}
		m := &Model{
			ID:                  d.ID,
			CanonicalSlug:       d.CanonicalSlug,
			Name:                d.Name,
			Description:         d.Description,
			Created:             d.Created,
			ContextLength:       d.ContextLength,
			Modality:            d.Architecture.Modality,
			InputModalities:     d.Architecture.InputModalities,
			OutputModalities:    d.Architecture.OutputModalities,
			Tokenizer:           d.Architecture.Tokenizer,
			SupportedParameters: d.SupportedParameters,
		}
		if d.Architecture.InstructType != nil {
			m.InstructType = *d.Architecture.InstructType
		}
		if d.TopProvider.MaxCompletionTokens != nil {
			m.MaxOutputTokens = *d.TopProvider.MaxCompletionTokens
		}
		if d.ExpirationDate != nil {
			m.ExpirationDate = *d.ExpirationDate
		}
		if len(d.Benchmarks) > 0 && string(d.Benchmarks) != "null" {
			m.Benchmarks = d.Benchmarks
		}
		m.Prices, m.PriceTiers, m.DynamicPrice = parsePricing(d.Pricing)
		m.Unpriced = !completePricing(d.Pricing)
		m.Inclusive = readInclusivePrice(m, d.Pricing)
		m.admissionPricing = d.Pricing
		m.syncPrices()
		m.Preview = isPreview(m.ID, m.Name)
		out[d.ID] = m
		pricings = append(pricings, d.Pricing)
	}
	warnUnknownPrices("models", pricings)
	return out, nil
}

// warnUnknownPrices logs, once for a whole list, the price lines in it that the
// gateway does not know.
func warnUnknownPrices(list string, pricings []map[string]any) {
	unknown, n := map[string]bool{}, 0
	for _, raw := range pricings {
		lines := unknownPricing(raw)
		for _, line := range lines {
			unknown[line] = true
		}
		if len(lines) > 0 {
			n++
		}
	}
	if n > 0 {
		slog.Warn("catalog: openrouter lists prices this gateway does not know; the models stay available",
			"list", list, "lines", slices.Sorted(maps.Keys(unknown)), "entries", n)
	}
}

// pricingKeys maps OpenRouter's pricing fields to the price card.
var pricingKeys = map[string]func(*Prices) *float64{
	"prompt":             func(p *Prices) *float64 { return &p.Prompt },
	"completion":         func(p *Prices) *float64 { return &p.Completion },
	"input_cache_read":   func(p *Prices) *float64 { return &p.CacheRead },
	"input_cache_write":  func(p *Prices) *float64 { return &p.CacheWrite },
	"request":            func(p *Prices) *float64 { return &p.Request },
	"image":              func(p *Prices) *float64 { return &p.Image },
	"web_search":         func(p *Prices) *float64 { return &p.WebSearch },
	"internal_reasoning": func(p *Prices) *float64 { return &p.Reasoning },

	"input_cache_write_1h": func(p *Prices) *float64 { return &p.CacheWrite1h },
	"audio":                func(p *Prices) *float64 { return &p.Audio },
	"input_audio_cache":    func(p *Prices) *float64 { return &p.AudioCache },
	"image_token":          func(p *Prices) *float64 { return &p.ImageToken },
	"image_output":         func(p *Prices) *float64 { return &p.ImageOutput },
	"audio_output":         func(p *Prices) *float64 { return &p.AudioOutput },
}

// notPrices are the pricing fields that are no price line.
var notPrices = map[string]bool{"discount": true, "overrides": true,
	"min_prompt_tokens": true, "utc_start": true, "utc_end": true, "utc_days": true}

// unknownFields lists the fields of one pricing object that the gateway does
// not know and that are not zero.
func unknownFields(raw map[string]any) (names []string) {
	for key, v := range raw {
		if pricingKeys[key] != nil || notPrices[key] {
			continue
		}
		if price, ok := number(v); !ok || price != 0 {
			names = append(names, key)
		}
	}
	return names
}

// unknownPricing is unknownFields of raw and of each of its overrides.
func unknownPricing(raw map[string]any) []string {
	names := unknownFields(raw)
	overrides, _ := raw["overrides"].([]any)
	for _, o := range overrides {
		obj, _ := o.(map[string]any)
		names = append(names, unknownFields(obj)...)
	}
	return names
}

// ParsePricing reads an OpenRouter-shaped pricing object (decimal strings or
// numbers, USD per token or unit) the way ParseOpenRouter does. listed
// reports whether it names any OpenRouter price line at all; another
// shape ({"input": 0.88} per million) lists none. A field the gateway does not
// know counts as not listed: only OpenRouter reports what a call cost.
func ParsePricing(raw map[string]any) (base Prices, tiers []PriceTier, dynamic, listed bool) {
	listed = completePricing(raw) && len(unknownPricing(raw)) == 0
	base, tiers, dynamic = parsePricing(raw)
	return base, tiers, dynamic, listed
}

// parsePricing reads an OpenRouter pricing object. A negative price on any
// line means only the upstream's reported cost can price the call: the
// price is dynamic and the card left empty. "overrides" are tiers that
// replace the listed lines for a larger prompt or a time of day; one with a
// condition the gateway does not know is kept for holds only. "discount" (OpenRouter's
// data-sharing discount) is never used (decision 20).
func parsePricing(raw map[string]any) (base Prices, tiers []PriceTier, dynamic bool) {
	base, dynamic = readPrices(raw, Prices{})
	base.UnknownPrice = len(unknownPricing(raw)) > 0
	overrides, _ := raw["overrides"].([]any)
	for _, o := range overrides {
		obj, ok := o.(map[string]any)
		if !ok {
			continue
		}
		tier, ok := stepConditions(obj)
		if !ok {
			continue // completePricing refuses the card
		}
		// A field that the base lists too is a price line, not a condition.
		tier.UnknownCondition = slices.ContainsFunc(unknownFields(obj), func(field string) bool {
			_, line := raw[field]
			return !line
		})
		var neg bool
		tier.Prices, neg = readPrices(obj, base)
		dynamic = dynamic || neg
		tiers = append(tiers, tier)
	}
	if dynamic {
		return Prices{}, nil, true
	}
	return base, tiers, false
}

var weekdays = map[string]time.Weekday{"sunday": time.Sunday, "monday": time.Monday, "tuesday": time.Tuesday,
	"wednesday": time.Wednesday, "thursday": time.Thursday, "friday": time.Friday, "saturday": time.Saturday}

// stepConditions reads when one entry of "overrides" applies; ok is false
// when a condition it knows cannot be read.
func stepConditions(obj map[string]any) (t PriceTier, ok bool) {
	if v, listed := obj["min_prompt_tokens"]; listed {
		n, ok := number(v)
		if !ok || n <= 0 || n > math.MaxInt32 || math.Trunc(n) != n {
			return t, false
		}
		t.MinPromptTokens = int(n) + 1 // OpenRouter's entry applies above its number
	}
	for key, field := range map[string]*int{"utc_start": &t.UTCStart, "utc_end": &t.UTCEnd} {
		if v, listed := obj[key]; listed {
			n, ok := number(v)
			if !ok || n < 0 || n > 2400 || math.Trunc(n) != n || int(n)%100 > 59 {
				return t, false
			}
			*field = int(n)
		}
	}
	if v, listed := obj["utc_days"]; listed {
		days, _ := v.([]any)
		if len(days) == 0 {
			return t, false
		}
		for _, name := range days {
			s, _ := name.(string)
			day, ok := weekdays[s]
			if !ok {
				return t, false
			}
			t.UTCDays |= 1 << day
		}
	}
	return t, true
}

// readPrices overlays the pricing lines raw lists on from; negative reports
// whether any listed line is negative.
func readPrices(raw map[string]any, from Prices) (p Prices, negative bool) {
	p = from
	for key, value := range raw {
		v, ok := number(value)
		if !ok || notPrices[key] {
			continue
		}
		negative = negative || v < 0
		if field := pricingKeys[key]; field != nil {
			*field(&p) = v
		}
	}
	return p, negative
}

// number reads an OpenRouter number, which is usually a decimal string
// ("0.0000025") and sometimes a JSON number.
func number(v any) (float64, bool) {
	switch x := v.(type) {
	case string:
		f, err := strconv.ParseFloat(x, 64)
		return f, err == nil && !math.IsNaN(f) && !math.IsInf(f, 0)
	case json.Number:
		return number(string(x))
	case float64:
		return x, !math.IsNaN(x) && !math.IsInf(x, 0)
	default:
		return 0, false
	}
}
