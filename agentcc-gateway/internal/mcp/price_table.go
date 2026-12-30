package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"math/big"
	"net/http"
	"strings"
	"sync"
	"time"
)

const (
	priceMicrosPerUSD = 1_000_000
	priceBpsDenom     = 10_000
)

// ManagedToolPriceCard is one tool-price-card-v1 entry from Django's
// /agentcc/internal/mcp/tool-price-cards/ feed (or the built-in fallback table).
type ManagedToolPriceCard struct {
	AppID                 string  `json:"app_id"`
	ToolName              string  `json:"tool_name,omitempty"`
	Unit                  string  `json:"unit"`
	UpstreamUSDPerUnit    float64 `json:"usd_per_unit"`
	UpstreamMicrosPerUnit int64   `json:"upstream_micros_per_unit"`
	BilledMicrosPerUnit   int64   `json:"billed_micros_per_unit"`
	MarkupBps             int     `json:"markup_bps"`
	FreeOnFailure         bool    `json:"free_on_failure"`
	MaxUSDPerCall         float64 `json:"max_usd_per_call,omitempty"`
	VendorPricingURL      string  `json:"vendor_pricing_url,omitempty"`
	LastVerifiedAt        string  `json:"last_verified_at,omitempty"`
	PriceEffectiveUntil   string  `json:"price_effective_until,omitempty"`
}

// ComputeCosts returns (upstreamMicros, billedMicros, markupMicros) for units
// using exact half-up integer math matching Django's ManagedToolPriceRate.
func (c ManagedToolPriceCard) ComputeCosts(units int64) (upstream, billed, markup int64) {
	if units <= 0 {
		units = 1
	}
	unitUpstream := c.UpstreamMicrosPerUnit
	if unitUpstream <= 0 && c.UpstreamUSDPerUnit > 0 && !math.IsInf(c.UpstreamUSDPerUnit, 0) && !math.IsNaN(c.UpstreamUSDPerUnit) {
		unitUpstream = int64(math.Floor(c.UpstreamUSDPerUnit*priceMicrosPerUSD + 0.5))
	}
	if unitUpstream <= 0 {
		return 0, 0, 0
	}
	upstream = unitUpstream * units
	if c.MaxUSDPerCall > 0 && !math.IsInf(c.MaxUSDPerCall, 0) && !math.IsNaN(c.MaxUSDPerCall) {
		capMicros := int64(math.Floor(c.MaxUSDPerCall*priceMicrosPerUSD + 0.5))
		if capMicros > 0 && upstream > capMicros {
			upstream = capMicros
		}
	}
	bps := c.MarkupBps
	if bps < 0 {
		bps = 0
	}
	n := new(big.Int).Mul(big.NewInt(upstream), big.NewInt(int64(priceBpsDenom+bps)))
	n.Add(n, big.NewInt(priceBpsDenom/2))
	billed = n.Quo(n, big.NewInt(priceBpsDenom)).Int64()
	if billed > upstream {
		markup = billed - upstream
	}
	return upstream, billed, markup
}

type priceCardKey struct {
	appID    string
	toolName string
}

// ManagedToolPriceTable stores live managed tool price cards with atomic
// sync.RWMutex swaps and periodic refresh from Django's internal feed.
type ManagedToolPriceTable struct {
	mu    sync.RWMutex
	cards map[priceCardKey]ManagedToolPriceCard
}

// NewManagedToolPriceTable constructs a price table seeded with cards.
func NewManagedToolPriceTable(cards ...ManagedToolPriceCard) *ManagedToolPriceTable {
	t := &ManagedToolPriceTable{cards: map[priceCardKey]ManagedToolPriceCard{}}
	t.Replace(cards)
	return t
}

// DefaultManagedToolPriceTable returns a table seeded with fallback defaults
// for all 61 Instant-Managed connectors.
func DefaultManagedToolPriceTable() *ManagedToolPriceTable {
	return NewManagedToolPriceTable(defaultManagedToolPriceCards()...)
}

func normalizePriceAppID(appID string) string {
	norm := strings.ToLower(strings.TrimSpace(appID))
	norm = strings.TrimPrefix(norm, "fagi.")
	return norm
}

