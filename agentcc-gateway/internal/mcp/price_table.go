package mcp

import (
	"fmt"
	"math"
	"strings"
	"sync"
)

// Execution fee constants (Pricing V2, in USD micros; 1 USD = 1,000,000 micros).
const (
	BYOExecutionFeeMicros     int64 = 240
	ManagedExecutionFeeMicros int64 = 1500
	DimensionMCPBYOCalls            = "mcp_byo_calls"
	DimensionMCPManagedCalls        = "mcp_managed_calls"
	DimensionPaidToolUpstream       = "paid_tool_upstream_usd"
)

// ManagedToolPriceCard describes a verified vendor tool price card (OME-1596).
// MarkupBps defaults strictly to 0 (0% upstream passthrough).
type ManagedToolPriceCard struct {
	AppID                 string  `json:"app_id"`
	Unit                  string  `json:"unit"`
	UpstreamUSDPerUnit    float64 `json:"upstream_usd_per_unit"`
	UpstreamMicrosPerUnit int64   `json:"upstream_micros_per_unit"`
	MarkupBps             int     `json:"markup_bps"`
	BilledMicrosPerUnit   int64   `json:"billed_micros_per_unit"`
	FreeOnFailure         bool    `json:"free_on_failure"`
	LastVerifiedAt        string  `json:"last_verified_at"`
	SourceURL             string  `json:"source_url"`
}

// ComputeCosts returns (upstreamMicros, billedMicros, markupMicros) for n units.
func (c ManagedToolPriceCard) ComputeCosts(units int64) (int64, int64, int64) {
	if units <= 0 {
		return 0, 0, 0
	}
	upstreamPerUnit := int64(math.Round(c.UpstreamUSDPerUnit * 1_000_000))
	upstream := upstreamPerUnit * units
	markupBps := c.MarkupBps
	if markupBps < 0 {
		markupBps = 0
	}
	markup := int64(math.Round(float64(upstream) * float64(markupBps) / 10000.0))
	return upstream, upstream + markup, markup
}

// ValidateMetadata guarantees every card carries verification date, source URL,
// and non-negative pricing/markup (OME-1596 AC1/AC2).
func (c ManagedToolPriceCard) ValidateMetadata() error {
	if strings.TrimSpace(c.AppID) == "" {
		return fmt.Errorf("managed tool price card missing app_id")
	}
	if strings.TrimSpace(c.LastVerifiedAt) == "" {
		return fmt.Errorf("managed tool %q missing last_verified_at", c.AppID)
	}
	if !strings.HasPrefix(strings.TrimSpace(c.SourceURL), "https://") {
		return fmt.Errorf("managed tool %q missing https source_url", c.AppID)
	}
	if c.UpstreamUSDPerUnit < 0 {
		return fmt.Errorf("managed tool %q has negative upstream price", c.AppID)
	}
	if c.MarkupBps < 0 {
		return fmt.Errorf("managed tool %q has negative markup_bps", c.AppID)
	}
	return nil
}

// ManagedToolPriceTable provides thread-safe lookups for managed tool cards.
type ManagedToolPriceTable struct {
	mu    sync.RWMutex
	cards map[string]ManagedToolPriceCard
}

func NewManagedToolPriceTable(cards ...ManagedToolPriceCard) *ManagedToolPriceTable {
	m := make(map[string]ManagedToolPriceCard, len(cards))
	for _, c := range cards {
		m[strings.ToLower(strings.TrimSpace(c.AppID))] = c
	}
	return &ManagedToolPriceTable{cards: m}
}

func (t *ManagedToolPriceTable) Lookup(appID string) (ManagedToolPriceCard, bool) {
	t.mu.RLock()
	defer t.mu.RUnlock()
	c, ok := t.cards[strings.ToLower(strings.TrimSpace(appID))]
	return c, ok
}

func (t *ManagedToolPriceTable) All() []ManagedToolPriceCard {
	t.mu.RLock()
	defer t.mu.RUnlock()
	out := make([]ManagedToolPriceCard, 0, len(t.cards))
	for _, c := range t.cards {
		out = append(out, c)
	}
	return out
}

// DefaultManagedToolPriceTable returns the built-in 26-vendor verified table with
// strict 0% markup (OME-1596 AC1/AC2).
func DefaultManagedToolPriceTable() *ManagedToolPriceTable {
	return DefaultManagedToolPriceTableWithMarkup(0)
}

func DefaultManagedToolPriceTableWithMarkup(markupBps int) *ManagedToolPriceTable {
	if markupBps < 0 {
		markupBps = 0
	}
	return NewManagedToolPriceTable(defaultManagedToolPriceCardsWithMarkup(markupBps)...)
}

func defaultManagedToolPriceCardsWithMarkup(defaultMarkup int) []ManagedToolPriceCard {
	if defaultMarkup < 0 {
		defaultMarkup = 0
	}
	mk := func(appID, unit string, upstreamUSD float64, verifiedDate, sourceURL string) ManagedToolPriceCard {
		c := ManagedToolPriceCard{
			AppID:              appID,
			Unit:               unit,
			UpstreamUSDPerUnit: upstreamUSD,
			MarkupBps:          defaultMarkup,
			FreeOnFailure:      true,
			LastVerifiedAt:     verifiedDate,
			SourceURL:          sourceURL,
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
	}
}

// MCPCallUsageRecord separates execution-fee usage units (mcp_byo_calls /
// mcp_managed_calls) from vendor upstream passthrough (OME-1596 AC5).
type MCPCallUsageRecord struct {
	Dimension            string `json:"dimension"`
	Units                int64  `json:"units"`
	ExecutionFeeMicros   int64  `json:"execution_fee_micros"`
	UpstreamCostMicros   int64  `json:"upstream_cost_micros"`
	TotalBilledMicros    int64  `json:"total_billed_micros"`
	BillableExecutionFee bool   `json:"billable_execution_fee"`
}

// RateMCPCallExecution produces the exact execution-fee + vendor-passthrough
// usage breakdown for BYO and Managed OAuth MCP calls (OME-1596 AC4/AC5).
func RateMCPCallExecution(
	table *ManagedToolPriceTable,
	appID string,
	isManaged bool,
	vendorUnits int64,
	freeAllowanceExhausted bool,
) MCPCallUsageRecord {
	rec := MCPCallUsageRecord{
		Units:                1,
		BillableExecutionFee: freeAllowanceExhausted,
	}
	if !isManaged {
		rec.Dimension = DimensionMCPBYOCalls
		if freeAllowanceExhausted {
			rec.ExecutionFeeMicros = BYOExecutionFeeMicros
		}
		rec.TotalBilledMicros = rec.ExecutionFeeMicros
		return rec
	}
	rec.Dimension = DimensionMCPManagedCalls
	if freeAllowanceExhausted {
		rec.ExecutionFeeMicros = ManagedExecutionFeeMicros
	}
	if table != nil && vendorUnits > 0 {
		if card, ok := table.Lookup(appID); ok {
			_, billed, _ := card.ComputeCosts(vendorUnits)
			rec.UpstreamCostMicros = billed
		}
	}
	rec.TotalBilledMicros = rec.ExecutionFeeMicros + rec.UpstreamCostMicros
	return rec
}
