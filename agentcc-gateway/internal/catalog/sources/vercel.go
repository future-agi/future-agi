package sources

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// vercelSnapshot is Vercel AI Gateway's public /v1/models list, trimmed to the
// fields ParseVercel reads, with the time it was fetched. It seeds a managed
// Vercel provider at boot and covers outages. Refresh it with
// scripts/update-vercel-catalog.sh.
//
//go:embed vercel_snapshot.json
var vercelSnapshot []byte

// BundledVercel parses the bundled Vercel AI Gateway snapshot and returns when
// it was fetched.
func BundledVercel() (map[string]*catalog.Model, time.Time, error) {
	var head struct {
		FetchedAt time.Time `json:"fetched_at"`
	}
	if err := json.Unmarshal(vercelSnapshot, &head); err != nil {
		return nil, time.Time{}, fmt.Errorf("bundled vercel snapshot header: %w", err)
	}
	if head.FetchedAt.IsZero() {
		return nil, time.Time{}, errors.New("bundled vercel snapshot: no fetched_at")
	}
	models, err := ParseVercel(vercelSnapshot)
	if err != nil {
		return nil, time.Time{}, fmt.Errorf("bundled vercel snapshot: %w", err)
	}
	return models, head.FetchedAt, nil
}

// BundledVercelSnapshot returns the bundled Vercel snapshot ready for
// catalog.SeedStatic.
func BundledVercelSnapshot(providerID string) (*catalog.Snapshot, error) {
	models, fetchedAt, err := BundledVercel()
	if err != nil {
		return nil, err
	}
	return &catalog.Snapshot{
		ProviderID:    providerID,
		Source:        catalog.OriginBundled,
		CatalogSource: catalog.SourceVercel,
		FetchedAt:     fetchedAt,
		Models:        models,
	}, nil
}

type vercelModelsResponse struct {
	Data []vercelModelEntry `json:"data"`
}

type vercelModelEntry struct {
	ID                  string `json:"id"`
	Name                string `json:"name"`
	Description         string `json:"description"`
	Type                string `json:"type"`
	Created             int64  `json:"created"`
	ContextWindow       int    `json:"context_window"`
	ContextLength       int    `json:"context_length"`
	MaxTokens           int    `json:"max_tokens"`
	MaxCompletionTokens int    `json:"max_completion_tokens"`
	Modalities          *struct {
		Input  []string `json:"input"`
		Output []string `json:"output"`
	} `json:"modalities"`
	SupportedParameters []string       `json:"supported_parameters"`
	Pricing             map[string]any `json:"pricing"`
}

// vercelMode is the mode of a model that Vercel lists as typ. A type without a
// mode of its own is kept as Vercel names it, so that it never passes for chat.
func vercelMode(typ string) modeldb.ModelMode {
	switch typ = strings.ToLower(strings.TrimSpace(typ)); typ {
	case "language":
		return modeldb.ModeChat
	case "image":
		return modeldb.ModeImageGeneration
	case "audio", "speech":
		return modeldb.ModeAudioSpeech
	case "transcription":
		return modeldb.ModeAudioTranscription
	case "reranking":
		return modeldb.ModeRerank
	}
	return modeldb.ModelMode(typ)
}