// Replace atomically swaps the entire price table.
func (t *ManagedToolPriceTable) Replace(cards []ManagedToolPriceCard) {
	if t == nil {
		return
	}
	next := make(map[priceCardKey]ManagedToolPriceCard, len(cards))
	for _, c := range cards {
		c.AppID = normalizePriceAppID(c.AppID)
		c.ToolName = strings.TrimSpace(c.ToolName)
		if c.AppID == "" {
			continue
		}
		if c.Unit == "" {
			c.Unit = "call"
		}
		if c.UpstreamMicrosPerUnit <= 0 || c.BilledMicrosPerUnit <= 0 {
			u, b, _ := c.ComputeCosts(1)
			if c.UpstreamMicrosPerUnit <= 0 {
				c.UpstreamMicrosPerUnit = u
			}
			if c.BilledMicrosPerUnit <= 0 {
				c.BilledMicrosPerUnit = b
			}
		}
		next[priceCardKey{appID: c.AppID, toolName: c.ToolName}] = c
	}
	t.mu.Lock()
	t.cards = next
	t.mu.Unlock()
}

// Lookup resolves the active price card for (appID, toolName): exact tool
// override first, then connector default (toolName="").
func (t *ManagedToolPriceTable) Lookup(appID, toolName string) (ManagedToolPriceCard, bool) {
	if t == nil {
		return ManagedToolPriceCard{}, false
	}
	normApp := normalizePriceAppID(appID)
	if normApp == "" {
		return ManagedToolPriceCard{}, false
	}
	normTool := strings.TrimSpace(toolName)

	t.mu.RLock()
	defer t.mu.RUnlock()
	if normTool != "" {
		if card, ok := t.cards[priceCardKey{appID: normApp, toolName: normTool}]; ok {
			return card, true
		}
	}
	card, ok := t.cards[priceCardKey{appID: normApp, toolName: ""}]
	return card, ok
}

// Count returns the number of active cards currently loaded.
func (t *ManagedToolPriceTable) Count() int {
	if t == nil {
		return 0
	}
	t.mu.RLock()
	defer t.mu.RUnlock()
	return len(t.cards)
}

type toolPriceFeedResponse struct {
	Schema string                 `json:"schema"`
	Count  int                    `json:"count"`
	Cards  []ManagedToolPriceCard `json:"cards"`
}

// RefreshFromURL fetches /agentcc/internal/mcp/tool-price-cards/ authenticated
// with X-Agentcc-MCP-Internal and atomically swaps the table on success.
func (t *ManagedToolPriceTable) RefreshFromURL(ctx context.Context, client *http.Client, endpointURL, internalSecret string) error {
	if t == nil {
		return nil
	}
	if client == nil {
		client = &http.Client{Timeout: 10 * time.Second}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpointURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "application/json")
	if internalSecret != "" {
		req.Header.Set("X-Agentcc-MCP-Internal", internalSecret)
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("tool price feed returned HTTP %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return err
	}
	var payload toolPriceFeedResponse
	if err := json.Unmarshal(body, &payload); err != nil {
		return err
	}
	if len(payload.Cards) == 0 {
		return fmt.Errorf("tool price feed returned empty cards list")
	}
	t.Replace(payload.Cards)
	return nil
}

// StartAutoRefresh runs an immediate refresh and then periodically refreshes
// the price table until ctx is cancelled, logging refresh failures.
func (t *ManagedToolPriceTable) StartAutoRefresh(ctx context.Context, client *http.Client, endpointURL, internalSecret string, interval time.Duration) {
	if t == nil || endpointURL == "" || interval <= 0 {
		return
	}
	go func() {
		if err := t.RefreshFromURL(ctx, client, endpointURL, internalSecret); err != nil && ctx.Err() == nil {
			slog.Warn("mcp: initial managed tool price refresh failed; retaining active price table",
				"url", endpointURL,
				"error", err,
			)
		}
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if err := t.RefreshFromURL(ctx, client, endpointURL, internalSecret); err != nil && ctx.Err() == nil {
					slog.Warn("mcp: periodic managed tool price refresh failed; retaining active price table",
						"url", endpointURL,
						"error", err,
					)
				}
			}
		}
	}()
}

// DefaultManagedToolPriceTableWithMarkup returns the built-in fallback managed
// tool price table using markupBps (clamped to >= 0). Pass 0 for strict
// upstream pass-through.
func DefaultManagedToolPriceTableWithMarkup(markupBps int) *ManagedToolPriceTable {
	if markupBps < 0 {
		markupBps = 0
	}
	return NewManagedToolPriceTable(defaultManagedToolPriceCardsWithMarkup(markupBps)...)
}

func defaultManagedToolPriceCards() []ManagedToolPriceCard {
	return defaultManagedToolPriceCardsWithMarkup(0)
}

func defaultManagedToolPriceCardsWithMarkup(defaultMarkup int) []ManagedToolPriceCard {
	if defaultMarkup < 0 {
		defaultMarkup = 0
	}
	// The verified vendor prices and verification dates of Django's managed
	// tool catalog (agentcc.services.managed_tool_pricing), which serves the
	// same cards on the tool-price-cards feed; a Django test keeps them equal.
	mk := func(appID, unit string, upstreamUSD float64, verifiedDate, sourceURL string) ManagedToolPriceCard {
		c := ManagedToolPriceCard{
			AppID:              appID,
			Unit:               unit,
			UpstreamUSDPerUnit: upstreamUSD,
			MarkupBps:          defaultMarkup,
			FreeOnFailure:      true,
			LastVerifiedAt:     verifiedDate,
			VendorPricingURL:   sourceURL,
		}
		u, b, _ := c.ComputeCosts(1)
		c.UpstreamMicrosPerUnit = u
		c.BilledMicrosPerUnit = b
		return c
	}
	return []ManagedToolPriceCard{
		mk("parallel-search", "search", 0.005, "2026-12-11", "https://docs.parallel.ai/pricing"),
		mk("parallel-task", "task", 0.025, "2026-12-11", "https://docs.parallel.ai/pricing"),
		mk("exa", "search", 0.004, "2026-12-14", "https://exa.ai/pricing"),
		mk("firecrawl", "page", 0.001, "2026-12-12", "https://www.firecrawl.dev/pricing"),
		mk("perplexity", "query", 0.005, "2026-12-12", "https://docs.perplexity.ai/guides/pricing"),
		mk("tavily", "search", 0.008, "2026-12-14", "https://tavily.com/#pricing"),
		mk("brave-search", "search", 0.005, "2026-12-12", "https://brave.com/search/api/"),
		mk("jina-ai", "page", 0.001, "2026-12-14", "https://jina.ai/reader/#pricing"),
		mk("serper", "search", 0.001, "2026-12-12", "https://serper.dev/"),
		mk("serpapi", "search", 0.015, "2026-12-14", "https://serpapi.com/pricing"),
		mk("apify", "call", 0.010, "2026-12-14", "https://apify.com/pricing"),
		mk("browserbase", "session", 0.020, "2026-12-14", "https://www.browserbase.com/pricing"),
		mk("scrapegraphai", "page", 0.010, "2026-12-12", "https://scrapegraphai.com/pricing"),
		mk("spider-cloud", "page", 0.0005, "2026-12-12", "https://spider.cloud/pricing"),
		mk("wolfram-alpha", "query", 0.005, "2026-12-11", "https://products.wolframalpha.com/api/pricing"),
		mk("openweather", "call", 0.0015, "2026-12-11", "https://openweathermap.org/price"),
		mk("sec-edgar", "query", 0.0, "2026-12-13", "https://www.sec.gov/edgar/sec-api-documentation"),
		mk("kagi", "search", 0.025, "2026-12-14", "https://help.kagi.com/kagi/api/search.html"),
		mk("you-com", "search", 0.005, "2026-12-14", "https://documentation.you.com/api-reference/pricing"),
		mk("diffbot", "credit", 0.001, "2026-12-14", "https://www.diffbot.com/pricing/"),
		mk("scrapingbee", "page", 0.002, "2026-12-12", "https://www.scrapingbee.com/pricing/"),
		mk("zenrows", "page", 0.002, "2026-12-12", "https://www.zenrows.com/pricing"),
		mk("linkup", "search", 0.005, "2026-12-14", "https://www.linkup.so/pricing"),
		mk("valyu", "search", 0.006, "2026-12-12", "https://www.valyu.network/pricing"),
		mk("arxiv-papers-mcp", "query", 0.0, "2026-12-13", "https://info.arxiv.org/help/api/index.html"),
		mk("noaa-weather-mcp", "query", 0.0, "2026-12-13", "https://www.weather.gov/documentation/services-web-api"),
		mk("cartesia", "call", 0.005, "2026-12-30", "https://cartesia.ai/pricing"),
		mk("deepgram", "call", 0.0043, "2026-12-30", "https://deepgram.com/pricing"),
		mk("elevenlabs", "call", 0.010, "2026-12-30", "https://elevenlabs.io/pricing"),
		mk("google-gemini", "call", 0.002, "2026-12-30", "https://ai.google.dev/gemini-api/docs/pricing"),
		mk("google-maps", "call", 0.005, "2026-12-30", "https://mapsplatform.google.com/pricing/"),
		mk("mistral-ai", "call", 0.002, "2026-12-30", "https://mistral.ai/pricing"),
		mk("agentmail", "call", 0.001, "2026-12-30", "https://agentmail.to/pricing"),
		mk("fal-ai", "call", 0.010, "2026-12-30", "https://fal.ai/pricing"),
		mk("browser-use", "session", 0.010, "2026-12-30", "https://browser-use.com/pricing"),
		mk("cohere", "call", 0.002, "2026-12-30", "https://cohere.com/pricing"),
		mk("openai", "call", 0.005, "2026-12-30", "https://openai.com/api/pricing/"),
		mk("openrouter", "call", 0.005, "2026-12-30", "https://openrouter.ai/pricing"),
		mk("vapi", "call", 0.005, "2026-12-30", "https://vapi.ai/pricing"),
		mk("hugging-face", "call", 0.001, "2026-12-30", "https://huggingface.co/pricing"),
		mk("hyperbrowser", "session", 0.010, "2026-12-30", "https://www.hyperbrowser.ai/pricing"),
		mk("bright-data", "page", 0.002, "2026-12-30", "https://brightdata.com/pricing"),
		mk("alpha-vantage", "call", 0.001, "2026-12-30", "https://www.alphavantage.co/premium/"),
		mk("twelve-data", "call", 0.001, "2026-12-30", "https://twelvedata.com/pricing"),
		mk("finnhub", "call", 0.001, "2026-12-30", "https://finnhub.io/pricing"),
		mk("hunter", "call", 0.010, "2026-12-30", "https://hunter.io/pricing"),
		mk("apollo", "call", 0.010, "2026-12-30", "https://www.apollo.io/pricing"),
		mk("assemblyai", "call", 0.005, "2026-12-30", "https://www.assemblyai.com/pricing"),
		mk("ipinfo", "call", 0.0005, "2026-12-30", "https://ipinfo.io/pricing"),
		mk("etherscan", "call", 0.0005, "2026-12-30", "https://etherscan.io/apis"),
		mk("scrapfly", "page", 0.002, "2026-12-30", "https://scrapfly.io/pricing"),
		mk("scrapingant", "page", 0.002, "2026-12-30", "https://scrapingant.com/pricing/"),
		mk("fireflies", "call", 0.002, "2026-12-30", "https://fireflies.ai/pricing"),
		mk("mem0", "call", 0.001, "2026-12-30", "https://mem0.ai/pricing"),
		mk("recraft", "call", 0.040, "2026-12-30", "https://www.recraft.ai/pricing"),
		mk("together-ai", "call", 0.002, "2026-12-30", "https://www.together.ai/pricing"),
		mk("fireworks-ai", "call", 0.002, "2026-12-30", "https://fireworks.ai/pricing"),
		mk("cerebras-ai", "call", 0.001, "2026-12-30", "https://cerebras.ai/pricing"),
		mk("frankfurter-fx", "query", 0.0, "2026-12-30", "https://frankfurter.dev/"),
		mk("wikipedia", "query", 0.0, "2026-12-30", "https://en.wikipedia.org/api/rest_v1/"),
		mk("nws-weather", "query", 0.0, "2026-12-30", "https://www.weather.gov/documentation/services-web-api"),
	}
}