// ParseVercel reads a Vercel AI Gateway GET /v1/models response. A model's type
// gives its Mode (vercelMode), priced or not.
//
// Pricing lines map directly: input->Prompt, output->Completion,
// input_cache_read->CacheRead, input_cache_write->CacheWrite, image->Image,
// web_search->WebSearch (plus request->Request when present).
//
// input_tiers and output_tiers are paired by min prompt token threshold;
// thresholds above zero become PriceTiers (overlaying input_cache_read_tiers
// and input_cache_write_tiers when present). Models with missing, malformed,
// non-billable, or unpaired-tier pricing stay listed with Unpriced=true and
// no endpoints.
func ParseVercel(body []byte) (map[string]*catalog.Model, error) {
	var resp vercelModelsResponse
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	if err := dec.Decode(&resp); err != nil {
		return nil, fmt.Errorf("parsing vercel models: %w", err)
	}
	if len(resp.Data) == 0 {
		return nil, errors.New("vercel models: empty catalog")
	}

	out := make(map[string]*catalog.Model, len(resp.Data))
	for _, d := range resp.Data {
		if d.ID == "" {
			continue
		}
		ctxLen := d.ContextWindow
		if ctxLen == 0 {
			ctxLen = d.ContextLength
		}
		maxOut := d.MaxTokens
		if maxOut == 0 {
			maxOut = d.MaxCompletionTokens
		}
		m := &catalog.Model{
			ID:                  d.ID,
			Name:                d.Name,
			Description:         d.Description,
			Mode:                vercelMode(d.Type),
			Created:             d.Created,
			ContextLength:       ctxLen,
			MaxOutputTokens:     maxOut,
			SupportedParameters: d.SupportedParameters,
		}
		if d.Modalities != nil {
			m.InputModalities = d.Modalities.Input
			m.OutputModalities = d.Modalities.Output
			if len(m.InputModalities) > 0 && len(m.OutputModalities) > 0 {
				m.Modality = strings.Join(m.InputModalities, "+") + "->" + strings.Join(m.OutputModalities, "+")
			}
		}

		prices, tiers, ok := parseVercelPricing(d.Pricing)
		if !ok {
			m.Unpriced = true
			out[d.ID] = m
			continue
		}

		m.Prices = prices
		m.PriceTiers = tiers
		m.InputPerToken = prices.Prompt
		m.OutputPerToken = prices.Completion
		m.CacheReadPerToken = prices.CacheRead
		m.Endpoints = []catalog.Endpoint{{
			ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, d.ID),
			Source:           catalog.SourceVercel,
			UpstreamProvider: catalog.SourceVercel,
			Tag:              catalog.SourceVercel,
			ContextLength:    ctxLen,
			MaxCompletion:    maxOut,
			Prices:           prices,
			PriceTiers:       tiers,
			SupportedParams:  d.SupportedParameters,
			DataCollection:   catalog.DataCollectionUnknown,
		}}
		out[d.ID] = m
	}
	if len(out) == 0 {
		return nil, errors.New("vercel models: empty catalog")
	}
	return out, nil
}

func parseVercelPricing(raw map[string]any) (catalog.Prices, []catalog.PriceTier, bool) {
	if len(raw) == 0 {
		return catalog.Prices{}, nil, false
	}

	var p catalog.Prices
	scalarFields := []struct {
		key  string
		dest *float64
	}{
		{"input", &p.Prompt},
		{"output", &p.Completion},
		{"input_cache_read", &p.CacheRead},
		{"input_cache_write", &p.CacheWrite},
		{"image", &p.Image},
		{"web_search", &p.WebSearch},
		{"request", &p.Request},
	}

	present := make(map[string]bool, len(scalarFields))
	for _, f := range scalarFields {
		v, exists := raw[f.key]
		if !exists || v == nil {
			continue
		}
		num, ok := vercelNumber(v)
		if !ok || num < 0 {
			return catalog.Prices{}, nil, false
		}
		*f.dest = num
		present[f.key] = true
	}

	// Token-priced models must quote both input and output (matching
	// completePricing); a positive request-only model is a separate valid shape.
	hasInput := present["input"]
	hasOutput := present["output"]
	requestOnly := !hasInput && !hasOutput && present["request"] && p.Request > 0
	if !(hasInput && hasOutput) && !requestOnly {
		return catalog.Prices{}, nil, false
	}
	if !p.BillsCall() {
		return catalog.Prices{}, nil, false
	}

	tiers, ok := parseVercelTiers(raw, p)
	if !ok {
		return catalog.Prices{}, nil, false
	}
	return p, tiers, true
}

func parseVercelTiers(raw map[string]any, base catalog.Prices) ([]catalog.PriceTier, bool) {
	_, hasInputTiers := raw["input_tiers"]
	_, hasOutputTiers := raw["output_tiers"]
	_, hasCacheReadTiers := raw["input_cache_read_tiers"]
	_, hasCacheWriteTiers := raw["input_cache_write_tiers"]

	if !hasInputTiers && !hasOutputTiers {
		if hasCacheReadTiers || hasCacheWriteTiers {
			return nil, false
		}
		return nil, true
	}
	if !hasInputTiers || !hasOutputTiers {
		return nil, false
	}

	inTiers, ok := decodeVercelTierMap(raw["input_tiers"])
	if !ok || len(inTiers) == 0 {
		return nil, false
	}
	outTiers, ok := decodeVercelTierMap(raw["output_tiers"])
	if !ok || len(outTiers) != len(inTiers) {
		return nil, false
	}

	var cacheReadTiers map[int]float64
	if hasCacheReadTiers && raw["input_cache_read_tiers"] != nil {
		cacheReadTiers, ok = decodeVercelTierMap(raw["input_cache_read_tiers"])
		if !ok {
			return nil, false
		}
		for minTok := range cacheReadTiers {
			if _, exists := inTiers[minTok]; !exists {
				return nil, false
			}
		}
	}

	var cacheWriteTiers map[int]float64
	if hasCacheWriteTiers && raw["input_cache_write_tiers"] != nil {
		cacheWriteTiers, ok = decodeVercelTierMap(raw["input_cache_write_tiers"])
		if !ok {
			return nil, false
		}
		for minTok := range cacheWriteTiers {
			if _, exists := inTiers[minTok]; !exists {
				return nil, false
			}
		}
	}

	mins := make([]int, 0, len(inTiers))
	for minTok := range inTiers {
		if _, matched := outTiers[minTok]; !matched {
			return nil, false
		}
		mins = append(mins, minTok)
	}
	sort.Ints(mins)

	var tiers []catalog.PriceTier
	for _, minTok := range mins {
		inCost := inTiers[minTok]
		outCost := outTiers[minTok]
		if minTok == 0 {
			// The [0, max) tier describes the base card; verify consistency.
			if inCost != base.Prompt || outCost != base.Completion {
				return nil, false
			}
			continue
		}
		tp := base
		tp.Prompt = inCost
		tp.Completion = outCost
		if cr, ok := cacheReadTiers[minTok]; ok {
			tp.CacheRead = cr
		}
		if cw, ok := cacheWriteTiers[minTok]; ok {
			tp.CacheWrite = cw
		}
		tiers = append(tiers, catalog.PriceTier{
			MinPromptTokens: minTok,
			Prices:          tp,
		})
	}
	return tiers, true
}

func decodeVercelTierMap(raw any) (map[int]float64, bool) {
	items, ok := raw.([]any)
	if !ok {
		return nil, false
	}
	out := make(map[int]float64, len(items))
	for _, item := range items {
		obj, ok := item.(map[string]any)
		if !ok {
			return nil, false
		}
		cost, ok := vercelNumber(obj["cost"])
		if !ok || cost < 0 {
			return nil, false
		}
		minTok := 0
		if rawMin, exists := obj["min"]; exists && rawMin != nil {
			f, ok := vercelNumber(rawMin)
			if !ok || f < 0 || math.Trunc(f) != f {
				return nil, false
			}
			minTok = int(f)
		}
		if _, dup := out[minTok]; dup {
			return nil, false
		}
		out[minTok] = cost
	}
	return out, true
}

func vercelNumber(v any) (float64, bool) {
	switch x := v.(type) {
	case string:
		f, err := strconv.ParseFloat(x, 64)
		return f, err == nil && !math.IsNaN(f) && !math.IsInf(f, 0)
	case json.Number:
		return vercelNumber(string(x))
	case float64:
		return x, !math.IsNaN(x) && !math.IsInf(x, 0)
	default:
		return 0, false
	}
}
